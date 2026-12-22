"""Run the SessionService tests under Node."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXT_DIR = ROOT / "extensions" / "aa_workflow_vscode"


def test_session_service(tmp_path: Path) -> None:
    """Verify SessionService S4822 await handling and payload narrowing."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to run the SessionService tests")

    mocks_url = json.dumps((EXT_DIR / "test" / "sessionServiceMocks.ts").as_uri())
    tests_url = json.dumps((EXT_DIR / "test" / "sessionService.test.ts").as_uri())

    (tmp_path / "vscode.ts").write_text(
        f"import {{ mockVscode }} from {mocks_url};\n"
        "export const env = mockVscode.env;\n"
        "export const commands = mockVscode.commands;\n"
        "export default mockVscode;\n",
        encoding="utf-8",
    )
    (tmp_path / "dbusClient.ts").write_text(
        f"export {{ mockDbus as dbus }} from {mocks_url};\n",
        encoding="utf-8",
    )
    (tmp_path / "logger.ts").write_text(
        f"export {{ mockCreateLogger as createLogger }} from {mocks_url};\n",
        encoding="utf-8",
    )
    (tmp_path / "state.ts").write_text("export class StateStore {}\n", encoding="utf-8")
    (tmp_path / "MessageBus.ts").write_text("export class MessageBus {}\n", encoding="utf-8")
    (tmp_path / "NotificationService.ts").write_text(
        "export class NotificationService {}\n",
        encoding="utf-8",
    )

    source = (EXT_DIR / "src" / "services" / "SessionService.ts").read_text(encoding="utf-8")
    rewritten = (
        source.replace('from "vscode";', 'from "./vscode.ts";')
        .replace('from "../dbusClient";', 'from "./dbusClient.ts";')
        .replace('from "../state/index";', 'from "./state.ts";')
        .replace('from "./MessageBus";', 'from "./MessageBus.ts";')
        .replace('from "./NotificationService";', 'from "./NotificationService.ts";')
        .replace('from "../logger";', 'from "./logger.ts";')
    )
    (tmp_path / "SessionService.ts").write_text(rewritten, encoding="utf-8")

    runner = tmp_path / "runner.ts"
    runner.write_text(
        'import { SessionService } from "./SessionService.ts";\n'
        f"import {{ runSessionServiceTests }} from {tests_url};\n"
        "await runSessionServiceTests(SessionService);\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        ["node", "--experimental-strip-types", str(runner)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
