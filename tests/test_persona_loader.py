"""Tests for persona_loader discovery, config, and module management."""

from importlib.machinery import ModuleSpec
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import yaml
from fastmcp import FastMCP
from mcp.types import Tool

from server.persona_loader import (
    CORE_TOOLS,
    PERSONAS_DIR,
    PROJECT_DIR,
    TOOL_MODULES_DIR,
    PersonaLoader,
    discover_tool_modules,
    get_available_modules,
    get_loader,
    init_loader,
    is_valid_module,
)


def _private(obj: Any, attr: str) -> Any:
    """Access a private helper on obj in unit tests."""
    return getattr(obj, attr)


class TestPaths:
    """Tests for path constants."""

    def test_servers_dir_exists(self):
        """TOOL_MODULES_DIR should point to tool_modules directory."""
        assert TOOL_MODULES_DIR.exists(), f"TOOL_MODULES_DIR does not exist: {TOOL_MODULES_DIR}"
        assert TOOL_MODULES_DIR.name == "tool_modules"

    def test_project_dir_exists(self):
        """PROJECT_DIR should point to project root."""
        assert PROJECT_DIR.exists(), f"PROJECT_DIR does not exist: {PROJECT_DIR}"

    def test_personas_dir_exists(self):
        """PERSONAS_DIR should point to personas directory."""
        assert PERSONAS_DIR.exists(), f"PERSONAS_DIR does not exist: {PERSONAS_DIR}"
        assert PERSONAS_DIR.name == "personas"


class TestToolModuleDiscovery:
    """Tests for dynamic tool module discovery."""

    def test_discover_tool_modules_not_empty(self):
        """discover_tool_modules should find modules."""
        modules = discover_tool_modules()
        assert len(modules) > 0

    def test_expected_modules_discovered(self):
        """Expected core modules should be discovered."""
        modules = get_available_modules()
        expected = ["git", "jira", "gitlab", "k8s", "workflow"]
        for module in expected:
            assert module in modules, f"Missing module: {module}"

    def test_basic_extra_variants_discovered(self):
        """Should discover _basic and _extra variants."""
        modules = get_available_modules()
        # Check that at least some _basic and _extra variants exist
        basic_modules = [m for m in modules if m.endswith("_basic")]
        extra_modules = [m for m in modules if m.endswith("_extra")]
        assert len(basic_modules) > 0, "No _basic modules found"
        assert len(extra_modules) > 0, "No _extra modules found"

    def test_is_valid_module(self):
        """is_valid_module should correctly validate modules."""
        assert is_valid_module("workflow") is True
        assert is_valid_module("k8s_basic") is True
        assert is_valid_module("nonexistent_module_xyz") is False


class TestCoreTools:
    """Tests for CORE_TOOLS constant."""

    def test_core_tools_not_empty(self):
        """CORE_TOOLS should have entries."""
        assert len(CORE_TOOLS) > 0

    def test_expected_core_tools(self):
        """Expected core tools should be present."""
        expected = ["persona_load", "session_start"]
        for tool in expected:
            assert tool in CORE_TOOLS, f"Missing core tool: {tool}"


class TestPersonaLoaderInit:
    """Tests for PersonaLoader initialization."""

    def test_init_with_server(self):
        """Should initialize with a server instance."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)

        assert loader.server == mock_server
        assert loader.current_persona == ""
        assert loader.loaded_modules == set()
        assert not loader.tool_to_module

    def test_init_starts_with_empty_status(self):
        """Fresh PersonaLoader should report zero tools in status."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)
        assert loader.get_status()["tool_count"] == 0


class TestLoadPersonaConfig:
    """Tests for load_persona_config method."""

    def test_load_existing_persona(self):
        """Should load config for existing persona."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)

        # Check that developer persona exists and can be loaded
        if (PERSONAS_DIR / "developer.yaml").exists():
            config = loader.load_persona_config("developer")
            assert config is not None
            assert isinstance(config, dict)

    def test_load_nonexistent_persona(self):
        """Should return None for nonexistent persona."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)

        config = loader.load_persona_config("nonexistent_persona_xyz")
        assert config is None


class TestPersonaLoaderGetStatus:
    """Tests for get_status method."""

    def test_get_status_empty(self):
        """Should return empty status for fresh loader."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)

        status = loader.get_status()
        assert status["current_persona"] == ""
        assert not status["loaded_modules"]
        assert status["tool_count"] == 0
        assert not status["tools"]

    def test_set_tool_module_map_copies_mapping(self):
        """set_tool_module_map should copy input and tool_to_module should return a copy."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)
        source = {"git_status": "git", "jira_list": "jira"}
        loader.set_tool_module_map(source)
        source["extra"] = "other"

        assert loader.tool_to_module == {"git_status": "git", "jira_list": "jira"}
        snapshot = loader.tool_to_module
        snapshot["mutated"] = "bad"
        assert "mutated" not in loader.tool_to_module


