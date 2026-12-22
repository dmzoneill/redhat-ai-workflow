"""Tests for extensions/aa_workflow_vscode/src/chatUtils.ts security fixes."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CHAT_UTILS_SRC = REPO_ROOT / "extensions" / "aa_workflow_vscode" / "src" / "chatUtils.ts"


def _run_chat_utils_probe(tmp_path: Path, script_body: str) -> dict[str, object]:
    """Stage chatUtils.ts with shimmed vscode/logger modules and run a Node probe."""
    if shutil.which("node") is None:
        pytest.skip("node executable not available")

    stage_dir = tmp_path / "stage"
    stage_dir.mkdir(parents=True, exist_ok=True)
    (stage_dir / "package.json").write_text('{"type": "module"}\n', encoding="utf-8")

    (stage_dir / "vscode.ts").write_text(
        "export const env = { clipboard: { readText: async () => '', writeText: async () => {} } };\n"
        "export const commands = { executeCommand: async () => {} };\n"
        "export const workspace = { workspaceFolders: [] };\n",
        encoding="utf-8",
    )
    (stage_dir / "logger.ts").write_text(
        "export function createLogger(_scope: string) {\n"
        "  return { log: (_msg: string) => {} };\n"
        "}\n"
        "export function showLog() {}\n",
        encoding="utf-8",
    )

    chat_utils_source = CHAT_UTILS_SRC.read_text(encoding="utf-8")
    chat_utils_source = chat_utils_source.replace('from "vscode";', 'from "./vscode.ts";')
    chat_utils_source = chat_utils_source.replace('from "./logger";', 'from "./logger.ts";')
    (stage_dir / "chatUtils.ts").write_text(chat_utils_source, encoding="utf-8")

    runner = stage_dir / "runner.ts"
    runner.write_text(
        'import { getYdotoolSocketPath, resolveSqlite3Path, handleExternalChatCommand } from "./chatUtils.ts";\n'
        + script_body,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", "--experimental-strip-types", "runner.ts"],
        cwd=stage_dir,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    parsed = json.loads(proc.stdout.strip())
    assert isinstance(parsed, dict)
    return parsed


def test_ydotool_socket_path_resolution(tmp_path: Path) -> None:
    """Verify getYdotoolSocketPath honours YDOTOOL_SOCKET, existing XDG socket, else /tmp fallback."""
    result = _run_chat_utils_probe(
        tmp_path,
        "const explicit = getYdotoolSocketPath({ YDOTOOL_SOCKET: '/run/user/1000/custom.sock' }, () => false);\n"
        "const xdgPresent = getYdotoolSocketPath("
        "{ XDG_RUNTIME_DIR: '/run/user/1000' }, (p: string) => p === '/run/user/1000/.ydotool_socket');\n"
        "const xdgMissing = getYdotoolSocketPath({ XDG_RUNTIME_DIR: '/run/user/1000' }, () => false);\n"
        "const unset = getYdotoolSocketPath({}, () => false);\n"
        "console.log(JSON.stringify({ explicit, xdgPresent, xdgMissing, unset }));\n",
    )
    assert result["explicit"] == "/run/user/1000/custom.sock"
    assert result["xdgPresent"] == "/run/user/1000/.ydotool_socket"
    assert result["xdgMissing"] == "/tmp/.ydotool_socket"
    assert result["unset"] == "/tmp/.ydotool_socket"


def test_resolve_sqlite3_path_returns_absolute_candidate(tmp_path: Path) -> None:
    """Verify resolveSqlite3Path returns an absolute trusted candidate without PATH search."""
    result = _run_chat_utils_probe(
        tmp_path,
        "const usrLocal = resolveSqlite3Path((p: string) => p === '/usr/local/bin/sqlite3');\n"
        "const binOnly = resolveSqlite3Path((p: string) => p === '/bin/sqlite3');\n"
        "const missing = resolveSqlite3Path(() => false);\n"
        "console.log(JSON.stringify({ usrLocal, binOnly, missing }));\n",
    )
    assert result["usrLocal"] == "/usr/local/bin/sqlite3"
    assert result["binOnly"] == "/bin/sqlite3"
    assert result["missing"] == "/usr/bin/sqlite3"


def test_handle_external_chat_command_unknown_command(tmp_path: Path) -> None:
    """Verify unknown external commands return a structured failure response."""
    result = _run_chat_utils_probe(
        tmp_path,
        "const response = await handleExternalChatCommand('nonexistent', {});\n"
        "console.log(JSON.stringify(response));\n",
    )
    assert result == {"success": False, "error": "Unknown command: nonexistent"}
