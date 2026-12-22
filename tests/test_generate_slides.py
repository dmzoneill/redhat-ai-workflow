"""Unit tests for scripts/generate_slides.py (SonarCloud S8707)."""

from pathlib import Path

import pytest

from scripts import generate_slides

SAMPLE_MD = """\
---
## Part 1: Overview

### Slide 1: Architecture
**Subtitle**: System Design

- Fast local workflows
* Clean separation of concerns

> **Speaker Notes**: Keep it concise.
"""


def testresolve_workspace_path_rejects_traversal(tmp_path: Path) -> None:
    """Paths escaping base_dir must raise ValueError."""
    workspace = tmp_path / "work"
    workspace.mkdir()
    outside = tmp_path / "secret.md"
    outside.write_text("nope", encoding="utf-8")

    with pytest.raises(ValueError, match="must reside within"):
        generate_slides.resolve_workspace_path(Path("../secret.md"), base_dir=workspace)

    with pytest.raises(ValueError, match="must reside within"):
        generate_slides.resolve_workspace_path(outside, base_dir=workspace)

    inside = workspace / "deck.md"
    inside.write_text(SAMPLE_MD, encoding="utf-8")
    assert generate_slides.resolve_workspace_path(Path("deck.md"), base_dir=workspace) == inside.resolve()


def test_parse_markdown_extracts_slides_and_notes() -> None:
    """parse_markdown extracts section dividers, bullets, and speaker notes."""
    slides = generate_slides.parse_markdown(SAMPLE_MD)
    assert len(slides) == 2
    assert slides[0].slide_type == "section"
    assert slides[0].title == "Overview"
    assert slides[1].title == "Architecture"
    assert slides[1].subtitle == "System Design"
    assert len(slides[1].content) == 2
    assert "Keep it concise." in slides[1].speaker_notes
