"""Run the PerformanceTab message-handling tests under Node."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXT_DIR = ROOT / "extensions" / "aa_workflow_vscode"


def test_performance_tab_message_handling(tmp_path: Path) -> None:
    """Verify PerformanceTab.handleMessage narrowing and action dispatch."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to run the PerformanceTab tests")

    mocks_url = json.dumps((EXT_DIR / "test" / "performanceTabMocks.ts").as_uri())
    tests_url = json.dumps((EXT_DIR / "test" / "performanceTab.test.ts").as_uri())

    (tmp_path / "vscode.ts").write_text(
        f"import {{ mockVscode }} from {mocks_url};\n"
        "export const Uri = mockVscode.Uri;\n"
        "export const env = mockVscode.env;\n"
        "export const window = mockVscode.window;\n"
        "export default mockVscode;\n",
        encoding="utf-8",
    )
    (tmp_path / "BaseTab.ts").write_text(
        "export {\n"
        "  MockBaseTab as BaseTab,\n"
        "  mockDbus as dbus,\n"
        "  mockCreateLogger as createLogger,\n"
        f"}} from {mocks_url};\n",
        encoding="utf-8",
    )
    source = (EXT_DIR / "src" / "tabs" / "PerformanceTab.ts").read_text(encoding="utf-8")
    rewritten = source.replace('from "vscode";', 'from "./vscode.ts";').replace(
        'from "./BaseTab";', 'from "./BaseTab.ts";'
    )
    (tmp_path / "PerformanceTab.ts").write_text(rewritten, encoding="utf-8")
    runner = tmp_path / "runner.ts"
    runner.write_text(
        'import { PerformanceTab } from "./PerformanceTab.ts";\n'
        f"import {{ runPerformanceTabTests }} from {tests_url};\n"
        "await runPerformanceTabTests(PerformanceTab);\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        ["node", "--experimental-strip-types", str(runner)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
