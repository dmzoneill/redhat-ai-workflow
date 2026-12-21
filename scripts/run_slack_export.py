"""Run Slack message export directly.

Run with: python -m scripts.run_slack_export [months]

Example: python -m scripts.run_slack_export 1
"""

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from server.utils import load_config
from tool_modules.aa_slack.src.slack_client import SlackSession
from tool_modules.common.errors import COMMON_ERRORS

PROJECT_ROOT = Path(__file__).parent.parent
MEMORY_DIR = PROJECT_ROOT / "memory"
STYLE_DIR = MEMORY_DIR / "style"

# Recoverable failures when calling the Slack API or writing export files.
EXPORT_ERRORS: tuple[type[Exception], ...] = (*COMMON_ERRORS, httpx.HTTPError, asyncio.TimeoutError)


def _reset_output_files(output_file: Path, context_file: Path) -> None:
    """Create or truncate both JSONL export files synchronously."""
    output_file.parent.mkdir(parents=True, exist_ok=True)
    with open(output_file, "w", encoding="utf-8"):
        pass
    with open(context_file, "w", encoding="utf-8"):
        pass


def _append_jsonl_lines(path: Path, lines: list[str]) -> None:
    """Append pre-serialized JSONL lines to a file synchronously."""
    if not lines:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.writelines(lines)


def _write_json_file(path: Path, payload: dict[str, Any]) -> None:
    """Write a JSON payload synchronously."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)


def _channel_type(conv: dict[str, Any]) -> str:
    """Return a normalized channel type label for a Slack conversation."""
    if conv.get("is_im"):
        return "dm"
    if conv.get("is_mpim"):
        return "group_dm"
    if conv.get("is_private"):
        return "private_channel"
    return "public_channel"


def _conversations_from_counts(counts: dict[str, Any]) -> list[dict[str, Any]]:
    """Build conversation entries from Slack's client.counts fallback payload."""
    conversations: list[dict[str, Any]] = []
    for entry in counts.get("ims", []):
        entry_id = entry.get("id", entry) if isinstance(entry, dict) else entry
        conversations.append({"id": entry_id, "is_im": True, "name": entry_id})
    for entry in counts.get("mpims", []):
        entry_id = entry.get("id", entry) if isinstance(entry, dict) else entry
        conversations.append({"id": entry_id, "is_mpim": True, "name": entry_id})
    for entry in counts.get("channels", []):
        entry_id = entry.get("id", entry) if isinstance(entry, dict) else entry
        conversations.append({"id": entry_id, "is_im": False, "is_mpim": False, "name": entry_id})
    return conversations


async def _fetch_conversations(session: SlackSession) -> list[dict[str, Any]]:
    """Fetch user conversations, falling back to client.counts under enterprise restrictions."""
    try:
        conversations = await session.get_user_conversations(
            types="im,mpim,public_channel,private_channel",
            limit=500,
        )
        print(f"✅ Found {len(conversations)} conversations via users.conversations")
        return list(conversations)
    except EXPORT_ERRORS as exc:
        if "enterprise_is_restricted" not in str(exc):
            print(f"❌ Failed to get conversations: {exc}")
            return []

    print("   ⚠️ Enterprise restricted, trying client.counts API...")
    counts = await session.get_client_counts()
    if not counts.get("ok"):
        print(f"❌ client.counts also failed: {counts.get('error')}")
        return []
    conversations = _conversations_from_counts(counts)
    print(f"✅ Found {len(conversations)} conversations via client.counts")
    return conversations


async def _fetch_channel_messages(session: SlackSession, channel_id: str) -> list[dict[str, Any]]:
    """Fetch full paginated message history for one channel."""
    all_messages: list[dict[str, Any]] = []
    latest_ts = None

    while True:
        batch = await session.get_channel_history(channel_id=channel_id, limit=100, latest=latest_ts)
        if not batch:
            break
        all_messages.extend(batch)
        if len(batch) < 100:
            break
        latest_ts = batch[-1].get("ts")
        if not latest_ts:
            break
        await asyncio.sleep(0.2)

    return all_messages


