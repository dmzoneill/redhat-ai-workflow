"""Tests for scripts/common/context_extractor.py - Slack context extraction."""

import json
from unittest.mock import AsyncMock

import pytest

from scripts.common.context_extractor import (
    ContextExtractor,
    ConversationContext,
    extract_context,
)
from tests.url_assertions import assert_text_contains_url, assert_url_list

# ==================== ConversationContext ====================


class TestConversationContext:
    """Tests for the ConversationContext dataclass."""

    def test_defaults(self):
        """Test defaults."""
        ctx = ConversationContext()
        assert ctx.channel_id == ""
        assert ctx.thread_ts is None
        assert ctx.message_count == 0
        assert not ctx.jira_issues
        assert not ctx.gitlab_mrs
        assert not ctx.gitlab_issues
        assert not ctx.mentioned_users
        assert not ctx.urls
        assert not ctx.messages
        assert ctx.raw_text == ""
        assert ctx.summary == ""
        assert ctx.inferred_type == ""
        assert ctx.inferred_priority == ""
        assert not ctx.key_topics
        assert ctx.confidence == "low"

    def test_is_valid_empty(self):
        """Test is valid empty."""
        ctx = ConversationContext()
        assert ctx.is_valid() is False

    def test_is_valid_with_messages(self):
        """Test is valid with messages."""
        ctx = ConversationContext(messages=[{"user": "U1", "text": "hi"}])
        assert ctx.is_valid() is True

    def test_is_valid_with_jira_issues(self):
        """Test is valid with jira issues."""
        ctx = ConversationContext(jira_issues=["AAP-1234"])
        assert ctx.is_valid() is True

    def test_is_valid_with_summary(self):
        """Test is valid with summary."""
        ctx = ConversationContext(summary="Some summary text")
        assert ctx.is_valid() is True

    def test_to_dict(self):
        """Test to dict."""
        ctx = ConversationContext(
            channel_id="C123",
            thread_ts="1234.5678",
            message_count=5,
            jira_issues=["AAP-100"],
            mentioned_users=["U999"],
            urls=["https://example.com"],
            summary="Test summary",
            inferred_type="bug",
            inferred_priority="high",
            key_topics=["billing"],
            raw_text="hello world",
        )
        d = ctx.to_dict()
        assert d["channel_id"] == "C123"
        assert d["thread_ts"] == "1234.5678"
        assert d["message_count"] == 5
        assert d["jira_issues"] == ["AAP-100"]
        assert d["mentioned_users"] == ["U999"]
        assert d["urls"] == ["https://example.com"]
        assert d["summary"] == "Test summary"
        assert d["inferred_type"] == "bug"
        assert d["inferred_priority"] == "high"
        assert d["key_topics"] == ["billing"]
        assert d["raw_text"] == "hello world"

    def test_to_dict_truncates_raw_text(self):
        """Test to dict truncates raw text."""
        long_text = "x" * 3000
        ctx = ConversationContext(raw_text=long_text)
        d = ctx.to_dict()
        assert len(d["raw_text"]) == 2000

    def test_to_dict_empty_raw_text(self):
        """Test to dict empty raw text."""
        ctx = ConversationContext(raw_text="")
        d = ctx.to_dict()
        assert d["raw_text"] == ""

    # ---- to_skill_inputs ----

    def test_to_skill_inputs_create_jira_issue_minimal(self):
        """Test to skill inputs create jira issue minimal."""
        ctx = ConversationContext()
        inputs = ctx.to_skill_inputs("create_jira_issue")
        assert inputs["summary"] == "Issue from Slack conversation"
        assert "description" in inputs
        assert inputs["slack_format"] is True

    def test_to_skill_inputs_create_jira_issue_full(self):
        """Test to skill inputs create jira issue full."""
        ctx = ConversationContext(
            channel_id="C123",
            summary="Fix the login bug",
            inferred_type="bug",
            inferred_priority="critical",
            jira_issues=["AAP-100", "AAP-200"],
            key_topics=["auth", "login"],
            urls=["https://example.com/mr/1"],
        )
        inputs = ctx.to_skill_inputs("create_jira_issue")
        assert inputs["summary"] == "Fix the login bug"
        assert inputs["issue_type"] == "Bug"
        assert inputs["priority"] == "Highest"
        assert inputs["link_to"] == "AAP-100"
        assert inputs["slack_format"] is True

    def test_to_skill_inputs_create_jira_issue_type_mapping(self):
        """Test to skill inputs create jira issue type mapping."""
        for itype, expected in [
            ("feature", "Story"),
            ("task", "Task"),
            ("question", "Task"),
        ]:
            ctx = ConversationContext(inferred_type=itype)
            inputs = ctx.to_skill_inputs("create_jira_issue")
            assert inputs["issue_type"] == expected

    def test_to_skill_inputs_create_jira_issue_priority_mapping(self):
        """Test to skill inputs create jira issue priority mapping."""
        for priority, expected in [
            ("high", "High"),
            ("medium", "Medium"),
            ("low", "Low"),
        ]:
            ctx = ConversationContext(inferred_priority=priority)
            inputs = ctx.to_skill_inputs("create_jira_issue")
            assert inputs["priority"] == expected

    def test_to_skill_inputs_create_jira_issue_unknown_type(self):
        """Test to skill inputs create jira issue unknown type."""
        ctx = ConversationContext(inferred_type="epic")
        inputs = ctx.to_skill_inputs("create_jira_issue")
        assert inputs["issue_type"] == "Task"

    def test_to_skill_inputs_create_jira_issue_unknown_priority(self):
        """Test to skill inputs create jira issue unknown priority."""
        ctx = ConversationContext(inferred_priority="urgent")
        inputs = ctx.to_skill_inputs("create_jira_issue")
        assert inputs["priority"] == "Medium"

    def test_to_skill_inputs_investigate_alert(self):
        """Test to skill inputs investigate alert."""
        ctx = ConversationContext(raw_text="Alert fired", summary="Disk full")
        inputs = ctx.to_skill_inputs("investigate_alert")
        assert inputs["context"] == "Alert fired"
        assert inputs["summary"] == "Disk full"

    def test_to_skill_inputs_start_work(self):
        """Test to skill inputs start work."""
        ctx = ConversationContext(
            jira_issues=["AAP-500"],
            gitlab_mrs=[{"id": "42", "project": "org/repo", "url": "http://x"}],
        )
        inputs = ctx.to_skill_inputs("start_work")
        assert inputs["issue_key"] == "AAP-500"
        assert inputs["mr_id"] == "42"
        assert inputs["project"] == "org/repo"

    def test_to_skill_inputs_review_pr(self):
        """Test to skill inputs review pr."""
        ctx = ConversationContext(jira_issues=["AAP-600"])
        inputs = ctx.to_skill_inputs("review_pr")
        assert inputs["issue_key"] == "AAP-600"

    def test_to_skill_inputs_unknown_skill(self):
        """Test to skill inputs unknown skill."""
        ctx = ConversationContext(jira_issues=["AAP-700"])
        inputs = ctx.to_skill_inputs("unknown_skill")
        assert not inputs


