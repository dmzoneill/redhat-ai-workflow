"""Tests for the Slack background cache sync (tool_modules/aa_slack/src/background_sync.py)."""

import asyncio
import sqlite3
from types import SimpleNamespace

import httpx
import pytest

from tool_modules.aa_slack.src import background_sync as bs
from tool_modules.aa_slack.src.background_sync import (
    BackgroundSync,
    SyncConfig,
    SyncStats,
    get_background_sync,
    set_background_sync,
)
from tool_modules.common.errors import COMMON_ERRORS


def _private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


def _set_private(obj, name, value):
    """Set an attribute by name (tests only)."""
    setattr(obj, name, value)


class FakeSlack:
    """Slack session stand-in with scripted answers."""

    def __init__(self):
        self.sections = {"ok": True}
        self.channel_ids = []
        self.channel_info = {}
        self.members = {"success": True, "users": []}
        self.members_error = None
        self.fail = None
        self.member_calls = []

    async def get_channel_sections(self):
        """Return the scripted sections response, or fail."""
        if self.fail:
            raise self.fail
        return self.sections

    def get_channel_sections_summary(self, _result):
        """Return the scripted channel IDs."""
        return {"all_channel_ids": self.channel_ids}

    async def get_channel_info(self, channel_id):
        """Return scripted channel info."""
        return self.channel_info.get(channel_id)

    async def list_channel_members_and_cache(self, channel_id, count):
        """Record the call and return the scripted members response."""
        self.member_calls.append((channel_id, count))
        if self.members_error is not None:
            raise self.members_error
        return self.members


class FakeDb:
    """State database stand-in recording what is cached."""

    def __init__(self):
        self.cached_channels = {}
        self.users = []
        self.channels = []
        self.all_users = {}

    async def get_cached_channel(self, channel_id):
        """Return a cached channel with a name, or None."""
        name = self.cached_channels.get(channel_id)
        return SimpleNamespace(name=name) if name else None

    async def cache_users_bulk(self, users):
        """Record the cached users."""
        self.users.extend(users)

    async def cache_channel(self, channel):
        """Record the cached channel."""
        self.channels.append(channel)

    async def get_all_cached_users(self):
        """Return the scripted user map."""
        return self.all_users


@pytest.fixture(name="sync")
def sync_fixture(tmp_path, monkeypatch):
    """A BackgroundSync with fakes, no delays and a temporary photo cache."""
    monkeypatch.setattr(bs, "PHOTO_CACHE_DIR", tmp_path / "photos")
    config = SyncConfig(min_delay_seconds=0, max_delay_seconds=0, rate_limit_backoff_seconds=0, delay_start_seconds=0)
    return BackgroundSync(FakeSlack(), FakeDb(), config)


def test_stats_to_dict_groups_counters_and_progress():
    """to_dict keeps the grouped layout and the synced/discovered progress strings."""
    stats = SyncStats()
    assert stats.to_dict()["channels"]["progress"] == "0/0"
    assert stats.to_dict()["uptime_seconds"] == 0
    stats.channels.discovered = 4
    stats.channels.synced = 1
    stats.users.discovered = 2
    stats.users.synced = 2
    stats.photos.cached = 3
    stats.activity.requests_made = 7
    stats.activity.operation = "syncing"
    stats.activity.last_error = "boom"
    stats.activity.error_count = 1
    stats.is_running = True
    stats.started_at = 1.0
    data = stats.to_dict()
    assert data["channels"] == {"discovered": 4, "synced": 1, "failed": 0, "progress": "1/4"}
    assert data["users"]["progress"] == "2/2"
    assert data["photos"] == {"downloaded": 0, "cached": 3, "failed": 0}
    assert data["rate_limiting"] == {"requests_made": 7, "rate_limit_hits": 0, "last_request_time": 0.0}
    assert data["current"] == {"operation": "syncing", "channel": ""}
    assert data["errors"] == {"last_error": "boom", "error_count": 1}
    assert data["is_running"] is True
    assert data["uptime_seconds"] > 0


def test_config_defaults_order_and_dict():
    """Config fields keep their order and defaults, and to_dict keeps its groups."""
    config = SyncConfig(2.0, 4.0, 5)
    assert (config.min_delay_seconds, config.max_delay_seconds, config.max_retries) == (2.0, 4.0, 5)
    data = SyncConfig().to_dict()
    assert data["rate_limiting"] == {"min_delay_seconds": 1.0, "max_delay_seconds": 3.0}
    assert data["retry"] == {"max_retries": 3, "retry_delay_seconds": 5.0, "rate_limit_backoff_seconds": 60.0}
    assert data["intervals"] == {"full_sync_hours": 24.0, "incremental_sync_minutes": 30.0}
    assert data["photos"] == {"size": 512, "enabled": True}
    assert data["channels"] == {"skip_archived": True, "skip_dm_channels": True, "max_members_per_channel": 200}
    assert data["startup"] == {"delay_start_seconds": 30.0}


