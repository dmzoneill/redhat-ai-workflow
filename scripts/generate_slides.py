#!/usr/bin/env python3
"""
Generate PowerPoint slides from markdown outline.

Usage:
    python scripts/generate_slides.py docs/slides/onboarding-outline.md
    python scripts/generate_slides.py docs/slides/onboarding-outline.md -o presentation.pptx

Requirements:
    uv add python-pptx
"""

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import PP_ALIGN
from pptx.presentation import Presentation as PptxPresentation
from pptx.util import Inches, Pt


@dataclass
class Slide:
    """Represents a single slide."""

    title: str
    subtitle: str = ""
    content: list = field(default_factory=list)
    speaker_notes: str = ""
    slide_type: str = "content"  # title, content, code, diagram


class _MarkdownSlideParser:
    """Stateful parser turning a markdown outline into Slide objects."""

    def __init__(self) -> None:
        self.slides: list[Slide] = []
        self.current_slide: Slide | None = None
        self.in_code_block = False
        self.code_content: list[str] = []
        self.in_speaker_notes = False

    def _start_slide(self, title: str, slide_type: str = "content") -> None:
        if self.current_slide is not None:
            self.slides.append(self.current_slide)
        self.current_slide = Slide(title=title, slide_type=slide_type)
        if slide_type == "content":
            self.in_speaker_notes = False

    def _handle_code_line(self, line: str) -> bool:
        if line.startswith("```"):
            if self.in_code_block:
                if self.code_content and self.current_slide is not None:
                    self.current_slide.content.append({"type": "code", "content": "\n".join(self.code_content)})
                self.code_content = []
                self.in_code_block = False
            else:
                self.in_code_block = True
            return True
        if self.in_code_block:
            self.code_content.append(line)
            return True
        return False

    def _handle_speaker_notes(self, line: str) -> bool:
        if self.current_slide is None:
            return False
        if line.startswith(("> **Speaker Notes**:", "> Speaker Notes:")):
            self.in_speaker_notes = True
            notes_text = line.split(":", 1)[1].strip() if ":" in line else ""
            self.current_slide.speaker_notes = notes_text
            return True
        if self.in_speaker_notes and line.startswith(">"):
            self.current_slide.speaker_notes += " " + line[1:].strip()
            return True
        if self.in_speaker_notes:
            self.in_speaker_notes = False
        return False

    def _handle_content_line(self, line: str) -> None:
        slide = self.current_slide
        if slide is None or line.startswith("**Title**:"):
            return
        if line.startswith("**Subtitle**:"):
            slide.subtitle = line.replace("**Subtitle**:", "").strip()
            return
        if line.startswith(("- ", "* ")):
            bullet = re.sub(r"\*\*(.+?)\*\*", r"\1", line[2:].strip())
            bullet = re.sub(r"\[(.+?)\]\(.+?\)", r"\1", bullet)
            slide.content.append({"type": "bullet", "content": bullet})
            return
        if line.startswith("**") and line.endswith("**:"):
            slide.content.append({"type": "header", "content": line.strip("*:").strip()})
            return
        if line.startswith("**") and "**:" in line:
            header, content = line.split("**:", 1)
            slide.content.append(
                {
                    "type": "header",
                    "content": f"{header.strip('*').strip()}: {content.strip()}",
                }
            )

    def _consume_table(self, lines: list[str], start_idx: int) -> int:
        table_rows: list[list[str]] = []
        idx = start_idx
        while idx < len(lines) and lines[idx].startswith("|"):
            row = lines[idx]
            if not row.startswith(("|--", "| --")):
                cells = [c.strip() for c in row.split("|")[1:-1]]
                if cells:
                    table_rows.append(cells)
            idx += 1
        if table_rows and self.current_slide is not None:
            self.current_slide.content.append({"type": "table", "content": table_rows})
        return idx

    def parse(self, md_content: str) -> list[Slide]:
        """Parse markdown outline text into a list of Slide objects."""
        lines = md_content.split("\n")
        idx = 0
        while idx < len(lines):
            line = lines[idx]
            if (
                line.startswith(
                    (
                        "# AI Workflow Engineer Onboarding Slides",
                        "> **Purpose**",
                        "> **Duration**",
                        "> **Audience**",
                    )
                )
                or line.strip() == "---"
            ):
                idx += 1
                continue
            if line.startswith(("## Appendix", "## Tips for Google Slides")):
                break

            slide_match = re.match(r"^### Slide \d+: (.+)$", line)
            if slide_match:
                self._start_slide(slide_match.group(1).strip())
                idx += 1
                continue

            part_match = re.match(r"^## Part \d+: (.+)$", line)
            if part_match:
                self._start_slide(part_match.group(1).strip(), slide_type="section")
                idx += 1
                continue

            if self.current_slide is None:
                idx += 1
                continue

            if self._handle_code_line(line) or self._handle_speaker_notes(line):
                idx += 1
                continue

            if line.startswith("|") and "|" in line[1:]:
                idx = self._consume_table(lines, idx)
                continue

            self._handle_content_line(line)
            idx += 1

        if self.current_slide is not None:
            self.slides.append(self.current_slide)
        return self.slides


def parse_markdown(md_content: str) -> list[Slide]:
    """Parse markdown outline into slide objects."""
    return _MarkdownSlideParser().parse(md_content)


TITLE_COLOR = RGBColor(99, 102, 241)  # Indigo-500
ACCENT_COLOR = RGBColor(139, 92, 246)  # Purple-500
TEXT_COLOR = RGBColor(31, 41, 55)  # Gray-800


