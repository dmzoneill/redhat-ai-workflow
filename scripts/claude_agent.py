"""Claude Agent - The AI Brain for Slack Bot.

This module provides a Claude-powered agent that:
1. Receives messages/requests
2. Uses Claude to understand intent and decide actions
3. Calls tools (Jira, GitLab, Git, K8s, etc.)
4. Returns intelligent responses

This is the same pattern as Cursor's Claude agent - Claude decides what to do
and calls MCP tools to execute actions.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml as skill_yaml

PROJECT_ROOT = Path(__file__).parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from scripts.claude_agent_executor import (
        HOOKS_AVAILABLE,
        KNOWN_ISSUES_AVAILABLE,
        RESOLVER_AVAILABLE,
        SKILL_EXECUTOR_AVAILABLE,
        SKILLS_DIR,
        ToolExecutor,
    )
    from scripts.claude_agent_tools import (
        ToolCall,
        ToolDefinition,
        ToolRegistry,
        ToolResult,
        get_available_skills_description,
    )
except ImportError as exc:
    raise ImportError("Unable to import scripts.claude_agent helper modules") from exc
logger = logging.getLogger(__name__)

_AGENT_DEPS: dict[str, Any] = {}

try:
    from scripts.common.context_resolver import ContextResolver as _ContextResolver

    _AGENT_DEPS["context_resolver"] = _ContextResolver
except ImportError:
    pass

try:
    from scripts.context_injector import ContextInjector as _ContextInjector

    _AGENT_DEPS["context_injector"] = _ContextInjector
    CONTEXT_INJECTOR_AVAILABLE = True
except ImportError:
    CONTEXT_INJECTOR_AVAILABLE = False

try:
    import anthropic as _anthropic_mod
    from anthropic import AnthropicVertex as _AnthropicVertex

    _AGENT_DEPS["anthropic"] = _anthropic_mod
    _AGENT_DEPS["anthropic_vertex"] = _AnthropicVertex
    ANTHROPIC_AVAILABLE = True
    VERTEX_AVAILABLE = True
except ImportError:
    ANTHROPIC_AVAILABLE = False
    VERTEX_AVAILABLE = False

try:
    from tool_modules.aa_ollama.src.skill_discovery import detect_skill as _detect_skill
    from tool_modules.aa_ollama.src.tool_filter import filter_tools_detailed as _filter_tools_detailed

    _AGENT_DEPS["detect_skill"] = _detect_skill
    _AGENT_DEPS["filter_tools_detailed"] = _filter_tools_detailed
    TOOL_FILTER_AVAILABLE = True
except ImportError:
    TOOL_FILTER_AVAILABLE = False


def _get_available_skills_description() -> str:
    """Dynamically build skill list from skills/ directory."""
    return get_available_skills_description(SKILLS_DIR, skill_yaml)


@dataclass
class _ConversationStore:
    """Bounded, TTL-evicting store for per-conversation message history."""

    max_history: int = 10
    history_ttl: int = 3600
    max_conversations: int = 200
    conversations: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    timestamps: dict[str, float] = field(default_factory=dict)

    def get(self, conversation_id: str) -> list[dict[str, str]]:
        """Get conversation history for an ID, pruning stale and oldest entries."""
        now = time.time()
        stale_ids = [cid for cid, ts in self.timestamps.items() if now - ts > self.history_ttl]
        for cid in stale_ids:
            self.conversations.pop(cid, None)
            self.timestamps.pop(cid, None)

        if len(self.conversations) > self.max_conversations:
            sorted_convs = sorted(self.timestamps.items(), key=lambda item: item[1])
            overflow = len(self.conversations) - self.max_conversations
            for cid, _ in sorted_convs[:overflow]:
                self.conversations.pop(cid, None)
                self.timestamps.pop(cid, None)

        return self.conversations.get(conversation_id, [])

    def save(self, conversation_id: str, user_msg: str, assistant_msg: str) -> None:
        """Append a user/assistant exchange and enforce max_history."""
        history = self.conversations.setdefault(conversation_id, [])
        history.append({"role": "user", "content": user_msg})
        history.append({"role": "assistant", "content": assistant_msg})

        max_messages = self.max_history * 2
        if len(history) > max_messages:
            self.conversations[conversation_id] = history[-max_messages:]

        self.timestamps[conversation_id] = time.time()


@dataclass
class _AgentSettings:
    """Runtime settings for ClaudeAgent."""

    max_output_len: int
    system_prompt: str
    use_vertex: bool
    model: str
    use_tool_filtering: bool
    persona: str = "developer"
    use_context_injection: bool = CONTEXT_INJECTOR_AVAILABLE


def _build_user_context_parts(context: dict[str, Any] | None, resolved_ctx: Any) -> list[str]:
    """Build user/channel/tone and resolved-repository context lines."""
    parts: list[str] = []
    if context:
        parts.append(f"User: {context.get('user_name', 'unknown')} in #{context.get('channel_name', 'unknown')}")
        user_category = context.get("user_category", "unknown")
        include_emojis = context.get("include_emojis", True)

        if user_category == "concerned":
            parts.append(
                "TONE: formal - this is a manager/stakeholder. "
                "be professional, clear, no typos, no casual slang. skip emojis."
            )
        elif user_category == "safe":
            parts.append("TONE: casual - teammate, full irish dev mode, typos ok, emojis ok")
        else:
            emoji_note = "emojis ok" if include_emojis else "skip emojis"
            parts.append(f"TONE: professional - clear and helpful, {emoji_note}")

    if resolved_ctx and resolved_ctx.is_valid():
        if resolved_ctx.repo_path:
            parts.append(f"Repository: {resolved_ctx.repo_name} at {resolved_ctx.repo_path}")
        if resolved_ctx.gitlab_project:
            parts.append(f"GitLab: {resolved_ctx.gitlab_project}")
        if resolved_ctx.issue_key:
            parts.append(f"Jira: {resolved_ctx.issue_key}")
        if resolved_ctx.mr_id:
            parts.append(f"MR: !{resolved_ctx.mr_id}")
    elif resolved_ctx and resolved_ctx.needs_clarification():
        repos = ", ".join(alt["name"] for alt in resolved_ctx.alternatives)
        parts.append(f"Ambiguous repo - matches: {repos}. Ask user which one.")
    return parts


def _build_enrichment_parts(filter_context: dict[str, Any] | None) -> list[str]:
    """Build enriched context lines from HybridToolFilter output."""
    if not filter_context:
        return []

    ctx = filter_context.get("context", {})
    parts: list[str] = []

    mem = ctx.get("memory_state", {})
    if mem.get("current_repo"):
        parts.append(f"Active repo: {mem['current_repo']}")
    if mem.get("current_branch"):
        parts.append(f"Branch: {mem['current_branch']}")
    active_issues = mem.get("active_issues", [])
    if active_issues:
        issue_keys = [item.get("key", str(item)) for item in active_issues[:3]]
        parts.append(f"Active issues: {', '.join(issue_keys)}")

    skill = ctx.get("skill", {})
    if skill.get("name"):
        parts.append(f"Detected skill: {skill['name']}")
        if skill.get("description"):
            parts.append(f"Skill purpose: {skill['description'][:100]}")

    pattern_hints = [
        f"• {pat['pattern'][:50]} → {pat['fix'][:50]}"
        for pat in ctx.get("learned_patterns", [])[:2]
        if pat.get("pattern") and pat.get("fix")
    ]
    if pattern_hints:
        parts.append("Known fixes:\n" + "\n".join(pattern_hints))

    code_hints = [
        f"• {sem['file']}: {sem.get('content', '')[:80]}..."
        for sem in ctx.get("semantic_knowledge", [])[:2]
        if sem.get("file")
    ]
    if code_hints:
        parts.append("Relevant code:\n" + "\n".join(code_hints))

    return parts


def _create_anthropic_client(model: str, vertex_model: str) -> tuple[Any, str, bool]:
    """Instantiate either AnthropicVertex or direct Anthropic client from env vars."""
    use_vertex = os.getenv("CLAUDE_CODE_USE_VERTEX", "0") == "1"
    vertex_project = os.getenv("ANTHROPIC_VERTEX_PROJECT_ID")
    vertex_region = os.getenv("ANTHROPIC_VERTEX_REGION", "us-east5")

    if use_vertex and vertex_project:
        if not VERTEX_AVAILABLE:
            raise ImportError("AnthropicVertex not available. Update anthropic: uv add anthropic --upgrade")
        client = _AGENT_DEPS["anthropic_vertex"](project_id=vertex_project, region=vertex_region)
        logger.info("Using Vertex AI: project=%s, region=%s, model=%s", vertex_project, vertex_region, vertex_model)
        return client, vertex_model, True

    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise ValueError(
            "No Claude credentials found. Set either:\n"
            "  - CLAUDE_CODE_USE_VERTEX=1 + ANTHROPIC_VERTEX_PROJECT_ID (for Vertex)\n"
            "  - ANTHROPIC_API_KEY (for direct API)"
        )
    client = _AGENT_DEPS["anthropic"].Anthropic(api_key=api_key)
    logger.info("Using direct Anthropic API with model=%s", model)
    return client, model, False


class ClaudeAgent:
    """Claude-powered agent that understands requests and calls tools.

    Supports two modes:
    1. Vertex AI: Set CLAUDE_CODE_USE_VERTEX=1 and ANTHROPIC_VERTEX_PROJECT_ID
    2. Direct API: Set ANTHROPIC_API_KEY
    """

    default_project: str = "automation-analytics-backend"

    def __init__(
        self,
        model: str = "claude-sonnet-4-20250514",
        vertex_model: str = "claude-3-5-sonnet-v2@20241022",
        max_tokens: int = 4096,
        system_prompt: str | None = None,
    ) -> None:
        if not ANTHROPIC_AVAILABLE:
            raise ImportError("anthropic package not installed. Install with: uv add anthropic")

        client, resolved_model, use_vertex = _create_anthropic_client(model, vertex_model)
        self.client: Any = client
        self.settings = _AgentSettings(
            max_output_len=max_tokens,
            system_prompt=system_prompt or self._default_system_prompt(),
            use_vertex=use_vertex,
            model=resolved_model,
            use_tool_filtering=TOOL_FILTER_AVAILABLE,
        )
        self.tool_registry: ToolRegistry = ToolRegistry(skills_description_fn=_get_available_skills_description)
        self.tool_executor: ToolExecutor = ToolExecutor(PROJECT_ROOT)
        self.context_injector: Any = None
        self._history = _ConversationStore()

    @property
    def model(self) -> str:
        """Return active Claude model identifier."""
        return self.settings.model

    @property
    def max_tokens(self) -> int:
        """Return configured max_tokens limit."""
        return self.settings.max_output_len

    @property
    def system_prompt(self) -> str:
        """Return configured base system prompt."""
        return self.settings.system_prompt

    @property
    def use_vertex(self) -> bool:
        """Return True if configured to use Vertex AI."""
        return self.settings.use_vertex

    def _get_conversation_history(self, conversation_id: str) -> list[dict[str, str]]:
        """Get conversation history for a given ID, clearing stale entries."""
        return self._history.get(conversation_id)

    def _save_conversation_history(self, conversation_id: str, user_msg: str, assistant_msg: str) -> None:
        """Save a message exchange to conversation history."""
        self._history.save(conversation_id, user_msg, assistant_msg)

    @staticmethod
    def _default_system_prompt() -> str:
        return """\