class TestPersonaFiles:
    """Tests for persona YAML files."""

    def test_expected_personas_exist(self):
        """Expected persona files should exist."""
        expected_personas = ["developer", "devops", "incident", "release"]
        for persona in expected_personas:
            persona_file = PERSONAS_DIR / f"{persona}.yaml"
            assert persona_file.exists(), f"Missing persona file: {persona}.yaml"

    def test_personas_have_valid_tools(self):
        """Persona configs should reference valid tool modules."""
        available_modules = get_available_modules()

        for persona_file in PERSONAS_DIR.glob("*.yaml"):
            with open(persona_file, encoding="utf-8") as f:
                config = yaml.safe_load(f)

            tools = config.get("tools", [])
            for tool in tools:
                assert tool in available_modules, f"Persona {persona_file.stem} references unknown module: {tool}"


class TestGlobalLoader:
    """Tests for global loader functions."""

    def test_get_loader_initial(self):
        """get_loader should return None initially."""
        # Note: This could be non-None if other tests ran first
        # Just verify it returns without error
        result = get_loader()
        assert result is None or isinstance(result, PersonaLoader)

    def test_init_loader(self):
        """init_loader should create and return loader."""
        mock_server = MagicMock(spec=FastMCP)
        loader = init_loader(mock_server)

        assert isinstance(loader, PersonaLoader)
        assert loader.server == mock_server

        # Global should now be set
        assert get_loader() == loader


# ---------------------------------------------------------------------------
# Tests for discover_tool_modules edge cases
# ---------------------------------------------------------------------------


class TestDiscoverToolModulesEdgeCases:
    """Edge case tests for discover_tool_modules."""

    def test_missing_tool_modules_dir(self, tmp_path):
        """Returns empty set when TOOL_MODULES_DIR does not exist."""
        with patch("server.persona_loader.TOOL_MODULES_DIR", tmp_path / "nonexistent"):
            modules = discover_tool_modules()
        assert modules == set()

    def test_skips_non_aa_directories(self, tmp_path):
        """Skips directories not starting with 'aa_'."""
        (tmp_path / "not_aa_module" / "src").mkdir(parents=True)
        (tmp_path / "not_aa_module" / "src" / "tools.py").touch()
        with patch("server.persona_loader.TOOL_MODULES_DIR", tmp_path):
            modules = discover_tool_modules()
        assert len(modules) == 0

    def test_skips_dir_without_src(self, tmp_path):
        """Skips aa_ directories without src subdirectory."""
        (tmp_path / "aa_nosrc").mkdir()
        with patch("server.persona_loader.TOOL_MODULES_DIR", tmp_path):
            modules = discover_tool_modules()
        assert len(modules) == 0

    def test_discovers_all_variants(self, tmp_path):
        """Discovers base, _core, _basic, _extra, and _style variants."""
        src = tmp_path / "aa_test" / "src"
        src.mkdir(parents=True)
        (src / "tools.py").touch()
        (src / "tools_core.py").touch()
        (src / "tools_basic.py").touch()
        (src / "tools_extra.py").touch()
        (src / "tools_style.py").touch()

        with patch("server.persona_loader.TOOL_MODULES_DIR", tmp_path):
            modules = discover_tool_modules()

        assert "test" in modules
        assert "test_core" in modules
        assert "test_basic" in modules
        assert "test_extra" in modules
        assert "test_style" in modules

    def test_base_discovered_from_core_only(self, tmp_path):
        """Base module discovered when only tools_core.py exists."""
        src = tmp_path / "aa_mymod" / "src"
        src.mkdir(parents=True)
        (src / "tools_core.py").touch()

        with patch("server.persona_loader.TOOL_MODULES_DIR", tmp_path):
            modules = discover_tool_modules()

        assert "mymod" in modules
        assert "mymod_core" in modules

    def test_base_discovered_from_basic_only(self, tmp_path):
        """Base module discovered when only tools_basic.py exists."""
        src = tmp_path / "aa_simple" / "src"
        src.mkdir(parents=True)
        (src / "tools_basic.py").touch()

        with patch("server.persona_loader.TOOL_MODULES_DIR", tmp_path):
            modules = discover_tool_modules()

        assert "simple" in modules
        assert "simple_basic" in modules

    def test_skips_files_in_tool_modules_dir(self, tmp_path):
        """Skips regular files (not dirs) in tool_modules directory."""
        (tmp_path / "aa_file.py").touch()
        with patch("server.persona_loader.TOOL_MODULES_DIR", tmp_path):
            modules = discover_tool_modules()
        assert len(modules) == 0


# ---------------------------------------------------------------------------
# Tests for PersonaLoader._load_tool_module
# ---------------------------------------------------------------------------


