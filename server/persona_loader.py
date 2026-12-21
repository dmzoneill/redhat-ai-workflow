"""Dynamic Persona Loader - Switch tools at runtime.

Enables loading different persona toolsets mid-session by:
1. Removing current tools (except core workflow tools)
2. Loading new persona's tool modules
3. Notifying the client that tools changed

This module is workspace-aware: persona state is stored per-workspace
in the WorkspaceRegistry, allowing different Cursor chats to have
different active personas.

Usage:
    from .persona_loader import PersonaLoader

    loader = PersonaLoader(server)
    await loader.switch_persona("devops", ctx)  # ctx provides workspace context
"""

import asyncio
import importlib.util
import logging
import traceback
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable

import yaml
from mcp.shared.exceptions import MCPError

from server import utils as server_utils
from server import workspace_state
from server.workspace_model import set_loader_getter
from tool_modules.aa_workflow.src import notification_emitter
from tool_modules.common.errors import COMMON_ERRORS

from .protocols import is_tool_module, validate_tool_module
from .tool_paths import (
    PROJECT_DIR,
    TOOL_MODULES_DIR,
    TOOLS_BASIC_FILE,
    TOOLS_CORE_FILE,
    TOOLS_EXTRA_FILE,
    TOOLS_FILE,
    TOOLS_STYLE_FILE,
    get_tools_file_path,
)

if TYPE_CHECKING:
    from fastmcp import Context, FastMCP

logger = logging.getLogger(__name__)

PERSONAS_DIR = PROJECT_DIR / "personas"

# Recoverable errors during dynamic module loading, tool toggling, and workspace/notification hooks.
LOADER_ERRORS: tuple[type[Exception], ...] = (*COMMON_ERRORS, ImportError, yaml.YAMLError, MCPError)


@runtime_checkable
class RemovableToolServer(Protocol):
    """Server surface supporting listing and removing registered tools."""

    async def list_tools(self) -> Any:
        """Return currently registered tools."""

    def remove_tool(self, name: str) -> Any:
        """Remove a registered tool by name."""


@dataclass
class _LoaderState:
    """Module-level singleton state for cached tool modules and global loader."""

    discovered_modules: set[str] | None = None
    loader: "PersonaLoader | None" = None


_STATE = _LoaderState()


def discover_tool_modules() -> set[str]:
    """Dynamically discover available tool modules from the tool_modules directory.

    Scans for:
    - Base modules: aa_*/src/tools.py or aa_*/src/tools_basic.py or aa_*/src/tools_core.py
    - Core variants: aa_*/src/tools_core.py -> module_core
    - Basic variants: aa_*/src/tools_basic.py -> module_basic
    - Extra variants: aa_*/src/tools_extra.py -> module_extra
    - Style variants: aa_*/src/tools_style.py -> module_style

    Returns:
        Set of available module names (e.g., {'git', 'git_core', 'git_basic', 'git_extra', ...})
    """
    modules: set[str] = set()

    if not TOOL_MODULES_DIR.exists():
        logger.warning("Tool modules directory not found: %s", TOOL_MODULES_DIR)
        return modules

    for module_dir in TOOL_MODULES_DIR.iterdir():
        if not module_dir.is_dir() or not module_dir.name.startswith("aa_"):
            continue

        base_name = module_dir.name[3:]
        src_dir = module_dir / "src"
        if not src_dir.exists():
            continue

        tools_py = src_dir / TOOLS_FILE
        tools_core_py = src_dir / TOOLS_CORE_FILE
        tools_basic_py = src_dir / TOOLS_BASIC_FILE
        tools_extra_py = src_dir / TOOLS_EXTRA_FILE
        tools_style_py = src_dir / TOOLS_STYLE_FILE

        if tools_py.exists() or tools_core_py.exists() or tools_basic_py.exists():
            modules.add(base_name)
        if tools_core_py.exists():
            modules.add(f"{base_name}_core")
        if tools_basic_py.exists():
            modules.add(f"{base_name}_basic")
        if tools_extra_py.exists():
            modules.add(f"{base_name}_extra")
        if tools_style_py.exists():
            modules.add(f"{base_name}_style")

    logger.debug("Discovered %s tool modules: %s", len(modules), sorted(modules))
    return modules