class TestJiraDescription:
    """Jira description text produced for the create_jira_issue skill."""

    def _description(self, ctx):
        """Return the description skill input for a context."""
        return ctx.to_skill_inputs("create_jira_issue")["description"]

    def test_build_jira_description_full(self):
        """A full context includes summary, topics, issues, and the reference URL."""
        ctx = ConversationContext(
            channel_id="C123",
            summary="Bug in billing",
            key_topics=["billing", "vCPU"],
            jira_issues=["AAP-100"],
            urls=["https://example.com"],
        )
        desc = self._description(ctx)
        assert "## Summary" in desc
        assert "Bug in billing" in desc
        assert "## Topics" in desc
        assert "billing, vCPU" in desc
        assert "## Related Issues" in desc
        assert "AAP-100" in desc
        assert "## References" in desc
        assert_text_contains_url(desc, "https://example.com")
        assert "C123" in desc

    def test_build_jira_description_minimal(self):
        """A channel id alone does not invent a summary section."""
        ctx = ConversationContext(channel_id="C999")
        desc = self._description(ctx)
        assert "C999" in desc
        assert "## Summary" not in desc

    def test_build_jira_description_limits_urls(self):
        """Only the first five reference URLs are included."""
        urls = [f"https://example.com/{i}" for i in range(10)]
        ctx = ConversationContext(channel_id="C1", urls=urls)
        desc = self._description(ctx)
        assert "https://example.com/4" in desc
        assert "https://example.com/5" not in desc