class TestLoadToolModule:
    """Tests for _load_tool_module."""

    async def test_nonexistent_tools_file(self, tmp_path):
        """Returns empty list for nonexistent tools file."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)

        with patch(
            "server.persona_loader.get_tools_file_path",
            return_value=tmp_path / "nonexistent.py",
        ):
            result = await _private(loader, "_load_tool_module")("fake_module")
        assert result == []

    async def test_spec_is_none(self, tmp_path):
        """Returns empty list when importlib spec is None."""
        tools_file = tmp_path / "tools.py"
        tools_file.write_text("# empty")

        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)

        with (
            patch(
                "server.persona_loader.get_tools_file_path",
                return_value=tools_file,
            ),
            patch(
                "importlib.util.spec_from_file_location",
                return_value=None,
            ),
        ):
            result = await _private(loader, "_load_tool_module")("test_mod")
        assert result == []

    async def test_module_not_tool_module(self, tmp_path):
        """Returns empty list when module does not implement ToolModuleProtocol."""
        tools_file = tmp_path / "tools.py"
        tools_file.write_text("x = 1\n")

        mock_server = MagicMock(spec=FastMCP)
        mock_server.list_tools = AsyncMock(return_value=[])
        loader = PersonaLoader(mock_server)

        mock_spec = MagicMock(spec=ModuleSpec)
        mock_spec.loader = MagicMock()

        with (
            patch(
                "server.persona_loader.get_tools_file_path",
                return_value=tools_file,
            ),
            patch(
                "importlib.util.spec_from_file_location",
                return_value=mock_spec,
            ),
            patch(
                "importlib.util.module_from_spec",
                return_value=MagicMock(spec=[]),
            ),
            patch(
                "server.persona_loader.is_tool_module",
                return_value=False,
            ),
        ):
            result = await _private(loader, "_load_tool_module")("bad_mod")
        assert result == []

    async def test_successful_module_load(self, tmp_path):
        """Successfully loads module and tracks tools."""
        tools_file = tmp_path / "tools.py"
        tools_file.write_text("def register_tools(server): pass\n")

        mock_server = MagicMock(spec=FastMCP)

        tool_before = MagicMock(spec=Tool)
        tool_before.name = "existing_tool"
        tool_after_1 = MagicMock(spec=Tool)
        tool_after_1.name = "existing_tool"
        tool_after_2 = MagicMock(spec=Tool)
        tool_after_2.name = "new_tool_1"
        tool_after_3 = MagicMock(spec=Tool)
        tool_after_3.name = "new_tool_2"

        mock_server.list_tools = AsyncMock(
            side_effect=[
                [tool_before],
                [tool_after_1, tool_after_2, tool_after_3],
            ]
        )
        loader = PersonaLoader(mock_server)

        mock_module = MagicMock()
        mock_module.register_tools = MagicMock()
        mock_spec = MagicMock(spec=ModuleSpec)
        mock_spec.loader = MagicMock()

        with (
            patch(
                "server.persona_loader.get_tools_file_path",
                return_value=tools_file,
            ),
            patch(
                "importlib.util.spec_from_file_location",
                return_value=mock_spec,
            ),
            patch(
                "importlib.util.module_from_spec",
                return_value=mock_module,
            ),
            patch(
                "server.persona_loader.is_tool_module",
                return_value=True,
            ),
            patch(
                "server.persona_loader.validate_tool_module",
                return_value=[],
            ),
        ):
            result = await _private(loader, "_load_tool_module")("test_mod")

        assert sorted(result) == ["new_tool_1", "new_tool_2"]
        assert "test_mod" in loader.loaded_modules
        assert loader.tool_to_module["new_tool_1"] == "test_mod"
        assert loader.tool_to_module["new_tool_2"] == "test_mod"

    async def test_load_module_with_validation_warnings(self, tmp_path):
        """Validation warnings are logged but don't prevent loading."""
        tools_file = tmp_path / "tools.py"
        tools_file.write_text("def register_tools(server): pass\n")

        mock_server = MagicMock(spec=FastMCP)
        mock_server.list_tools = AsyncMock(return_value=[])
        loader = PersonaLoader(mock_server)

        mock_module = MagicMock()
        mock_spec = MagicMock(spec=ModuleSpec)
        mock_spec.loader = MagicMock()

        with (
            patch(
                "server.persona_loader.get_tools_file_path",
                return_value=tools_file,
            ),
            patch(
                "importlib.util.spec_from_file_location",
                return_value=mock_spec,
            ),
            patch(
                "importlib.util.module_from_spec",
                return_value=mock_module,
            ),
            patch(
                "server.persona_loader.is_tool_module",
                return_value=True,
            ),
            patch(
                "server.persona_loader.validate_tool_module",
                return_value=["warn: something"],
            ),
        ):
            await _private(loader, "_load_tool_module")("warn_mod")

        # Module loaded despite warnings
        assert "warn_mod" in loader.loaded_modules

    async def test_load_module_exception(self, tmp_path):
        """Exception during module load returns empty list."""
        tools_file = tmp_path / "tools.py"
        tools_file.write_text("raise RuntimeError('boom')\n")

        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)

        with (
            patch(
                "server.persona_loader.get_tools_file_path",
                return_value=tools_file,
            ),
            patch(
                "importlib.util.spec_from_file_location",
                side_effect=RuntimeError("import failed"),
            ),
        ):
            result = await _private(loader, "_load_tool_module")("broken_mod")
        assert result == []