def get_available_modules() -> set[str]:
    """Get available tool modules, discovering them if needed."""
    if _STATE.discovered_modules is None:
        _STATE.discovered_modules = discover_tool_modules()
    return _STATE.discovered_modules


def is_valid_module(module_name: str) -> bool:
    """Check if a module name is valid (exists in tool_modules)."""
    return module_name in get_available_modules()


# Core tools that should never be removed
CORE_TOOLS = {
    "persona_load",
    "persona_list",
    "session_start",
    "debug_tool",
    # Unified memory abstraction tools
    "memory_ask",
    "memory_search",
    "memory_store",
    "memory_health",
    "memory_list_adapters",
}


def _load_persona_context(persona_name: str, config: dict[str, Any]) -> str:
    """Load persona markdown/inline instructions and optional persona_append."""
    persona_ref = config.get("persona", "")
    persona = ""

    if persona_ref.endswith(".md"):
        persona_path = PERSONAS_DIR.parent / persona_ref
        if persona_path.exists():
            persona = persona_path.read_text(encoding="utf-8")
    elif persona_ref:
        persona = persona_ref
    else:
        persona_file = PERSONAS_DIR / f"{persona_name}.md"
        if persona_file.exists():
            persona = persona_file.read_text(encoding="utf-8")

    persona_append = config.get("persona_append", "")
    if persona_append:
        persona = persona + "\n" + persona_append

    return persona


def _emit_persona_failed(persona_name: str, reason: str) -> None:
    """Best-effort toast notification when persona loading fails."""
    try:
        notification_emitter.notify_persona_failed(persona_name, reason)
    except LOADER_ERRORS as exc:
        logger.debug("Suppressed error: %s", exc)


