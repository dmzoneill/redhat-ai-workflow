"""
Slop Bot Daemon - Orchestrator-based Code Quality Monitor.

A systemd service with named parallel analysis loops that each focus on
one code smell at a time, iterating until done before moving to the next task.

Features:
- File watcher triggers analysis on code changes
- Max 3 concurrent analysis loops (configurable)
- SQLite database for findings
- D-Bus interface for control and status
- VSCode integration via D-Bus

Usage:
    # Run directly
    python -m services.slop --dbus

    # Via systemd
    systemctl --user start bot-slop

    # Check status
    python -m services.slop --status
"""

import asyncio
import json
import logging
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from services.base.daemon import BaseDaemon
from services.base.dbus import DaemonDBusBase
from services.base.sleep_wake import CALLBACK_ERRORS, SleepWakeAwareDaemon
from services.slop.orchestrator import SlopOrchestrator

logger = logging.getLogger(__name__)

# Failures a scan or a database probe can raise. They are reported and survived so one bad scan
# doesn't take the daemon down; programming errors outside this set are not swallowed.
ANALYSIS_ERRORS: tuple[type[Exception], ...] = (*CALLBACK_ERRORS, sqlite3.Error)


@dataclass
class _DaemonFlags:
    """The generic daemon flags, first in the constructor's positional order."""

    verbose: bool = False
    enable_dbus: bool = False


@dataclass
class SlopOptions(_DaemonFlags):
    """
    Every SlopDaemon constructor argument, in the constructor's positional order.

    The daemon flags come first, then the settings the daemon passes on to its orchestrator.
    """

    max_parallel: int = 3
    codebase_path: str | None = None
    db_path: str | None = None
    preferred_backend: str | None = None


@dataclass
class ScanState:
    """Progress of the analysis scans, plus the scan tasks that are still running."""

    in_progress: bool = False
    last_time: datetime | None = None
    count: int = 0
    # asyncio keeps only weak references to tasks, so a fire-and-forget scan must be referenced here.
    tasks: set = field(default_factory=set)

    def last_time_iso(self) -> str | None:
        """Return the last scan time as an ISO string, or None before the first scan."""
        return self.last_time.isoformat() if self.last_time else None