# ---------------------------------------------------------------------------
# Tests for PersonaLoader._unload_module_tools
# ---------------------------------------------------------------------------


class TestUnloadModuleTools:
    """Tests for _unload_module_tools."""

    async def test_removes_module_tools(self):
        """Removes tools belonging to a module."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)
        loader.set_tool_module_map(
            {
                "tool_a": "mod1",
                "tool_b": "mod1",
                "tool_c": "mod2",
            }
        )
        loader.loaded_modules = {"mod1", "mod2"}

        count = await _private(loader, "_unload_module_tools")("mod1")
        assert count == 2
        mock_server.remove_tool.assert_any_call("tool_a")
        mock_server.remove_tool.assert_any_call("tool_b")
        assert "tool_a" not in loader.tool_to_module
        assert "tool_b" not in loader.tool_to_module
        assert "tool_c" in loader.tool_to_module
        assert "mod1" not in loader.loaded_modules

    async def test_does_not_remove_core_tools(self):
        """Core tools are never removed."""
        mock_server = MagicMock(spec=FastMCP)
        loader = PersonaLoader(mock_server)
        loader.set_tool_module_map(
            {
                "persona_load": "mod1",
                "regular_tool": "mod1",
            }
        )
        loader.loaded_modules = {"mod1"}

        count = await _private(loader, "_unload_module_tools")("mod1")
        assert count == 1  # Only regular_tool removed
        assert "persona_load" in loader.tool_to_module

    async def test_handles_remove_failure(self):
        """Handles failure when removing a tool."""
        mock_server = MagicMock(spec=FastMCP)
        mock_server.remove_tool.side_effect = RuntimeError("remove failed")
        loader = PersonaLoader(mock_server)
        loader.set_tool_module_map({"tool_a": "mod1"})
        loader.loaded_modules = {"mod1"}

        count = await _private(loader, "_unload_module_tools")("mod1")
        assert count == 1  # Attempted to remove 1 tool
        assert "mod1" not in loader.loaded_modules


# ---------------------------------------------------------------------------
# Tests for PersonaLoader._clear_non_core_tools
# ---------------------------------------------------------------------------


class TestClearNonCoreTools:
    """Tests for _clear_non_core_tools."""

    async def test_clears_all_non_core(self):
        """Removes all tools except core ones."""
        mock_server = MagicMock(spec=FastMCP)

        tool_core = MagicMock(spec=Tool)
        tool_core.name = "persona_load"
        tool_regular = MagicMock(spec=Tool)
        tool_regular.name = "custom_tool"
        tool_regular2 = MagicMock(spec=Tool)
        tool_regular2.name = "another_tool"

        mock_server.list_tools = AsyncMock(return_value=[tool_core, tool_regular, tool_regular2])
        loader = PersonaLoader(mock_server)
        loader.set_tool_module_map({"custom_tool": "mod1", "another_tool": "mod2"})
        loader.loaded_modules = {"mod1", "mod2"}

        removed = await _private(loader, "_clear_non_core_tools")()
        assert removed == 2
        assert not loader.tool_to_module
        assert loader.loaded_modules == set()

    async def test_handles_tool_without_name_attr(self):
        """Handles tool objects without .name attribute."""
        mock_server = MagicMock(spec=FastMCP)

        tool_str = "some_tool_string"
        mock_server.list_tools = AsyncMock(return_value=[tool_str])
        loader = PersonaLoader(mock_server)

        removed = await _private(loader, "_clear_non_core_tools")()
        assert removed == 1

    async def test_handles_remove_exception(self):
        """Handles exception when removing tools."""
        mock_server = MagicMock(spec=FastMCP)

        tool = MagicMock(spec=Tool)
        tool.name = "bad_tool"
        mock_server.list_tools = AsyncMock(return_value=[tool])
        mock_server.remove_tool.side_effect = RuntimeError("oops")
        loader = PersonaLoader(mock_server)

        removed = await _private(loader, "_clear_non_core_tools")()
        assert removed == 0  # Failed to remove


# ---------------------------------------------------------------------------
# Tests for PersonaLoader.switch_persona
# ---------------------------------------------------------------------------
