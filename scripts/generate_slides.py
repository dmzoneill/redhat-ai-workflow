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
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import PP_ALIGN
from pptx.presentation import Presentation as PptxPresentation
from pptx.util import Inches, Pt


def RgbColor(r: int, g: int, b: int):
    """Create an RGB color from components."""
    # In python-pptx, we set colors via the .rgb property with an RGBColor
    from pptx.dml.color import RGBColor

    return RGBColor(r, g, b)


@dataclass
class Slide:
    """Represents a single slide."""

    title: str
    subtitle: str = ""
    content: list = field(default_factory=list)
    speaker_notes: str = ""
    slide_type: str = "content"  # title, content, code, diagram


def parse_markdown(md_content: str) -> list[Slide]:
    """Parse markdown outline into slide objects."""
    slides = []
    current_slide = None
    in_code_block = False
    code_content: list[str] = []
    in_speaker_notes = False

    lines = md_content.split("\n")
    i = 0

    while i < len(lines):
        line = lines[i]

        # Skip front matter and meta sections
        if line.startswith("# AI Workflow Engineer Onboarding Slides"):
            i += 1
            continue
        if line.startswith(("> **Purpose**", "> **Duration**", "> **Audience**")):
            i += 1
            continue

        # New slide marker: ### Slide N: Title
        slide_match = re.match(r"^### Slide \d+: (.+)$", line)
        if slide_match:
            if current_slide:
                slides.append(current_slide)
            current_slide = Slide(title=slide_match.group(1).strip())
            in_speaker_notes = False
            i += 1
            continue

        # Part header - create section slide
        part_match = re.match(r"^## Part \d+: (.+)$", line)
        if part_match:
            if current_slide:
                slides.append(current_slide)
            current_slide = Slide(title=part_match.group(1).strip(), slide_type="section")
            i += 1
            continue

        # Skip appendix and tips sections
        if line.startswith(("## Appendix", "## Tips for Google Slides")):
            break

        # Skip horizontal rules
        if line.strip() == "---":
            i += 1
            continue

        if current_slide is None:
            i += 1
            continue

        # Code blocks
        if line.startswith("```"):
            if in_code_block:
                # End of code block
                if code_content:
                    current_slide.content.append({"type": "code", "content": "\n".join(code_content)})
                code_content = []
                in_code_block = False
            else:
                # Start of code block
                in_code_block = True
            i += 1
            continue

        if in_code_block:
            code_content.append(line)
            i += 1
            continue

        # Speaker notes
        if line.startswith(("> **Speaker Notes**:", "> Speaker Notes:")):
            in_speaker_notes = True
            notes_text = line.split(":", 1)[1].strip() if ":" in line else ""
            current_slide.speaker_notes = notes_text
            i += 1
            continue

        if in_speaker_notes and line.startswith(">"):
            current_slide.speaker_notes += " " + line[1:].strip()
            i += 1
            continue
        elif in_speaker_notes and not line.startswith(">"):
            in_speaker_notes = False

        # Title/Subtitle
        if line.startswith("**Title**:"):
            # Already have title from slide header
            i += 1
            continue

        if line.startswith("**Subtitle**:"):
            current_slide.subtitle = line.replace("**Subtitle**:", "").strip()
            i += 1
            continue

        # Key points / bullet lists
        if line.startswith(("- ", "* ")):
            bullet_text = line[2:].strip()
            # Clean up markdown formatting
            bullet_text = re.sub(r"\*\*(.+?)\*\*", r"\1", bullet_text)  # Remove bold
            bullet_text = re.sub(r"\[(.+?)\]\(.+?\)", r"\1", bullet_text)  # Remove links
            current_slide.content.append({"type": "bullet", "content": bullet_text})
            i += 1
            continue

        # Tables - convert to text
        if line.startswith("|") and "|" in line[1:]:
            # Parse table
            table_rows = []
            while i < len(lines) and lines[i].startswith("|"):
                row = lines[i]
                if not row.startswith("|--") and not row.startswith("| --"):
                    cells = [c.strip() for c in row.split("|")[1:-1]]
                    if cells:
                        table_rows.append(cells)
                i += 1
            if table_rows:
                current_slide.content.append({"type": "table", "content": table_rows})
            continue

        # Regular text paragraphs (bold headers)
        if line.startswith("**") and line.endswith("**:"):
            header = line.strip("*:").strip()
            current_slide.content.append({"type": "header", "content": header})
            i += 1
            continue

        if line.startswith("**") and "**:" in line:
            # Header with inline content
            parts = line.split("**:", 1)
            if len(parts) == 2:
                header = parts[0].strip("*").strip()
                content = parts[1].strip()
                current_slide.content.append({"type": "header", "content": f"{header}: {content}"})
            i += 1
            continue

        i += 1

    # Don't forget the last slide
    if current_slide:
        slides.append(current_slide)

    return slides


TITLE_COLOR = RgbColor(99, 102, 241)  # Indigo-500
ACCENT_COLOR = RgbColor(139, 92, 246)  # Purple-500
TEXT_COLOR = RgbColor(31, 41, 55)  # Gray-800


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
    p.font.color.rgb = RgbColor(255, 255, 255)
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