class PersonaLoader:
    """Manages dynamic persona/tool loading."""

    def __init__(self, server: "FastMCP"):
        self.server = server
        self.current_persona: str = ""
        self.loaded_modules: set[str] = set()
        self._tool_to_module: dict[str, str] = {}
        self._state_lock = asyncio.Lock()

    @property
    def tool_to_module(self) -> dict[str, str]:
        """Return a copy of the tool-to-module mapping."""
        return self._tool_to_module.copy()

    def set_tool_module_map(self, tool_to_module: dict[str, str]) -> None:
        """Replace the tool-to-module mapping (used during server startup)."""
        self._tool_to_module = tool_to_module.copy()

    def _remove_server_tool(self, tool_name: str) -> bool:
        """Remove a single tool from the MCP server when supported."""
        if not isinstance(self.server, RemovableToolServer):
            logger.warning("Server %s does not support remove_tool(%s)", type(self.server).__name__, tool_name)
            return False
        self.server.remove_tool(tool_name)
        return True

    def load_persona_config(self, persona_name: str) -> dict[str, Any] | None:
        """Load persona configuration from YAML file."""
        persona_file = PERSONAS_DIR / f"{persona_name}.yaml"
        if not persona_file.exists():
            return None

        try:
            with open(persona_file, encoding="utf-8") as handle:
                return cast(dict[str, Any], yaml.safe_load(handle))
        except (yaml.YAMLError, OSError) as exc:
            logger.error("Failed to load persona config %s: %s", persona_name, exc)
            return None

    async def _load_tool_module(self, module_name: str) -> list[str]:
        """Load a tool module and return list of tool names added."""
        tools_file = get_tools_file_path(module_name)

        if not tools_file.exists():
            logger.warning("Tools file not found: %s", tools_file)
            return []

        try:
            spec = importlib.util.spec_from_file_location(f"aa_{module_name}_tools_dynamic", tools_file)
            if spec is None or spec.loader is None:
                return []

            module = importlib.util.module_from_spec(spec)
            tools_before = {tool.name for tool in await self.server.list_tools()}
            spec.loader.exec_module(module)

            if not is_tool_module(module):
                logger.warning("Module %s does not implement ToolModuleProtocol", module_name)
                return []

            for error in validate_tool_module(module, module_name):
                logger.warning("Tool module validation: %s", error)

            module.register_tools(self.server)

            tools_after = {tool.name for tool in await self.server.list_tools()}
            new_tool_names = list(tools_after - tools_before)

            async with self._state_lock:
                for tool_name in new_tool_names:
                    self._tool_to_module[tool_name] = module_name
                self.loaded_modules.add(module_name)

            logger.info("Loaded %s: %s tools", module_name, len(new_tool_names))
            return new_tool_names

        except LOADER_ERRORS as exc:
            logger.error("Error loading %s: %s", module_name, exc)
            return []

    async def _unload_module_tools(self, module_name: str) -> int:
        """Remove all tools from a specific module."""
        async with self._state_lock:
            tools_to_remove = [
                name for name, mod in self._tool_to_module.items() if mod == module_name and name not in CORE_TOOLS
            ]

            for tool_name in tools_to_remove:
                try:
                    if self._remove_server_tool(tool_name):
                        del self._tool_to_module[tool_name]
                except LOADER_ERRORS as exc:
                    logger.warning("Failed to remove tool %s: %s", tool_name, exc)

            self.loaded_modules.discard(module_name)

        return len(tools_to_remove)

    async def _clear_non_core_tools(self) -> int:
        """Remove all tools except core ones."""
        all_tools = list(await self.server.list_tools())
        removed = 0

        for tool in all_tools:
            tool_name = tool.name if hasattr(tool, "name") else str(tool)
            if tool_name not in CORE_TOOLS:
                try:
                    if self._remove_server_tool(tool_name):
                        removed += 1
                except LOADER_ERRORS as exc:
                    logger.warning("Failed to remove %s: %s", tool_name, exc)

        async with self._state_lock:
            self._tool_to_module.clear()
            self.loaded_modules.clear()

        return removed

    async def _update_workspace_session(
        self,
        persona_name: str,
        loaded_count: int,
        ctx: "Context",
    ) -> None:
        """Update active session and persist workspace persona state."""
        try:
            ws_state = await workspace_state.WorkspaceRegistry.get_for_ctx(ctx)

            session = ws_state.get_active_session()
            if session:
                old_persona = session.persona
                session.persona = persona_name
                session.static_tool_count = loaded_count
                logger.info(
                    "Updated session %s: persona '%s' -> '%s', tools: %s",
                    session.session_id[:8],
                    old_persona,
                    persona_name,
                    loaded_count,
                )
            else:
                session = ws_state.create_session(persona=persona_name)
                session.static_tool_count = loaded_count
                logger.info(
                    "Created session %s with persona '%s', tools: %s",
                    session.session_id[:8],
                    persona_name,
                    loaded_count,
                )

            ws_state.clear_filter_cache()
            workspace_state.update_persona_tool_count(persona_name, loaded_count)

            logger.info(
                "Set persona '%s' for workspace %s with %s tools",
                persona_name,
                ws_state.workspace_uri,
                loaded_count,
            )
            workspace_state.WorkspaceRegistry.save_to_disk()
        except LOADER_ERRORS as exc:
            logger.warning("Failed to update workspace state: %s", exc)
            logger.warning(traceback.format_exc())

    async def _notify_persona_change(
        self,
        persona_name: str,
        loaded_count: int,
        ctx: "Context",
    ) -> None:
        """Notify MCP client and UI toast emitter about a persona switch."""
        try:
            if ctx.session:
                await ctx.session.send_tool_list_changed()
                logger.info("Sent tool_list_changed notification")
        except LOADER_ERRORS as exc:
            logger.warning("Failed to send notification: %s", exc)

        try:
            notification_emitter.notify_persona_loaded(persona_name, loaded_count)
        except LOADER_ERRORS as exc:
            logger.debug("Failed to emit persona notification: %s", exc)

    async def switch_persona(self, persona_name: str, ctx: "Context") -> dict[str, Any]:
        """Switch to a different persona, loading its tools.

        Loads and validates configuration and persona context before modifying active
        tools so a read/config failure cannot leave tools cleared. Post-switch workspace
        and notification hooks run only after the persona switch is complete.
        """
        config = self.load_persona_config(persona_name)
        if not config:
            _emit_persona_failed(persona_name, "Persona not found")
            return {
                "success": False,
                "error": f"Persona not found: {persona_name}",
                "available": [file.stem for file in PERSONAS_DIR.glob("*.yaml")],
            }

        persona_context = _load_persona_context(persona_name, config)

        removed = await self._clear_non_core_tools()
        logger.info("Removed %s tools from previous persona", removed)

        loaded_tools: list[str] = []
        for module_name in config.get("tools", []):
            if not is_valid_module(module_name):
                logger.warning("Unknown module: %s", module_name)
                continue
            loaded_tools.extend(await self._load_tool_module(module_name))

        self.current_persona = persona_name

        # Post-switch hooks run after tools and current_persona are updated so hook failures
        # cannot leave PersonaLoader half-switched.
        await self._update_workspace_session(persona_name, len(loaded_tools), ctx)
        await self._notify_persona_change(persona_name, len(loaded_tools), ctx)

        return {
            "success": True,
            "persona": persona_name,
            "description": config.get("description", ""),
            "modules_loaded": list(self.loaded_modules),
            "tool_count": len(loaded_tools),
            "persona_context": persona_context,
        }

    async def get_workspace_persona(self, ctx: "Context") -> str:
        """Get the persona for the current workspace."""
        try:
            ws_state = await workspace_state.WorkspaceRegistry.get_for_ctx(ctx)
            return str(ws_state.persona)
        except LOADER_ERRORS:
            if self.current_persona:
                return self.current_persona
            try:
                cfg = server_utils.load_config()
                return str(cfg.get("agent", {}).get("default_persona", "researcher"))
            except LOADER_ERRORS:
                return "researcher"

    async def set_workspace_persona(self, ctx: "Context", persona_name: str) -> None:
        """Set the persona for the current workspace without loading tools."""
        try:
            ws_state = await workspace_state.WorkspaceRegistry.get_for_ctx(ctx)
            ws_state.persona = persona_name
            ws_state.clear_filter_cache()
            logger.debug("Set workspace persona to '%s'", persona_name)
        except LOADER_ERRORS as exc:
            logger.warning("Failed to set workspace persona: %s", exc)

    def get_status(self) -> dict[str, Any]:
        """Get current persona loader status (global)."""
        return {
            "current_persona": self.current_persona,
            "loaded_modules": list(self.loaded_modules),
            "tool_count": len(self._tool_to_module),
            "tools": list(self._tool_to_module.keys()),
        }

    async def get_workspace_status(self, ctx: "Context") -> dict[str, Any]:
        """Get persona loader status for the current workspace."""
        try:
            ws_state = await workspace_state.WorkspaceRegistry.get_for_ctx(ctx)
            return {
                "workspace_uri": ws_state.workspace_uri,
                "persona": ws_state.persona,
                "project": ws_state.project,
                "active_tools": list(ws_state.active_tools),
                "global_persona": self.current_persona,
                "loaded_modules": list(self.loaded_modules),
                "tool_count": len(self._tool_to_module),
            }
        except LOADER_ERRORS as exc:
            logger.warning("Failed to get workspace status: %s", exc)
            return self.get_status()


def get_loader() -> PersonaLoader | None:
    """Get the global persona loader instance."""
    return _STATE.loader


def init_loader(server: "FastMCP") -> PersonaLoader:
    """Initialize the global persona loader."""
    _STATE.loader = PersonaLoader(server)
    return _STATE.loader


def _resolve_loader() -> PersonaLoader | None:
    """Indirect lookup so workspace_model sees monkeypatched get_loader in tests."""
    return get_loader()


set_loader_getter(_resolve_loader)
