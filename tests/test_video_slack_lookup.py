"""Tests for the video daemon's Slack attendee resolver (services/video/slack_lookup.py)."""

from unittest.mock import AsyncMock, MagicMock, patch

from tests.video_support import private, set_private, slack_lookup

SlackAttendeeResolver = slack_lookup.SlackAttendeeResolver


def _client(users=None, success=True):
    client = MagicMock()
    client.lookup_user_by_name = AsyncMock(return_value={"success": success, "users": users or []})
    return client


def _resolver_with(client, max_cache_size=200):
    resolver = SlackAttendeeResolver(max_cache_size=max_cache_size)
    set_private(resolver, "_client", client)
    return resolver


async def test_resolve_returns_the_best_slack_match():
    """Resolve returns the best slack match."""
    user = {"user_id": "U1", "photo_path": "/p.png", "match_score": 0.9, "display_name": "jd", "real_name": "J Doe"}
    resolver = _resolver_with(_client([user]))

    result = await resolver.resolve("Jane Doe")

    assert result == {
        "slack_id": "U1",
        "photo_path": "/p.png",
        "match_score": 0.9,
        "display_name": "jd",
        "real_name": "J Doe",
    }
    private(resolver, "_client").lookup_user_by_name.assert_awaited_once_with("Jane Doe", threshold=0.7)


async def test_resolve_caches_results_including_misses():
    """Resolve caches results including misses."""
    client = _client([])
    resolver = _resolver_with(client)

    first = await resolver.resolve("Nobody")
    second = await resolver.resolve("Nobody")

    assert first == second == {"slack_id": "", "photo_path": "", "match_score": 0}
    assert client.lookup_user_by_name.await_count == 1


async def test_resolve_evicts_the_oldest_entry_when_the_cache_is_full():
    """Resolve evicts the oldest entry when the cache is full."""
    resolver = _resolver_with(_client([]), max_cache_size=2)

    for name in ("a", "b", "c"):
        await resolver.resolve(name)

    assert list(private(resolver, "_cache")) == ["b", "c"]


async def test_resolve_without_a_slack_client_returns_an_empty_match_and_does_not_cache():
    """Resolve without a slack client returns an empty match and does not cache."""
    resolver = SlackAttendeeResolver()
    with patch.object(slack_lookup, "SlackAgentClient", side_effect=OSError("no bus")):
        result = await resolver.resolve("Jane")

    assert result["slack_id"] == ""
    assert not private(resolver, "_cache")


async def test_resolve_survives_a_failing_lookup():
    """Resolve survives a failing lookup."""
    client = MagicMock()
    client.lookup_user_by_name = AsyncMock(side_effect=RuntimeError("boom"))
    resolver = _resolver_with(client)

    assert (await resolver.resolve("Jane"))["slack_id"] == ""
    assert not private(resolver, "_cache")


async def test_get_client_connects_once_and_reuses_the_client():
    """Get client connects once and reuses the client."""
    fake = MagicMock()
    fake.connect = AsyncMock()
    resolver = SlackAttendeeResolver()
    with patch.object(slack_lookup, "SlackAgentClient", return_value=fake) as factory:
        first = await private(resolver, "_get_client")()
        second = await private(resolver, "_get_client")()

    assert first is second is fake
    factory.assert_called_once_with()
    fake.connect.assert_awaited_once()


async def test_enrich_merges_slack_data_and_keeps_unnamed_attendees():
    """Enrich merges slack data and keeps unnamed attendees."""
    user = {"user_id": "U1", "photo_path": "/p.png", "display_name": "jd"}
    resolver = _resolver_with(_client([user]))

    enriched = await resolver.enrich([{"name": "Jane"}, {"role": "guest"}, {"name": ""}])

    assert enriched == [
        {"name": "Jane", "slack_id": "U1", "photo_path": "/p.png", "slack_display_name": "jd"},
        {"role": "guest"},
        {"name": ""},
    ]


async def test_enrich_leaves_unmatched_attendees_unchanged():
    """Enrich leaves unmatched attendees unchanged."""
    resolver = _resolver_with(_client([]))

    assert await resolver.enrich([{"name": "Unknown"}]) == [{"name": "Unknown"}]
