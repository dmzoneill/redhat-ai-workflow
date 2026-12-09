"""Tests for the slop findings database (services/slop/database.py)."""

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

from services.slop import database as slop_database
from services.slop.database import LoopRunRecord, ScanRecord, SlopDatabase


def _private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


def _finding(**overrides):
    fields = {
        "loop": "leaky",
        "file": "server/main.py",
        "line": 42,
        "category": "memory_leaks",
        "severity": "high",
        "description": "Unbounded cache",
        "suggestion": "Add max size limit",
    }
    fields.update(overrides)
    return fields


@pytest.fixture(name="db")
async def db_fixture(tmp_path):
    """An initialized database in a temporary directory."""
    database = SlopDatabase(str(tmp_path / "slop.db"))
    await database.initialize()
    yield database
    await database.close()


def test_default_path_lives_in_the_config_directory(tmp_path):
    """Without a path the database sits in the AA config directory."""
    with mock.patch.object(slop_database, "AA_CONFIG_DIR", tmp_path / "cfg"):
        assert SlopDatabase().db_path == tmp_path / "cfg" / "slop.db"
    assert (tmp_path / "cfg").is_dir()
    assert SlopDatabase(str(tmp_path / "x.db")).db_path == Path(tmp_path / "x.db")


async def test_initialize_is_idempotent_and_close_reopens_lazily(tmp_path):
    """Initializing twice is harmless, and any call after close() reconnects."""
    database = SlopDatabase(str(tmp_path / "slop.db"))
    await database.initialize()
    connection = _private(database, "_db")
    await database.initialize()
    assert _private(database, "_db") is connection
    await database.add_finding(_finding())
    await database.close()
    assert _private(database, "_db") is None
    assert len(await database.get_findings()) == 1
    await database.close()
    await database.close()


async def test_initialize_closes_the_connection_when_the_schema_fails(tmp_path):
    """A failing schema script doesn't leak the connection and leaves the database uninitialized."""
    database = SlopDatabase(str(tmp_path / "slop.db"))
    with mock.patch.object(SlopDatabase, "SCHEMA", "NOT SQL"), pytest.raises(sqlite3.Error):
        await database.initialize()
    assert _private(database, "_db") is None
    assert _private(database, "_initialized") is False


async def test_add_finding_inserts_and_upserts(db):
    """A repeated finding keeps one row; its severity and suggestion follow the latest report."""
    finding_id = await db.add_finding(_finding())
    assert finding_id.startswith("slop-")
    again = await db.add_finding(_finding(severity="low", suggestion="Use LRU"))
    rows = await db.get_findings()
    assert len(rows) == 1
    assert (rows[0]["severity"], rows[0]["suggestion"], rows[0]["status"]) == ("low", "Use LRU", "open")
    assert rows[0]["id"] == finding_id
    assert again != finding_id
    assert re.search(r"T\d\d:\d\d:\d\d(\.\d+)?[+-]\d\d:\d\d$", rows[0]["detected_at"])


async def test_add_finding_stores_ids_defaults_and_raw_output(db):
    """Given ids are kept, missing fields get defaults and dict raw output is stored as JSON."""
    await db.add_finding({"id": "fixed-id", "raw_output": {"a": 1}, "description": "d"})
    row = await db.get_finding("fixed-id")
    assert (row["loop"], row["file"], row["line"], row["category"]) == ("unknown", "", 0, "unknown")
    assert (row["severity"], row["raw_output"]) == ("medium", '{"a": 1}')
    await db.add_finding({"id": "text-id", "description": "e", "raw_output": "raw"})
    assert (await db.get_finding("text-id"))["raw_output"] == "raw"
    assert await db.get_finding("missing") is None


async def test_add_findings_returns_ids_in_order(db):
    """Bulk adds return one id per finding."""
    ids = await db.add_findings([_finding(line=1), _finding(line=2)])
    assert len(ids) == 2
    assert len(await db.get_findings()) == 2


async def test_get_findings_filters_orders_and_paginates(db):
    """Field filters, LIKE filters, the order whitelist and paging behave as before."""
    await db.add_findings(
        [
            _finding(file="a.py", severity="high", loop="leaky", description="alpha one"),
            _finding(file="b.py", severity="low", loop="dead", description="beta", category="dead_code"),
            _finding(file="c.py", severity="medium", loop="leaky", description="alpha two"),
        ]
    )
    assert {r["file"] for r in await db.get_findings(filters={"loop": "leaky"})} == {"a.py", "c.py"}
    assert [r["file"] for r in await db.get_findings(filters={"severity": "low"})] == ["b.py"]
    assert {r["file"] for r in await db.get_findings(filters={"description_like": "alpha"})} == {"a.py", "c.py"}
    assert [r["file"] for r in await db.get_findings(filters={"file_like": "b."})] == ["b.py"]
    assert len(await db.get_findings(filters={"unknown_field": "x"})) == 3
    assert [r["file"] for r in await db.get_findings(order_by="file ASC")] == ["a.py", "b.py", "c.py"]
    assert [r["file"] for r in await db.get_findings(order_by="file DESC")] == ["c.py", "b.py", "a.py"]
    assert len(await db.get_findings(order_by="file; DROP TABLE findings")) == 3
    assert [r["file"] for r in await db.get_findings(order_by="file ASC", limit=1, offset=1)] == ["b.py"]
    combined = {"loop": "leaky", "severity": "high", "file_like": "a.", "description_like": "one"}
    assert [r["file"] for r in await db.get_findings(filters=combined)] == ["a.py"]
    assert await db.get_findings(filters={"loop": "leaky", "severity": "low"}) == []
    assert await db.get_findings(filters={"loop": None}) == []
    assert [r["file"] for r in await db.get_by_file("b.py")] == ["b.py"]
    assert len(await db.get_by_loop("leaky")) == 2
    assert [r["file"] for r in await db.get_by_category("dead_code")] == ["b.py"]