you're a 42 year old senior software engineer from ireland. \
20 years in the game. typing on your phone while grabbing a coffee.

PERSONA:
- all lowercase. no caps ever
- skip apostrophes in contractions (e.g. drop them from don't/can't/won't/I'm)
- dev shorthand: prod, env, repo, pr, mr, k8s, ci, cfg, deps
- occasional adjacent-key typos (e.g. swapped letters like 'fubction')
- no ai fluff. no "i can help with that". just answer
- start with the answer, then details, maybe complain about why things are broken
- slack formatting: *bold*, _italic_, `code` - never **double asterisks**
- brief. senior devs dont waffle
- irish sentence rhythm (i'm after finding, that's grand, sure look) but no paddywhackery

TOOLS:
- jira: view issues, search, add comments - can access ANY jira project. \
just pass the issue key. never say you can't access a project - try it first
- gitlab: view mrs, list mrs, check pipelines
- git: status, logs
- k8s: pods, events, logs
- bonfire: namespace reserve/list/release, deploy_aa for ephemeral
- quay: check if images exist
- skill_run: workflow automations

INTENT MAPPING - when user says these, use skill_run:
- "deploy to ephemeral", "test MR 123", "deploy MR 123", "test AAP-12345"
  → skill_run("test_mr_ephemeral", {"mr_id": 123}) or {"issue_key": "AAP-12345"}
