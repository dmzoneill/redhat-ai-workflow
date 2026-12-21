"""Performance MCP Tools - Tools for tracking PSE competency performance.

Provides:
- performance_status: Current quarter progress and scores
- performance_refresh: Collect data for today or specific date
- performance_backfill: Find and fill missing days
- performance_log_activity: Manual entry for presentations, mentoring, etc.
- performance_history: Daily scores history
- performance_gaps: Competencies needing attention
- performance_highlights: Notable achievements
- performance_questions: List quarterly questions
- performance_question_edit: Edit a question
- performance_question_add: Add custom question
- performance_question_note: Add manual note
- performance_evaluate: LLM evaluation of questions
- performance_export: Export quarterly report
"""

import asyncio
import json
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from mcp.types import TextContent
from pydantic import Field

from server.tool_registry import ToolRegistry
from tool_modules.common.errors import COMMON_ERRORS

from .competency_mapper import CompetencyMapper
from .question_manager import QuestionManager
from .scoring_engine import ScoringEngine, get_performance_dir, get_quarter_info

if TYPE_CHECKING:
    from fastmcp import FastMCP

logger = logging.getLogger(__name__)

_CATEGORY_MAPPING: dict[str, tuple[str, int]] = {
    "speaking": ("speaking_publicity", 10),
    "presentation": ("speaking_publicity", 10),
    "demo": ("speaking_publicity", 4),
    "blog": ("speaking_publicity", 8),
    "mentorship": ("mentorship", 5),
    "other": ("technical_contribution", 2),
}


def _today_local() -> date:
    """Return the current local date, consistent with scoring_engine.py."""
    return datetime.now().astimezone().date()


def _read_json_file(path: Path) -> dict[str, Any]:
    """Read a JSON object from disk synchronously."""
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    return data if isinstance(data, dict) else {}


def _write_json_file(path: Path, payload: dict[str, Any]) -> None:
    """Write a JSON object to disk synchronously."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)


def _write_text_file(path: Path, content: str) -> None:
    """Write UTF-8 text to disk synchronously."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)


