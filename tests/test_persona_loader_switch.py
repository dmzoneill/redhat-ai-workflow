"""Tests for persona_loader switching, workspace state, and config error paths."""

from unittest.mock import AsyncMock, MagicMock, patch

from fastmcp import Context, FastMCP

from server.persona_loader import PersonaLoader
from server.workspace_state import ChatSession, WorkspaceState


class TestSwitchPersona:
    """Tests for switch_persona method."""

    async def test_persona_not_found(self, tmp_path):
        """Returns error when persona config not found."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)

        mock_ctx = MagicMock(spec=Context)

        with (
            patch.object(loader, "load_persona_config", return_value=None),
            patch(
                "server.persona_loader.PERSONAS_DIR",
                tmp_path,
            ),
        ):
            result = await loader.switch_persona("nonexistent", mock_ctx)

        assert result["success"] is False
        assert "not found" in result["error"].lower()

    async def test_switch_persona_loads_valid_modules(self):
        """Loads tools for valid modules in persona config."""
        mock_server = MagicMock(spec=FastMCP)
        mock_server.list_tools = AsyncMock(return_value=[])
        loader = PersonaLoader(mock_server)

        config = {
            "tools": ["valid_mod"],
            "description": "Test persona",
            "persona": "",
        }

        mock_ctx = MagicMock(spec=Context)
        mock_ctx.session = MagicMock()
        mock_ctx.session.send_tool_list_changed = AsyncMock()

        with (
            patch.object(loader, "load_persona_config", return_value=config),
            patch.object(loader, "_clear_non_core_tools", new_callable=AsyncMock, return_value=0),
            patch(
                "server.persona_loader.is_valid_module",
                side_effect=lambda m: m == "valid_mod",
            ),
            patch.object(
                loader,
                "_load_tool_module",
                new_callable=AsyncMock,
                return_value=["tool1", "tool2"],
            ),
            patch(
                "server.workspace_state.WorkspaceRegistry",
            ) as mock_ws,
        ):
            mock_ws_state = MagicMock(spec=WorkspaceState)
            mock_session = MagicMock(spec=ChatSession)
            mock_session.session_id = "abc12345"
            mock_session.persona = "old"
            mock_ws_state.get_active_session.return_value = mock_session
            mock_ws_state.workspace_uri = "file:///test"
            mock_ws.get_for_ctx = AsyncMock(return_value=mock_ws_state)

            with patch(
                "server.workspace_state.update_persona_tool_count",
            ):
                result = await loader.switch_persona("test_persona", mock_ctx)

        assert result["success"] is True
        assert result["persona"] == "test_persona"
        assert result["tool_count"] == 2
        assert loader.current_persona == "test_persona"

    async def test_switch_persona_skips_invalid_modules(self):
        """Skips modules not in available modules."""
        mock_server = MagicMock(spec=FastMCP)
        mock_server.list_tools = AsyncMock(return_value=[])
        loader = PersonaLoader(mock_server)

        config = {
            "tools": ["invalid_mod", "also_invalid"],
            "description": "Bad persona",
            "persona": "",
        }

        mock_ctx = MagicMock(spec=Context)
        mock_ctx.session = MagicMock()
        mock_ctx.session.send_tool_list_changed = AsyncMock()

        with (
            patch.object(loader, "load_persona_config", return_value=config),
            patch.object(loader, "_clear_non_core_tools", new_callable=AsyncMock, return_value=0),
            patch("server.persona_loader.is_valid_module", return_value=False),
            patch(
                "server.workspace_state.WorkspaceRegistry",
            ) as mock_ws,
        ):
            mock_ws_state = MagicMock(spec=WorkspaceState)
            mock_ws_state.get_active_session.return_value = None
            mock_session = MagicMock(spec=ChatSession)
            mock_session.session_id = "xyz"
            mock_ws_state.create_session.return_value = mock_session
            mock_ws_state.workspace_uri = "file:///test"
            mock_ws.get_for_ctx = AsyncMock(return_value=mock_ws_state)

            with patch(
                "server.workspace_state.update_persona_tool_count",
            ):
                result = await loader.switch_persona("bad_persona", mock_ctx)

        assert result["success"] is True
        assert result["tool_count"] == 0

    async def test_switch_persona_md_file_persona(self, tmp_path):
        """Loads persona text from .md file reference."""
        mock_server = MagicMock(spec=FastMCP)
        mock_server.list_tools = AsyncMock(return_value=[])
        loader = PersonaLoader(mock_server)

        # Create the .md file relative to PERSONAS_DIR parent
        md_file = tmp_path / "personas" / "test.md"
        md_file.parent.mkdir(parents=True)
        md_file.write_text("You are a test persona.")

        config = {
            "tools": [],
            "description": "MD persona",
            "persona": "personas/test.md",
        }

        mock_ctx = MagicMock(spec=Context)
        mock_ctx.session = MagicMock()
        mock_ctx.session.send_tool_list_changed = AsyncMock()

        with (
            patch.object(loader, "load_persona_config", return_value=config),
            patch.object(loader, "_clear_non_core_tools", new_callable=AsyncMock, return_value=0),
            patch("server.persona_loader.PERSONAS_DIR", tmp_path / "personas"),
            patch(
                "server.workspace_state.WorkspaceRegistry",
            ) as mock_ws,
        ):
            mock_ws.get_for_ctx = AsyncMock(side_effect=RuntimeError("no ws"))
            result = await loader.switch_persona("test", mock_ctx)

        assert result["success"] is True
        assert "test persona" in result["persona_context"]

    async def test_switch_persona_inline_persona(self):
        """Uses inline persona text."""
        mock_server = MagicMock(spec=FastMCP)
        mock_server.list_tools = AsyncMock(return_value=[])
        loader = PersonaLoader(mock_server)

        config = {
            "tools": [],
            "description": "Inline",
            "persona": "You are inline.",
        }

        mock_ctx = MagicMock(spec=Context)
        mock_ctx.session = MagicMock()
        mock_ctx.session.send_tool_list_changed = AsyncMock()

        with (
            patch.object(loader, "load_persona_config", return_value=config),
            patch.object(loader, "_clear_non_core_tools", new_callable=AsyncMock, return_value=0),
            patch(
                "server.workspace_state.WorkspaceRegistry",
            ) as mock_ws,
        ):
            mock_ws.get_for_ctx = AsyncMock(side_effect=RuntimeError("skip"))
            result = await loader.switch_persona("inline_test", mock_ctx)

        assert result["persona_context"] == "You are inline."

    async def test_switch_persona_with_persona_append(self):
        """Appends persona_append text."""
        mock_server = MagicMock(spec=FastMCP)
        mock_server.list_tools = AsyncMock(return_value=[])
        loader = PersonaLoader(mock_server)

        config = {
            "tools": [],
            "description": "Appended",
            "persona": "Base persona.",
            "persona_append": "Extra instructions.",
        }

        mock_ctx = MagicMock(spec=Context)
        mock_ctx.session = MagicMock()
        mock_ctx.session.send_tool_list_changed = AsyncMock()

        with (
            patch.object(loader, "load_persona_config", return_value=config),
            patch.object(loader, "_clear_non_core_tools", new_callable=AsyncMock, return_value=0),
            patch(
                "server.workspace_state.WorkspaceRegistry",
            ) as mock_ws,
        ):
            mock_ws.get_for_ctx = AsyncMock(side_effect=RuntimeError("skip"))
            result = await loader.switch_persona("append_test", mock_ctx)

        assert "Base persona." in result["persona_context"]
        assert "Extra instructions." in result["persona_context"]

    async def test_switch_persona_fallback_md_file(self, tmp_path):
        """Falls back to {persona_name}.md when persona ref is empty."""
        mock_server = MagicMock(spec=FastMCP)
        mock_server.list_tools = AsyncMock(return_value=[])
        loader = PersonaLoader(mock_server)

        # Create fallback md file
        personas_dir = tmp_path / "personas"
        personas_dir.mkdir()
        (personas_dir / "fallback_test.md").write_text("Fallback content.")

        config = {
            "tools": [],
            "description": "Fallback",
            "persona": "",
        }

        mock_ctx = MagicMock(spec=Context)
        mock_ctx.session = MagicMock()
        mock_ctx.session.send_tool_list_changed = AsyncMock()

        with (
            patch.object(loader, "load_persona_config", return_value=config),
            patch.object(loader, "_clear_non_core_tools", new_callable=AsyncMock, return_value=0),
            patch("server.persona_loader.PERSONAS_DIR", personas_dir),
            patch(
                "server.workspace_state.WorkspaceRegistry",
            ) as mock_ws,
        ):
            mock_ws.get_for_ctx = AsyncMock(side_effect=RuntimeError("skip"))
            result = await loader.switch_persona("fallback_test", mock_ctx)

        assert result["persona_context"] == "Fallback content."

    async def test_switch_persona_notification_failure_ignored(self):
        """Notification failure does not block persona switch."""
        mock_server = MagicMock(spec=FastMCP)
        mock_server.list_tools = AsyncMock(return_value=[])
        loader = PersonaLoader(mock_server)

        config = {
            "tools": [],
            "description": "Notif test",
            "persona": "test",
        }

        mock_ctx = MagicMock(spec=Context)
        mock_ctx.session = MagicMock()
        mock_ctx.session.send_tool_list_changed = AsyncMock(side_effect=RuntimeError("notification failed"))

        with (
            patch.object(loader, "load_persona_config", return_value=config),
            patch.object(loader, "_clear_non_core_tools", new_callable=AsyncMock, return_value=0),
            patch(
                "server.workspace_state.WorkspaceRegistry",
            ) as mock_ws,
        ):
            mock_ws.get_for_ctx = AsyncMock(side_effect=RuntimeError("skip"))
            result = await loader.switch_persona("notif_test", mock_ctx)

        assert result["success"] is True


# ---------------------------------------------------------------------------
# Tests for PersonaLoader.get_workspace_persona
# ---------------------------------------------------------------------------


class TestGetWorkspacePersona:
    """Tests for get_workspace_persona."""

    async def test_returns_workspace_persona(self):
        """Returns persona from workspace state."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)
        mock_ctx = MagicMock(spec=Context)

        mock_ws_state = MagicMock(spec=WorkspaceState)
        mock_ws_state.persona = "devops"

        with patch(
            "server.workspace_state.WorkspaceRegistry",
        ) as mock_ws:
            mock_ws.get_for_ctx = AsyncMock(return_value=mock_ws_state)
            result = await loader.get_workspace_persona(mock_ctx)

        assert result == "devops"

    async def test_fallback_to_current_persona(self):
        """Falls back to current_persona when workspace fails."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)
        loader.current_persona = "developer"
        mock_ctx = MagicMock(spec=Context)

        with patch(
            "server.workspace_state.WorkspaceRegistry",
        ) as mock_ws:
            mock_ws.get_for_ctx = AsyncMock(side_effect=RuntimeError("no ws"))
            result = await loader.get_workspace_persona(mock_ctx)

        assert result == "developer"

    async def test_fallback_to_config_default(self):
        """Falls back to config default when everything else fails."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)
        loader.current_persona = ""
        mock_ctx = MagicMock(spec=Context)

        with patch(
            "server.workspace_state.WorkspaceRegistry",
        ) as mock_ws:
            mock_ws.get_for_ctx = AsyncMock(side_effect=RuntimeError("no ws"))
            with patch(
                "server.utils.load_config",
                return_value={"agent": {"default_persona": "incident"}},
            ):
                result = await loader.get_workspace_persona(mock_ctx)

        assert result == "incident"

    async def test_fallback_to_researcher(self):
        """Falls back to 'researcher' when all else fails."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)
        loader.current_persona = ""
        mock_ctx = MagicMock(spec=Context)

        with patch(
            "server.workspace_state.WorkspaceRegistry",
        ) as mock_ws:
            mock_ws.get_for_ctx = AsyncMock(side_effect=RuntimeError("no ws"))
            with patch(
                "server.utils.load_config",
                side_effect=RuntimeError("no config"),
            ):
                result = await loader.get_workspace_persona(mock_ctx)

        assert result == "researcher"


# ---------------------------------------------------------------------------
# Tests for PersonaLoader.set_workspace_persona
# ---------------------------------------------------------------------------


class TestSetWorkspacePersona:
    """Tests for set_workspace_persona."""

    async def test_sets_persona_on_workspace(self):
        """Sets persona and clears filter cache."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)
        mock_ctx = MagicMock(spec=Context)

        mock_ws_state = MagicMock(spec=WorkspaceState)

        with patch(
            "server.workspace_state.WorkspaceRegistry",
        ) as mock_ws:
            mock_ws.get_for_ctx = AsyncMock(return_value=mock_ws_state)
            await loader.set_workspace_persona(mock_ctx, "devops")

        assert mock_ws_state.persona == "devops"
        mock_ws_state.clear_filter_cache.assert_called_once()

    async def test_handles_exception(self):
        """Handles exception without raising."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)
        mock_ctx = MagicMock(spec=Context)

        with patch(
            "server.workspace_state.WorkspaceRegistry",
        ) as mock_ws:
            mock_ws.get_for_ctx = AsyncMock(side_effect=RuntimeError("boom"))
            await loader.set_workspace_persona(mock_ctx, "devops")
            # Test verifies no exception is raised
        assert True


# ---------------------------------------------------------------------------
# Tests for PersonaLoader.get_workspace_status
# ---------------------------------------------------------------------------


class TestGetWorkspaceStatus:
    """Tests for get_workspace_status."""

    async def test_returns_workspace_status(self):
        """Returns workspace-specific status."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)
        loader.current_persona = "global_persona"
        loader.loaded_modules = {"mod1", "mod2"}
        loader.set_tool_module_map({"t1": "mod1", "t2": "mod2"})
        mock_ctx = MagicMock(spec=Context)

        mock_ws_state = MagicMock(spec=WorkspaceState)
        mock_ws_state.workspace_uri = "file:///workspace"
        mock_ws_state.persona = "devops"
        mock_ws_state.project = "my-project"
        mock_ws_state.active_tools = {"tool_a", "tool_b"}

        with patch(
            "server.workspace_state.WorkspaceRegistry",
        ) as mock_ws:
            mock_ws.get_for_ctx = AsyncMock(return_value=mock_ws_state)
            status = await loader.get_workspace_status(mock_ctx)

        assert status["workspace_uri"] == "file:///workspace"
        assert status["persona"] == "devops"
        assert status["project"] == "my-project"
        assert status["global_persona"] == "global_persona"
        assert status["tool_count"] == 2

    async def test_fallback_to_get_status(self):
        """Falls back to get_status() on exception."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)
        loader.current_persona = "fallback"
        mock_ctx = MagicMock(spec=Context)

        with patch(
            "server.workspace_state.WorkspaceRegistry",
        ) as mock_ws:
            mock_ws.get_for_ctx = AsyncMock(side_effect=RuntimeError("no ws"))
            status = await loader.get_workspace_status(mock_ctx)

        assert status["current_persona"] == "fallback"
        assert "workspace_uri" not in status


# ---------------------------------------------------------------------------
# Tests for PersonaLoader.load_persona_config error handling
# ---------------------------------------------------------------------------


class TestPersonaLoaderErrorsAndStatus:
    """Tests for load_persona_config error handling and populated status."""

    def test_yaml_parse_error(self, tmp_path):
        """Returns None on YAML parse error."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)

        bad_yaml = tmp_path / "bad.yaml"
        bad_yaml.write_text("{{invalid yaml:::")

        with patch("server.persona_loader.PERSONAS_DIR", tmp_path):
            result = loader.load_persona_config("bad")

        assert result is None

    def test_status_reflects_loaded_state(self):
        """Status reflects loaded modules and tools."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)
        loader.current_persona = "devops"
        loader.loaded_modules = {"mod1", "mod2"}
        loader.set_tool_module_map({"tool_a": "mod1", "tool_b": "mod2", "tool_c": "mod1"})

        status = loader.get_status()
        assert status["current_persona"] == "devops"
        assert len(status["loaded_modules"]) == 2
        assert status["tool_count"] == 3
        assert sorted(status["tools"]) == ["tool_a", "tool_b", "tool_c"]

    async def test_switch_persona_keeps_state_when_post_hooks_fail(self, tmp_path):
        """Failures in workspace/toast hooks after tool load must not abort switch_persona."""
        mock_server = MagicMock(spec=FastMCP)
        mock_server.list_tools = AsyncMock(return_value=[])
        loader = PersonaLoader(mock_server)
        mock_ctx = MagicMock(spec=Context)
        mock_ctx.session = MagicMock()
        mock_ctx.session.send_tool_list_changed = AsyncMock(side_effect=RuntimeError("notify down"))

        persona_yaml = tmp_path / "safe.yaml"
        persona_yaml.write_text("description: Safe\ntools: []\npersona: inline context\n", encoding="utf-8")

        with (
            patch("server.persona_loader.PERSONAS_DIR", tmp_path),
            patch("server.workspace_state.WorkspaceRegistry") as mock_ws,
            patch(
                "tool_modules.aa_workflow.src.notification_emitter.notify_persona_loaded",
                side_effect=OSError("toast failed"),
            ),
        ):
            mock_ws.get_for_ctx = AsyncMock(side_effect=RuntimeError("ws down"))
            result = await loader.switch_persona("safe", mock_ctx)

        assert result["success"] is True
        assert loader.current_persona == "safe"
        assert result["persona_context"] == "inline context"