class SlopDaemon(SleepWakeAwareDaemon, DaemonDBusBase, BaseDaemon):
    """
    Orchestrator-based code quality daemon with named loops.

    Monitors code for quality issues using parallel analysis loops,
    each focused on one type of code smell.
    """

    name = "slop"
    description = "Slop Bot - Code Quality Monitor"

    # D-Bus configuration
    service_name = "com.aiworkflow.BotSlop"
    object_path = "/com/aiworkflow/BotSlop"
    interface_name = "com.aiworkflow.BotSlop"

    def __init__(self, *args: Any, **kwargs: Any):
        """
        Initialize the Slop Bot daemon.

        The arguments are those of SlopOptions, positionally or by keyword, in this order:
        verbose (enable verbose logging), enable_dbus (enable the D-Bus interface),
        max_parallel (maximum concurrent analysis loops), codebase_path (codebase to
        analyze), db_path (SQLite database) and preferred_backend (preferred LLM backend).
        Unknown, extra or duplicated arguments raise TypeError.
        """
        options = SlopOptions(*args, **kwargs)
        BaseDaemon.__init__(self, verbose=options.verbose, enable_dbus=options.enable_dbus)
        DaemonDBusBase.__init__(self)
        SleepWakeAwareDaemon.__init__(self)

        self._options = options
        self._options.codebase_path = self._options.codebase_path or str(Path.cwd())

        self._orchestrator: SlopOrchestrator | None = None
        self._scan = ScanState()

        # Register D-Bus handlers
        self.register_handler("scan_now", self._handle_scan_now)
        self.register_handler("scan_loops", self._handle_scan_loops)
        self.register_handler("stop_loop", self._handle_stop_loop)
        self.register_handler("stop_all", self._handle_stop_all)
        self.register_handler("get_loop_status", self._handle_get_loop_status)
        self.register_handler("get_findings", self._handle_get_findings)
        self.register_handler("get_findings_by_loop", self._handle_get_findings_by_loop)
        self.register_handler("acknowledge", self._handle_acknowledge)
        self.register_handler("mark_false_positive", self._handle_mark_false_positive)
        self.register_handler("mark_fixed", self._handle_mark_fixed)
        self.register_handler("get_stats", self._handle_get_stats)

    async def get_service_stats(self) -> dict:
        """Return service-specific statistics."""
        stats: dict = {
            "scan_in_progress": self._scan.in_progress,
            "scan_count": self._scan.count,
            "last_scan_time": self._scan.last_time_iso(),
            "max_parallel": self._options.max_parallel,
            "codebase_path": self._options.codebase_path,
        }

        if self._orchestrator:
            stats["orchestrator"] = self._orchestrator.get_status()
            db_stats = await self._orchestrator.get_stats()
            stats["findings"] = db_stats

        return stats

    async def get_service_status(self) -> dict:
        """Return detailed service status."""
        status: dict = {
            "scan_in_progress": self._scan.in_progress,
            "scan_count": self._scan.count,
            "last_scan_time": self._scan.last_time_iso(),
        }

        if self._orchestrator:
            status["loops"] = self._orchestrator.get_status()

        return status

    async def health_check(self) -> dict:
        """Perform a health check on the service."""
        self._last_health_check = time.time()

        checks = {
            "running": self.is_running,
            "orchestrator_initialized": self._orchestrator is not None,
        }

        # Check if we can access the database
        if self._orchestrator:
            try:
                await self._orchestrator.get_stats()
                checks["database_accessible"] = True
            except ANALYSIS_ERRORS:
                checks["database_accessible"] = False
        else:
            checks["database_accessible"] = False

        healthy = all(checks.values())

        return {
            "healthy": healthy,
            "checks": checks,
            "message": "Service is healthy" if healthy else "Service has issues",
            "timestamp": self._last_health_check,
        }

    async def on_system_wake(self):
        """
        Called when system wakes from sleep.

        Triggers a fresh analysis scan to catch any changes made while asleep.
        """
        logger.info("System wake detected - triggering analysis scan")
        if self._orchestrator and not self._scan.in_progress:
            self._spawn_analysis()

    async def run_daemon(self):
        """Main daemon loop - stays alive and responds to D-Bus scan requests."""
        self.start_time = time.time()
        self.is_running = True

        logger.info("Starting Slop Bot daemon (max_parallel=%s)", self._options.max_parallel)
        logger.info("Codebase path: %s", self._options.codebase_path)

        # Initialize orchestrator
        self._orchestrator = SlopOrchestrator(
            max_parallel=self._options.max_parallel,
            db_path=self._options.db_path,
            preferred_backend=self._options.preferred_backend,
            codebase_path=self._options.codebase_path,
        )
        await self._orchestrator.initialize()

        # Start D-Bus if enabled (for status queries and scan_now)
        if self.enable_dbus:
            await self.start_dbus()
            logger.info("D-Bus interface started - waiting for scan_now requests")

        # Run initial analysis on startup
        logger.info("Running initial analysis...")
        await self._run_analysis()

        # Stay alive and wait for D-Bus requests (scan_now, etc.)
        # The daemon responds to:
        # - scan_now: Trigger a new scan
        # - scan_loops: Run specific loops
        # - get_findings: Query findings
        # - acknowledge/mark_fixed/mark_false_positive: Update status
        logger.info("Daemon ready - waiting for D-Bus commands")
        while not self._shutdown_event.is_set():
            # Wait for shutdown signal, checking every 60 seconds
            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=60.0)
            except TimeoutError:
                # Just a heartbeat - daemon is still alive
                logger.debug("Daemon alive - %s scans completed", self._scan.count)
                continue

        # Cleanup on shutdown
        logger.info("Shutdown requested, cleaning up...")
        if self._orchestrator:
            await self._orchestrator.stop_all()
            # Close the database connection to prevent file descriptor leak
            if self._orchestrator.database:
                await self._orchestrator.database.close()

        self.is_running = False
        logger.info("Slop Bot daemon stopped")

    def _spawn_analysis(self) -> asyncio.Task:
        """Start a scan in the background and keep a reference so it can't be garbage collected mid-run."""
        task = asyncio.create_task(self._run_analysis())
        self._scan.tasks.add(task)
        task.add_done_callback(self._scan.tasks.discard)
        return task

    async def _run_analysis(self):
        """Run full analysis with all loops."""
        if self._scan.in_progress:
            logger.warning("Scan already in progress, skipping")
            return

        self._scan.in_progress = True
        self._scan.last_time = datetime.now(tz=timezone.utc)
        self._scan.count += 1

        logger.info("Starting analysis #%s", self._scan.count)
        self.emit_status_changed("scanning")

        try:
            results = await self._orchestrator.run_all(parallel=True)

            total_findings = sum(r.findings_count for r in results.values())
            logger.info("Analysis complete: %s findings", total_findings)

            self.emit_event(
                "scan_complete",
                json.dumps(
                    {
                        "scan_count": self._scan.count,
                        "total_findings": total_findings,
                        "loops_run": list(results.keys()),
                    }
                ),
            )

        except ANALYSIS_ERRORS as e:
            logger.exception("Analysis error")
            self.emit_event("scan_error", json.dumps({"error": str(e)}))

        finally:
            self._scan.in_progress = False
            self.emit_status_changed("idle")

    # ==================== D-Bus Handlers ====================

    async def _handle_scan_now(self) -> dict:
        """Trigger immediate full scan of all loops."""
        if self._scan.in_progress:
            return {
                "status": "already_running",
                "loop_status": (self._orchestrator.get_status() if self._orchestrator else {}),
            }

        self._spawn_analysis()
        return {
            "status": "started",
            "loop_status": (self._orchestrator.get_status() if self._orchestrator else {}),
        }

    async def _handle_scan_loops(self, loops: list | None = None) -> dict:
        """Run specific loops by name."""
        if not loops:
            return {"error": "No loops specified"}

        if not self._orchestrator:
            return {"error": "Orchestrator not initialized"}

        results = await self._orchestrator.run_specific(loops)
        return {
            "status": "completed",
            "results": {name: result.to_dict() for name, result in results.items()},
        }

    async def _handle_stop_loop(self, loop_name: str | None = None) -> dict:
        """Stop a specific loop."""
        if not loop_name:
            return {"error": "No loop name specified"}

        if not self._orchestrator:
            return {"error": "Orchestrator not initialized"}

        success = await self._orchestrator.stop_loop(loop_name)
        return {"success": success, "loop": loop_name}

    async def _handle_stop_all(self) -> dict:
        """Stop all running loops."""
        if not self._orchestrator:
            return {"error": "Orchestrator not initialized"}

        await self._orchestrator.stop_all()
        return {"success": True}

    async def _handle_get_loop_status(self) -> dict:
        """Get status of all named loops."""
        if not self._orchestrator:
            return {"error": "Orchestrator not initialized"}

        # Get orchestrator status and merge with daemon-level stats
        status = self._orchestrator.get_status()
        status["scan_in_progress"] = self._scan.in_progress
        status["scan_count"] = self._scan.count
        status["last_scan_time"] = self._scan.last_time_iso()
        return status

    async def _handle_get_findings(
        self,
        loop: str | None = None,
        severity: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> dict:
        """Get findings with optional filters."""
        if not self._orchestrator:
            return {"error": "Orchestrator not initialized"}

        findings = await self._orchestrator.get_findings(
            loop_name=loop,
            severity=severity,
            status=status,
            limit=limit,
        )
        return {"findings": findings, "count": len(findings)}

    async def _handle_get_findings_by_loop(self, loop_name: str | None = None) -> dict:
        """Get all findings from a specific loop."""
        if not loop_name:
            return {"error": "No loop name specified"}

        return await self._handle_get_findings(loop=loop_name)

    async def _handle_acknowledge(self, finding_id: str | None = None) -> dict:
        """Mark a finding as acknowledged."""
        if not finding_id:
            return {"error": "No finding ID specified"}

        if not self._orchestrator:
            return {"error": "Orchestrator not initialized"}

        success = await self._orchestrator.acknowledge_finding(finding_id)
        return {"success": success, "finding_id": finding_id}

    async def _handle_mark_false_positive(self, finding_id: str | None = None) -> dict:
        """Mark a finding as false positive."""
        if not finding_id:
            return {"error": "No finding ID specified"}

        if not self._orchestrator:
            return {"error": "Orchestrator not initialized"}

        success = await self._orchestrator.mark_false_positive(finding_id)
        return {"success": success, "finding_id": finding_id}

    async def _handle_mark_fixed(self, finding_id: str | None = None) -> dict:
        """Mark a finding as fixed."""
        if not finding_id:
            return {"error": "No finding ID specified"}

        if not self._orchestrator:
            return {"error": "Orchestrator not initialized"}

        success = await self._orchestrator.mark_fixed(finding_id)
        return {"success": success, "finding_id": finding_id}

    async def _handle_get_stats(self) -> dict:
        """Get statistics from database."""
        if not self._orchestrator:
            return {"error": "Orchestrator not initialized"}

        return await self._orchestrator.get_stats()

    @classmethod
    def create_argument_parser(cls):
        """Create argument parser with slop-specific options."""
        parser = super().create_argument_parser()

        parser.add_argument(
            "--max-parallel",
            type=int,
            default=3,
            help="Maximum concurrent analysis loops (default: 3)",
        )
        parser.add_argument(
            "--codebase",
            type=str,
            default=None,
            help="Path to codebase to analyze (default: current directory)",
        )
        parser.add_argument(
            "--db-path",
            type=str,
            default=None,
            help="Path to SQLite database",
        )
        parser.add_argument(
            "--backend",
            type=str,
            default=None,
            choices=["claude", "gemini", "codex", "opencode"],
            help="Preferred LLM backend",
        )

        return parser

    @classmethod
    def main(cls, args=None):
        """Main entry point with custom argument handling."""
        parser = cls.create_argument_parser()
        parsed = parser.parse_args(args)

        # Handle --status
        if parsed.status:
            sys.exit(cls.handle_status())

        # Handle --stop
        if parsed.stop:
            sys.exit(cls.handle_stop())

        # Configure logging
        cls.configure_logging(verbose=parsed.verbose)

        # Create and run daemon with custom options
        daemon = cls(
            verbose=parsed.verbose,
            enable_dbus=parsed.enable_dbus,
            max_parallel=parsed.max_parallel,
            codebase_path=parsed.codebase,
            db_path=parsed.db_path,
            preferred_backend=parsed.backend,
        )
        daemon.run()


if __name__ == "__main__":
    SlopDaemon.main()
