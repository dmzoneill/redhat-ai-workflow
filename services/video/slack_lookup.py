"""Slack photo lookups for the video daemon's attendee overlay."""

import logging

from services.base.sleep_wake import CALLBACK_ERRORS
from services.slack.dbus import SlackAgentClient

logger = logging.getLogger(__name__)

MAX_CACHE_SIZE = 200  # Prevent unbounded memory growth


class SlackAttendeeResolver:
    """Resolves attendee names to Slack users (id and photo path) over D-Bus, with a bounded cache."""

    def __init__(self, max_cache_size: int = MAX_CACHE_SIZE):
        self._client: SlackAgentClient | None = None
        self._cache: dict[str, dict] = {}  # name -> {slack_id, photo_path, ...}
        self._max_cache_size = max_cache_size

    async def _get_client(self) -> SlackAgentClient | None:
        """Get or create the Slack D-Bus client."""
        if self._client is None:
            try:
                client = SlackAgentClient()
                await client.connect()
                self._client = client
                logger.info("Connected to Slack D-Bus service")
            except CALLBACK_ERRORS as e:
                logger.warning("Could not connect to Slack D-Bus: %s", e)
                self._client = None
        return self._client

    async def resolve(self, name: str) -> dict:
        """
        Resolve an attendee name to their Slack ID and photo path.

        Uses fuzzy name matching against the Slack user cache.

        Args:
            name: Display name from Google Meet (e.g., "John Smith")

        Returns:
            Dict with slack_id, photo_path, and match_score (empty if not found)
        """
        # Check cache first
        if name in self._cache:
            return self._cache[name]

        result = {"slack_id": "", "photo_path": "", "match_score": 0}

        try:
            client = await self._get_client()
            if not client:
                return result

            # Use fuzzy name matching (threshold 0.7 = 70% similarity)
            lookup_result = await client.lookup_user_by_name(name, threshold=0.7)

            if lookup_result.get("success") and lookup_result.get("users"):
                # Take the best match
                best_match = lookup_result["users"][0]
                result = {
                    "slack_id": best_match.get("user_id", ""),
                    "photo_path": best_match.get("photo_path", ""),
                    "match_score": best_match.get("match_score", 0),
                    "display_name": best_match.get("display_name", ""),
                    "real_name": best_match.get("real_name", ""),
                }
                logger.debug(
                    "Resolved '%s' -> Slack user %s (score: %.2f)", name, result["slack_id"], result["match_score"]
                )

            # Cache the result (even if empty to avoid repeated lookups), enforcing the size limit
            if len(self._cache) >= self._max_cache_size:
                # Remove oldest entry
                del self._cache[next(iter(self._cache))]
            self._cache[name] = result

        except CALLBACK_ERRORS as e:
            logger.debug("Slack lookup failed for '%s': %s", name, e)

        return result

    async def enrich(self, attendees: list[dict]) -> list[dict]:
        """
        Enrich attendees with Slack data (photo paths).

        Args:
            attendees: List of attendee dicts with 'name' key

        Returns:
            Enriched attendees with 'slack_id' and 'photo_path' added
        """
        enriched = []
        for attendee in attendees:
            name = attendee.get("name", "")
            if not name:
                enriched.append(attendee)
                continue

            slack_data = await self.resolve(name)

            # Merge with attendee data
            enriched_attendee = {**attendee}
            if slack_data.get("slack_id"):
                enriched_attendee["slack_id"] = slack_data["slack_id"]
            if slack_data.get("photo_path"):
                enriched_attendee["photo_path"] = slack_data["photo_path"]
            if slack_data.get("display_name"):
                enriched_attendee["slack_display_name"] = slack_data["display_name"]

            enriched.append(enriched_attendee)

        return enriched
