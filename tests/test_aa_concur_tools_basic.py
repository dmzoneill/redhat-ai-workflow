"""Tests for tool_modules/aa_concur/src/tools_basic.py."""

import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastmcp import FastMCP
from mcp.types import TextContent

from tool_modules.aa_concur.src import tools_basic

EXPECTED_TOOL_PARAMS: dict[str, dict[str, Any]] = {
    "concur_get_gomo_credentials": {},
    "concur_get_sso_credentials": {},
    "concur_get_expense_params": {"month": {"default": "", "type": "string"}},
    "concur_extract_bill_amount": {"pdf_path": {"type": "string"}},
    "concur_check_receipt_status": {"month": {"default": "", "type": "string"}},
    "concur_download_gomo_bill": {
        "skip_concur": {"default": True, "type": "boolean"},
        "headless": {"default": True, "type": "boolean"},
    },
    "concur_run_full_automation": {"headless": {"default": True, "type": "boolean"}},
    "concur_cleanup_unsubmitted": {"headless": {"default": True, "type": "boolean"}},
    "concur_workflow_status": {},
}


def _make_completed(returncode: int = 0, stdout: str = "ok", stderr: str = "") -> MagicMock:
    """Create a mock CompletedProcess result."""
    res = MagicMock()
    res.returncode = returncode
    res.stdout = stdout
    res.stderr = stderr
    return res


@pytest.mark.asyncio
async def test_register_tools_preserves_mcp_schemas() -> None:
    """All 9 concur MCP tools keep their exact parameter names, types, and defaults."""
    mcp = FastMCP("test-concur")
    with patch.object(tools_basic, "load_concur_config", return_value={}):
        count = tools_basic.register_tools(mcp)

    assert count == len(EXPECTED_TOOL_PARAMS)
    for name, expected_props in EXPECTED_TOOL_PARAMS.items():
        tool = await mcp.get_tool(name)
        assert tool is not None, f"Missing tool {name}"
        assert tool.parameters.get("properties", {}) == expected_props


@pytest.mark.asyncio
async def test_async_subprocess_tools_offload_via_to_thread(tmp_path: Path) -> None:
    """Download, full automation, and cleanup tools offload subprocess.run via asyncio.to_thread."""
    script = tmp_path / "gomo_to_concur.py"
    script.write_text("# stub\n", encoding="utf-8")

    mcp = FastMCP("test-concur-run")
    with patch.object(tools_basic, "load_concur_config", return_value={}):
        tools_basic.register_tools(mcp)
    dl_tool = await mcp.get_tool("concur_download_gomo_bill")
    full_tool = await mcp.get_tool("concur_run_full_automation")
    clean_tool = await mcp.get_tool("concur_cleanup_unsubmitted")
    assert dl_tool is not None and full_tool is not None and clean_tool is not None

    to_thread_calls: list[str] = []
    real_to_thread = tools_basic.asyncio.to_thread

    async def spy_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        to_thread_calls.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    results = [
        _make_completed(0, "downloaded ok"),
        _make_completed(0, "submitted ok"),
        _make_completed(0, "deleted 3 expense reports"),
    ]
    with (
        patch.object(tools_basic, "GOMO_SCRIPT", script),
        patch.object(tools_basic, "DOWNLOADS_DIR", tmp_path),
        patch.object(tools_basic, "AA_CONCUR_DIR", tmp_path),
        patch.object(tools_basic.asyncio, "to_thread", side_effect=spy_to_thread),
        patch.object(tools_basic.subprocess, "run", side_effect=results) as mock_run,
    ):
        dl_res = await dl_tool.run({"skip_concur": True, "headless": False})
        full_res = await full_tool.run({"headless": True})
        clean_res = await clean_tool.run({"headless": True})

    assert mock_run.call_count == 3
    assert to_thread_calls == ["_run_pipenv_sync", "_run_pipenv_sync", "_run_pipenv_sync"]
    assert isinstance(dl_res.content[0], TextContent) and "downloaded successfully" in dl_res.content[0].text
    assert isinstance(full_res.content[0], TextContent) and "completed successfully" in full_res.content[0].text
    assert isinstance(clean_res.content[0], TextContent) and "**Deleted:** 3" in clean_res.content[0].text


@pytest.mark.asyncio
async def test_cleanup_handles_subprocess_timeout(tmp_path: Path) -> None:
    """TimeoutExpired raised inside the worker thread is reported cleanly."""
    script = tmp_path / "gomo_to_concur.py"
    script.write_text("# stub\n", encoding="utf-8")

    mcp = FastMCP("test-concur-timeout")
    with patch.object(tools_basic, "load_concur_config", return_value={}):
        tools_basic.register_tools(mcp)
    clean_tool = await mcp.get_tool("concur_cleanup_unsubmitted")
    assert clean_tool is not None

    with (
        patch.object(tools_basic, "GOMO_SCRIPT", script),
        patch.object(tools_basic, "AA_CONCUR_DIR", tmp_path),
        patch.object(tools_basic.subprocess, "run", side_effect=subprocess.TimeoutExpired(["pipenv"], 300)),
    ):
        res = await clean_tool.run({"headless": True})

    assert isinstance(res.content[0], TextContent) and "timed out" in res.content[0].text