# ==================== ContextExtractor Entity Extraction ====================


class TestContextExtractorEntities:
    """Tests for entity extraction from raw text."""

    def test_extract_jira_issues(self):
        """Test extract jira issues."""
        ctx = ContextExtractor().extract_from_text("Look at AAP-1234 and also AAP-5678")
        assert "AAP-1234" in ctx.jira_issues
        assert "AAP-5678" in ctx.jira_issues

    def test_extract_jira_issues_deduplication(self):
        """Test extract jira issues deduplication."""
        ctx = ContextExtractor().extract_from_text("AAP-100 again AAP-100 and AAP-200")
        assert ctx.jira_issues == ["AAP-100", "AAP-200"]

    def test_extract_gitlab_mrs(self):
        """Test extract gitlab mrs."""
        text = "Check https://gitlab.example.com/org/repo/-/merge_requests/42"
        ctx = ContextExtractor().extract_from_text(text)
        assert len(ctx.gitlab_mrs) == 1
        assert ctx.gitlab_mrs[0]["project"] == "org/repo"
        assert ctx.gitlab_mrs[0]["id"] == "42"

    def test_extract_gitlab_issues(self):
        """Test extract gitlab issues."""
        text = "See https://gitlab.example.com/org/repo/-/issues/99"
        ctx = ContextExtractor().extract_from_text(text)
        assert len(ctx.gitlab_issues) == 1
        assert ctx.gitlab_issues[0]["project"] == "org/repo"
        assert ctx.gitlab_issues[0]["id"] == "99"

    def test_extract_urls_excludes_gitlab(self):
        """Test extract urls excludes gitlab."""
        text = "MR: https://gitlab.example.com/org/repo/-/merge_requests/42 also https://docs.example.com/page"
        ctx = ContextExtractor().extract_from_text(text)
        assert len(ctx.gitlab_mrs) == 1
        # GitLab URLs are classified separately and must not remain in the general list.
        assert_url_list(ctx.urls, ["https://docs.example.com/page"])

    def test_extract_urls_deduplication(self):
        """Test extract urls deduplication."""
        text = "https://a.com/1 https://a.com/1 https://a.com/2"
        ctx = ContextExtractor().extract_from_text(text)
        assert_url_list(ctx.urls, ["https://a.com/1", "https://a.com/2"])

    def test_extract_slack_users(self):
        """Test extract slack users."""
        text = "Hey <@U12ABC> can you check with <@U99XYZ>?"
        ctx = ContextExtractor().extract_from_text(text)
        assert "U12ABC" in ctx.mentioned_users
        assert "U99XYZ" in ctx.mentioned_users

    def test_extract_slack_users_deduplication(self):
        """Test extract slack users deduplication."""
        text = "<@U111> and <@U111> again"
        ctx = ContextExtractor().extract_from_text(text)
        assert ctx.mentioned_users == ["U111"]

    def test_url_strips_trailing_punctuation(self):
        """Test url strips trailing punctuation."""
        text = "See https://example.com/page."
        ctx = ContextExtractor().extract_from_text(text)
        found = [u for u in ctx.urls if u == "https://example.com/page"]
        assert len(found) == 1

    def test_no_entities_in_empty_text(self):
        """Test no entities in empty text."""
        ctx = ContextExtractor().extract_from_text("")
        assert not ctx.jira_issues
        assert not ctx.gitlab_mrs
        assert not ctx.urls
        assert not ctx.mentioned_users