async def test_discover_channels_names_come_from_the_cache(sync):
    """Channel IDs from the sidebar are paired with any cached names."""
    sync.slack_client.channel_ids = ["C1", "C2"]
    sync.state_db.cached_channels = {"C1": "general"}
    assert await _private(sync, "_discover_channels")() == [("C1", "general"), ("C2", "")]
    assert sync.stats.activity.requests_made == 1


async def test_discover_channels_reports_api_errors_and_failures(sync):
    """An API error gives no channels; an exception is recorded in the stats."""
    sync.slack_client.sections = {"ok": False, "error": "nope"}
    assert await _private(sync, "_discover_channels")() == []
    sync.slack_client.fail = OSError("down")
    assert await _private(sync, "_discover_channels")() == []
    assert sync.stats.activity.last_error == "Channel discovery: down"


async def test_sync_channel_members_resolves_name_and_caches_users_once(sync):
    """Unknown names are looked up, new users are cached once, and the channel record is stored."""
    sync.slack_client.channel_info = {"C1": {"name": "dev", "purpose": {"value": "build"}, "topic": {"value": "t"}}}
    sync.slack_client.members = {
        "success": True,
        "users": [
            {"user_id": "U1", "user_name": "a", "avatar_url": "http://x/a.jpg"},
            {"user_id": ""},
            {"user_id": "U2"},
        ],
    }
    await _private(sync, "_sync_channel_members")("C1", "")
    assert [u.user_id for u in sync.state_db.users] == ["U1", "U2"]
    assert sync.state_db.users[0].avatar_url == "http://x/a.jpg"
    channel = sync.state_db.channels[0]
    assert (channel.channel_id, channel.name, channel.purpose, channel.topic, channel.num_members) == (
        "C1",
        "dev",
        "build",
        "t",
        3,
    )
    assert sync.slack_client.member_calls == [("C1", 200)]
    assert (sync.stats.users.discovered, sync.stats.users.synced, sync.stats.activity.requests_made) == (3, 2, 2)
    await _private(sync, "_sync_channel_members")("C1", "dev")
    assert len(sync.state_db.users) == 2


async def test_sync_channel_members_keeps_going_without_channel_info(sync):
    """A failing name lookup is ignored and the ID is used as the name."""
    sync.slack_client.get_channel_info = None  # calling it raises TypeError
    await _private(sync, "_sync_channel_members")("C9", "")
    assert sync.state_db.channels[0].name == "C9"


async def test_sync_channel_members_raises_and_backs_off_on_errors(sync):
    """API errors raise ValueError; rate limiting is counted first."""
    sync.slack_client.members = {"success": False, "error": "rate_limited"}
    with pytest.raises(ValueError, match="rate_limited"):
        await _private(sync, "_sync_channel_members")("C1", "dev")
    assert sync.stats.activity.rate_limit_hits == 1
    sync.slack_client.members = {"success": False}
    with pytest.raises(ValueError, match="Unknown error"):
        await _private(sync, "_sync_channel_members")("C1", "dev")
    assert sync.stats.activity.rate_limit_hits == 1
    sync.slack_client.members_error = RuntimeError("api")
    with pytest.raises(RuntimeError):
        await _private(sync, "_sync_channel_members")("C1", "dev")


async def test_full_sync_filters_channels_and_counts_failures(sync):
    """DMs and already-synced channels are skipped, failures are counted, and the stats end as 'sync_complete'."""
    sync.config.download_photos = False
    sync.slack_client.channel_ids = ["C1", "D1", "C2", "C3"]
    _private(sync, "_synced").channels.add("C3")

    calls = []

    async def fake_members(channel_id, _name):
        calls.append(channel_id)
        if channel_id == "C2":
            raise ValueError("bad")

    _set_private(sync, "_sync_channel_members", fake_members)
    await _private(sync, "_full_sync")()
    assert calls == ["C1", "C2"]
    assert (sync.stats.channels.discovered, sync.stats.channels.synced, sync.stats.channels.failed) == (4, 1, 1)
    assert sync.stats.activity.last_error == "Channel C2: bad"
    assert sync.stats.activity.operation == "sync_complete"
    assert sync.stats.activity.channel == ""


