"""Run the PerformanceTab message-handling tests under Node."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_performance_tab_message_handling():
    """Verify PerformanceTab.handleMessage narrowing and action dispatch."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to run the PerformanceTab tests")

    result = subprocess.run(
        [
            "node",
            "--experimental-strip-types",
            "extensions/aa_workflow_vscode/test/performanceTab.test.ts",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