# ==================== ContextExtractor Simple Summary ====================


class TestContextExtractorSimpleSummary:
    """Summary text taken from the conversation when Claude is not used."""

    def test_simple_summary_extracts_first_line(self):
        """The first substantial speaker line becomes the summary."""
        text = "user1: This is a longer message about the billing issue\nuser2: Yeah"
        summary = ContextExtractor().extract_from_text(text).summary
        assert "This is a longer message" in summary

    def test_simple_summary_skips_short_lines(self):
        """Lines of ten characters or fewer are skipped."""
        text = "user1: ok\nuser2: This is a much longer and more meaningful message here"
        summary = ContextExtractor().extract_from_text(text).summary
        assert "meaningful message" in summary

    def test_simple_summary_truncates_long_content(self):
        """Long lines are cut to 100 characters plus an ellipsis."""
        text = "user1: " + "a" * 200
        summary = ContextExtractor().extract_from_text(text).summary
        assert len(summary) <= 103  # 100 chars + "..."
        assert summary.endswith("...")

    def test_simple_summary_fallback(self):
        """Text with no substantial line uses the fallback summary."""
        summary = ContextExtractor().extract_from_text("short").summary
        assert summary == "Issue from Slack conversation"

    def test_simple_summary_empty(self):
        """Empty text uses the fallback summary."""
        summary = ContextExtractor().extract_from_text("").summary
        assert summary == "Issue from Slack conversation"


# ==================== ContextExtractor Confidence ====================


class TestContextExtractorConfidence:
    """Confidence derived from the public extract paths."""

    def test_low_confidence(self):
        """Text with no entities stays at low confidence."""
        assert ContextExtractor().extract_from_text("short").confidence == "low"

    def test_medium_confidence(self):
        """A summary plus one Jira key is medium confidence."""
        text = "user1: Please look at AAP-1 and fix the billing calculation"
        assert ContextExtractor().extract_from_text(text).confidence == "medium"

    async def test_high_confidence(self):
        """A typed Claude summary with topics and a Jira key is high confidence."""
        slack = AsyncMock()
        slack.get_channel_history.return_value = [
            {"user": "U1", "text": "Please fix AAP-1 in the billing service today", "ts": "1.0"},
        ]
        claude = AsyncMock()
        claude.process_message.return_value = json.dumps(
            {"summary": "Fix billing", "type": "bug", "priority": "high", "topics": ["billing"]}
        )
        ctx = await ContextExtractor(slack_client=slack, claude_agent=claude).extract("C1")
        assert ctx.confidence == "high"

    async def test_high_confidence_with_topics(self):
        """Topics plus a summary and a Jira key reach high confidence without a type."""
        slack = AsyncMock()
        slack.get_channel_history.return_value = [
            {"user": "U1", "text": "Please fix AAP-1 in the billing service today", "ts": "1.0"},
        ]
        claude = AsyncMock()
        claude.process_message.return_value = json.dumps(
            {"summary": "Fix billing", "type": "", "priority": "low", "topics": ["billing"]}
        )
        ctx = await ContextExtractor(slack_client=slack, claude_agent=claude).extract("C1")
        assert ctx.confidence == "high"


# ==================== ContextExtractor extract_from_text ====================


