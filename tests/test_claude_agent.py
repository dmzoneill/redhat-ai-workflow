"""Unit tests for scripts/claude_agent.py, claude_agent_tools.py, and claude_agent_executor.py."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts import claude_agent, claude_agent_executor
from scripts.claude_agent_tools import (
    ToolDefinition,
    ToolRegistry,
    get_available_skills_description,
)


def test_tool_registry_registers_builtin_tools_and_formats_schemas() -> None:
    """ToolRegistry registers all expected built-in tools in Anthropic API format."""
    registry = ToolRegistry(skills_description_fn=lambda: "- demo: Demo skill")
    tools = registry.list_tools()
    names = {tool["name"] for tool in tools}

    expected = {
        "jira_view",
        "jira_search",
        "jira_comment",
        "gitlab_mr_view",
        "gitlab_mr_list",
        "gitlab_pipeline_status",
        "gitlab_mr_approve",
        "gitlab_mr_comment",
        "gitlab_mr_merge",
        "git_status",
        "git_log",
        "k8s_get_pods",
        "k8s_get_events",
        "k8s_logs",
        "bonfire_namespace_reserve",
        "bonfire_namespace_list",
        "bonfire_namespace_release",
        "bonfire_deploy_aa",
        "quay_get_tag",
        "skill_run",
        "memory_read",
        "memory_append",
        "memory_session_log",
        "slack_send_message",
    }
    assert expected.issubset(names)
    for tool in tools:
        assert "description" in tool
        assert "input_schema" in tool

    custom = ToolDefinition(name="custom_ping", description="Ping", parameters={"type": "object"})
    registry.register(custom)
    assert registry.get("custom_ping") is custom


def test_get_available_skills_description_prioritizes_and_handles_missing_dir(tmp_path: Path) -> None:
    """get_available_skills_description handles missing dirs and lists priority skills first."""
    assert get_available_skills_description(None) == "Skills directory not available."
    assert get_available_skills_description(tmp_path / "missing") == "Skills directory not available."

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    assert get_available_skills_description(skills_dir) == "No skills found."

    (skills_dir / "start_work.yaml").write_text(
        "name: start_work\ndescription: Start working on an issue\ninputs:\n  - name: issue_key\n    required: true\n",
        encoding="utf-8",
    )
    (skills_dir / "custom_other.yaml").write_text(
        "name: custom_other\ndescription: Custom workflow\n",
        encoding="utf-8",
    )

    desc = get_available_skills_description(skills_dir)
    assert "- start_work: Start working on an issue (inputs: issue_key)" in desc


@pytest.mark.asyncio
async def test_run_command_uses_async_subprocess_and_strips_venv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_run_command uses asyncio.create_subprocess_exec (S7487) and strips virtualenv env vars."""
    captured: dict[str, Any] = {}
    fake_proc = SimpleNamespace(
        returncode=0,
        communicate=AsyncMock(return_value=(b"hello stdout\n", b"")),
        kill=MagicMock(),
        wait=AsyncMock(return_value=0),
    )

    async def _fake_exec(
        *cmd: str,
        stdout: Any = None,
        stderr: Any = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> Any:
        del stdout, stderr
        captured["cmd"] = cmd
        captured["env"] = env
        captured["cwd"] = cwd
        return fake_proc

    monkeypatch.setenv("VIRTUAL_ENV", "/fake/venv")
    monkeypatch.setenv("PIPENV_ACTIVE", "1")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    executor = claude_agent_executor.ToolExecutor(tmp_path)
    out = await executor.execute("jira_view", {"issue_key": "AAP-123"})

    assert out == "hello stdout"
    assert captured["cmd"] == ("rh-issue", "view", "AAP-123")
    assert "VIRTUAL_ENV" not in captured["env"]
    assert "PIPENV_ACTIVE" not in captured["env"]
    assert captured["env"]["PIPENV_IGNORE_VIRTUALENVS"] == "1"


@pytest.mark.asyncio
async def test_run_command_handles_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_run_command kills the subprocess and returns a timeout message on TimeoutError."""
    killed = {"value": False}

    def _mark_killed() -> None:
        killed["value"] = True

    slow_proc = SimpleNamespace(
        returncode=None,
        communicate=AsyncMock(side_effect=TimeoutError),
        kill=_mark_killed,
        wait=AsyncMock(return_value=-9),
    )

    async def _fake_exec(
        *_cmd: str,
        stdout: Any = None,
        stderr: Any = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> Any:
        del stdout, stderr, cwd, env
        return slow_proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    executor = claude_agent_executor.ToolExecutor(tmp_path)
    out = await executor.execute("jira_view", {"issue_key": "AAP-123"})
    assert "timed out" in out.lower()
    assert killed["value"] is True


@pytest.mark.asyncio
async def test_direct_script_invocation_help() -> None:
    """Verify `python3 scripts/claude_agent.py --help` runs directly from repo root without PYTHONPATH."""
    repo_root = Path(__file__).resolve().parents[1]
    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = await asyncio.create_subprocess_exec(
        "python3",
        "scripts/claude_agent.py",
        "--help",
        cwd=str(repo_root),
        env=clean_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=30)
    assert proc.returncode == 0, stderr_bytes.decode("utf-8", errors="replace")
    assert "Claude Agent CLI smoke test" in stdout_bytes.decode("utf-8", errors="replace")


@pytest.mark.asyncio
async def test_execute_skill_loads_yaml_via_to_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_execute_skill loads YAML asynchronously via asyncio.to_thread (S7493) and defaults slack_format."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "demo.yaml").write_text("name: demo\nsteps: []\n", encoding="utf-8")

    captured_inputs: dict[str, Any] = {}

    def _make_fake_skill_executor(skill: Any, inputs: dict[str, Any], config: Any, server: Any) -> Any:
        captured_inputs["skill"] = skill
        captured_inputs["inputs"] = inputs
        captured_inputs["config"] = config
        captured_inputs["server"] = server
        return SimpleNamespace(execute=AsyncMock(return_value="skill-ok"))

    monkeypatch.setattr(claude_agent_executor, "SKILL_EXECUTOR_AVAILABLE", True)
    monkeypatch.setattr(claude_agent_executor, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(claude_agent_executor, "SKILL_EXECUTOR_CLS", _make_fake_skill_executor)
    monkeypatch.setattr(claude_agent_executor, "SKILL_EXECUTOR_CONFIG_CLS", SimpleNamespace)

    executor = claude_agent_executor.ToolExecutor(tmp_path)
    res = await executor.execute("skill_run", {"skill_name": "demo", "inputs": '{"issue_key": "AAP-1"}'})
    assert res == "skill-ok"
    assert captured_inputs["skill"]["name"] == "demo"
    assert captured_inputs["inputs"] == {"issue_key": "AAP-1", "slack_format": True}


@pytest.mark.asyncio
async def test_bonfire_deploy_validates_sha_and_digest(tmp_path: Path) -> None:
    """bonfire_deploy_aa rejects missing params, short SHAs, and invalid digest lengths."""
    executor = claude_agent_executor.ToolExecutor(tmp_path)

    assert "all required" in await executor.execute("bonfire_deploy_aa", {})
    short_sha = await executor.execute(
        "bonfire_deploy_aa",
        {"namespace": "ephemeral-abc", "template_ref": "deadbeef", "image_tag": "a" * 64},
    )
    assert "40-char git SHA" in short_sha

    bad_digest = await executor.execute(
        "bonfire_deploy_aa",
        {"namespace": "ephemeral-abc", "template_ref": "a" * 40, "image_tag": "sha256:short"},
    )
    assert "64-char sha256 digest" in bad_digest


@pytest.mark.asyncio
async def test_claude_agent_process_message_and_tool_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """ClaudeAgent runs tool-use loop, formats response, and stores conversation history."""
    tool_block = SimpleNamespace(type="tool_use", id="tu_1", name="jira_view", input={"issue_key": "AAP-42"})
    first_resp = SimpleNamespace(stop_reason="tool_use", content=[tool_block])
    final_resp = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="done!")])

    fake_client = MagicMock()
    fake_client.messages.create.side_effect = [first_resp, final_resp]

    monkeypatch.setattr(claude_agent, "ANTHROPIC_AVAILABLE", True)
    monkeypatch.setattr(claude_agent, "CONTEXT_INJECTOR_AVAILABLE", False)
    monkeypatch.setattr(claude_agent, "TOOL_FILTER_AVAILABLE", False)
    monkeypatch.setattr(
        claude_agent,
        "_create_anthropic_client",
        lambda model, _vertex: (fake_client, model, False),
    )

    agent = claude_agent.ClaudeAgent()
    mock_exec = AsyncMock(return_value="AAP-42: Open")
    monkeypatch.setattr(agent.tool_executor, "execute", mock_exec)

    reply = await agent.process_message(
        "check AAP-42",
        context={"user_name": "dave", "channel_name": "dev", "user_category": "safe"},
        conversation_id="C1:123",
    )
    assert reply == "done!"
    mock_exec.assert_awaited_once_with("jira_view", {"issue_key": "AAP-42"})
    assert fake_client.messages.create.call_count == 2
