"""Run the skill-step message-key tests under Node."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STEP_TEST = ROOT / "extensions" / "aa_workflow_vscode" / "test" / "skillStepUpdate.test.ts"


def test_message_keys_cannot_pollute_step_objects():
    """Reject __proto__, constructor, and prototype and keep normal indices."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to run the skill step tests")

    result = subprocess.run(
        [node, "--experimental-strip-types", "--test", str(STEP_TEST)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