class TestExtractFromText:
    """Tests for the synchronous extract_from_text method."""

    def test_extract_from_text_basic(self):
        """Test extract from text basic."""
        ctx = ContextExtractor().extract_from_text("user1: Please look at AAP-1234 and fix the billing bug")
        assert "AAP-1234" in ctx.jira_issues
        assert ctx.summary != ""
        assert ctx.confidence in ("low", "medium", "high")

    def test_extract_from_text_with_multiple_entities(self):
        """Test extract from text with multiple entities."""
        text = (
            "user1: Check AAP-100 and https://example.com/docs\n"
            "user2: Also <@U123> should review https://gitlab.com/org/repo/-/merge_requests/55"
        )
        ctx = ContextExtractor().extract_from_text(text)
        assert "AAP-100" in ctx.jira_issues
        assert len(ctx.gitlab_mrs) == 1
        assert "U123" in ctx.mentioned_users


# ==================== ContextExtractor async extract ====================


class TestContextExtractorAsyncExtract:
    """Tests for the async extract method."""

    @pytest.mark.asyncio
    async def test_extract_no_slack_client(self):
        """Test extract no slack client."""
        extractor = ContextExtractor(slack_client=None)
        ctx = await extractor.extract("C123")
        assert ctx.channel_id == "C123"
        assert ctx.message_count == 0

    @pytest.mark.asyncio
    async def test_extract_with_thread(self):
        """Test extract with thread."""
        slack = AsyncMock()
        slack.get_thread_replies.return_value = [
            {"user": "U1", "text": "Bug in AAP-100", "ts": "1.1"},
            {"user": "U2", "text": "Agreed, high priority", "ts": "1.2"},
        ]
        extractor = ContextExtractor(slack_client=slack)
        ctx = await extractor.extract("C123", thread_ts="1.0")
        assert ctx.message_count == 2
        assert "AAP-100" in ctx.jira_issues
        slack.get_thread_replies.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_extract_without_thread(self):
        """Test extract without thread."""
        slack = AsyncMock()
        slack.get_channel_history.return_value = [
            {"user": "U1", "text": "Hello there", "ts": "2.1"},
        ]
        extractor = ContextExtractor(slack_client=slack)
        ctx = await extractor.extract("C123")
        assert ctx.message_count == 1
        slack.get_channel_history.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_extract_excludes_command_message(self):
        """Test extract excludes command message."""
        slack = AsyncMock()
        slack.get_channel_history.return_value = [
            {"user": "U1", "text": "@me do something", "ts": "3.0"},
            {"user": "U2", "text": "Context message", "ts": "3.1"},
        ]
        extractor = ContextExtractor(slack_client=slack)
        ctx = await extractor.extract("C123", message_ts="3.0", exclude_command_message=True)
        assert ctx.message_count == 1
        assert ctx.messages[0]["text"] == "Context message"

    @pytest.mark.asyncio
    async def test_extract_keeps_command_message(self):
        """Test extract keeps command message."""
        slack = AsyncMock()
        slack.get_channel_history.return_value = [
            {"user": "U1", "text": "@me do something", "ts": "3.0"},
            {"user": "U2", "text": "Context message", "ts": "3.1"},
        ]
        extractor = ContextExtractor(slack_client=slack)
        ctx = await extractor.extract("C123", message_ts="3.0", exclude_command_message=False)
        assert ctx.message_count == 2

    @pytest.mark.asyncio
    async def test_extract_empty_messages(self):
        """Test extract empty messages."""
        slack = AsyncMock()
        slack.get_channel_history.return_value = []
        extractor = ContextExtractor(slack_client=slack)
        ctx = await extractor.extract("C123")
        assert ctx.message_count == 0
        assert ctx.confidence == "low"

    @pytest.mark.asyncio
    async def test_extract_slack_error(self):
        """Test extract slack error."""
        slack = AsyncMock()
        slack.get_channel_history.side_effect = RuntimeError("API error")
        extractor = ContextExtractor(slack_client=slack)
        ctx = await extractor.extract("C123")
        assert ctx.message_count == 0

    @pytest.mark.asyncio
    async def test_extract_with_claude_summarization(self):
        """Test extract with claude summarization."""
        slack = AsyncMock()
        slack.get_channel_history.return_value = [
            {"user": "U1", "text": "Billing is broken", "ts": "4.0"},
        ]
        claude = AsyncMock()
        claude.process_message.return_value = json.dumps(
            {
                "summary": "Billing module is failing",
                "type": "bug",
                "priority": "high",
                "topics": ["billing", "payments"],
            }
        )
        extractor = ContextExtractor(slack_client=slack, claude_agent=claude)
        ctx = await extractor.extract("C123")
        assert ctx.summary == "Billing module is failing"
        assert ctx.inferred_type == "bug"
        assert ctx.inferred_priority == "high"
        assert ctx.key_topics == ["billing", "payments"]

    @pytest.mark.asyncio
    async def test_extract_claude_failure_falls_back(self):
        """Test extract claude failure falls back."""
        slack = AsyncMock()
        slack.get_channel_history.return_value = [
            {
                "user": "U1",
                "text": "Something is wrong with the billing system now",
                "ts": "5.0",
            },
        ]
        claude = AsyncMock()
        claude.process_message.side_effect = RuntimeError("Claude down")
        extractor = ContextExtractor(slack_client=slack, claude_agent=claude)
        ctx = await extractor.extract("C123")
        # Falls back to _simple_summary
        assert ctx.summary != ""

    @pytest.mark.asyncio
    async def test_extract_claude_invalid_json(self):
        """Test extract claude invalid json."""
        slack = AsyncMock()
        slack.get_channel_history.return_value = [
            {
                "user": "U1",
                "text": "Check the auth module for the login issue we discussed",
                "ts": "6.0",
            },
        ]
        claude = AsyncMock()
        claude.process_message.return_value = "Not valid JSON at all"
        extractor = ContextExtractor(slack_client=slack, claude_agent=claude)
        ctx = await extractor.extract("C123")
        # No JSON found, so summary remains empty from Claude path
        # but confidence is set
        assert ctx.confidence in ("low", "medium", "high")


