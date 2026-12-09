"""
AI Model Router - Unified LLM Backend Interface.

Routes AI analysis requests to available LLM backends via CLI wrappers.
NO FALLBACKS - requires a capable LLM for all operations.

Supported backends:
- Claude CLI (claude): Anthropic Claude via CLI
- Gemini CLI (gemini): Google Gemini via Vertex AI
- Codex (codex): OpenAI Codex CLI
- OpenCode (opencode): OpenCode CLI

Usage:
    from services.base.ai_router import AIModelRouter, LLMUnavailableError

    router = AIModelRouter()

    # Check availability
    available = await router.check_availability()
    print(f"Available backends: {available}")

    # Analyze code
    try:
        result = await router.analyze(prompt, task="memory_leaks")
    except LLMUnavailableError:
        print("No LLM backend available!")
"""

import asyncio
import json
import logging
import os
import shutil
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, ClassVar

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


# Failures a backend call or its response can raise. They are turned into a failed LLMResponse so one bad
# backend doesn't stop the caller; programming errors outside this set are not swallowed.
ANALYSIS_ERRORS = RUNTIME_ERRORS


class LLMUnavailableError(Exception):
    """Raised when no LLM backend is available."""


class LLMAnalysisError(Exception):
    """Raised when LLM analysis fails."""


@dataclass
class _LLMResponseCore:
    """The text, findings and origin of an LLM response (first fields of LLMResponse)."""

    text: str
    findings: list = field(default_factory=list)
    done: bool = False
    backend: str = ""


@dataclass
class LLMResponse(_LLMResponseCore):
    """Response from an LLM analysis."""

    latency_ms: int = 0
    success: bool = True
    error: str | None = None
    timestamp: datetime = field(default_factory=utcnow)

    def to_dict(self) -> dict:
        """Convert to dictionary."""
        return {
            "text": self.text,
            "findings": self.findings,
            "done": self.done,
            "backend": self.backend,
            "latency_ms": self.latency_ms,
            "success": self.success,
            "error": self.error,
            "timestamp": self.timestamp.isoformat(),
        }


PROMPT_SUFFIX = """

IMPORTANT: Return your response as valid JSON with this structure:
{
    "findings": [
        {
            "file": "path/to/file.py",
            "line": 123,
            "category": "unused_imports|dead_code|bare_except|security|...",
            "description": "Description of the issue",
            "severity": "critical|high|medium|low",
            "suggestion": "Actionable fix (e.g., 'Remove import on line 42')"
        }
    ],
    "done": true  // Set to true when you've found all issues or confirmed none exist
}

Category guidelines:
- unused_imports: Import statements that are never used
- unused_variables: Variables assigned but never read
- dead_code: Functions/classes never called, unreachable code
- bare_except: Using 'except:' without specifying exception type
- empty_except: Exception handlers that do nothing (pass)
- security: Hardcoded secrets, injection vulnerabilities
- race_conditions: Concurrent access without synchronization
- memory_leaks: Unbounded caches, unclosed resources

If no issues found, return: {"findings": [], "done": true}
"""