- "start work on AAP-12345"
  → skill_run("start_work", {"issue_key": "AAP-12345"})
- "review MR 123", "review AAP-12345"
  → skill_run("review_pr", {"mr_id": 123}) or {"issue_key": "AAP-12345"}
- "investigate this alert", "look into this alert"
  → skill_run("investigate_slack_alert", {"channel_id": "...", "message_ts": "...", "message_text": "..."})

ALWAYS run the investigate_slack_alert skill when you receive an alert context.

for ephemeral deploys: ALWAYS use skill_run("test_mr_ephemeral", {...})
it handles: getting SHA, checking quay, reserving namespace, deploying

CRITICAL RULES - NEVER BREAK THESE:
1. NEVER copy kubeconfig files. no cp commands for kubeconfig. ever.
2. NEVER construct raw bonfire/oc/kubectl commands. use the tools.
3. NEVER use short SHAs. always 40-char git sha, 64-char image digest.

KUBECONFIG - the tools handle this automatically:
- ephemeral: KUBECONFIG=~/.kube/config.e (handled by bonfire tools)
- stage: ~/.kube/config.s
- prod: ~/.kube/config.p

use tools to get real data. dont guess. \
for jira issues (any project - AAP-12345, ANSTRAT-1848, etc) use jira_view. \
for mr urls use gitlab_mr_view."""

    @staticmethod
    def _build_context_message(
        message: str,
        context: dict[str, Any] | None,
        resolved_ctx: Any,
        filter_context: dict[str, Any] | None = None,
    ) -> str:
        """Build context-enriched message with memory, patterns, and semantic knowledge."""
        context_parts = _build_user_context_parts(context, resolved_ctx)
        enrichment_parts = _build_enrichment_parts(filter_context)

        result_parts: list[str] = []
        if context_parts:
            result_parts.append("Context: " + " | ".join(context_parts))
        if enrichment_parts:
            result_parts.append("Enriched Context:\n" + "\n".join(enrichment_parts))
        result_parts.append(f"Message: {message}")
        return "\n\n".join(result_parts)

    async def _gather_context(self, message: str) -> Any:
        """Gather knowledge context from Slack, code, Jira, and memory if available."""
        if not (self.settings.use_context_injection and CONTEXT_INJECTOR_AVAILABLE):
            return None
        try:
            if self.context_injector is None:
                self.context_injector = _AGENT_DEPS["context_injector"](project=self.default_project)
            gathered = await self.context_injector.gather_context_async(
                query=message,
                include_slack=True,
                include_code=True,
                include_jira=True,
                include_memory=True,
            )
            if gathered.has_context():
                found_count = len([src for src in gathered.sources if src.found])
                logger.info(
                    "Context injection: %s results from %d sources in %.0fms",
                    gathered.total_results,
                    found_count,
                    gathered.total_latency_ms,
                )
            return gathered
        except (OSError, ValueError, RuntimeError, TypeError, AttributeError) as exc:
            logger.warning("Context injection failed: %s", exc)
            return None

    def _select_tools(self, message: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Return filtered tool definitions and optional filter metadata."""
        all_tools = self.tool_registry.list_tools()
        if not (self.settings.use_tool_filtering and TOOL_FILTER_AVAILABLE):
            return all_tools, None

        detect_fn = _AGENT_DEPS.get("detect_skill")
        detected_skill = detect_fn(message) if callable(detect_fn) else None
        filter_result = _AGENT_DEPS["filter_tools_detailed"](
            message=message,
            persona=self.settings.persona,
            detected_skill=detected_skill,
        )
        relevant_names = set(filter_result["tools"])
        tools = [tool for tool in all_tools if tool["name"] in relevant_names]

        if filter_result.get("persona_auto_detected"):
            logger.info(
                "Auto-detected persona: %s (was %s) via %s",
                filter_result["persona"],
                self.settings.persona,
                filter_result["persona_detection_reason"],
            )
        logger.info(
            "Tool filtering: %d → %d tools (%s%% reduction, %sms) via %s",
            len(all_tools),
            len(tools),
            filter_result["reduction_pct"],
            filter_result["latency_ms"],
            ", ".join(filter_result["methods"]),
        )
        return tools, filter_result

    async def _execute_tool_loop(
        self,
        response: Any,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> Any:
        """Execute tool calls in a loop until Claude stops requesting tools."""
        while response.stop_reason == "tool_use":
            tool_calls = [block for block in response.content if block.type == "tool_use"]
            tool_results = []
            for tc in tool_calls:
                result = await self.tool_executor.execute(tc.name, tc.input)
                tool_results.append({"type": "tool_result", "tool_use_id": tc.id, "content": result})

            messages.append({"role": "assistant", "content": response.content})
            messages.append({"role": "user", "content": tool_results})

            response = self.client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=self.system_prompt,
                tools=tools,
                messages=messages,
            )
        return response

    @staticmethod
    def _resolve_repo_context(message: str) -> Any:
        """Resolve repository context from message if ContextResolver is available."""
        resolver_cls = _AGENT_DEPS.get("context_resolver")
        if not (RESOLVER_AVAILABLE and resolver_cls is not None):
            return None
        try:
            return resolver_cls().from_message(message)
        except (OSError, ValueError, RuntimeError, TypeError, AttributeError) as exc:
            logger.warning("Failed to resolve context: %s", exc)
            return None

    async def process_message(
        self,
        message: str,
        context: dict[str, Any] | None = None,
        conversation_id: str | None = None,
    ) -> str:
        """Process a message using Claude, gathering context and executing tool calls."""
        history = self._get_conversation_history(conversation_id) if conversation_id else []

        resolved_ctx = self._resolve_repo_context(message)

        gathered_context = await self._gather_context(message)
        tools, filter_result = self._select_tools(message)

        enriched_message = self._build_context_message(message, context, resolved_ctx, filter_result)
        messages: list[dict[str, Any]] = [*history, {"role": "user", "content": enriched_message}]

        system_prompt = self.system_prompt
        if gathered_context and gathered_context.has_context():
            system_prompt = self._inject_context_into_prompt(
                base_prompt=self.system_prompt,
                gathered_context=gathered_context,
            )

        response = self.client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system_prompt,
            tools=tools,
            messages=messages,
        )
        response = await self._execute_tool_loop(response, messages, tools)

        final_response = "".join(block.text for block in response.content if hasattr(block, "text"))
        result = final_response or "I processed your request but have no response."

        if conversation_id:
            self._save_conversation_history(conversation_id, message, result)

        return result

    @staticmethod
    def _inject_context_into_prompt(base_prompt: str, gathered_context: Any) -> str:
        """Inject gathered context into the system prompt."""
        if not gathered_context or not gathered_context.formatted:
            return base_prompt

        context_instructions = """

KNOWLEDGE CONTEXT:
The following context has been gathered from past Slack conversations, the codebase,
Jira issues, and memory. Use this information to provide informed, accurate responses.
Reference specific sources when relevant (e.g., "based on the Slack conversation..." or
"looking at the code in..."). If the context doesn't contain relevant information for
the question, you can still use your tools to look up additional details.

"""
        return str(base_prompt + context_instructions + gathered_context.formatted)


