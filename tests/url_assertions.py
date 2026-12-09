"""URL assertions that parse with urllib instead of matching a host substring.

CodeQL py/incomplete-url-substring-sanitization flags ``"host" in url`` because
the host can appear in the path, query, or a lookalike domain. These helpers
parse the URL and require the scheme, hostname, and full string to match.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

# Trailing punctuation is not part of the URL token. ``]`` and ``)`` stop at
# markup such as Jira ``[text|url]`` and Markdown ``[text](url)``.
_URL_TOKEN = re.compile(r"https?://[^\s<>\"'|)\]]+")


def assert_url(actual: str, expected: str) -> None:
    """Assert ``actual`` parses to ``expected`` and the two strings are equal."""
    got = urlparse(actual)
    want = urlparse(expected)
    assert want.hostname, f"expected URL has no hostname: {expected!r}"
    assert got.scheme == want.scheme
    assert got.hostname == want.hostname
    assert got.path == want.path
    assert actual == expected


def assert_url_list(actual: list[str], expected: list[str]) -> None:
    """Assert two URL lists match item for item, including parsed hosts."""
    assert len(actual) == len(expected)
    for got, want in zip(actual, expected):
        assert_url(got, want)


def assert_text_contains_url(text: str, expected: str) -> None:
    """Assert ``text`` contains ``expected`` as a whole URL, then parse it.

    The match is on an extracted URL token, not a substring of ``text``, so a
    longer URL that merely contains ``expected`` does not pass.
    """
    for match in _URL_TOKEN.finditer(text):
        candidate = match.group(0).rstrip(".,;")
        if candidate == expected:
            assert_url(candidate, expected)
            return
    raise AssertionError(f"{expected!r} was not found as a whole URL in {text!r}")
