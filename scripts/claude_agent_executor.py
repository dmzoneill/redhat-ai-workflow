"""Tool execution engine for ClaudeAgent (Jira, GitLab, Git, K8s, Bonfire, Quay, Memory, Slack, Skills)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

PROJECT_ROOT = Path(__file__).parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
_AA_WORKFLOW_SRC = PROJECT_ROOT / "tool_modules" / "aa_workflow" / "src"
if str(_AA_WORKFLOW_SRC) not in sys.path:
    sys.path.insert(0, str(_AA_WORKFLOW_SRC))

logger = logging.getLogger(__name__)


def _noop_check_known_issues(tool_name: str = "", error_text: str = "") -> list[Any]:
    """Fallback known-issues lookup when server.debuggable is unavailable."""
    del tool_name, error_text
    return []


def _noop_format_known_issues(matches: list[Any]) -> str:
    """Fallback known-issues formatter when server.debuggable is unavailable."""
    del matches
    return ""


try:
    from scripts.common import memory as _imported_memory
    from scripts.common.config_loader import get_timezone as _imported_get_timezone

    MEMORY_HELPER: Any = _imported_memory
    GET_TIMEZONE_HELPER: Callable[[], str] | None = _imported_get_timezone
except ImportError:
    MEMORY_HELPER = None
    GET_TIMEZONE_HELPER = None

_OPTIONAL_DEPS: dict[str, Any] = {}

try:
    from scripts.common.context_resolver import ContextResolver as _ImportedContextResolver

    _OPTIONAL_DEPS["context_resolver"] = _ImportedContextResolver
    RESOLVER_AVAILABLE = True
except ImportError:
    RESOLVER_AVAILABLE = False

try:
    from scripts.skill_hooks import SkillHooks as _ImportedSkillHooks

    _OPTIONAL_DEPS["skill_hooks"] = _ImportedSkillHooks
    HOOKS_AVAILABLE = True
except ImportError:
    HOOKS_AVAILABLE = False

try:
    import server.debuggable as _debuggable_mod

    _CHECK_FN = getattr(_debuggable_mod, "_check_known_issues_sync", None)
    _FORMAT_FN = getattr(_debuggable_mod, "_format_known_issues", None)
    if callable(_CHECK_FN) and callable(_FORMAT_FN):
        CHECK_KNOWN_ISSUES_FN: Callable[..., list[Any]] = _CHECK_FN
        FORMAT_KNOWN_ISSUES_FN: Callable[..., str] = _FORMAT_FN
        KNOWN_ISSUES_AVAILABLE = True
    else:
        CHECK_KNOWN_ISSUES_FN = _noop_check_known_issues
        FORMAT_KNOWN_ISSUES_FN = _noop_format_known_issues
        KNOWN_ISSUES_AVAILABLE = False
except ImportError:
    CHECK_KNOWN_ISSUES_FN = _noop_check_known_issues
    FORMAT_KNOWN_ISSUES_FN = _noop_format_known_issues
    KNOWN_ISSUES_AVAILABLE = False

try:
    from skill_engine import SkillExecutor as _ImportedSkillExecutor
    from skill_engine import SkillExecutorConfig as _ImportedSkillExecutorConfig

    SKILL_EXECUTOR_CLS: Any = _ImportedSkillExecutor
    SKILL_EXECUTOR_CONFIG_CLS: Any = _ImportedSkillExecutorConfig
    SKILL_EXECUTOR_AVAILABLE = True
    SKILLS_DIR: Path | None = PROJECT_ROOT / "skills"
except ImportError as exc:
    SKILL_EXECUTOR_CLS = None
    SKILL_EXECUTOR_CONFIG_CLS = None
    SKILL_EXECUTOR_AVAILABLE = False
    SKILLS_DIR = None
    logger.debug("Skill executor not available: %s", exc)

try:
    from services.slack.dbus import SlackAgentClient as _ImportedSlackAgentClient

    _OPTIONAL_DEPS["slack_client"] = _ImportedSlackAgentClient
except ImportError:
    pass

_AA_IMAGE_BASE = "quay.io/redhat-user-workloads/aap-aa-tenant/aap-aa-main/automation-analytics-backend-main"
_AA_REPOSITORY = "aap-aa-tenant/aap-aa-main/automation-analytics-backend-main"

_KUBECONFIG_MAP = {
    "stage": "config.s",
    "s": "config.s",
    "production": "config.p",
    "prod": "config.p",
    "p": "config.p",
    "ephemeral": "config.e",
    "e": "config.e",
    "appsre-pipelines": "config.ap",
    "ap": "config.ap",
}


def _load_skill_yaml(skill_file: Path) -> Any:
    """Load a skill YAML file synchronously (called via asyncio.to_thread)."""
    with open(skill_file, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _format_image_not_found(template_ref: str) -> str:
    """Format the hard-stop message when a Quay image does not exist."""
    return (
        "❌ **STOP: Image not found in Quay**\n\n"
        f"The image for commit `{template_ref[:12]}` does not exist in redhat-user-workloads.\n\n"
        f"**Image checked:** `{_AA_IMAGE_BASE}:{template_ref}`\n\n"
        "**Possible causes:**\n"
        "1. Konflux hasn't built the image yet (check pipeline status)\n"
        "2. The commit SHA is incorrect\n"
        "3. The build failed\n\n"
        "**What to do:**\n"
        "1. Check Konflux build status for this commit\n"
        "2. Wait for the build to complete\n"
        "3. Retry once the image is available\n\n"
        "**DO NOT** proceed with deployment - it will fail with ImagePullBackOff."
    )


def _build_bonfire_deploy_cmd(namespace: str, component: str, template_ref: str, digest: str) -> list[str]:
    """Build the exact ITS bonfire deploy command for Automation Analytics."""
    return [
        "bonfire",
        "deploy",
        "--source=appsre",
        "--ref-env",
        "insights-production",
        "--namespace",
        namespace,
        "--timeout",
        "900",
        "--optional-deps-method",
        "hybrid",
        "--frontends",
        "false",
        "--component",
        component,
        "--no-remove-resources",
        "all",
        "--set-template-ref",
        f"{component}={template_ref}",
        "--set-parameter",
        f"{component}/IMAGE={_AA_IMAGE_BASE}@sha256",
        "--set-parameter",
        f"{component}/IMAGE_TAG={digest}",
        "tower-analytics",
    ]


class ToolExecutor:
    """Executes tools by calling the appropriate CLI commands or MCP tools.

    Uses ContextResolver to determine repo paths from URLs and issue keys.
    Uses SkillHooks to emit event notifications (DMs to PR authors, team updates).
    """

    def __init__(self, project_root: Path) -> None:
        self.project_root: Path = project_root
        self.rh_issue: str = os.getenv("RH_ISSUE_CLI", "rh-issue")
        self.resolver: Any = self._init_resolver()
        self.hooks: Any = self._init_hooks()

    @staticmethod
    def _init_resolver() -> Any:
        resolver_cls = _OPTIONAL_DEPS.get("context_resolver")
        if not RESOLVER_AVAILABLE or resolver_cls is None:
            return None
        try:
            resolver = resolver_cls()
            logger.info("Context resolver loaded with %d repositories", len(resolver.repos))
            return resolver
        except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
            logger.warning("Failed to load context resolver: %s", exc)
            return None

    @staticmethod
    def _init_hooks() -> Any:
        hooks_cls = _OPTIONAL_DEPS.get("skill_hooks")
        if not HOOKS_AVAILABLE or hooks_cls is None:
            return None
        try:
            hooks = hooks_cls.from_config()
            logger.info("Skill hooks initialized for event notifications")
            return hooks
        except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
            logger.warning("Failed to load skill hooks: %s", exc)
            return None

    async def execute(self, tool_name: str, arguments: dict[str, Any]) -> str:
        """Execute a tool and return the result."""
        logger.info("Executing tool: %s with %s", tool_name, arguments)

        handlers: list[tuple[str, Callable[[str, dict[str, Any]], Any]]] = [
            ("jira_", self._execute_jira),
            ("gitlab_", self._execute_gitlab),
            ("git_", self._execute_git),
            ("k8s_", self._execute_k8s),
            ("bonfire_", self._execute_bonfire),
            ("quay_", self._execute_quay),
            ("memory_", self._execute_memory),
            ("slack_", self._execute_slack),
        ]

        try:
            if tool_name == "skill_run":
                return await self._execute_skill(arguments)
            for prefix, handler in handlers:
                if tool_name.startswith(prefix):
                    return str(await handler(tool_name, arguments))
            return f"Unknown tool: {tool_name}"
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError) as exc:
            logger.exception("Tool execution error for %s", tool_name)
            return self.format_tool_error(tool_name, exc)

    @staticmethod
    def format_tool_error(tool_name: str, exc: BaseException) -> str:
        """Format a tool execution error and enrich with known issues if available."""
        error_msg = str(exc)

        matches = CHECK_KNOWN_ISSUES_FN(tool_name=tool_name, error_text=error_msg)
        known_text = FORMAT_KNOWN_ISSUES_FN(matches)

        if known_text:
            return f"❌ Error with {tool_name}: {error_msg}\n{known_text}"
        return (
            f"❌ The {tool_name} tool failed: {error_msg}\n\n"
            f"💡 **Auto-fix:** `debug_tool('{tool_name}')`\n"
            f"📚 **After fixing:** `learn_tool_fix('{tool_name}', '<pattern>', '<cause>', '<fix>')`"
        )

    @staticmethod
    async def _spawn_allowed_command(
        executable: str,
        args: list[str],
        cwd: str,
        run_env: dict[str, str],
    ) -> asyncio.subprocess.Process:
        """Spawn an allow-listed CLI binary asynchronously using static executable names."""
        binary = Path(executable).name
        pipe = asyncio.subprocess.PIPE
        if binary == "git":
            return await asyncio.create_subprocess_exec("git", *args, stdout=pipe, stderr=pipe, cwd=cwd, env=run_env)
        if binary == "glab":
            return await asyncio.create_subprocess_exec("glab", *args, stdout=pipe, stderr=pipe, cwd=cwd, env=run_env)
        if binary == "kubectl":
            return await asyncio.create_subprocess_exec(
                "kubectl", *args, stdout=pipe, stderr=pipe, cwd=cwd, env=run_env
            )
        if binary == "bonfire":
            return await asyncio.create_subprocess_exec(
                "bonfire", *args, stdout=pipe, stderr=pipe, cwd=cwd, env=run_env
            )
        if binary == "skopeo":
            return await asyncio.create_subprocess_exec("skopeo", *args, stdout=pipe, stderr=pipe, cwd=cwd, env=run_env)
        if binary == "rh-issue":
            return await asyncio.create_subprocess_exec(
                "rh-issue", *args, stdout=pipe, stderr=pipe, cwd=cwd, env=run_env
            )
        raise ValueError(f"Unsupported command executable: {binary}")

    async def _run_command(
        self,
        cmd: list[str],
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        """Run an allow-listed CLI command asynchronously and return combined output."""
        if not cmd:
            return "Unable to execute that command right now."
        try:
            run_env = os.environ.copy()
            if env:
                run_env.update(env)

            # Clear virtualenv variables so pipenv commands (like rh-issue) use their own venv
            for var in ("VIRTUAL_ENV", "PIPENV_ACTIVE", "PYTHONHOME"):
                run_env.pop(var, None)
            run_env["PIPENV_IGNORE_VIRTUALENVS"] = "1"

            proc = await self._spawn_allowed_command(
                cmd[0],
                cmd[1:],
                cwd or str(self.project_root),
                run_env,
            )
            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=60)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                return "The command timed out. Please try a simpler request."

            output = stdout_bytes.decode("utf-8", errors="replace")
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")
            if proc.returncode != 0 and stderr_text:
                output += f"\nError: {stderr_text}"
            return output.strip() or "(no output)"
        except (OSError, ValueError, RuntimeError):
            logger.exception("Command execution failed")
            return "Unable to execute that command right now."

    async def _execute_jira(self, tool_name: str, args: dict[str, Any]) -> str:
        """Execute Jira tools via rh-issue CLI."""
        if tool_name == "jira_view":
            return await self._run_command([self.rh_issue, "view", args.get("issue_key", "")])
        if tool_name == "jira_search":
            return await self._run_command(
                [self.rh_issue, "search", args.get("jql", ""), "--max", str(args.get("max_results", 10))]
            )
        if tool_name == "jira_comment":
            return await self._run_command(
                [self.rh_issue, "comment", args.get("issue_key", ""), args.get("comment", "")]
            )
        return f"Unknown Jira tool: {tool_name}"

    def _resolve_gitlab_context(self, args: dict[str, Any]) -> dict[str, Any]:
        """Resolve GitLab project, MR ID, and execution context from arguments."""
        mr_input = args.get("mr_id", "") or args.get("url", "")
        project = args.get("repo", args.get("project", ""))
        mr_id = ""
        local_repo_path: str | None = None

        if self.resolver and mr_input:
            ctx = self.resolver.from_message(mr_input)
            project = ctx.gitlab_project or project
            mr_id = ctx.mr_id or mr_id
            if ctx.repo_path:
                local_repo_path = ctx.repo_path
                logger.info("Resolved GitLab project to local path: %s", local_repo_path)

        if not project or not mr_id:
            url_match = re.match(r"https?://[^/]+/(.+?)/-/merge_requests/(\d+)", mr_input)
            if url_match:
                project = project or url_match.group(1)
                mr_id = mr_id or url_match.group(2)
            else:
                mr_id = mr_id or mr_input.lstrip("!").strip()

        if not local_repo_path and project and self.resolver:
            local_repo_path = self.resolver.get_repo_path(project)

        if local_repo_path and Path(local_repo_path).exists():
            run_cwd: str | None = local_repo_path
            use_repo_flag = False
            logger.info("Running glab from local repo: %s", run_cwd)
        else:
            run_cwd = None
            use_repo_flag = True
            logger.info("Running glab with --repo flag: %s", project)

        return {
            "project": project,
            "mr_id": mr_id,
            "run_cwd": run_cwd,
            "use_repo_flag": use_repo_flag,
        }

    async def _gitlab_mr_view(self, ctx: dict[str, Any]) -> str:
        """Execute gitlab_mr_view tool."""
        if not ctx["mr_id"]:
            return "MR ID is required for gitlab_mr_view"
        cmd = ["glab", "mr", "view", ctx["mr_id"], "--web=false"]
        if ctx["use_repo_flag"]:
            cmd.extend(["--repo", ctx["project"]])
        return await self._run_command(cmd, cwd=ctx["run_cwd"])

    async def _gitlab_mr_list(self, ctx: dict[str, Any], args: dict[str, Any]) -> str:
        """Execute gitlab_mr_list tool."""
        cmd = ["glab", "mr", "list"]
        if args.get("author"):
            cmd.extend(["--author", args["author"]])
        cmd.extend(["--state", args.get("state", "opened")])
        if ctx["use_repo_flag"]:
            cmd.extend(["--repo", ctx["project"]])
        return await self._run_command(cmd, cwd=ctx["run_cwd"])

    async def _gitlab_pipeline_status(self, ctx: dict[str, Any]) -> str:
        """Execute gitlab_pipeline_status tool."""
        cmd = ["glab", "ci", "status"]
        if ctx["use_repo_flag"]:
            cmd.extend(["--repo", ctx["project"]])
        return await self._run_command(cmd, cwd=ctx["run_cwd"])

    async def _gitlab_mr_approve(self, ctx: dict[str, Any], args: dict[str, Any]) -> str:
        """Execute gitlab_mr_approve tool with event emission."""
        if not ctx["mr_id"]:
            return "MR ID is required for gitlab_mr_approve"
        cmd = ["glab", "mr", "approve", ctx["mr_id"]]
        if ctx["use_repo_flag"]:
            cmd.extend(["--repo", ctx["project"]])
        result = await self._run_command(cmd, cwd=ctx["run_cwd"])

        if self.hooks and "error" not in result.lower():
            await self.hooks.emit(
                "review_approved",
                {
                    "mr_id": ctx["mr_id"],
                    "author": args.get("author", ""),
                    "project": ctx["project"],
                    "target_branch": args.get("target_branch", "main"),
                },
            )
        return result

    async def _gitlab_mr_comment(self, ctx: dict[str, Any], args: dict[str, Any]) -> str:
        """Execute gitlab_mr_comment tool with event emission."""
        if not ctx["mr_id"]:
            return "MR ID is required for gitlab_mr_comment"
        comment = args.get("comment", args.get("body", ""))
        if not comment:
            return "Comment text is required"
        cmd = ["glab", "mr", "note", ctx["mr_id"], "-m", comment]
        if ctx["use_repo_flag"]:
            cmd.extend(["--repo", ctx["project"]])
        result = await self._run_command(cmd, cwd=ctx["run_cwd"])

        if self.hooks and "error" not in result.lower():
            await self.hooks.emit(
                "review_comment",
                {"mr_id": ctx["mr_id"], "author": args.get("author", ""), "project": ctx["project"]},
            )
        return result

    async def _gitlab_mr_merge(self, ctx: dict[str, Any], args: dict[str, Any]) -> str:
        """Execute gitlab_mr_merge tool with event emission."""
        if not ctx["mr_id"]:
            return "MR ID is required for gitlab_mr_merge"
        cmd = ["glab", "mr", "merge", ctx["mr_id"], "--yes"]
        if args.get("squash"):
            cmd.append("--squash")
        if ctx["use_repo_flag"]:
            cmd.extend(["--repo", ctx["project"]])
        result = await self._run_command(cmd, cwd=ctx["run_cwd"])

        if self.hooks and "error" not in result.lower():
            await self.hooks.emit(
                "mr_merged",
                {
                    "mr_id": ctx["mr_id"],
                    "author": args.get("author", ""),
                    "project": ctx["project"],
                    "target_branch": args.get("target_branch", "main"),
                },
            )
        return result

    async def _execute_gitlab(self, tool_name: str, args: dict[str, Any]) -> str:
        """Execute GitLab tools using ContextResolver for URL and project resolution."""
        ctx = self._resolve_gitlab_context(args)
        if not ctx["project"]:
            return "Project/repo is required. Provide a full GitLab URL or specify the project."

        dispatch: dict[str, Callable[[], Any]] = {
            "gitlab_mr_view": lambda: self._gitlab_mr_view(ctx),
            "gitlab_mr_list": lambda: self._gitlab_mr_list(ctx, args),
            "gitlab_pipeline_status": lambda: self._gitlab_pipeline_status(ctx),
            "gitlab_mr_approve": lambda: self._gitlab_mr_approve(ctx, args),
            "gitlab_mr_comment": lambda: self._gitlab_mr_comment(ctx, args),
            "gitlab_mr_merge": lambda: self._gitlab_mr_merge(ctx, args),
        }
        handler = dispatch.get(tool_name)
        if handler is None:
            return f"Unknown GitLab tool: {tool_name}"
        return str(await handler())

    async def _execute_git(self, tool_name: str, args: dict[str, Any]) -> str:
        """Execute Git tools, resolving repo paths from issue keys or repo names."""
        repo_path = args.get("repo_path", "")

        if not repo_path and self.resolver:
            issue_key = args.get("issue_key", "")
            if issue_key:
                ctx = self.resolver.from_issue_key(issue_key)
                if ctx.repo_path:
                    repo_path = ctx.repo_path
                    logger.info("Resolved git repo from issue key: %s", repo_path)

            repo_name = args.get("repo_name", "")
            if repo_name and not repo_path:
                ctx = self.resolver.from_repo_name(repo_name)
                if ctx.repo_path:
                    repo_path = ctx.repo_path

        if not repo_path:
            repo_path = str(self.project_root)

        if not Path(repo_path).exists():
            return f"Repository path not found: {repo_path}"

        if tool_name == "git_status":
            return await self._run_command(["git", "status", "-sb"], cwd=repo_path)
        if tool_name == "git_log":
            count = args.get("count", 10)
            return await self._run_command(["git", "log", f"-{count}", "--oneline"], cwd=repo_path)
        return f"Unknown Git tool: {tool_name}"

    @staticmethod
    def _get_kubeconfig(environment: str) -> str:
        """Get kubeconfig path for environment."""
        config_name = _KUBECONFIG_MAP.get(environment.lower(), f"config.{environment}")
        return str(Path.home() / ".kube" / config_name)

    async def _execute_k8s(self, tool_name: str, args: dict[str, Any]) -> str:
        """Execute Kubernetes tools via kubectl."""
        namespace = args.get("namespace", "")
        environment = args.get("environment", "stage")

        if namespace.startswith(("ephemeral-", "tower-analytics-pr-")):
            environment = "ephemeral"

        env = {"KUBECONFIG": self._get_kubeconfig(environment)}

        if tool_name == "k8s_get_pods":
            return await self._run_command(["kubectl", "get", "pods", "-n", namespace], env=env)
        if tool_name == "k8s_get_events":
            return await self._run_command(
                ["kubectl", "get", "events", "-n", namespace, "--sort-by=.lastTimestamp"],
                env=env,
            )
        if tool_name == "k8s_logs":
            pod = args.get("pod", "")
            tail = args.get("tail", 100)
            return await self._run_command(["kubectl", "logs", "-n", namespace, pod, f"--tail={tail}"], env=env)
        return f"Unknown K8s tool: {tool_name}"

    @staticmethod
    def _get_bonfire_env() -> dict[str, str]:
        """Get environment for bonfire commands (ephemeral cluster)."""
        env = os.environ.copy()
        env["KUBECONFIG"] = str(Path.home() / ".kube" / "config.e")
        return env

    async def _bonfire_reserve(self, args: dict[str, Any], env: dict[str, str]) -> str:
        duration = args.get("duration", "2h")
        cmd = [
            "bonfire",
            "namespace",
            "reserve",
            "--duration",
            duration,
            "--pool",
            "default",
            "--timeout",
            "600",
            "--force",
        ]
        return await self._run_command(cmd, env=env)

    async def _bonfire_list(self, args: dict[str, Any], env: dict[str, str]) -> str:
        cmd = ["bonfire", "namespace", "list"]
        if args.get("mine_only", True):
            cmd.append("--mine")
        return await self._run_command(cmd, env=env)

    async def _bonfire_release(self, args: dict[str, Any], env: dict[str, str]) -> str:
        namespace = args.get("namespace", "")
        if not namespace:
            return "Error: namespace is required"
        check_result = await self._run_command(["bonfire", "namespace", "list", "--mine"], env=env)
        if namespace not in check_result:
            return f"Cannot release namespace '{namespace}' - not in your namespaces:\n{check_result}"
        return await self._run_command(["bonfire", "namespace", "release", namespace], env=env)

    async def _bonfire_deploy_aa(self, args: dict[str, Any], env: dict[str, str]) -> str:
        namespace = args.get("namespace", "")
        template_ref = args.get("template_ref", "")
        image_tag = args.get("image_tag", "")
        billing = bool(args.get("billing", False))

        if not all([namespace, template_ref, image_tag]):
            return "Error: namespace, template_ref, and image_tag are all required"
        if len(template_ref) != 40:
            return f"Error: template_ref must be 40-char git SHA, got {len(template_ref)} chars"

        digest = image_tag.removeprefix("sha256:")
        if len(digest) != 64:
            return (
                f"Error: image_tag must be 64-char sha256 digest, got {len(digest)} chars. "
                "Use quay_get_tag to get the digest."
            )

        component = "tower-analytics-billing-clowdapp" if billing else "tower-analytics-clowdapp"
        logger.info("Checking if image exists: %s:%s", _AA_IMAGE_BASE, template_ref)
        image_ref = f"docker://quay.io/redhat-user-workloads/{_AA_REPOSITORY}:{template_ref}"
        check_result = await self._run_command(["skopeo", "inspect", "--raw", image_ref])

        if "manifest unknown" in check_result.lower() or "error" in check_result.lower():
            return _format_image_not_found(template_ref)

        if "schemaVersion" not in check_result and "mediaType" not in check_result:
            return (
                "⚠️ **Image check inconclusive**\n\n"
                "Got unexpected response when checking image:\n"
                f"```\n{check_result[:500]}\n```\n\n"
                "Please verify the image exists before proceeding."
            )

        logger.info("Image verified: %s:%s", _AA_IMAGE_BASE, template_ref)
        cmd = _build_bonfire_deploy_cmd(namespace, component, template_ref, digest)
        logger.info("Bonfire deploy command: KUBECONFIG=%s %s", env["KUBECONFIG"], " ".join(cmd))
        return await self._run_command(cmd, env=env)

    async def _execute_bonfire(self, tool_name: str, args: dict[str, Any]) -> str:
        """Execute bonfire tools for ephemeral namespace management."""
        env = self._get_bonfire_env()
        dispatch: dict[str, Callable[[dict[str, Any], dict[str, str]], Any]] = {
            "bonfire_namespace_reserve": self._bonfire_reserve,
            "bonfire_namespace_list": self._bonfire_list,
            "bonfire_namespace_release": self._bonfire_release,
            "bonfire_deploy_aa": self._bonfire_deploy_aa,
        }
        handler = dispatch.get(tool_name)
        if handler is None:
            return f"Unknown bonfire tool: {tool_name}"
        return str(await handler(args, env))

    async def _execute_quay(self, tool_name: str, args: dict[str, Any]) -> str:
        """Execute Quay tools to check images."""
        if tool_name != "quay_get_tag":
            return f"Unknown Quay tool: {tool_name}"

        repository = args.get("repository", "")
        tag = args.get("tag", "")
        if not repository or not tag:
            return "Error: repository and tag are required"

        image_ref = f"docker://quay.io/redhat-user-workloads/{repository}:{tag}"
        result = await self._run_command(["skopeo", "inspect", image_ref])

        if "manifest unknown" in result.lower() or "error" in result.lower():
            return f"Image not found: {repository}:{tag}\n\nThe image may not be built yet. Check Konflux build status."

        digest_match = re.search(r'"Digest":\s*"sha256:([a-f0-9]{64})"', result)
        if digest_match:
            digest = digest_match.group(1)
            return (
                f"Image found!\n\n**Tag:** {tag}\n**Manifest Digest:** sha256:{digest}\n\n"
                "Use the 64-char digest (without 'sha256:' prefix) as image_tag for bonfire_deploy_aa."
            )

        return f"Image exists but could not parse digest:\n{result[:500]}"

    @staticmethod
    def _execute_memory_read(key: str, read_memory: Callable[[str], Any]) -> str:
        """Execute memory_read tool."""
        if not key:
            memory_dir = Path.home() / ".config/aa_workflow/memory"
            if not memory_dir.exists():
                return "No memory directory found"
            files = [str(f.relative_to(memory_dir)).replace(".yaml", "") for f in memory_dir.rglob("*.yaml")]
            return "Available memory files:\n" + "\n".join(f"- {f}" for f in sorted(files))

        data = read_memory(key)
        if not data:
            return f"Memory file '{key}' is empty or not found"
        return f"## Memory: {key}\n```yaml\n{yaml.safe_dump(data, default_flow_style=False)}\n```"

    @staticmethod
    def _execute_memory_append(
        key: str,
        list_path: str,
        item_str: Any,
        append_to_list: Callable[[str, str, Any], Any],
    ) -> str:
        """Execute memory_append tool."""
        if not key or not list_path:
            return "Error: key and list_path are required"

        try:
            item = yaml.safe_load(item_str) if isinstance(item_str, str) else item_str
        except (yaml.YAMLError, ValueError, TypeError) as exc:
            logger.debug("Suppressed error in _execute_memory_append: %s", exc)
            item = {"value": item_str}

        append_to_list(key, list_path, item)
        return f"Appended to {key}.{list_path}"

    @staticmethod
    def _execute_memory_session_log(action: str, details: str) -> str:
        """Execute memory_session_log tool."""
        if not action:
            return "Error: action is required"
        if MEMORY_HELPER is None or GET_TIMEZONE_HELPER is None:
            return "Failed to log: memory helpers unavailable"

        try:
            tz = ZoneInfo(GET_TIMEZONE_HELPER())
            today = datetime.now(tz).strftime("%Y-%m-%d")
            log_key = f"sessions/{today}"

            log_data = MEMORY_HELPER.read_memory(log_key) or {"date": today, "entries": []}
            entry: dict[str, str] = {"time": datetime.now(tz).strftime("%H:%M"), "action": action}
            if details:
                entry["details"] = details

            log_data.setdefault("entries", []).append(entry)
            MEMORY_HELPER.write_memory(log_key, log_data)
            return f"Logged: {action}"
        except (OSError, ValueError, KeyError, RuntimeError, TypeError) as exc:
            return f"Failed to log: {exc}"

    async def _execute_memory(self, tool_name: str, args: dict[str, Any]) -> str:
        """Execute memory tools using scripts.common.memory helpers."""
        if MEMORY_HELPER is None:
            return "Memory tools not available (scripts.common.memory not found)"

        if tool_name == "memory_read":
            return self._execute_memory_read(args.get("key", ""), MEMORY_HELPER.read_memory)
        if tool_name == "memory_append":
            return self._execute_memory_append(
                args.get("key", ""),
                args.get("list_path", ""),
                args.get("item", "{}"),
                MEMORY_HELPER.append_to_list,
            )
        if tool_name == "memory_session_log":
            return self._execute_memory_session_log(args.get("action", ""), args.get("details", ""))

        return f"Unknown memory tool: {tool_name}"

    async def _execute_slack(self, tool_name: str, args: dict[str, Any]) -> str:
        """Execute Slack tools via D-Bus or direct API."""
        if tool_name != "slack_send_message":
            return f"Unknown Slack tool: {tool_name}"

        channel_id = args.get("channel_id", "")
        text = args.get("text", "")
        thread_ts = args.get("thread_ts", "")
        if not channel_id or not text:
            return "Error: channel_id and text are required"
        slack_cls = _OPTIONAL_DEPS.get("slack_client")
        if slack_cls is None:
            return "❌ Error sending to Slack: SlackAgentClient not available"

        try:
            client = slack_cls()
            if not await client.connect():
                reply = "❌ D-Bus not connected - is slack-daemon running?"
            else:
                result = await client.send_message(channel_id, text, thread_ts or "")
                await client.disconnect()
                if result.get("success"):
                    suffix = f" in thread {thread_ts}" if thread_ts else ""
                    reply = f"✅ Message sent to {channel_id}{suffix}"
                else:
                    reply = f"❌ Failed to send message: {result.get('error', 'unknown error')}"
            return reply
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            logger.error("Slack send failed: %s", exc)
            return f"❌ Error sending to Slack: {exc}"

    async def _execute_skill(self, args: dict[str, Any]) -> str:
        """Execute a workflow skill from YAML using the full SkillExecutor."""
        skill_name = args.get("skill_name", "")
        inputs = args.get("inputs", {})

        if isinstance(inputs, str):
            try:
                inputs = json.loads(inputs)
            except json.JSONDecodeError:
                inputs = {}

        if "slack_format" not in inputs:
            inputs["slack_format"] = True

        if not SKILL_EXECUTOR_AVAILABLE or SKILLS_DIR is None:
            logger.warning("Skill executor not available, using inline fallback")
            return await self._skill_fallback(
                skill_name, inputs, f"Skill executor not available. Cannot run: {skill_name}"
            )

        skill_file = SKILLS_DIR / f"{skill_name}.yaml"
        if not skill_file.exists():
            available = [f.stem for f in SKILLS_DIR.glob("*.yaml")] if SKILLS_DIR.exists() else []
            return f"❌ Skill not found: {skill_name}\n\nAvailable: {', '.join(sorted(available)) or 'none'}"

        try:
            skill = await asyncio.to_thread(_load_skill_yaml, skill_file)
            agent_config = SKILL_EXECUTOR_CONFIG_CLS(debug=True, source="slack")
            executor = SKILL_EXECUTOR_CLS(skill=skill, inputs=inputs, config=agent_config, server=None)
            return str(await executor.execute())
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, yaml.YAMLError) as exc:
            logger.exception("Skill execution error for %s", skill_name)
            return await self._skill_fallback(skill_name, inputs, f"❌ Skill execution failed: {exc}")

    async def _skill_fallback(self, skill_name: str, inputs: dict[str, Any], error_message: str) -> str:
        """Fall back to inline test_mr_ephemeral execution or return error_message."""
        if skill_name == "test_mr_ephemeral":
            logger.info("Falling back to inline executor for test_mr_ephemeral")
            return await self._skill_test_mr_ephemeral(inputs)
        return error_message

    async def _resolve_mr_commit_sha(self, mr_id: Any, commit_sha: str) -> tuple[str, str | None]:
        """Resolve and validate a 40-char commit SHA from mr_id or commit_sha."""
        if mr_id and not commit_sha:
            mr_result = await self._run_command(["glab", "api", f"projects/:id/merge_requests/{mr_id}"])
            try:
                mr_data = json.loads(mr_result)
                commit_sha = mr_data.get("sha", "")
                if mr_data.get("state", "") == "merged" and mr_data.get("merge_commit_sha"):
                    commit_sha = mr_data["merge_commit_sha"]
                    logger.info("MR %s is merged, using merge commit: %s", mr_id, commit_sha[:12])
            except (json.JSONDecodeError, TypeError, AttributeError) as exc:
                sha_match = re.search(r"[a-f0-9]{40}", mr_result)
                if sha_match:
                    commit_sha = sha_match.group(0)
                else:
                    return "", f"Could not get commit SHA from MR {mr_id}: {exc}"

        if len(commit_sha) != 40:
            expand_result = await self._run_command(["git", "rev-parse", commit_sha])
            if len(expand_result.strip()) == 40:
                commit_sha = expand_result.strip()
            else:
                return "", f"Invalid commit SHA: {commit_sha}. Need 40-char SHA."
        return commit_sha, None

    async def _fetch_quay_digest(self, commit_sha: str) -> tuple[str, str | None]:
        """Look up the 64-char sha256 digest in Quay for commit_sha."""
        quay_result = await self._execute_quay(
            "quay_get_tag",
            {"repository": _AA_REPOSITORY, "tag": commit_sha},
        )
        if "not found" in quay_result.lower() or "error" in quay_result.lower():
            msg = (
                f"❌ Image not ready for commit {commit_sha[:12]}.\n\n"
                "The Konflux build may still be in progress. Check back in a few minutes.\n\n"
                f"{quay_result}"
            )
            return "", msg

        digest_match = re.search(r"sha256:([a-f0-9]{64})", quay_result)
        if not digest_match:
            return "", f"Could not extract sha256 digest from Quay:\n{quay_result[:500]}"
        return digest_match.group(1), None

    async def _skill_test_mr_ephemeral(self, inputs: dict[str, Any]) -> str:
        """Execute test_mr_ephemeral skill inline using bonfire tools."""
        mr_id = inputs.get("mr_id")
        commit_sha = str(inputs.get("commit_sha") or "")
        billing = bool(inputs.get("billing", False))
        duration = inputs.get("duration", "2h")

        if not mr_id and not commit_sha:
            return "Error: need either mr_id or commit_sha"

        commit_sha, err = await self._resolve_mr_commit_sha(mr_id, commit_sha)
        if err:
            return err

        image_digest, quay_err = await self._fetch_quay_digest(commit_sha)
        if quay_err:
            return quay_err

        reserve_result = await self._execute_bonfire("bonfire_namespace_reserve", {"duration": duration})
        ns_match = re.search(r"(ephemeral-[a-z0-9]+)", reserve_result.lower())
        if not ns_match:
            return f"Could not reserve namespace:\n{reserve_result}"
        namespace = ns_match.group(1)

        deploy_result = await self._execute_bonfire(
            "bonfire_deploy_aa",
            {
                "namespace": namespace,
                "template_ref": commit_sha,
                "image_tag": image_digest,
                "billing": billing,
            },
        )
        component = "billing" if billing else "main"
        return (
            "## ✅ Ephemeral Deployment Complete\n\n"
            f"**MR:** {mr_id or 'N/A'}\n"
            f"**Commit:** `{commit_sha[:12]}`\n"
            f"**Namespace:** `{namespace}`\n"
            f"**Component:** {component}\n\n"
            f"{deploy_result}\n\n"
            "**Next steps:**\n"
            f"- Check pods: `k8s_get_pods` with namespace='{namespace}'\n"
            f"- Release when done: `bonfire_namespace_release` with namespace='{namespace}'"
        )