def _format_status_lines(year: int, q_num: int, summary: dict[str, Any]) -> list[str]:
    """Build markdown status lines for a quarter summary."""
    lines = [
        f"## 📊 Performance Status - Q{q_num} {year}\n",
        f"**Day {summary.get('day_of_quarter', 0)} of 90** | Overall: **{summary.get('overall_percentage', 0)}%**",
        f"**Period:** {summary.get('quarter_start', '')} to {summary.get('quarter_end', '')}",
        f"**Total Events:** {summary.get('total_events', 0)}",
        "",
        "### 📈 Competency Progress\n",
    ]

    comp_pcts = summary.get("cumulative_percentage", {})
    comp_pts = summary.get("cumulative_points", {})
    for comp_id, pct in sorted(comp_pcts.items(), key=lambda item: item[1], reverse=True):
        pts = comp_pts.get(comp_id, 0)
        progress_bar = "█" * (pct // 10) + "░" * (10 - pct // 10)
        icon = "✓" if pct >= 80 else "⚠" if pct < 50 else ""
        lines.append(f"- **{comp_id}**: {progress_bar} {pct}% ({pts} pts) {icon}")

    gaps = summary.get("gaps", [])
    if gaps:
        lines.append("\n### ⚠️ Gaps (below 50%)\n")
        for gap in gaps:
            lines.append(f"- {gap}: {comp_pcts.get(gap, 0)}%")

    highlights = summary.get("highlights", [])
    if highlights:
        lines.append("\n### ✨ Recent Highlights\n")
        for highlight in highlights[:5]:
            lines.append(f"- {highlight}")

    return lines


def _format_question_lines(questions: list[dict[str, Any]]) -> list[str]:
    """Format quarterly questions and manual notes for markdown export."""
    lines = ["", "## Quarterly Questions", ""]
    for question in questions:
        lines.append(f"### {question.get('text', '')}")
        if question.get("subtext"):
            lines.append(f"_{question.get('subtext')}_")
        lines.append("")
        llm_summary = question.get("llm_summary")
        lines.append(str(llm_summary) if llm_summary else "_Not yet evaluated_")

        notes = question.get("manual_notes", [])
        if notes:
            lines.extend(["", "**Manual Notes:**"])
            for note_entry in notes:
                lines.append(f"- {note_entry.get('text', '')}")
        lines.append("")
    return lines


def _format_export_markdown(
    year: int,
    quarter: int,
    summary: dict[str, Any],
    questions: list[dict[str, Any]],
) -> str:
    """Build the markdown export report for a quarter."""
    now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    lines = [
        f"# Quarterly Performance Report - Q{quarter} {year}",
        "",
        f"**Generated:** {now_str}",
        f"**Period:** {summary.get('quarter_start')} to {summary.get('quarter_end')}",
        f"**Day of Quarter:** {summary.get('day_of_quarter')} of 90",
        "",
        "## Summary",
        "",
        f"**Overall Progress:** {summary.get('overall_percentage', 0)}%",
        f"**Total Events:** {summary.get('total_events', 0)}",
        "",
        "## Competency Scores",
        "",
    ]

    comp_pcts = summary.get("cumulative_percentage", {})
    for comp_id, pct in sorted(comp_pcts.items(), key=lambda item: item[1], reverse=True):
        lines.append(f"- **{comp_id}:** {pct}%")

    lines.extend(_format_question_lines(questions))

    highlights = summary.get("highlights", [])
    if highlights:
        lines.extend(["## Highlights", ""])
        for highlight in highlights:
            lines.append(f"- {highlight}")
        lines.append("")

    gaps = summary.get("gaps", [])
    if gaps:
        lines.extend(["## Areas for Improvement", ""])
        for gap in gaps:
            lines.append(f"- **{gap}:** {comp_pcts.get(gap, 0)}%")

    return "\n".join(lines)


def _extract_highlights_from_day(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract high-value events (>= 3 points) from one daily performance payload."""
    found: list[dict[str, Any]] = []
    for event in data.get("events", []):
        points = event.get("points", {})
        total = sum(points.values()) if isinstance(points, dict) else 0
        if total >= 3:
            found.append(
                {
                    "date": data.get("date"),
                    "title": event.get("title", ""),
                    "source": event.get("source", ""),
                    "points": total,
                    "competencies": list(points.keys()) if isinstance(points, dict) else [],
                }
            )
    return found


async def _performance_status(quarter: str = "") -> list[TextContent]:
    """Show current quarter performance status."""
    if quarter:
        try:
            q_num = int(quarter[1])
            year = int(quarter.split()[1])
        except (IndexError, ValueError):
            return [
                TextContent(
                    type="text",
                    text=f"❌ Invalid quarter format: {quarter}. Use 'Q1 2026' format.",
                )
            ]
    else:
        year, q_num, _, _, _ = get_quarter_info()

    engine = ScoringEngine(year=year, quarter=q_num)
    summary = engine.calculate_summary()
    return [TextContent(type="text", text="\n".join(_format_status_lines(year, q_num, summary)))]


async def _performance_refresh(target_date: str = "") -> list[TextContent]:
    """Collect performance data for a specific date."""
    if target_date:
        try:
            dt = date.fromisoformat(target_date)
        except ValueError:
            return [
                TextContent(
                    type="text",
                    text=f"❌ Invalid date format: {target_date}. Use YYYY-MM-DD.",
                )
            ]
    else:
        dt = _today_local()

    year, quarter, _, _, day_of_quarter = get_quarter_info(dt)
    lines = [
        f"## 🔄 Collecting Performance Data for {dt.isoformat()}\n",
        f"**Quarter:** Q{quarter} {year} (Day {day_of_quarter})",
        "",
        "### Data Collection",
        "",
        "To collect data, run the `collect_daily` skill which will:",
        "1. Query Jira for resolved/created issues",
        "2. Query GitLab for merged MRs and reviews",
        "3. Query GitHub for merged PRs",
        "4. Scan local git repos for commits",
        "",
        "```",
        'skill_run("performance/collect_daily", \'{{"date": "{dt.isoformat()}"}}\')',
        "```",
    ]
    return [TextContent(type="text", text="\n".join(lines))]


async def _performance_backfill() -> list[TextContent]:
    """Find and backfill missing days in the current quarter."""
    year, quarter, start_date, _, _ = get_quarter_info()
    engine = ScoringEngine(year=year, quarter=quarter)

    today = _today_local()
    missing: list[date] = []
    current = start_date
    existing_files = {file.stem for file in engine.daily_dir.glob("*.json")}

    while current <= today:
        if current.weekday() < 5 and current.isoformat() not in existing_files:
            missing.append(current)
        current += timedelta(days=1)

    lines = [f"## 🔍 Backfill Check - Q{quarter} {year}\n"]
    if not missing:
        lines.append("✅ No missing days found! All weekdays have data.")
    else:
        lines.append(f"Found **{len(missing)}** missing weekday(s):\n")
        for dt in missing[:20]:
            lines.append(f"- {dt.isoformat()} ({dt.strftime('%A')})")
        if len(missing) > 20:
            lines.append(f"- ... and {len(missing) - 20} more")
        lines.extend(["", "To backfill, run:", "```", 'skill_run("performance/backfill_missing")', "```"])

    return [TextContent(type="text", text="\n".join(lines))]


async def _load_or_init_daily_data(daily_file: Path, today: date) -> dict[str, Any]:
    """Load an existing daily JSON file via a worker thread or initialize a blank day."""
    if daily_file.exists():
        return await asyncio.to_thread(_read_json_file, daily_file)
    return {
        "date": today.isoformat(),
        "day_of_quarter": get_quarter_info(today)[4],
        "events": [],
        "daily_points": {},
        "daily_total": 0,
    }


def _build_manual_event(category: str, description: str, comp_id: str, points: int) -> dict[str, Any]:
    """Construct a manual activity event payload with a UTC timestamp."""
    now_iso = datetime.now().astimezone().isoformat()
    return {
        "id": f"manual:{category}:{now_iso}",
        "source": "manual",
        "type": category.lower(),
        "title": description,
        "timestamp": now_iso,
        "points": {comp_id: points},
    }


async def _performance_log_activity(
    category: str,
    description: str,
    points: int = 0,
) -> list[TextContent]:
    """Log a manual activity (presentation, mentoring, etc.)."""
    category_key = category.lower()
    if category_key not in _CATEGORY_MAPPING:
        valid = ", ".join(_CATEGORY_MAPPING)
        return [
            TextContent(
                type="text",
                text=f"❌ Invalid category: {category}\n\nValid categories: {valid}",
            )
        ]

    comp_id, default_points = _CATEGORY_MAPPING[category_key]
    actual_points = points if points > 0 else default_points
    event = _build_manual_event(category, description, comp_id, actual_points)

    q_info = get_quarter_info()
    engine = ScoringEngine(year=q_info[0], quarter=q_info[1])
    daily_file = engine.daily_dir / f"{_today_local().isoformat()}.json"

    data = await _load_or_init_daily_data(daily_file, _today_local())

    data["events"].append(event)
    data["daily_points"][comp_id] = data["daily_points"].get(comp_id, 0) + actual_points
    data["daily_total"] = sum(data["daily_points"].values())
    await asyncio.to_thread(_write_json_file, daily_file, data)

    tagged = QuestionManager(engine.perf_dir).tag_event_to_questions(event)
    lines = [
        "✅ Logged manual activity",
        "",
        f"**Category:** {category}",
        f"**Description:** {description}",
        f"**Competency:** {comp_id}",
        f"**Points:** {actual_points}",
    ]
    if tagged:
        lines.append(f"**Tagged to questions:** {', '.join(tagged)}")

    return [TextContent(type="text", text="\n".join(lines))]


async def _performance_history(days: int = 7) -> list[TextContent]:
    """Show daily performance history."""
    year, quarter, _, _, _ = get_quarter_info()
    engine = ScoringEngine(year=year, quarter=quarter)
    lines = [f"## 📅 Performance History (Last {days} Days)\n"]

    daily_files = sorted(engine.daily_dir.glob("*.json"), reverse=True)[:days]
    if not daily_files:
        lines.append("No data available yet.")
        return [TextContent(type="text", text="\n".join(lines))]

    total_points = 0
    total_events = 0
    for daily_file in daily_files:
        try:
            data = await asyncio.to_thread(_read_json_file, daily_file)
            dt = data.get("date", daily_file.stem)
            day_total = data.get("daily_total", 0)
            event_count = len(data.get("events", []))
            total_points += day_total
            total_events += event_count
            progress_bar = "█" * min(day_total // 2, 20)
            lines.append(f"**{dt}**: {progress_bar} {day_total} pts ({event_count} events)")
        except COMMON_ERRORS:
            lines.append(f"**{daily_file.stem}**: ❌ Error loading")

    lines.extend(
        [
            "",
            f"**Total:** {total_points} points from {total_events} events",
            f"**Average:** {total_points // len(daily_files) if daily_files else 0} pts/day",
        ]
    )
    return [TextContent(type="text", text="\n".join(lines))]


async def _performance_gaps() -> list[TextContent]:
    """Show competencies that need attention."""
    year, quarter, _, _, _ = get_quarter_info()
    engine = ScoringEngine(year=year, quarter=quarter)
    mapper = CompetencyMapper()
    comp_pcts = engine.calculate_summary().get("cumulative_percentage", {})

    lines = ["## ⚠️ Competency Gaps\n"]
    gaps = sorted(((comp_id, pct) for comp_id, pct in comp_pcts.items() if pct < 50), key=lambda item: item[1])
    if not gaps:
        lines.append("✅ No significant gaps! All competencies are at 50% or above.")
        return [TextContent(type="text", text="\n".join(lines))]

    for comp_id, pct in gaps:
        comp_info = mapper.get_competency_info(comp_id)
        name = comp_info.get("name", comp_id) if comp_info else comp_id
        keywords = comp_info.get("keywords", []) if comp_info else []
        lines.extend([f"### {name}: {pct}%", ""])
        if keywords:
            lines.append(f"**Focus areas:** {', '.join(keywords[:5])}")
        suggestions = _get_gap_suggestions(comp_id)
        if suggestions:
            lines.append("**Suggestions:**")
            for suggestion in suggestions:
                lines.append(f"- {suggestion}")
        lines.append("")

    return [TextContent(type="text", text="\n".join(lines))]


async def _performance_highlights(period: str = "week") -> list[TextContent]:
    """Show notable achievements for a period."""
    year, quarter, start_date, _, _ = get_quarter_info()
    engine = ScoringEngine(year=year, quarter=quarter)

    today = _today_local()
    if period == "week":
        since = today - timedelta(days=7)
    elif period == "month":
        since = today - timedelta(days=30)
    else:
        since = start_date

    lines = [f"## ✨ Highlights ({period.title()})\n"]
    highlights: list[dict[str, Any]] = []
    for daily_file in engine.daily_dir.glob("*.json"):
        try:
            if date.fromisoformat(daily_file.stem) < since:
                continue
            data = await asyncio.to_thread(_read_json_file, daily_file)
            highlights.extend(_extract_highlights_from_day(data))
        except COMMON_ERRORS as exc:
            logger.debug("Suppressed error: %s", exc)

    highlights.sort(key=lambda item: item["points"], reverse=True)
    if not highlights:
        lines.append("No significant highlights found for this period.")
        return [TextContent(type="text", text="\n".join(lines))]

    for item in highlights[:15]:
        comps = ", ".join(item["competencies"][:2])
        lines.append(f"- **{item['title']}** ({item['source']}, {item['points']} pts)")
        lines.append(f"  _{item['date']} - {comps}_")

    return [TextContent(type="text", text="\n".join(lines))]


async def _performance_questions() -> list[TextContent]:
    """List quarterly questions with evidence counts."""
    year, quarter, _, _, _ = get_quarter_info()
    question_mgr = QuestionManager(get_performance_dir(year, quarter))
    lines = [f"## 📋 Quarterly Questions - Q{quarter} {year}\n"]

    for question in question_mgr.get_questions():
        evidence_count = len(question.get("auto_evidence", []))
        notes_count = len(question.get("manual_notes", []))
        status = "🤖 Evaluated" if question.get("llm_summary") is not None else "⏳ Not evaluated"
        last_eval = question.get("last_evaluated", "")
        if last_eval:
            status += f" ({last_eval[:10]})"

        lines.append(f"### {question.get('id', '')}")
        lines.append(f"**{question.get('text', '')}**")
        if question.get("subtext"):
            lines.append(f"_{question.get('subtext')}_")
        lines.append(f"📊 {evidence_count} evidence | 📝 {notes_count} notes | {status}")
        lines.append("")

    lines.extend(
        [
            "**Actions:**",
            "- `performance_question_note(id, note)` - Add a manual note",
            "- `performance_evaluate(id)` - Run AI evaluation",
            "- `performance_question_add(text, categories)` - Add custom question",
        ]
    )
    return [TextContent(type="text", text="\n".join(lines))]


async def _performance_question_note(question_id: str, note: str) -> list[TextContent]:
    """Add a manual note to a quarterly question."""
    year, quarter, _, _, _ = get_quarter_info()
    question_mgr = QuestionManager(get_performance_dir(year, quarter))
    if question_mgr.add_note(question_id, note):
        return [TextContent(type="text", text=f"✅ Added note to question '{question_id}'")]
    return [TextContent(type="text", text=f"❌ Question not found: {question_id}")]


async def _performance_question_add(
    text: str,
    question_id: str = "",
    subtext: str = "",
    categories: str = "all",
) -> list[TextContent]:
    """Add a custom quarterly question."""
    year, quarter, _, _, _ = get_quarter_info()
    question_mgr = QuestionManager(get_performance_dir(year, quarter))

    if not question_id:
        question_id = f"custom_{datetime.now().astimezone().strftime('%Y%m%d%H%M%S')}"

    cat_list = [category.strip() for category in categories.split(",")]
    question_mgr.add_question(
        question_id=question_id,
        text=text,
        subtext=subtext or None,
        evidence_categories=cat_list,
    )
    return [
        TextContent(
            type="text",
            text=(f"✅ Added custom question\n\n**ID:** {question_id}\n**Text:** {text}\n**Categories:** {categories}"),
        )
    ]


async def _performance_question_edit(
    question_id: str,
    text: str = "",
    subtext: str = "",
) -> list[TextContent]:
    """Edit an existing quarterly question."""
    year, quarter, _, _, _ = get_quarter_info()
    question_mgr = QuestionManager(get_performance_dir(year, quarter))
    if question_mgr.edit_question(question_id=question_id, text=text or None, subtext=subtext or None):
        return [TextContent(type="text", text=f"✅ Updated question '{question_id}'")]
    return [TextContent(type="text", text=f"❌ Question not found: {question_id}")]


async def _performance_evaluate(question_id: str = "") -> list[TextContent]:
    """Run AI evaluation on quarterly questions."""
    skill_line = (
        'skill_run("performance/evaluate_questions", \'{{"question_id": "{question_id}"}}\')'
        if question_id
        else 'skill_run("performance/evaluate_questions")'
    )
    lines = [
        "## 🤖 Question Evaluation\n",
        "To evaluate questions with AI, run the evaluation skill:",
        "",
        "```",
        skill_line,
        "```",
        "",
        "This will:",
        "1. Gather evidence for each question",
        "2. Build a prompt with the evidence",
        "3. Generate a summary using Claude",
        "4. Save the summary to the question",
    ]
    return [TextContent(type="text", text="\n".join(lines))]


async def _performance_export(
    output_format: Annotated[str, Field(alias="format")] = "markdown",
) -> list[TextContent]:
    """Export quarterly performance report."""
    year, quarter, _, _, _ = get_quarter_info()
    engine = ScoringEngine(year=year, quarter=quarter)
    perf_dir = get_performance_dir(year, quarter)
    question_mgr = QuestionManager(perf_dir)
    summary = engine.calculate_summary()

    if output_format == "json":
        export_data = {**summary, "questions": question_mgr.get_questions_summary()}
        return [TextContent(type="text", text=json.dumps(export_data, indent=2))]

    report_text = _format_export_markdown(year, quarter, summary, question_mgr.get_questions())
    report_file = perf_dir / f"report_q{quarter}_{year}.md"
    await asyncio.to_thread(_write_text_file, report_file, report_text)

    return [
        TextContent(
            type="text",
            text=f"📄 Report exported to: {report_file}\n\n---\n\n{report_text}",
        )
    ]


def register_performance_tools(server: "FastMCP") -> int:
    """Register performance tracking tools with the MCP server."""
    registry = ToolRegistry(server)

    tools = (
        ("performance_status", _performance_status),
        ("performance_refresh", _performance_refresh),
        ("performance_backfill", _performance_backfill),
        ("performance_log_activity", _performance_log_activity),
        ("performance_history", _performance_history),
        ("performance_gaps", _performance_gaps),
        ("performance_highlights", _performance_highlights),
        ("performance_questions", _performance_questions),
        ("performance_question_note", _performance_question_note),
        ("performance_question_add", _performance_question_add),
        ("performance_question_edit", _performance_question_edit),
        ("performance_evaluate", _performance_evaluate),
        ("performance_export", _performance_export),
    )
    for name, fn in tools:
        registry.tool(name=name)(fn)

    return registry.count


def _get_gap_suggestions(comp_id: str) -> list[str]:
    """Get suggestions for improving a competency gap."""
    suggestions = {
        "speaking_publicity": [
            "Schedule a demo for your team",
            "Write a blog post about recent work",
            "Present at a team meeting",
            "Log presentations with performance_log_activity",
        ],
        "mentorship": [
            "Offer to help onboard new team members",
            "Write detailed code review comments",
            "Create documentation for newcomers",
            "Log mentoring sessions with performance_log_activity",
        ],
        "collaboration": [
            "Review more MRs from teammates",
            "Comment on Jira issues you're not assigned to",
            "Pair program on complex tasks",
        ],
        "leadership": [
            "Take on cross-team initiatives",
            "Offer to lead technical discussions",
            "Watch and advise on others' issues",
        ],
        "creativity_innovation": [
            "Create a POC for a new idea",
            "Propose process improvements",
            "Work on automation/tooling",
        ],
        "planning_execution": [
            "Create proactive tech-debt issues",
            "Participate in sprint planning",
            "Document future improvements",
        ],
        "opportunity_recognition": [
            "Identify and propose new features",
            "Contribute to upstream projects",
            "Look for optimization opportunities",
        ],
        "portfolio_impact": [
            "Work on API/interface changes",
            "Contribute to app-interface",
            "Document architecture decisions",
        ],
        "continuous_improvement": [
            "Improve CI/CD pipelines",
            "Create automation tools",
            "Resolve tech-debt issues",
        ],
        "end_to_end_delivery": [
            "Own issues from start to finish",
            "Help with customer-reported issues",
            "Participate in releases",
        ],
        "technical_contribution": [
            "Take on larger/more complex tasks",
            "Work on Epic-level items",
            "Contribute to cross-team projects",
        ],
        "technical_knowledge": [
            "Contribute to multiple repos",
            "Write documentation",
            "Give thorough code reviews",
        ],
    }
    return suggestions.get(comp_id, ["Focus on activities related to this competency"])