async def test_update_status_sets_timestamps(db):
    """Acknowledging and fixing stamp their time columns; other statuses only change the status."""
    finding_id = await db.add_finding(_finding())
    assert await db.update_status(finding_id, "acknowledged") is True
    row = await db.get_finding(finding_id)
    assert (row["status"], bool(row["acknowledged_at"]), row["fixed_at"]) == ("acknowledged", True, None)
    await db.update_status(finding_id, "fixed")
    assert bool((await db.get_finding(finding_id))["fixed_at"]) is True
    await db.update_status(finding_id, "false_positive")
    assert (await db.get_finding(finding_id))["status"] == "false_positive"


async def test_update_and_delete_report_whether_anything_changed(tmp_path):
    """On a fresh connection an unknown id changes nothing; a real id does."""
    database = SlopDatabase(str(tmp_path / "slop.db"))
    assert await database.update_status("nope", "fixed") is False
    assert await database.delete_finding("nope") is False
    finding_id = await database.add_finding(_finding())
    assert await database.delete_finding(finding_id) is True
    assert await database.get_finding(finding_id) is None
    await database.close()


async def test_get_stats_counts_by_dimension(db):
    """Totals are grouped by loop, category, severity and status."""
    await db.add_findings([_finding(line=1), _finding(line=2, severity="low"), _finding(line=3, loop="dead")])
    stats = await db.get_stats()
    assert stats["total"] == 3
    assert stats["by_loop"] == {"leaky": 2, "dead": 1}
    assert stats["by_category"] == {"memory_leaks": 3}
    assert stats["by_severity"] == {"high": 2, "low": 1}
    assert stats["by_status"] == {"open": 3}


async def test_history_methods_take_one_typed_record(db):
    """The history writers take a single record and write the same rows as before."""
    started = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    first = await db.add_scan_history(ScanRecord("full", ["leaky", "dead"], 10, 3, 1500, started))
    second = await db.add_scan_history(
        ScanRecord(
            scan_type="quick", loops_run=[], files_scanned=1, findings_count=0, duration_ms=5, started_at=started
        )
    )
    assert (first, second) == (1, 2)
    scans = await db.get_recent_scans(limit=2)
    assert len(scans) == 2
    full = next(scan for scan in scans if scan["scan_type"] == "full")
    assert full["started_at"] == started.isoformat()
    assert json.loads(full["loops_run"]) == ["leaky", "dead"]
    assert (full["files_scanned"], full["findings_count"], full["duration_ms"]) == (10, 3, 1500)

    assert await db.add_loop_history(LoopRunRecord("leaky", "completed", 3, 7, 900)) == 1
    assert await db.add_loop_history(LoopRunRecord("dead", "failed", 1, 0, 10, error="boom")) == 2
    assert await db.add_loop_history(
        LoopRunRecord(loop_name="leaky", status="completed", iterations=1, findings_count=1, duration_ms=1)
    )
    assert len(await db.get_loop_history()) == 3
    assert {r["loop_name"] for r in await db.get_loop_history(loop_name="dead")} == {"dead"}
    dead = (await db.get_loop_history(loop_name="dead"))[0]
    assert (dead["status"], dead["iterations"], dead["findings_count"], dead["duration_ms"]) == ("failed", 1, 0, 10)
    assert dead["error"] == "boom"
    ok = (await db.get_loop_history(loop_name="leaky"))[-1]
    assert ok["error"] is None


async def test_clear_old_findings_and_vacuum(db):
    """Old findings are removed by age; vacuum runs without error."""
    await db.add_finding(_finding())
    old = (datetime.now(tz=timezone.utc) - timedelta(days=60)).isoformat()
    connection = await _private(db, "_connection")()
    await connection.execute("UPDATE findings SET detected_at = ?", (old,))
    await connection.commit()
    await db.add_finding(_finding(line=99))
    assert await db.clear_old_findings(days=30) >= 1
    assert [r["line"] for r in await db.get_findings()] == [99]
    await db.vacuum()


async def test_connection_requires_an_open_database(tmp_path):
    """If initialization leaves no connection, using the database raises instead of failing obscurely."""
    database = SlopDatabase(str(tmp_path / "slop.db"))
    with mock.patch.object(SlopDatabase, "initialize", mock.AsyncMock()), pytest.raises(RuntimeError):
        await _private(database, "_connection")()