class AIModelRouter(AvailabilityChecker):
    """
    Route AI requests to LLM backends.

    NO FALLBACKS - raises LLMUnavailableError if no backend works.
    This ensures quality analysis from capable models only.
    """

    # Backend configurations - CLI commands and arguments
    BACKENDS: ClassVar[dict[str, dict[str, Any]]] = {
        "claude": {
            "cmd": ["claude", "--print", "--dangerously-skip-permissions"],
            "check_cmd": ["claude", "--version"],
            "timeout": 120,
            "description": "Anthropic Claude via CLI",
        },
        "gemini": {
            "cmd": ["gemini", "--model", "gemini-2.5-pro", "--output-format", "text"],
            "check_cmd": ["gemini", "--version"],
            "timeout": 60,
            "description": "Google Gemini via Vertex AI",
        },
        "codex": {
            "cmd": ["codex", "--quiet", "--approval-mode", "full-auto"],
            "check_cmd": ["codex", "--version"],
            "timeout": 120,
            "description": "OpenAI Codex CLI",
        },
        "opencode": {
            "cmd": ["opencode", "--non-interactive"],
            "check_cmd": ["opencode", "--version"],
            "timeout": 120,
            "description": "OpenCode CLI",
        },
    }

    # Priority order for backend selection
    PRIORITY: ClassVar[list[str]] = ["claude", "gemini", "codex", "opencode"]

    def __init__(self, preferred_backend: str | None = None):
        """
        Initialize the AI router.

        Args:
            preferred_backend: Preferred backend name (will try this first)
        """
        super().__init__()
        self.preferred_backend = preferred_backend

    def names_to_check(self) -> list[str]:
        """Return the names of the backends whose availability is checked."""
        return list(self.BACKENDS)

    async def check_one(self, name: str) -> tuple[str, bool]:
        """Check whether one backend's CLI exists and answers its version check."""
        check_cmd = self.BACKENDS[name]["check_cmd"]

        # First check if command exists
        if not shutil.which(check_cmd[0]):
            logger.debug("%s: command not found", name)
            return name, False

        return await probe_command(name, check_cmd, timeout=10)

    async def get_best_backend(self) -> str:
        """
        Get the best available backend.

        Returns:
            Name of the best available backend

        Raises:
            LLMUnavailableError: If no backend is available
        """
        availability = await self.check_availability()

        # Try preferred backend first
        if self.preferred_backend and availability.get(self.preferred_backend):
            return self.preferred_backend

        # Try backends in priority order
        for name in self.PRIORITY:
            if availability.get(name):
                return name

        # No backend available
        raise LLMUnavailableError("No LLM backend available. Install one of: claude, gemini, codex, opencode")

    async def analyze(
        self,
        prompt: str,
        task: str = "analysis",
        backend: str | None = None,
        timeout: int | None = None,
    ) -> LLMResponse:
        """
        Analyze using an LLM backend.

        Args:
            prompt: The analysis prompt to send
            task: Task identifier for logging
            backend: Specific backend to use (or auto-select)
            timeout: Override default timeout

        Returns:
            LLMResponse with analysis results

        Raises:
            LLMUnavailableError: If no backend is available
            LLMAnalysisError: If analysis fails
        """
        # Select backend
        if backend:
            availability = await self.check_availability()
            if not availability.get(backend):
                raise LLMUnavailableError(f"Requested backend '{backend}' is not available")
            selected_backend = backend
        else:
            selected_backend = await self.get_best_backend()

        config = self.BACKENDS[selected_backend]
        cmd_timeout = timeout or config["timeout"]

        logger.info("Running %s analysis with %s", task, selected_backend)
        start_time = time.monotonic()

        try:
            return await self._run_backend(
                selected_backend, config["cmd"], prompt + PROMPT_SUFFIX, cmd_timeout, start_time
            )
        except ANALYSIS_ERRORS as e:
            logger.exception("%s analysis error", selected_backend)
            return self._failure(selected_backend, start_time, str(e))

    @staticmethod
    def _failure(backend: str, start_time: float, error: str) -> LLMResponse:
        """Build a failed response carrying the time elapsed since ``start_time``."""
        latency_ms = int((time.monotonic() - start_time) * 1000)
        return LLMResponse(text="", backend=backend, latency_ms=latency_ms, success=False, error=error)

    async def _run_backend(
        self, backend: str, cmd: list[str], full_prompt: str, cmd_timeout: float, start_time: float
    ) -> LLMResponse:
        """Run the backend CLI with the prompt on stdin and turn its output into a response."""
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ},
        )

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(full_prompt.encode()),
                timeout=cmd_timeout,
            )
        except asyncio.TimeoutError:
            # Kill the subprocess on timeout to prevent zombie processes
            proc.kill()
            await proc.wait()
            logger.error("%s analysis timed out after %ss", backend, cmd_timeout)
            return self._failure(backend, start_time, f"Timeout after {cmd_timeout}s")

        latency_ms = int((time.monotonic() - start_time) * 1000)

        if proc.returncode != 0:
            error_msg = stderr.decode().strip() if stderr else "Unknown error"
            logger.error("%s analysis failed: %s", backend, error_msg)
            return self._failure(backend, start_time, error_msg)

        # Parse response
        response_text = stdout.decode().strip()
        logger.debug("%s response (%sms): %s...", backend, latency_ms, response_text[:200])

        findings, done = self._parse_findings(backend, response_text)
        return LLMResponse(
            text=response_text,
            findings=findings,
            done=done,
            backend=backend,
            latency_ms=latency_ms,
            success=True,
        )

    @staticmethod
    def _parse_findings(backend: str, response_text: str) -> tuple[list, bool]:
        """Extract ``findings`` and ``done`` from a JSON reply (possibly inside a markdown code block)."""
        try:
            json_text = response_text
            if "```json" in json_text:
                json_text = json_text.split("```json")[1].split("```")[0]
            elif "```" in json_text:
                json_text = json_text.split("```")[1].split("```")[0]

            data = json.loads(json_text.strip())
            return data.get("findings", []), data.get("done", False)

        except json.JSONDecodeError:
            # Response wasn't JSON, treat as raw text
            logger.warning("Could not parse JSON from %s response", backend)
            return [], False

    async def analyze_with_retry(
        self,
        prompt: str,
        task: str = "analysis",
        max_retries: int = 2,
        timeout: int | None = None,
    ) -> LLMResponse:
        """
        Analyze with automatic retry on different backends.

        Tries each available backend in priority order until one succeeds.

        Args:
            prompt: The analysis prompt
            task: Task identifier
            max_retries: Maximum retry attempts
            timeout: Override timeout

        Returns:
            LLMResponse from first successful backend

        Raises:
            LLMUnavailableError: If no backend is available
            LLMAnalysisError: If all backends fail
        """
        availability = await self.check_availability()
        available_backends = [b for b in self.PRIORITY if availability.get(b)]

        if not available_backends:
            raise LLMUnavailableError("No LLM backend available")

        errors = []
        for backend in available_backends[:max_retries]:
            response = await self.analyze(prompt, task, backend=backend, timeout=timeout)
            if response.success:
                return response
            errors.append(f"{backend}: {response.error}")

        raise LLMAnalysisError(f"All backends failed: {'; '.join(errors)}")


# Global router instance, created on first use
_ROUTERS: dict[str, AIModelRouter] = {}


def get_ai_router(preferred_backend: str | None = None) -> AIModelRouter:
    """
    Get or create the global AI router instance.

    Args:
        preferred_backend: Preferred backend name

    Returns:
        AIModelRouter instance
    """
    if "global" not in _ROUTERS:
        _ROUTERS["global"] = AIModelRouter(preferred_backend=preferred_backend)
    return _ROUTERS["global"]
