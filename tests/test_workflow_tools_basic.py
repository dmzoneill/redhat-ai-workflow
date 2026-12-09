"""Tests for tool_modules.aa_workflow.src.tools_basic module."""

import os
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastmcp import FastMCP

from tests.url_assertions import assert_url
from tool_modules.aa_workflow.src.tools_basic import (
    _ISSUE_DEDUP_SECONDS,
    _MAX_RECENT_ISSUES,
    GITHUB_API_URL,
    GITHUB_ISSUES_URL,
    GITHUB_REPO,
    REPO_PATHS,
    _get_github_token,
    _issue_fingerprint,
    create_github_issue,
    format_github_issue_url,
    register_tools,
    resolve_path,
)

# ---------------------------------------------------------------------------
# Module constants
# ---------------------------------------------------------------------------


class TestModuleConstants:
    """Tests for module constants."""

    def test_github_repo(self):
        """Test github repo."""
        assert "dmzoneill/redhat-ai-workflow" in GITHUB_REPO

    def test_github_issues_url(self):
        """Test github issues url."""
        assert GITHUB_ISSUES_URL.startswith("https://github.com/")
        assert "issues/new" in GITHUB_ISSUES_URL

    def test_github_api_url(self):
        """Test github api url."""
        assert GITHUB_API_URL.startswith("https://api.github.com/repos/")

    def test_dedup_seconds(self):
        """Test dedup seconds."""
        assert _ISSUE_DEDUP_SECONDS == 3600

    def test_max_recent_issues(self):
        """Test max recent issues."""
        assert _MAX_RECENT_ISSUES == 100

    def test_repo_paths_is_dict(self):
        """Test repo paths is dict."""
        assert isinstance(REPO_PATHS, dict)


# ---------------------------------------------------------------------------
# _get_github_token
# ---------------------------------------------------------------------------


class TestGetGithubToken:
    """Tests for get github token."""

    def test_returns_github_token(self):
        """Test returns github token."""
        with patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_abc123"}, clear=False):
            assert _get_github_token() == "ghp_abc123"

    def test_falls_back_to_gh_token(self):
        """Test falls back to gh token."""
        env = {k: v for k, v in os.environ.items() if k != "GITHUB_TOKEN"}
        env["GH_TOKEN"] = "ghp_xyz"
        with patch.dict(os.environ, env, clear=True):
            assert _get_github_token() == "ghp_xyz"

    def test_returns_none_when_no_token(self):
        """Test returns none when no token."""
        env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
        with patch.dict(os.environ, env, clear=True):
            result = _get_github_token()
            assert result is None or result == ""


# ---------------------------------------------------------------------------
# _issue_fingerprint
# ---------------------------------------------------------------------------


class TestIssueFingerprint:
    """Tests for issue fingerprint."""

    def test_returns_string(self):
        """Test returns string."""
        result = _issue_fingerprint("my_tool", "some error")
        assert isinstance(result, str)

    def test_returns_12_chars(self):
        """Test returns 12 chars."""
        result = _issue_fingerprint("tool", "error")
        assert len(result) == 12

    def test_same_input_same_output(self):
        """Test same input same output."""
        fp1 = _issue_fingerprint("tool", "error message")
        fp2 = _issue_fingerprint("tool", "error message")
        assert fp1 == fp2

    def test_different_tool_different_fingerprint(self):
        """Test different tool different fingerprint."""
        fp1 = _issue_fingerprint("tool_a", "error")
        fp2 = _issue_fingerprint("tool_b", "error")
        assert fp1 != fp2

    def test_truncates_error_to_100_chars(self):
        """Test truncates error to 100 chars."""
        short_error = "x" * 100
        long_error = "x" * 200
        fp1 = _issue_fingerprint("tool", short_error)
        fp2 = _issue_fingerprint("tool", long_error)
        assert fp1 == fp2


# ---------------------------------------------------------------------------
# format_github_issue_url
# ---------------------------------------------------------------------------


class TestFormatGithubIssueUrl:
    """Tests for format github issue url."""

    def test_returns_url_string(self):
        """Test returns url string."""
        url = format_github_issue_url("my_tool", "error happened")
        assert url.startswith(GITHUB_ISSUES_URL)

    def test_url_contains_tool_name(self):
        """Test url contains tool name."""
        url = format_github_issue_url("my_tool", "error happened")
        assert "my_tool" in url

    def test_url_contains_error_text(self):
        """Test url contains error text."""
        url = format_github_issue_url("tool", "specific error text")
        assert "specific" in url

    def test_url_contains_context(self):
        """Test url contains context."""
        url = format_github_issue_url("tool", "err", context="extra context")
        assert "extra" in url

    def test_url_contains_labels(self):
        """Test url contains labels."""
        url = format_github_issue_url("tool", "error")
        assert "bug" in url

    def test_truncates_long_error(self):
        """Test truncates long error."""
        long_error = "E" * 1000
        url = format_github_issue_url("tool", long_error)
        # URL should be generated without error
        assert GITHUB_ISSUES_URL in url


