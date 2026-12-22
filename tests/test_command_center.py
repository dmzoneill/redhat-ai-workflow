"""Unit tests for extracted Command Center helper modules."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "extensions" / "aa_workflow_vscode" / "src"


def _run_node_probe(tmp_path: Path, script_body: str) -> dict[str, object]:
    """Stage pure Command Center helper modules and run a Node TypeScript probe."""
    if shutil.which("node") is None:
        pytest.skip("node executable not available")

    stage_dir = tmp_path / "stage"
    stage_dir.mkdir(parents=True, exist_ok=True)
    (stage_dir / "package.json").write_text('{"type": "module"}\n', encoding="utf-8")

    types_src = (SRC_DIR / "commandCenterTypes.ts").read_text(encoding="utf-8")
    (stage_dir / "commandCenterTypes.ts").write_text(types_src, encoding="utf-8")

    renderers_src = (SRC_DIR / "commandCenterRenderers.ts").read_text(encoding="utf-8")
    renderers_src = renderers_src.replace('from "./commandCenterTypes";', 'from "./commandCenterTypes.ts";')
    (stage_dir / "commandCenterRenderers.ts").write_text(renderers_src, encoding="utf-8")

    runner = stage_dir / "runner.ts"
    runner.write_text(script_body, encoding="utf-8")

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


def test_resolve_python3_and_sqlite3_paths(tmp_path: Path) -> None:
    """Verify venv/uv python3 precedence, trusted system fallback, and sqlite3 resolution (S4036)."""
    result = _run_node_probe(
        tmp_path,
        """
import { resolvePython3Path, resolveSqlite3Path } from "./commandCenterTypes.ts";
const env = { VIRTUAL_ENV: "/home/u/venv" };
const all = (p: string) => true;
const pyVirtualEnv = resolvePython3Path("/repo", env, all);
const venvOrSys = (p: string) => p === "/repo/.venv/bin/python3" || p === "/usr/bin/python3";
const pyProjectVenv = resolvePython3Path("/repo", {}, venvOrSys);
const absNotUsrBin = (p: string) => !p.startsWith("/usr/bin") && p.startsWith("/");
const pyIgnoresRelative = resolvePython3Path("repo", { VIRTUAL_ENV: "venv" }, absNotUsrBin);
const pyUsrLocal = resolvePython3Path("/repo", {}, (p: string) => p === "/usr/local/bin/python3");
const pyFallback = resolvePython3Path(undefined, {}, () => false);
const sqUsrLocal = resolveSqlite3Path((p: string) => p === "/usr/local/bin/sqlite3");
const sqFallback = resolveSqlite3Path(() => false);
console.log(JSON.stringify({
  pyVirtualEnv, pyProjectVenv, pyIgnoresRelative, pyUsrLocal, pyFallback, sqUsrLocal, sqFallback,
}));
""",
    )
    assert result["pyVirtualEnv"] == "/home/u/venv/bin/python3"
    assert result["pyProjectVenv"] == "/repo/.venv/bin/python3"
    assert result["pyIgnoresRelative"] == "/usr/local/bin/python3"
    assert result["pyUsrLocal"] == "/usr/local/bin/python3"
    assert result["pyFallback"] == "/usr/bin/python3"
    assert result["sqUsrLocal"] == "/usr/local/bin/sqlite3"
    assert result["sqFallback"] == "/usr/bin/sqlite3"


def test_parse_dbus_output_and_error_message(tmp_path: Path) -> None:
    """Verify parseDBusOutput extracts JSON payloads and errorMessage handles all throwables."""
    result = _run_node_probe(
        tmp_path,
        """
import { parseDBusOutput, errorMessage } from "./commandCenterTypes.ts";
const payload = JSON.stringify({ running: true, count: 3 });
const parsedJson = parseDBusOutput(`   string "${payload.replace(/"/g, '\\"')}"\n`);
const parsedPlain = parseDBusOutput("raw status text");
const errObj = errorMessage(new Error("boom"));
const errStr = errorMessage("plain error");
console.log(JSON.stringify({ parsedJson, parsedPlain, errObj, errStr }));
""",
    )
    assert result["parsedJson"] == {"running": True, "count": 3}
    assert result["parsedPlain"] == "raw status text"
    assert result["errObj"] == "boom"
    assert result["errStr"] == "plain error"


def test_pure_formatters_and_persona_sorting(tmp_path: Path) -> None:
    """Verify extracted formatting, icon, and persona sorting helpers preserve behaviour."""
    result = _run_node_probe(
        tmp_path,
        """
import {
  formatModuleName,
  formatNumber,
  getSkillIcon,
  sortPersonas,
  formatMeetingNote,
} from "./commandCenterTypes.ts";
import { renderPersonaCards } from "./commandCenterRenderers.ts";

const sorted = sortPersonas([
  { name: "incident", description: "", fileName: "incident", tools: [], skills: [] },
  { name: "developer", description: "", fileName: "developer", tools: [], skills: [] },
  { name: "devops", description: "", fileName: "devops", tools: [], skills: [] },
]).map((p) => p.name);

const html = renderPersonaCards(
  [{ name: "developer", description: "Dev persona", fileName: "developer", tools: ["git"], skills: ["start_work"] }],
  { name: "developer" },
);

const noteMd = formatMeetingNote({
  title: "Sprint Sync",
  date: "2026-12-22",
  summary: "All green",
});

console.log(JSON.stringify({
  modName: formatModuleName("k8s_basic"),
  numK: formatNumber(1500),
  numM: formatNumber(2500000),
  skillIcon: getSkillIcon("start_work"),
  sorted,
  hasActiveCard: html.includes("persona-card") && html.includes("developer"),
  hasTitle: noteMd.includes("# Sprint Sync"),
}));
""",
    )
    assert result["modName"] == "K8s Basic"
    assert result["numK"] == "1.5K"
    assert result["numM"] == "2.5M"
    assert isinstance(result["skillIcon"], str) and len(result["skillIcon"]) > 0
    assert result["sorted"] == ["developer", "devops", "incident"]
    assert result["hasActiveCard"] is True
    assert result["hasTitle"] is True
