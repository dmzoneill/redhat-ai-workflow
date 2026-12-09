"""
SQLite Database for Slop Bot Findings.

Stores and queries code quality findings with:
- Full-text search on descriptions
- Filtering by loop, category, severity, status
- Statistics aggregation
- Status updates (acknowledge, fix, false positive)

Usage:
    from services.slop.database import SlopDatabase

    db = SlopDatabase()
    await db.initialize()

    # Add a finding
    finding_id = await db.add_finding({
        "loop": "leaky",
        "file": "server/main.py",
        "line": 42,
        "category": "memory_leaks",
        "severity": "high",
        "description": "Unbounded cache",
        "suggestion": "Add max size limit",
    })

    # Query findings
    findings = await db.get_findings(filters={"severity": "high"})

    # Update status
    await db.update_status(finding_id, "acknowledged")
"""

import json
import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import aiosqlite

from server.paths import AA_CONFIG_DIR

logger = logging.getLogger(__name__)


# Whitelist of columns findings can be ordered by, to prevent SQL injection
ALLOWED_ORDER_COLUMNS = frozenset(
    {
        "detected_at",
        "severity",
        "category",
        "status",
        "file",
        "loop",
        "detected_at DESC",
        "detected_at ASC",
        "severity DESC",
        "severity ASC",
        "category DESC",
        "category ASC",
        "status DESC",
        "status ASC",
        "file DESC",
        "file ASC",
    }
)

# Exact-match filters get_findings accepts
_EXACT_FILTERS = ("loop", "file", "category", "severity", "status")

# The one statement get_findings runs. Every filter is a "(:has_x = 0 OR column = :x)" test and the ordering
# is a set of CASE terms keyed on :sort / :descending (only the matching pair yields a value), so all caller
# input is bound as parameters and the SQL text is constant.
_FINDINGS_SQL = """
SELECT * FROM findings
WHERE (:has_loop = 0 OR loop = :loop)
  AND (:has_file = 0 OR file = :file)
  AND (:has_category = 0 OR category = :category)
  AND (:has_severity = 0 OR severity = :severity)
  AND (:has_status = 0 OR status = :status)
  AND (:has_file_like = 0 OR file LIKE :file_like)
  AND (:has_description_like = 0 OR description LIKE :description_like)
ORDER BY
  CASE WHEN :sort = 'detected_at' AND :descending = 0 THEN detected_at END ASC,
  CASE WHEN :sort = 'detected_at' AND :descending = 1 THEN detected_at END DESC,
  CASE WHEN :sort = 'severity' AND :descending = 0 THEN severity END ASC,
  CASE WHEN :sort = 'severity' AND :descending = 1 THEN severity END DESC,
  CASE WHEN :sort = 'category' AND :descending = 0 THEN category END ASC,
  CASE WHEN :sort = 'category' AND :descending = 1 THEN category END DESC,
  CASE WHEN :sort = 'status' AND :descending = 0 THEN status END ASC,
  CASE WHEN :sort = 'status' AND :descending = 1 THEN status END DESC,
  CASE WHEN :sort = 'file' AND :descending = 0 THEN file END ASC,
  CASE WHEN :sort = 'file' AND :descending = 1 THEN file END DESC,
  CASE WHEN :sort = 'loop' AND :descending = 0 THEN loop END ASC,
  CASE WHEN :sort = 'loop' AND :descending = 1 THEN loop END DESC
LIMIT :limit OFFSET :offset
"""
_DEFAULT_ORDER = "detected_at DESC"

# Statements update_status runs, by the status being set
_UPDATE_STATUS_SQL = {
    "acknowledged": "UPDATE findings SET status = ?, acknowledged_at = ? WHERE id = ?",
    "fixed": "UPDATE findings SET status = ?, fixed_at = ? WHERE id = ?",
}
_UPDATE_STATUS_ONLY_SQL = "UPDATE findings SET status = ? WHERE id = ?"


def _now_iso() -> str:
    """Return the current local time as a timezone-aware ISO string (same text as before, plus the UTC offset)."""
    return datetime.now().astimezone().isoformat()


