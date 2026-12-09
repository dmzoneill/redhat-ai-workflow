"""Failure classification shared by the scheduler's job runner.

The auth and network markers come from the canonical lists in server.error_patterns so they are defined once.
The scheduler has always used a slightly different set than the canonical lists (it also matches a bare
"credentials" and "httpsconnectionpool", but not the newer login/token wording), and that set decides whether a
failed job is retried, so it is derived here rather than switched to the full lists.
"""

from server.error_patterns import AUTH_PATTERNS, NETWORK_PATTERNS

# The first eight canonical auth patterns (unauthorized ... permission denied), plus the bare "credentials"
_AUTH_CORE_COUNT = 8
AUTH_MARKERS: tuple[str, ...] = (*AUTH_PATTERNS[:_AUTH_CORE_COUNT], "credentials")
NETWORK_MARKERS: tuple[str, ...] = (*NETWORK_PATTERNS, "httpsconnectionpool")
TIMEOUT_MARKERS: tuple[str, ...] = ("timed out", "deadline exceeded", "context deadline")


def marker_hit(text: str, markers: tuple[str, ...]) -> bool:
    """Return True if any marker occurs in the (already lower-cased) text."""
    return any(marker in text for marker in markers)


def classify_failure(error_text: str) -> str:
    """Classify error text as "auth", "network", "timeout" or "unknown"."""
    if not error_text:
        return "unknown"
    lowered = error_text.lower()
    if marker_hit(lowered, AUTH_MARKERS):
        return "auth"
    if marker_hit(lowered, NETWORK_MARKERS):
        return "network"
    if marker_hit(lowered, TIMEOUT_MARKERS):
        return "timeout"
    return "unknown"