def _split_channel_records(
    messages: list[dict[str, Any]],
    my_user_id: str,
    channel_id: str,
    channel_type: str,
) -> tuple[list[str], list[str]]:
    """Split raw Slack messages into JSONL lines for my messages and context messages."""
    mine: list[str] = []
    context: list[str] = []

    for msg in messages:
        msg_user = msg.get("user", "")
        msg_text = msg.get("text", "")
        msg_ts = msg.get("ts", "")
        thread_ts = msg.get("thread_ts", "")

        if msg_user == my_user_id and msg_text:
            record = {
                "text": msg_text,
                "ts": msg_ts,
                "channel_type": channel_type,
                "channel_id": channel_id,
                "is_thread_reply": bool(thread_ts and thread_ts != msg_ts),
                "reply_to": None,
                "reactions": msg.get("reactions", []),
                "has_attachments": bool(msg.get("files") or msg.get("attachments")),
            }
            mine.append(json.dumps(record) + "\n")
        elif msg_text:
            ctx_record = {
                "user": msg_user,
                "text": msg_text[:500],
                "ts": msg_ts,
                "channel_id": channel_id,
            }
            context.append(json.dumps(ctx_record) + "\n")

    return mine, context


async def _export_conversations(
    session: SlackSession,
    conversations: list[dict[str, Any]],
    my_user_id: str,
    output_file: Path,
    context_file: Path,
) -> tuple[int, int, int]:
    """Export all conversations to JSONL files, returning (total_messages, my_messages, channels_done)."""
    total_messages = 0
    my_messages = 0
    channels_done = 0

    for conv in conversations:
        channel_id = conv.get("id", "")
        channel_name = conv.get("name", conv.get("user", channel_id[:8]))

        try:
            messages = await _fetch_channel_messages(session, channel_id)
            mine, context = _split_channel_records(messages, my_user_id, channel_id, _channel_type(conv))
            await asyncio.to_thread(_append_jsonl_lines, output_file, mine)
            await asyncio.to_thread(_append_jsonl_lines, context_file, context)

            total_messages += len(messages)
            my_messages += len(mine)
            channels_done += 1
            if mine:
                print(
                    f"  [{channels_done}/{len(conversations)}] "
                    f"{_channel_type(conv)}: {channel_name} - {len(mine)} messages"
                )
            await asyncio.sleep(0.3)
        except EXPORT_ERRORS as exc:
            print(f"  ⚠️ Error on {channel_name}: {exc}")
            channels_done += 1

    return total_messages, my_messages, channels_done


async def run_export(months: int = 1) -> None:
    """Run the Slack message export."""
    print("=" * 60)
    print(f"Slack Message Export - {months} month(s)")
    print("=" * 60)

    auth = load_config().get("slack", {}).get("auth", {})
    if not auth.get("xoxc_token"):
        print("❌ No Slack credentials found in config.json")
        return

    session = SlackSession(
        xoxc_token=auth.get("xoxc_token", ""),
        d_cookie=auth.get("d_cookie", ""),
        workspace_id=auth.get("workspace_id", ""),
        enterprise_id=auth.get("enterprise_id", ""),
    )

    print("📡 Validating session...")
    await session.validate_session()
    my_user_id = session.user_id
    print(f"✅ User ID: {my_user_id}")

    now = datetime.now(tz=timezone.utc)
    oldest_date = now - timedelta(days=months * 30)
    print(f"📅 Date range: {oldest_date.strftime('%Y-%m-%d')} to {now.strftime('%Y-%m-%d')}")

    print("\n📂 Fetching conversations...")
    conversations = await _fetch_conversations(session)
    if not conversations:
        print("❌ No conversations found")
        return

    output_file = STYLE_DIR / "slack_corpus.jsonl"
    context_file = STYLE_DIR / "slack_corpus_context.jsonl"
    print(f"\n📝 Exporting to: {output_file}")
    print("-" * 60)

    try:
        await asyncio.to_thread(_reset_output_files, output_file, context_file)
    except OSError as exc:
        print(f"❌ Failed to open output files: {exc}")
        return

    total_messages, my_messages, channels_done = await _export_conversations(
        session, conversations, my_user_id, output_file, context_file
    )

    metadata = {
        "export_date": datetime.now(tz=timezone.utc).isoformat(),
        "months_exported": months,
        "total_messages_scanned": total_messages,
        "my_messages_exported": my_messages,
        "channels_processed": channels_done,
        "user_id": my_user_id,
    }
    metadata_file = STYLE_DIR / "export_metadata.json"
    try:
        await asyncio.to_thread(_write_json_file, metadata_file, metadata)
    except OSError as exc:
        print(f"⚠️ Failed to write metadata: {exc}")

    print("-" * 60)
    print("\n✅ Export complete!")
    print(f"   Your messages: {my_messages:,}")
    print(f"   Total scanned: {total_messages:,}")
    print(f"   Channels: {channels_done}")
    print("\n📁 Files:")
    print(f"   - {output_file}")
    print(f"   - {context_file}")
    print(f"   - {metadata_file}")


def main() -> None:
    """CLI entry point."""
    requested_months = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    asyncio.run(run_export(requested_months))


if __name__ == "__main__":
    main()
