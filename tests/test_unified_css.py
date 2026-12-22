"""Regression tests for extensions/aa_workflow_vscode/src/webview/styles/unified.css."""

import re
from pathlib import Path

UNIFIED_CSS = (
    Path(__file__).resolve().parent.parent
    / "extensions"
    / "aa_workflow_vscode"
    / "src"
    / "webview"
    / "styles"
    / "unified.css"
)


def test_perf_tab_has_no_duplicate_white_space_property() -> None:
    """The .perf-tab rule declares white-space at most once (SonarCloud css:S4656)."""
    css_text = UNIFIED_CSS.read_text(encoding="utf-8")
    match = re.search(r"(?m)^\.perf-tab\s*\{([^}]*)\}", css_text)
    assert match is not None
    block = match.group(1)
    assert len(re.findall(r"\bwhite-space\s*:", block)) == 1
