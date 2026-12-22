"""MCP Server - Main Entry Point.

This module provides the MCP server infrastructure that loads tool modules dynamically.
Tool modules are plugins in the tool_modules/ directory.

Usage:
    # Run with specific tools:
    python -m server --tools git,jira,gitlab

    # Run all tools (may exceed tool limits!):
    python -m server --all

    # Run with a persona config (recommended - stays under tool limits):
    python -m server --agent devops

    # Disable scheduler:
    python -m server --agent developer --no-scheduler
"""

import argparse
import asyncio
import importlib
import importlib.util
import logging
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import yaml
from fastmcp import FastMCP

from tool_modules.common.errors import COMMON_ERRORS

# Import shared path resolution utilities
from .tool_paths import PROJECT_DIR, TOOL_MODULES_DIR, get_tools_file_path

SERVER_ERRORS: tuple[type[Exception], ...] = (*COMMON_ERRORS, ImportError, yaml.YAMLError)


def get_available_modules() -> set[str]:
    """Dynamically discover available tool modules from the tool_modules directory.

    Uses the same discovery logic as persona_loader to ensure consistency.
    """
    persona_loader = importlib.import_module("server.persona_loader")
    return cast(set[str], persona_loader.get_available_modules())


def is_valid_module(module_name: str) -> bool:
    """Check if a module name is valid (exists in tool_modules)."""
    return module_name in get_available_modules()


def load_agent_config(agent_name: str) -> list[str] | None:
    """Load tool modules from an agent config file."""
    agent_file = PROJECT_DIR / "personas" / f"{agent_name}.yaml"
    if not agent_file.exists():
        return None

    try:
        with open(agent_file, encoding="utf-8") as handle:
            config = yaml.safe_load(handle)
        return cast(list[str], config.get("tools", []))
    except (yaml.YAMLError, OSError):
        return None


def get_tool_module(name: str):
    """Dynamically load a tool module."""
    module_dir = TOOL_MODULES_DIR / f"aa_{name}"
    if not module_dir.exists():
        return None

    src_path = str(module_dir)
    if src_path not in sys.path:
        sys.path.insert(0, src_path)

    try:
        return importlib.import_module("src.tools")
    except ImportError:
        return None
    finally:
        if src_path in sys.path:
            sys.path.remove(src_path)


def setup_logging() -> logging.Logger:
    """Configure logging for MCP server.

    Logs go to journalctl when running under systemd.
    Format excludes timestamp since journald adds its own.
    Logs to stderr since stdout is reserved for JSON-RPC.
    """
    stream_handler = logging.StreamHandler(sys.stderr)

    logging.basicConfig(
        level=logging.INFO,
        format="%(name)s - %(levelname)s - %(message)s",
        handlers=[stream_handler],
    )
    return logging.getLogger(__name__)


def _get_tool_names_sync(server: FastMCP) -> set[str]:
    """Get tool names from FastMCP server synchronously.

    FastMCP v3 stores tools in providers._components with keys like 'tool:name@version'.
    """
    tool_names: set[str] = set()
    for provider in server.providers:
        components = getattr(provider, "_components", None)
        if components is not None:
            for key in components:
                if key.startswith("tool:"):
                    name = key.split(":")[1].split("@")[0]
                    tool_names.add(name)
    return tool_names


def _load_single_tool_module(tool_name: str, server: FastMCP, tools_before: set[str] | None = None) -> list[str]:
    """Load a single tool module and register its tools."""
    logger = logging.getLogger(__name__)

    tools_file = get_tools_file_path(tool_name)
    if not tools_file.exists():
        logger.warning("Tools file not found: %s", tools_file)
        return []

    spec = importlib.util.spec_from_file_location(f"aa_{tool_name}_tools", tools_file)
    if spec is None or spec.loader is None:
        logger.warning("Could not create spec for %s", tool_name)
        return []

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    if not hasattr(module, "register_tools"):
        logger.warning("Module aa_%s has no register_tools function", tool_name)
        return []

    module.register_tools(server)
    tools_after = _get_tool_names_sync(server)
    new_tools = list(tools_after - (tools_before or set()))
    logger.info("Loaded %s: %d tools", tool_name, len(new_tools))
    return new_tools