async def test_full_sync_with_no_channels_stops_early(sync):
    """Nothing is synced, and photos are not downloaded, when no channels are found."""
    await _private(sync, "_full_sync")()
    assert sync.stats.channels.discovered == 0
    assert sync.stats.activity.operation == "discovering_channels"


async def test_full_sync_stops_when_asked_and_downloads_photos(sync):
    """The stop event ends the channel loop; photo sync runs when enabled."""
    sync.slack_client.channel_ids = ["C1"]
    photos = []

    async def fake_photos():
        photos.append(True)

    _set_private(sync, "_sync_photos", fake_photos)
    _private(sync, "_stop_event").set()
    await _private(sync, "_full_sync")()
    assert sync.stats.channels.synced == 0
    assert photos == [True]


class FakeHttpClient:
    """httpx.AsyncClient stand-in returning a scripted response."""

    response = SimpleNamespace(status_code=200, content=b"img", raise_for_status=lambda: None)

    async def __aenter__(self):
        """Enter the client context."""
        return self

    async def __aexit__(self, *_exc):
        """Leave the client context."""
        return False

    async def get(self, _url, timeout):
        """Return the scripted response."""
        assert timeout == 30.0
        return type(self).response


async def test_sync_photos_downloads_missing_and_counts_cached(sync, monkeypatch, tmp_path):
    """Users with an avatar URL get a photo downloaded unless one exists; failures are counted."""
    monkeypatch.setattr(bs.httpx, "AsyncClient", FakeHttpClient)
    (tmp_path / "photos" / "U2.jpg").write_bytes(b"old")
    sync.state_db.all_users = {"U1": {"avatar_url": "http://x/1"}, "U2": {"avatar_url": "http://x/2"}, "U3": {}}
    await _private(sync, "_sync_photos")()
    assert (tmp_path / "photos" / "U1.jpg").read_bytes() == b"img"
    assert (sync.stats.photos.downloaded, sync.stats.photos.cached, sync.stats.photos.failed) == (1, 1, 0)
    FakeHttpClient.response = SimpleNamespace(status_code=429, content=b"", raise_for_status=lambda: None)
    sync.state_db.all_users = {"U4": {"avatar_url": "http://x/4"}}
    await _private(sync, "_sync_photos")()
    assert sync.stats.photos.failed == 1
    assert sync.stats.activity.rate_limit_hits == 1
    FakeHttpClient.response = SimpleNamespace(status_code=200, content=b"img", raise_for_status=lambda: None)


async def test_download_photo_raises_http_errors(sync, monkeypatch, tmp_path):
    """HTTP status errors propagate to the caller."""

    def fail():
        raise httpx.HTTPStatusError("500", request=None, response=None)

    FakeHttpClient.response = SimpleNamespace(status_code=500, content=b"", raise_for_status=fail)
    monkeypatch.setattr(bs.httpx, "AsyncClient", FakeHttpClient)
    with pytest.raises(httpx.HTTPStatusError):
        await _private(sync, "_download_photo")("U1", "http://x", tmp_path / "u.jpg")
    FakeHttpClient.response = SimpleNamespace(status_code=200, content=b"img", raise_for_status=lambda: None)


async def test_sync_loop_exits_if_stopped_during_startup_delay(sync):
    """Setting the stop event during the startup delay ends the loop without syncing."""
    sync.config.delay_start_seconds = 5
    _private(sync, "_stop_event").set()
    synced = []

    async def fake_full():
        synced.append(True)

    _set_private(sync, "_full_sync", fake_full)
    await _private(sync, "_sync_loop")()
    assert not synced
    assert sync.stats.activity.operation == "stopped"
    assert sync.stats.is_running is False


async def test_sync_loop_records_errors_and_retries(sync, monkeypatch):
    """A failing sync is recorded, waits a minute, and the loop continues until stopped."""
    real_sleep = asyncio.sleep
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(bs.asyncio, "sleep", fake_sleep)
    attempts = []

    async def failing_full():
        attempts.append(True)
        if len(attempts) == 1:
            raise ValueError("first")
        _private(sync, "_stop_event").set()

    _set_private(sync, "_full_sync", failing_full)
    await _private(sync, "_sync_loop")()
    assert len(attempts) == 2
    assert sync.stats.activity.last_error == "first"
    assert sync.stats.activity.error_count == 1
    assert 60 in sleeps


