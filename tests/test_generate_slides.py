"""Unit tests for scripts/generate_slides.py."""

import sys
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


def test_main_accepts_absolute_and_parent_relative_cli_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI accepts normal absolute and ../ paths outside cwd and creates output parent dirs."""
    input_dir = tmp_path / "decks"
    input_dir.mkdir()
    md_file = input_dir / "outline.md"
    md_file.write_text(SAMPLE_MD, encoding="utf-8")

    work_dir = tmp_path / "runner"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)

    out_abs = tmp_path / "nested" / "out" / "deck.pptx"
    monkeypatch.setattr(sys, "argv", ["generate_slides.py", "../decks/outline.md", "-o", str(out_abs)])
    assert generate_slides.main() == 0
    assert out_abs.is_file()


def test_main_returns_error_when_input_missing_or_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI returns exit code 1 when input_file does not exist or is a directory."""
    monkeypatch.setattr(sys, "argv", ["generate_slides.py", str(tmp_path / "missing.md")])
    assert generate_slides.main() == 1

    monkeypatch.setattr(sys, "argv", ["generate_slides.py", str(tmp_path)])
    assert generate_slides.main() == 1