def _register_debug_for_module(server: FastMCP, tool_name: str) -> None:
    """Register debug tools for a single loaded module."""
    debuggable = importlib.import_module("server.debuggable")
    tools_file = get_tools_file_path(tool_name)
    if not tools_file.exists():
        return

    spec = importlib.util.spec_from_file_location(f"aa_{tool_name}_tools_debug", tools_file)
    if spec and spec.loader:
        module = importlib.util.module_from_spec(spec)
        debuggable.wrap_all_tools(server, module)


def _setup_debug_tools(server: FastMCP, loaded_modules: list[str], logger: logging.Logger) -> None:
    """Register debug_tool and wrap all loaded tools with auto-fix hints."""
    try:
        debuggable = importlib.import_module("server.debuggable")
        debuggable.register_debug_tool(server)
        for tool_name in loaded_modules:
            _register_debug_for_module(server, tool_name)
        wrapped_count = debuggable.wrap_server_tools_runtime(server)
        logger.info("Registered debug_tool and wrapped %d tools for auto-fixing", wrapped_count)
    except SERVER_ERRORS as exc:
        logger.warning("Could not register debug_tool: %s", exc)


def _setup_persona_loader(
    server: FastMCP,
    loaded_modules: list[str],
    tool_to_module: dict[str, str],
    logger: logging.Logger,
) -> None:
    """Initialize dynamic persona loader with the loaded tool-to-module mapping."""
    try:
        persona_loader = importlib.import_module("server.persona_loader")
        loader = persona_loader.init_loader(server)
        loader.loaded_modules = set(loaded_modules)
        tool_map = tool_to_module.copy()
        loader.set_tool_module_map(tool_map)
        logger.info(
            "Initialized PersonaLoader: %d modules, %d tools",
            len(loader.loaded_modules),
            len(tool_map),
        )
    except SERVER_ERRORS as exc:
        logger.warning("Could not initialize persona loader: %s", exc)


def _restore_workspace_sessions(logger: logging.Logger) -> None:
    """Restore workspace sessions from disk across server restarts."""
    try:
        workspace_state = importlib.import_module("server.workspace_state")
        restored = workspace_state.WorkspaceRegistry.restore_if_empty()
        if restored > 0:
            logger.info("Restored %d session(s) from previous server run", restored)
    except SERVER_ERRORS as exc:
        logger.warning("Could not restore workspace sessions: %s", exc)


def create_mcp_server(
    name: str = "aa_workflow",
    tools: list[str] | None = None,
) -> FastMCP:
    """Create and configure an MCP server with the specified tools."""
    logger = logging.getLogger(__name__)
    server = FastMCP(name)

    available_modules = get_available_modules()
    selected_tools = list(available_modules) if tools is None else tools

    if len(selected_tools) > 128:
        logger.warning("Loading %d tools, may exceed Cursor's limit of 128!", len(selected_tools))

    loaded_modules: list[str] = []
    tool_to_module: dict[str, str] = {}

    for module_name in selected_tools:
        if module_name not in available_modules:
            logger.warning(
                "Unknown tool module: %s. Available: %s",
                module_name,
                sorted(available_modules),
            )
            continue

        try:
            tools_before = _get_tool_names_sync(server)
            new_tools = _load_single_tool_module(module_name, server, tools_before)
            if new_tools:
                loaded_modules.append(module_name)
                for tool_name in new_tools:
                    tool_to_module[tool_name] = module_name
        except SERVER_ERRORS as exc:
            logger.error("Error loading %s: %s", module_name, exc)

    _setup_debug_tools(server, loaded_modules, logger)
    _setup_persona_loader(server, loaded_modules, tool_to_module, logger)
    _restore_workspace_sessions(logger)

    logger.info("Server ready with tools from %d modules: %s", len(loaded_modules), loaded_modules)
    return server


# ==================== Scheduler Integration ====================


def _write_scheduler_log(msg: str, logger: logging.Logger) -> None:
    """Append a diagnostic line to the scheduler log file."""
    try:
        log_file = Path.home() / ".config" / "aa-workflow" / "scheduler.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with open(log_file, "a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now(tz=timezone.utc).isoformat()} - [main.py] {msg}\n")
    except OSError as exc:
        logger.debug("Suppressed error: %s", exc)