async def test_sync_loop_propagates_cancellation(sync):
    """Cancelling the task ends it with CancelledError and marks the sync stopped."""
    sync.config.full_sync_interval_hours = 1

    async def quick_full():
        return None

    _set_private(sync, "_full_sync", quick_full)
    task = asyncio.create_task(_private(sync, "_sync_loop")())
    await asyncio.sleep(0.05)
    assert sync.stats.activity.operation == "waiting_for_next_sync"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sync.stats.activity.operation == "stopped"


async def test_start_stop_and_trigger_sync(sync):
    """start is idempotent, trigger_sync only works between syncs, and stop ends the task."""
    assert await sync.trigger_sync() == {"success": False, "error": "Background sync not running"}
    sync.config.delay_start_seconds = 30
    await sync.start()
    task = _private(sync, "_task")
    await sync.start()
    assert _private(sync, "_task") is task
    assert sync.get_status()["stats"]["is_running"] is True
    assert sync.get_status()["config"]["startup"]["delay_start_seconds"] == 30
    await asyncio.sleep(0)
    result = await sync.trigger_sync()
    assert result["success"] is False and "already in progress" in result["error"]
    await sync.stop()
    assert _private(sync, "_task") is None
    await sync.stop()


async def test_stop_cancels_a_task_that_ignores_the_stop_event(sync, monkeypatch):
    """When the graceful stop times out the task is cancelled, awaited and dropped."""

    async def timed_out(awaitable, timeout):
        del awaitable, timeout
        raise asyncio.TimeoutError

    async def stuck():
        await asyncio.sleep(60)

    task = asyncio.create_task(stuck())
    await asyncio.sleep(0)
    _set_private(sync, "_task", task)
    monkeypatch.setattr(bs.asyncio, "wait_for", timed_out)
    await sync.stop()
    assert task.cancelled()
    assert _private(sync, "_task") is None


async def test_stop_survives_a_task_that_fails_while_being_cancelled(sync, monkeypatch):
    """A sync task that raises while it is cancelled does not break stop."""

    async def timed_out(awaitable, timeout):
        del awaitable, timeout
        raise asyncio.TimeoutError

    async def failing():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise RuntimeError("sync broke") from None

    task = asyncio.create_task(failing())
    await asyncio.sleep(0)
    _set_private(sync, "_task", task)
    monkeypatch.setattr(bs.asyncio, "wait_for", timed_out)
    await sync.stop()
    assert isinstance(task.exception(), RuntimeError)
    assert _private(sync, "_task") is None


async def test_trigger_sync_clears_the_requested_tracking(sync):
    """Full, channel and user triggers clear the matching synced-ID sets."""
    sync.stats.is_running = True
    sync.stats.activity.operation = "sync_complete"
    synced = _private(sync, "_synced")
    for sync_type, channels_left, users_left in (("full", 0, 0), ("channels", 0, 1), ("users", 1, 0), ("photos", 1, 1)):
        synced.channels.add("C1")
        synced.users.add("U1")
        result = await sync.trigger_sync(sync_type)
        assert result["success"] is True
        assert sync_type in result["message"]
        assert (len(synced.channels), len(synced.users)) == (channels_left, users_left)
        synced.channels.clear()
        synced.users.clear()


def test_singleton_accessors(sync):
    """The singleton holds whatever was last set."""
    set_background_sync(sync)
    assert get_background_sync() is sync
    set_background_sync(None)
    assert get_background_sync() is None


def test_sync_errors_add_http_database_and_timeout_failures_to_the_common_ones():
    """The sync recovers from the common failures plus HTTP, SQLite and timeout errors."""
    assert set(bs.SYNC_ERRORS) == {*COMMON_ERRORS, httpx.HTTPError, sqlite3.Error, asyncio.TimeoutError}


async def test_rate_limit_delay_sleeps_within_configured_jitter(sync, monkeypatch):
    """The jitter delay comes from the OS-entropy RNG and stays within the configured bounds."""
    assert isinstance(_private(bs, "_rng"), bs.random.SystemRandom)
    sync.config.min_delay_seconds = 0.5
    sync.config.max_delay_seconds = 1.5
    slept = []

    async def fake_sleep(delay):
        slept.append(delay)

    monkeypatch.setattr(bs.asyncio, "sleep", fake_sleep)
    for _ in range(20):
        await _private(sync, "_rate_limit_delay")()
    assert len(slept) == 20
    assert all(0.5 <= delay <= 1.5 for delay in slept)
    assert sync.stats.activity.last_request_time > 0