@dataclass
class ScanRecord:
    """One entry of the scan history."""

    scan_type: str
    loops_run: list[str]
    files_scanned: int
    findings_count: int
    duration_ms: int
    started_at: datetime


@dataclass
class LoopRunRecord:
    """One entry of the loop run history."""

    loop_name: str
    status: str
    iterations: int
    findings_count: int
    duration_ms: int
    error: str | None = None


class SlopDatabase:
    """SQLite database for slop findings."""

    SCHEMA = """
    -- Findings table with unique constraint to prevent duplicates
    CREATE TABLE IF NOT EXISTS findings (
        id TEXT PRIMARY KEY,
        loop TEXT NOT NULL,
        file TEXT NOT NULL,
        line INTEGER DEFAULT 0,
        category TEXT NOT NULL,
        severity TEXT NOT NULL,
        description TEXT NOT NULL,
        suggestion TEXT DEFAULT '',
        tool TEXT DEFAULT '',
        raw_output TEXT DEFAULT '{}',
        detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        last_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        status TEXT DEFAULT 'open',
        acknowledged_at TIMESTAMP,
        fixed_at TIMESTAMP,
        git_commit TEXT,
        -- Prevent duplicate findings for same file/line/category/description
        UNIQUE(file, line, category, description)
    );

    -- Indexes for common queries
    CREATE INDEX IF NOT EXISTS idx_findings_loop ON findings(loop);
    CREATE INDEX IF NOT EXISTS idx_findings_file ON findings(file);
    CREATE INDEX IF NOT EXISTS idx_findings_category ON findings(category);
    CREATE INDEX IF NOT EXISTS idx_findings_severity ON findings(severity);
    CREATE INDEX IF NOT EXISTS idx_findings_status ON findings(status);
    CREATE INDEX IF NOT EXISTS idx_findings_detected ON findings(detected_at);
    CREATE INDEX IF NOT EXISTS idx_findings_last_seen ON findings(last_seen_at);

    -- Scan history table
    CREATE TABLE IF NOT EXISTS scan_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scan_type TEXT,
        loops_run TEXT,
        files_scanned INTEGER DEFAULT 0,
        findings_count INTEGER DEFAULT 0,
        duration_ms INTEGER DEFAULT 0,
        started_at TIMESTAMP,
        completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    -- Loop run history
    CREATE TABLE IF NOT EXISTS loop_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        loop_name TEXT NOT NULL,
        status TEXT NOT NULL,
        iterations INTEGER DEFAULT 0,
        findings_count INTEGER DEFAULT 0,
        duration_ms INTEGER DEFAULT 0,
        error TEXT,
        completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE INDEX IF NOT EXISTS idx_loop_history_name ON loop_history(loop_name);
    CREATE INDEX IF NOT EXISTS idx_loop_history_completed ON loop_history(completed_at);
    """

    def __init__(self, db_path: str | None = None):
        """
        Initialize the database.

        Args:
            db_path: Path to SQLite database file (default: ~/.config/aa-workflow/slop.db)
        """
        if db_path:
            self.db_path = Path(db_path)
        else:
            AA_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            self.db_path = AA_CONFIG_DIR / "slop.db"

        self._db: aiosqlite.Connection | None = None
        self._initialized = False

    async def initialize(self):
        """Initialize the database and create tables."""
        if self._initialized:
            return

        logger.info("Initializing slop database at %s", self.db_path)

        db = await aiosqlite.connect(str(self.db_path))
        db.row_factory = aiosqlite.Row

        # Create tables
        try:
            await db.executescript(self.SCHEMA)
            await db.commit()
        except sqlite3.Error:
            await db.close()
            raise

        self._db = db
        self._initialized = True
        logger.info("Slop database initialized")

    async def _connection(self) -> aiosqlite.Connection:
        """Return the open connection, initializing the database first when needed."""
        if not self._initialized:
            await self.initialize()
        if self._db is None:
            raise RuntimeError("Slop database is not open")
        return self._db

    async def close(self):
        """Close the database connection."""
        if self._db:
            await self._db.close()
            self._db = None
            self._initialized = False

    async def add_finding(self, finding: dict) -> str:
        """
        Add a finding to the database, or update last_seen_at if it already exists.

        Args:
            finding: Finding dict with required fields:
                - loop: Loop name that found this
                - file: File path
                - category: Issue category
                - severity: critical/high/medium/low
                - description: Issue description

        Returns:
            Finding ID
        """
        db = await self._connection()

        finding_id = finding.get("id") or f"slop-{uuid.uuid4().hex[:12]}"

        raw_output = finding.get("raw_output", {})
        if isinstance(raw_output, dict):
            raw_output = json.dumps(raw_output)

        now = _now_iso()

        # Use INSERT OR IGNORE to skip duplicates, then update last_seen_at
        # The UNIQUE constraint on (file, line, category, description) prevents duplicates
        await db.execute(
            """
            INSERT INTO findings
            (id, loop, file, line, category, severity, description,
             suggestion, tool, raw_output, detected_at, last_seen_at, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(file, line, category, description) DO UPDATE SET
                last_seen_at = excluded.last_seen_at,
                severity = excluded.severity,
                suggestion = excluded.suggestion
            """,
            (
                finding_id,
                finding.get("loop", "unknown"),
                finding.get("file", ""),
                finding.get("line", 0),
                finding.get("category", "unknown"),
                finding.get("severity", "medium"),
                finding.get("description", ""),
                finding.get("suggestion", ""),
                finding.get("tool", ""),
                raw_output,
                now,
                now,
                "open",
            ),
        )
        await db.commit()

        return finding_id

    async def add_findings(self, findings: list[dict]) -> list[str]:
        """Add multiple findings at once."""
        ids = []
        for finding in findings:
            finding_id = await self.add_finding(finding)
            ids.append(finding_id)
        return ids

    async def get_findings(
        self,
        filters: dict | None = None,
        limit: int = 100,
        offset: int = 0,
        order_by: str = "detected_at DESC",
    ) -> list[dict]:
        """
        Get findings with optional filters.

        Args:
            filters: Dict of field -> value filters
            limit: Maximum results
            offset: Offset for pagination
            order_by: SQL ORDER BY clause

        Returns:
            List of finding dicts
        """
        db = await self._connection()

        filters = filters or {}
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        for field in (*_EXACT_FILTERS, "file_like", "description_like"):
            value = filters.get(field)
            params[field] = f"%{value}%" if field.endswith("_like") else value
            params[f"has_{field}"] = int(field in filters)

        if order_by not in ALLOWED_ORDER_COLUMNS:
            order_by = _DEFAULT_ORDER
        sort, _, direction = order_by.partition(" ")
        params["sort"] = sort
        params["descending"] = int(direction == "DESC")

        async with db.execute(_FINDINGS_SQL, params) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_finding(self, finding_id: str) -> dict | None:
        """Get a single finding by ID."""
        db = await self._connection()

        async with db.execute(
            "SELECT * FROM findings WHERE id = ?",
            (finding_id,),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_by_file(self, file_path: str) -> list[dict]:
        """Get all findings for a specific file."""
        return await self.get_findings(filters={"file": file_path})

    async def get_by_loop(self, loop_name: str) -> list[dict]:
        """Get all findings from a specific loop."""
        return await self.get_findings(filters={"loop": loop_name})

    async def get_by_category(self, category: str) -> list[dict]:
        """Get all findings of a specific category."""
        return await self.get_findings(filters={"category": category})

    async def update_status(self, finding_id: str, status: str) -> bool:
        """
        Update the status of a finding.

        Args:
            finding_id: Finding ID
            status: New status (open, acknowledged, fixed, false_positive)

        Returns:
            True if updated, False if not found
        """
        db = await self._connection()

        statement = _UPDATE_STATUS_SQL.get(status)
        if statement:
            await db.execute(statement, (status, _now_iso(), finding_id))
        else:
            await db.execute(_UPDATE_STATUS_ONLY_SQL, (status, finding_id))

        await db.commit()
        return db.total_changes > 0

    async def delete_finding(self, finding_id: str) -> bool:
        """Delete a finding."""
        db = await self._connection()

        await db.execute("DELETE FROM findings WHERE id = ?", (finding_id,))
        await db.commit()
        return db.total_changes > 0

    async def get_stats(self) -> dict:
        """
        Get statistics about findings.

        Returns:
            Dict with counts by loop, category, severity, status
        """
        db = await self._connection()

        stats: dict[str, Any] = {
            "total": 0,
            "by_loop": {},
            "by_category": {},
            "by_severity": {},
            "by_status": {},
        }

        # Total count
        async with db.execute("SELECT COUNT(*) as count FROM findings") as cursor:
            row = await cursor.fetchone()
            stats["total"] = row["count"]

        # By loop
        async with db.execute("SELECT loop, COUNT(*) as count FROM findings GROUP BY loop") as cursor:
            async for row in cursor:
                stats["by_loop"][row["loop"]] = row["count"]

        # By category
        async with db.execute("SELECT category, COUNT(*) as count FROM findings GROUP BY category") as cursor:
            async for row in cursor:
                stats["by_category"][row["category"]] = row["count"]

        # By severity
        async with db.execute("SELECT severity, COUNT(*) as count FROM findings GROUP BY severity") as cursor:
            async for row in cursor:
                stats["by_severity"][row["severity"]] = row["count"]

        # By status
        async with db.execute("SELECT status, COUNT(*) as count FROM findings GROUP BY status") as cursor:
            async for row in cursor:
                stats["by_status"][row["status"]] = row["count"]

        return stats

    async def add_scan_history(self, *args: Any, **kwargs: Any) -> int:
        """Record a scan in history.

        Takes the fields of ``ScanRecord`` (scan_type, loops_run, files_scanned,
        findings_count, duration_ms, started_at), positionally or by keyword.
        """
        record = ScanRecord(*args, **kwargs)
        db = await self._connection()

        cursor = await db.execute(
            """
            INSERT INTO scan_history
            (scan_type, loops_run, files_scanned, findings_count, duration_ms, started_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                record.scan_type,
                json.dumps(record.loops_run),
                record.files_scanned,
                record.findings_count,
                record.duration_ms,
                record.started_at.isoformat(),
            ),
        )
        await db.commit()
        return cursor.lastrowid

    async def add_loop_history(self, *args: Any, **kwargs: Any) -> int:
        """Record a loop run in history.

        Takes the fields of ``LoopRunRecord`` (loop_name, status, iterations,
        findings_count, duration_ms, error=None), positionally or by keyword.
        """
        record = LoopRunRecord(*args, **kwargs)
        db = await self._connection()

        cursor = await db.execute(
            """
            INSERT INTO loop_history
            (loop_name, status, iterations, findings_count, duration_ms, error)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                record.loop_name,
                record.status,
                record.iterations,
                record.findings_count,
                record.duration_ms,
                record.error,
            ),
        )
        await db.commit()
        return cursor.lastrowid

    async def get_recent_scans(self, limit: int = 10) -> list[dict]:
        """Get recent scan history."""
        db = await self._connection()

        async with db.execute(
            "SELECT * FROM scan_history ORDER BY completed_at DESC LIMIT ?",
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_loop_history(self, loop_name: str | None = None, limit: int = 10) -> list[dict]:
        """Get loop run history."""
        db = await self._connection()

        if loop_name:
            query = "SELECT * FROM loop_history WHERE loop_name = ? ORDER BY completed_at DESC LIMIT ?"
            params: tuple[Any, ...] = (loop_name, limit)
        else:
            query = "SELECT * FROM loop_history ORDER BY completed_at DESC LIMIT ?"
            params = (limit,)

        async with db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def clear_old_findings(self, days: int = 30) -> int:
        """
        Clear findings older than N days.

        Args:
            days: Age threshold in days

        Returns:
            Number of deleted findings
        """
        db = await self._connection()

        await db.execute(
            "DELETE FROM findings WHERE detected_at < datetime('now', ?)",
            (f"-{days} days",),
        )
        await db.commit()
        return db.total_changes

    async def vacuum(self):
        """Vacuum the database to reclaim space."""
        db = await self._connection()

        await db.execute("VACUUM")