async def init_scheduler(server: FastMCP) -> bool:
    """Initialize and start the scheduler subsystem.

    The scheduler always starts to enable config watching.
    Jobs are only scheduled if enabled in config.
    """
    logger = logging.getLogger(__name__)
    _write_scheduler_log("init_scheduler called", logger)

    try:
        notif_mod = importlib.import_module("tool_modules.aa_workflow.src.notification_engine")
        poll_mod = importlib.import_module("tool_modules.aa_workflow.src.poll_engine")
        sched_mod = importlib.import_module("tool_modules.aa_workflow.src.scheduler")
        state_mod = importlib.import_module("server.state_manager")
        utils_mod = importlib.import_module("server.utils")

        config = utils_mod.load_config()
        schedules_config = config.get("schedules", {})

        scheduler_enabled = state_mod.state.is_service_enabled("scheduler")
        if not scheduler_enabled:
            logger.info("Scheduler disabled (will start config watcher only)")

        notif_mod.init_notification_engine(server=server, config=config)

        scheduler = sched_mod.init_scheduler(
            server=server,
            notification_callback=notif_mod.send_notification,
        )

        async def poll_job_callback(
            job_name: str,
            skill: str,
            inputs: dict[str, Any],
            notify: list[str],
        ) -> None:
            await scheduler.execute_job(
                job_name=job_name,
                skill=skill,
                inputs=inputs,
                notify=notify,
            )

        poll_engine = poll_mod.init_poll_engine(server=server, job_callback=poll_job_callback)

        if scheduler_enabled:
            poll_engine.configure(
                poll_sources=schedules_config.get("poll_sources", {}),
                poll_jobs=scheduler.config.get_poll_jobs(),
            )

        _write_scheduler_log("Calling start_scheduler(add_cron_jobs=False)", logger)
        await sched_mod.start_scheduler(add_cron_jobs=False)
        _write_scheduler_log("start_scheduler() completed", logger)

        if scheduler_enabled:
            await poll_engine.start()
            logger.info("Scheduler subsystem initialized and started")
            _write_scheduler_log("Scheduler subsystem initialized and started", logger)
        else:
            logger.info("Scheduler config watcher started (jobs disabled)")
            _write_scheduler_log("Scheduler config watcher started (jobs disabled)", logger)

        return True

    except ImportError as exc:
        logger.warning("Scheduler dependencies not available: %s", exc)
        logger.info("Install with: uv add apscheduler croniter")
        _write_scheduler_log(f"ImportError: {exc}", logger)
        return False
    except COMMON_ERRORS as exc:
        logger.error("Failed to initialize scheduler: %s", exc)
        _write_scheduler_log(f"Exception: {exc}", logger)
        _write_scheduler_log(f"Traceback: {traceback.format_exc()}", logger)
        return False


async def stop_scheduler() -> None:
    """Stop the scheduler subsystem gracefully."""
    logger = logging.getLogger(__name__)

    try:
        poll_mod = importlib.import_module("tool_modules.aa_workflow.src.poll_engine")
        sched_mod = importlib.import_module("tool_modules.aa_workflow.src.scheduler")

        await sched_mod.stop_scheduler()

        poll_engine = poll_mod.get_poll_engine()
        if poll_engine:
            await poll_engine.stop()

        logger.info("Scheduler subsystem stopped")
    except SERVER_ERRORS as exc:
        logger.warning("Error stopping scheduler: %s", exc)