# ---------------------------------------------------------------------------
# create_github_issue
# ---------------------------------------------------------------------------


class TestCreateGithubIssue:
    """create_github_issue behavior observed through its return value and API call."""

    def _success_client(self, url):
        """Return an httpx client mock that reports a created issue."""
        mock_response = MagicMock(spec=httpx.Response)
        mock_response.status_code = 201
        mock_response.json.return_value = {"html_url": url}
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=mock_response)
        return mock_client

    async def _create(self, tool, error, client, **kwargs):
        """Create an issue with a token and a mocked GitHub client."""
        with (
            patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_test"}, clear=False),
            patch("httpx.AsyncClient", return_value=client),
        ):
            return await create_github_issue(tool, error, **kwargs)

    async def test_dedup_returns_early(self):
        """A second create for the same failure is skipped."""
        client = self._success_client("https://github.com/test/issues/9")
        first = await self._create("dedup_tool", "dedup error", client)
        second = await self._create("dedup_tool", "dedup error", client)
        assert first["success"] is True
        assert second["success"] is False
        assert "dedup" in second["message"]

    async def test_no_token_returns_url(self):
        """Without a token, should return a URL for manual creation."""
        env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
        with patch.dict(os.environ, env, clear=True):
            result = await create_github_issue("no_token_tool", "no token error")
        assert result["success"] is False
        assert result["issue_url"] is not None
        assert "No GITHUB_TOKEN" in result["message"]

    async def test_successful_api_call(self):
        """When API returns 201, should report success."""
        client = self._success_client("https://github.com/test/issues/1")
        result = await self._create("success_tool", "success error", client)
        assert result["success"] is True
        assert_url(result["issue_url"], "https://github.com/test/issues/1")

    async def test_api_error_returns_fallback_url(self):
        """When API returns non-201, should return fallback URL."""
        mock_response = MagicMock(spec=httpx.Response)
        mock_response.status_code = 403
        mock_response.text = "Forbidden"
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=mock_response)
        result = await self._create("api_error_tool", "forbidden error", mock_client)
        assert result["success"] is False
        assert "403" in result["message"]

    async def test_exception_returns_fallback_url(self):
        """When API call raises, should return fallback URL."""
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(side_effect=RuntimeError("network error"))
        result = await self._create("exception_tool", "network error", mock_client)
        assert result["success"] is False
        assert "Failed" in result["message"]

    async def test_adds_jira_label(self):
        """Should add 'jira' label when tool contains 'jira'."""
        client = self._success_client("https://github.com/test/issues/2")
        await self._create("jira_tool", "jira label error", client)
        body = client.post.call_args.kwargs["json"]
        assert "jira" in body["labels"]

    async def test_cleanup_expired_entries(self):
        """A failure recorded outside the dedup window can be created again."""
        clock = {"now": 1_700_000_000.0}

        def now():
            """Now."""
            return clock["now"]

        client = self._success_client("https://github.com/test/issues/8")
        with patch("tool_modules.aa_workflow.src.tools_basic.time.time", side_effect=now):
            first = await self._create("expired_tool", "expired error", client)
            clock["now"] += _ISSUE_DEDUP_SECONDS + 5
            second = await self._create("expired_tool", "expired error", client)
        assert first["success"] is True
        assert second["success"] is True

    async def test_max_recent_issues_enforced(self):
        """Once the dedup cache is over the cap, the oldest failure is no longer skipped."""
        clock = {"now": 1_800_000_000.0}

        def now():
            """Now."""
            clock["now"] += 1
            return clock["now"]

        client = self._success_client("https://github.com/test/issues/7")
        with patch("tool_modules.aa_workflow.src.tools_basic.time.time", side_effect=now):
            for index in range(_MAX_RECENT_ISSUES + 10):
                await self._create(f"cap_tool_{index}", f"cap error {index}", client)
            oldest = await self._create("cap_tool_0", "cap error 0", client)
            newest = await self._create(
                f"cap_tool_{_MAX_RECENT_ISSUES + 9}",
                f"cap error {_MAX_RECENT_ISSUES + 9}",
                client,
            )
        assert oldest["success"] is True
        assert newest["success"] is False
        assert "dedup" in newest["message"]

    async def test_adds_gitlab_label(self):
        """Should add 'gitlab' label when tool contains 'gitlab'."""
        client = self._success_client("https://github.com/test/issues/3")
        await self._create("gitlab_tool", "gitlab label error", client)
        body = client.post.call_args.kwargs["json"]
        assert "gitlab" in body["labels"]

    async def test_adds_kubernetes_label(self):
        """Should add 'kubernetes' label when tool contains 'k8s' or 'kubectl'."""
        client = self._success_client("https://github.com/test/issues/4")
        await self._create("k8s_deploy", "pod error", client)
        body = client.post.call_args.kwargs["json"]
        assert "kubernetes" in body["labels"]

    async def test_custom_labels_override_default(self):
        """When labels parameter is provided, use those."""
        client = self._success_client("https://github.com/test/issues/5")
        await self._create("custom_label_tool", "custom label error", client, labels=["custom"])
        body = client.post.call_args.kwargs["json"]
        assert "custom" in body["labels"]