# ==================== extract_context convenience ====================


class TestExtractContextFunction:
    """Tests for the module-level extract_context convenience function."""

    @pytest.mark.asyncio
    async def test_extract_context_no_clients(self):
        """Test extract context no clients."""
        ctx = await extract_context(channel_id="C999")
        assert ctx.channel_id == "C999"
        assert ctx.message_count == 0

    @pytest.mark.asyncio
    async def test_extract_context_with_slack(self):
        """Test extract context with slack."""
        slack = AsyncMock()
        slack.get_channel_history.return_value = [
            {"user": "U1", "text": "Test message AAP-999", "ts": "7.0"},
        ]
        ctx = await extract_context(
            channel_id="C777",
            slack_client=slack,
        )
        assert ctx.channel_id == "C777"
        assert "AAP-999" in ctx.jira_issues


# ==================== _build_raw_text ====================


class TestBuildRawText:
    """Raw conversation text assembled by extract()."""

    async def _raw_text(self, messages):
        """Extract raw text from channel messages."""
        slack = AsyncMock()
        slack.get_channel_history.return_value = messages
        ctx = await ContextExtractor(slack_client=slack).extract("C1")
        return ctx.raw_text

    async def test_build_raw_text(self):
        """Speaker lines are joined in order."""
        text = await self._raw_text(
            [
                {"user": "U1", "text": "Hello", "ts": "1"},
                {"user": "U2", "text": "World", "ts": "2"},
            ]
        )
        assert text == "U1: Hello\nU2: World"

    async def test_build_raw_text_skips_empty(self):
        """Messages with no text are left out of the raw text."""
        text = await self._raw_text(
            [
                {"user": "U1", "text": "Hello", "ts": "1"},
                {"user": "U2", "text": "", "ts": "2"},
                {"user": "U3", "text": "Bye", "ts": "3"},
            ]
        )
        assert "U2" not in text

    async def test_build_raw_text_missing_fields(self):
        """A message with neither user nor text contributes nothing."""
        text = await self._raw_text([{"foo": "bar", "ts": "1"}])
        assert text == ""