async def run_mcp_server(server: FastMCP, enable_scheduler: bool = True) -> None:
    """Run the MCP server in stdio mode (for AI integrations)."""
    logger = logging.getLogger(__name__)
    logger.info("Starting MCP server (stdio mode)...")

    scheduler_started = False
    if enable_scheduler:
        scheduler_started = await init_scheduler(server)

    ws_server = None
    try:
        ws_mod = importlib.import_module("server.websocket_server")
        ws_server = await ws_mod.start_websocket_server()
        logger.info("WebSocket server started for real-time updates")
    except ImportError:
        logger.debug("WebSocket server not available (websockets package not installed)")
    except COMMON_ERRORS as exc:
        logger.warning("Failed to start WebSocket server: %s", exc)

    try:
        mem_mod = importlib.import_module("services.memory_abstraction")
        adapters = mem_mod.discover_and_load_all_adapters()
        logger.info("Discovered %d memory adapters: %s", len(adapters), list(adapters.keys()))
        memory = mem_mod.MemoryInterface(adapters=adapters, websocket_server=ws_server)
        mem_mod.set_memory_interface(memory)
        cast(Any, server).memory = memory
        logger.info("Memory abstraction layer initialized")
    except ImportError as exc:
        logger.debug("Memory abstraction not available: %s", exc)
    except COMMON_ERRORS as exc:
        logger.warning("Failed to initialize memory abstraction: %s", exc)

    try:
        await server.run_stdio_async()
    finally:
        if ws_server:
            try:
                ws_mod = importlib.import_module("server.websocket_server")
                await ws_mod.stop_websocket_server()
                logger.info("WebSocket server stopped")
            except SERVER_ERRORS as exc:
                logger.warning("Error stopping WebSocket server: %s", exc)

        if scheduler_started:
            await stop_scheduler()


def main() -> None:
    """Main entry point with tool selection."""
    available = sorted(get_available_modules())
    base_modules = sorted({m.replace("_basic", "").replace("_extra", "") for m in available})

    parser = argparse.ArgumentParser(
        description="AA Modular MCP Server",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Available tool modules (dynamically discovered):
  {", ".join(base_modules)}

  Note: Most modules support _basic and _extra variants (e.g., git_basic, git_extra)

Available agents (recommended - stays under tool limit):
  devops, developer, incident, release

Examples:
  python -m server --agent devops              # Load DevOps agent tools
  python -m server --agent developer           # Load Developer agent tools
  python -m server --tools git,jira,gitlab     # Load specific tools
  python -m server --all                       # Load ALL tools (may exceed limit!)
        """,
    )
    parser.add_argument(
        "--agent",
        type=str,
        default="",
        help="Load tools for a specific agent (devops, developer, incident, release)",
    )
    parser.add_argument(
        "--tools",
        type=str,
        default="",
        help="Comma-separated list of tool modules to load",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Load all available tool modules (WARNING: may exceed Cursor's 128 tool limit)",
    )
    parser.add_argument(
        "--name",
        default="",
        help="Server name (default: based on agent or 'aa_workflow')",
    )
    parser.add_argument(
        "--no-scheduler",
        action="store_true",
        help="Disable the cron scheduler subsystem",
    )

    args = parser.parse_args()
    logger = setup_logging()

    if args.agent:
        tools = load_agent_config(args.agent)
        if tools is None:
            logger.error("Agent config not found: %s", args.agent)
            logger.info("Available agents: devops, developer, incident, release, universal")
            sys.exit(1)
        server_name = args.name or f"aa-{args.agent}"
        logger.info("Loading agent '%s' with %d modules: %s", args.agent, len(tools), tools)
    elif args.all:
        tools = None
        server_name = args.name or "aa_workflow"
        logger.warning("Loading ALL tools - may exceed Cursor's 128 tool limit!")
    elif args.tools:
        tools = [t.strip() for t in args.tools.split(",") if t.strip()]
        server_name = args.name or "aa_workflow"
    else:
        utils_mod = importlib.import_module("server.utils")
        cfg = utils_mod.load_config()
        default_agent = cfg.get("agent", {}).get("default_persona", "researcher")
        tools = load_agent_config(default_agent)
        if tools is None:
            tools = ["workflow"]
            server_name = args.name or "aa_workflow"
            logger.info("Starting in dynamic mode - use persona_load() to switch personas")
        else:
            server_name = args.name or f"aa-{default_agent}"
            logger.info("Loading default agent '%s' with %d modules: %s", default_agent, len(tools), tools)

    try:
        server = create_mcp_server(name=server_name, tools=tools)
        enable_scheduler = not args.no_scheduler
        asyncio.run(run_mcp_server(server, enable_scheduler=enable_scheduler))
    except KeyboardInterrupt:
        logger.info("Server shutdown requested")
    except SERVER_ERRORS as exc:
        logger.error("Server error: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