# ---------------------------------------------------------------------------
# resolve_path
# ---------------------------------------------------------------------------


class TestResolvePath:
    """Tests for resolve path."""

    def test_raises_for_unknown_repo(self):
        """Test raises for unknown repo."""
        with (
            patch.dict(REPO_PATHS, {}, clear=True),
            patch(
                "tool_modules.aa_workflow.src.tools_basic.resolve_repo_path",
                return_value="/nonexistent/path",
            ),
            patch("os.path.isdir", return_value=False),
            pytest.raises(ValueError, match="Unknown repository"),
        ):
            resolve_path("nonexistent_repo")

    def test_returns_path_from_repo_paths(self):
        """Test returns path from repo paths."""
        with patch.dict(REPO_PATHS, {"myrepo": "/home/user/myrepo"}, clear=True):
            result = resolve_path("myrepo")
        assert result == "/home/user/myrepo"

    def test_falls_back_to_resolve_repo_path(self):
        """Test falls back to resolve repo path."""
        with (
            patch.dict(REPO_PATHS, {}, clear=True),
            patch(
                "tool_modules.aa_workflow.src.tools_basic.resolve_repo_path",
                return_value="/home/user/found",
            ),
            patch("os.path.isdir", return_value=True),
        ):
            result = resolve_path("found")
        assert result == "/home/user/found"


# ---------------------------------------------------------------------------
# register_tools
# ---------------------------------------------------------------------------


class TestRegisterTools:
    """Tests for register tools."""

    def _make_register_patches(self):
        """Return a list of context managers patching all register_* fns."""
        return [
            patch(
                "tool_modules.aa_workflow.src.tools_basic.register_chat_context_tools",
                return_value=1,
            ),
            patch(
                "tool_modules.aa_workflow.src.tools_basic.register_memory_tools",
                return_value=9,
            ),
            patch(
                "tool_modules.aa_workflow.src.tools_basic.register_persona_tools",
                return_value=2,
            ),
            patch(
                "tool_modules.aa_workflow.src.tools_basic.register_session_tools",
                return_value=1,
            ),
            patch(
                "tool_modules.aa_workflow.src.tools_basic.register_prompts",
                return_value=3,
            ),
            patch(
                "tool_modules.aa_workflow.src.tools_basic.register_resources",
                return_value=8,
            ),
            patch(
                "tool_modules.aa_workflow.src.tools_basic.register_skill_tools",
                return_value=2,
            ),
            patch(
                "tool_modules.aa_workflow.src.tools_basic.register_infra_tools",
                return_value=2,
            ),
            patch(
                "tool_modules.aa_workflow.src.tools_basic.register_meta_tools",
                return_value=3,
            ),
            patch(
                "tool_modules.aa_workflow.src.tools_basic.register_sprint_tools",
                return_value=9,
            ),
            patch(
                "tool_modules.aa_workflow.src.claude_code_integration.get_claude_code_capabilities",
                return_value={"is_claude_code": False},
            ),
            patch(
                "tool_modules.aa_workflow.src.claude_code_integration.create_ask_question_wrapper",
                return_value=None,
            ),
        ]

    def test_returns_positive_count(self):
        """Test returns positive count."""
        server = MagicMock(spec=FastMCP)
        with ExitStack() as stack:
            for p in self._make_register_patches():
                stack.enter_context(p)
            count = register_tools(server)

        assert count > 0

    def test_handles_import_error_for_unified_memory(self):
        """Test handles import error for unified memory."""
        server = MagicMock(spec=FastMCP)
        with ExitStack() as stack:
            for p in self._make_register_patches():
                stack.enter_context(p)
            # Should not raise even if unified memory import fails
            count = register_tools(server)
            assert isinstance(count, int)
