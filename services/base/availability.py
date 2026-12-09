"""
Shared helpers for components that probe external command-line programs.

Used by the AI router (LLM CLIs) and the slop external tools (analysis tools): a subprocess probe,
a cached availability check, a UTC clock and the error set a probe or its caller may raise.
"""

import asyncio
import logging
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# Failures that running a program or reading its output can raise. Callers log them and carry on, so one
# bad program doesn't stop the others; programming errors outside this set are not swallowed.
RUNTIME_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    RuntimeError,
    ValueError,
    LookupError,
    TypeError,
    AttributeError,
)

CACHE_TTL_SECONDS = 300  # 5 minutes


def utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(tz=timezone.utc)


async def probe_command(name: str, command: Sequence[str], timeout: float) -> tuple[str, bool]:
    """
    Run a version-check command and report whether it succeeded.

    Args:
        name: Name used in the result and in log messages
        command: The command line to run
        timeout: Seconds to wait for it to finish

    Returns:
        (name, True) if the command exited with status 0, else (name, False)
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=timeout)

        available = proc.returncode == 0
        if available:
            logger.debug("%s: available", name)
        else:
            logger.debug("%s: check failed (exit code %s)", name, proc.returncode)
        return name, available

    except asyncio.TimeoutError:
        logger.debug("%s: check timed out", name)
        return name, False
    except RUNTIME_ERRORS as e:
        logger.debug("%s: check error - %s", name, e)
        return name, False


class AvailabilityChecker:
    """
    Base for classes that cache which named programs are available.

    Subclasses say what to check (names_to_check) and how to check one name (check_one);
    check_availability runs the checks in parallel and caches the result.
    """

    def __init__(self) -> None:
        """Start with an empty availability cache."""
        self._availability_cache: dict[str, bool] = {}
        self._cache_time: datetime | None = None
        self._cache_ttl_seconds = CACHE_TTL_SECONDS

    def names_to_check(self) -> Iterable[str]:
        """Return the names of everything whose availability is checked."""
        raise NotImplementedError

    async def check_one(self, name: str) -> tuple[str, bool]:
        """Check one name and return (name, available)."""
        raise NotImplementedError

    async def check_availability(self, force_refresh: bool = False) -> dict[str, bool]:
        """
        Check which programs are available, using a cache that expires after a few minutes.

        Args:
            force_refresh: Force refresh of cached availability

        Returns:
            Dict mapping name to availability status
        """
        # Check cache
        if not force_refresh and self._cache_time:
            age = (utcnow() - self._cache_time).total_seconds()
            if age < self._cache_ttl_seconds:
                return self._availability_cache.copy()

        # Run the checks in parallel
        check_results = await asyncio.gather(*(self.check_one(name) for name in self.names_to_check()))
        results = dict(check_results)

        # Update cache
        self._availability_cache = results
        self._cache_time = utcnow()

        return results
