"""Accessibility checks for docs/slides HTML pages (SonarCloud Web:InputWithoutLabelCheck)."""

from html.parser import HTMLParser
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SLIDE_HTML_FILES = [
    REPO_ROOT / "docs" / "slides" / "index.html",
    REPO_ROOT / "docs" / "slides" / "skill_mind_map.html",
]


class _InputLabelParser(HTMLParser):
    """Collect <input> elements and <label for=...> targets."""

    def __init__(self) -> None:
        super().__init__()
        self.label_targets: set[str] = set()
        self.inputs: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "label" and attr_map.get("for"):
            self.label_targets.add(str(attr_map["for"]))
        elif tag == "input":
            self.inputs.append(attr_map)


@pytest.mark.parametrize("html_path", SLIDE_HTML_FILES, ids=lambda p: p.name)
def test_all_inputs_have_accessible_labels(html_path: Path) -> None:
    """Every <input> in docs/slides HTML pages must have an accessible label."""
    parser = _InputLabelParser()
    parser.feed(html_path.read_text(encoding="utf-8"))
    assert parser.inputs, f"Expected at least one <input> element in {html_path.name}"

    for inp in parser.inputs:
        input_id = inp.get("id")
        has_label = bool(inp.get("aria-label") or inp.get("aria-labelledby")) or (
            input_id is not None and input_id in parser.label_targets
        )
        assert has_label, f"<input {inp!r}> in {html_path.name} is missing an accessible label"