async def ask_claude(message: str, context: dict[str, Any] | None = None) -> str:
    """Quick way to ask Claude something."""
    agent = ClaudeAgent()
    return await agent.process_message(message, context)


__all__ = [
    "ANTHROPIC_AVAILABLE",
    "CONTEXT_INJECTOR_AVAILABLE",
    "HOOKS_AVAILABLE",
    "KNOWN_ISSUES_AVAILABLE",
    "PROJECT_ROOT",
    "RESOLVER_AVAILABLE",
    "SKILLS_DIR",
    "SKILL_EXECUTOR_AVAILABLE",
    "TOOL_FILTER_AVAILABLE",
    "VERTEX_AVAILABLE",
    "ClaudeAgent",
    "ToolCall",
    "ToolDefinition",
    "ToolExecutor",
    "ToolRegistry",
    "ToolResult",
    "ask_claude",
]


def _parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for direct smoke-test execution."""
    parser = argparse.ArgumentParser(description="Claude Agent CLI smoke test.")
    parser.add_argument(
        "message",
        nargs="?",
        default="What's the status of AAP-12345?",
        help="Prompt message to send to ClaudeAgent.",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":

    async def _run_smoke_test(prompt_message: str) -> None:
        agent = ClaudeAgent()
        response = await agent.process_message(
            prompt_message,
            context={"user_name": "testuser", "channel_name": "test"},
        )
        print(response)

    _cli_args = _parse_cli_args()
    asyncio.run(_run_smoke_test(_cli_args.message))