def resolve_workspace_path(path: Path, base_dir: Path | None = None) -> Path:
    """Resolve a CLI path and verify it stays inside base_dir (defaults to cwd)."""
    allowed_root = (base_dir or Path.cwd()).resolve()
    candidate = path if path.is_absolute() else (allowed_root / path)
    resolved = candidate.resolve()
    if not resolved.is_relative_to(allowed_root):
        raise ValueError(f"Path {path} must reside within {allowed_root}")
    return resolved


def _add_section_slide(prs: PptxPresentation, slide_data: Slide) -> None:
    """Render a section divider slide."""
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    shape = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE,
        Inches(0),
        Inches(0),
        prs.slide_width,
        prs.slide_height,
    )
    shape.fill.solid()
    shape.fill.fore_color.rgb = TITLE_COLOR
    shape.line.fill.background()

    title_box = slide.shapes.add_textbox(Inches(0.5), Inches(2.5), Inches(12.333), Inches(2))
    tf = title_box.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.text = slide_data.title
    p.font.size = Pt(54)
    p.font.bold = True
    p.font.color.rgb = RGBColor(255, 255, 255)
    p.alignment = PP_ALIGN.CENTER


def _append_content_item(tf, item: dict, is_first: bool) -> None:
    """Append a single parsed content item to a slide text frame."""
    p = tf.paragraphs[0] if is_first else tf.add_paragraph()
    item_type = item["type"]

    if item_type == "bullet":
        p.text = f"• {item['content']}"
        p.font.size = Pt(18)
        p.font.color.rgb = TEXT_COLOR
        p.space_after = Pt(8)
    elif item_type == "header":
        p.text = item["content"]
        p.font.size = Pt(20)
        p.font.bold = True
        p.font.color.rgb = ACCENT_COLOR
        p.space_before = Pt(12)
        p.space_after = Pt(4)
    elif item_type == "code":
        raw_lines = item["content"].split("\n")
        code_lines = raw_lines[:8]
        if len(raw_lines) > 8:
            code_lines.append("...")
        p.text = "\n".join(code_lines)
        p.font.size = Pt(12)
        p.font.name = "Courier New"
        p.font.color.rgb = TEXT_COLOR
        p.space_before = Pt(8)
    elif item_type == "table":
        rows = item["content"]
        if rows:
            p.text = " | ".join(rows[0])
            p.font.size = Pt(14)
            p.font.bold = True
            p.font.color.rgb = ACCENT_COLOR
            p.space_before = Pt(8)
            for row in rows[1:]:
                row_p = tf.add_paragraph()
                row_p.text = " | ".join(row)
                row_p.font.size = Pt(14)
                row_p.font.color.rgb = TEXT_COLOR


def _add_content_slide(prs: PptxPresentation, slide_data: Slide) -> None:
    """Render a standard content slide with optional subtitle and notes."""
    slide = prs.slides.add_slide(prs.slide_layouts[6])

    title_box = slide.shapes.add_textbox(Inches(0.5), Inches(0.3), Inches(12.333), Inches(0.8))
    tf = title_box.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.text = slide_data.title
    p.font.size = Pt(36)
    p.font.bold = True
    p.font.color.rgb = TITLE_COLOR

    y_offset = Inches(1.2)
    if slide_data.subtitle:
        sub_box = slide.shapes.add_textbox(Inches(0.5), Inches(1.1), Inches(12.333), Inches(0.5))
        sub_p = sub_box.text_frame.paragraphs[0]
        sub_p.text = slide_data.subtitle
        sub_p.font.size = Pt(20)
        sub_p.font.color.rgb = TEXT_COLOR
        y_offset = Inches(1.7)

    content_box = slide.shapes.add_textbox(Inches(0.5), y_offset, Inches(12.333), Inches(5.5))
    content_tf = content_box.text_frame
    content_tf.word_wrap = True
    for idx, item in enumerate(slide_data.content):
        _append_content_item(content_tf, item, is_first=idx == 0)

    if slide_data.speaker_notes:
        notes_tf = slide.notes_slide.notes_text_frame
        notes_tf.text = slide_data.speaker_notes


def create_presentation(slides: list[Slide], output_path: Path) -> None:
    """Create PowerPoint presentation from slides."""
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)

    for slide_data in slides:
        if slide_data.slide_type == "section":
            _add_section_slide(prs, slide_data)
        else:
            _add_content_slide(prs, slide_data)

    prs.save(str(output_path))
    print(f"✅ Created presentation: {output_path}")
    print(f"   Slides: {len(slides)}")


def main() -> int:
    """CLI entry point for generating a PPTX deck from markdown."""
    parser = argparse.ArgumentParser(description="Generate PowerPoint slides from markdown outline")
    parser.add_argument("input_file", type=Path, help="Path to markdown outline file")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output PPTX file path (default: same name as input with .pptx)",
    )

    args = parser.parse_args()

    input_path = resolve_workspace_path(args.input_file)
    if not input_path.exists():
        print(f"❌ Error: Input file not found: {input_path}")
        return 1

    output_path = resolve_workspace_path(args.output if args.output is not None else input_path.with_suffix(".pptx"))

    md_content = input_path.read_text(encoding="utf-8")

    print(f"📖 Parsing: {input_path}")
    slides = parse_markdown(md_content)
    print(f"   Found {len(slides)} slides")

    print("🎨 Generating presentation...")
    create_presentation(slides, output_path)

    return 0


if __name__ == "__main__":
    sys.exit(main())
