"""Commands and Lithos agent registration, through the real client (task e0d12aeb).

Only the MCP transport is faked (``LithosClient._establish`` installs a mock
session), so each command's real client opens, reads and closes as it does in
production: these tests see every tool call a command makes, registration
included. Each test uses its own Lithos URL, because the client remembers a
registration per process and per server.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult, TextContent
from typer.testing import CliRunner

from lithos_loom import main as main_module
from lithos_loom.cli.project import project_app
from lithos_loom.lithos_client import LithosClient
from lithos_loom.main import app

_REGISTER = "lithos_agent_register"
_REGISTERED = {"success": True, "created": False, "warnings": []}
_REFUSED = {
    "status": "error",
    "code": "agent_id_case_mismatch",
    "message": "Agent id 'test-agent' is not registered, but 'Test-Agent' is.",
}


def _fake_transport(
    monkeypatch: pytest.MonkeyPatch, by_tool: dict[str, dict[str, Any]]
) -> list[str]:
    """Answer each tool from ``by_tool`` and return the list of tools called."""
    called: list[str] = []

    async def call_tool(tool: str, *, arguments: dict[str, Any] | None = None) -> Any:
        await asyncio.sleep(0)
        called.append(tool)
        if tool not in by_tool:
            raise AssertionError(f"unexpected tool call: {tool!r}")
        text = json.dumps(by_tool[tool])
        return CallToolResult(content=[TextContent(type="text", text=text)])

    async def fake_establish(self: LithosClient) -> None:
        session = AsyncMock()
        session.call_tool.side_effect = call_tool
        self._session_ctx = AsyncMock()
        self._session = session

    monkeypatch.setattr(LithosClient, "_establish", fake_establish)
    return called


def _write_config(
    tmp_path: Path, *, projects: tuple[str, ...] = (), vault: bool = False
) -> Path:
    url = f"http://lithos-{uuid.uuid4().hex[:8]}.test:8765"
    lines = [
        "[orchestrator]",
        'agent_id = "test-agent"',
        f'lithos_url = "{url}"',
        f'work_dir = "{tmp_path / "work"}"',
        "",
    ]
    if vault:
        lines += [
            "[obsidian_sync]",
            f'vault_path = "{tmp_path / "vault"}"',
            'tasks_file = "_lithos/tasks.md"',
            'projects_dir = "_lithos/projects"',
            "",
        ]
    for slug in projects:
        lines += [f"[projects.{slug}]", f'repo = "{tmp_path / slug}"', ""]
    config = tmp_path / "config.toml"
    config.write_text("\n".join(lines), encoding="utf-8")
    return config


def test_project_import_dry_run_leaves_the_agent_registry_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--dry-run`` promises no Lithos writes; registering the agent id is one."""
    called = _fake_transport(
        monkeypatch, {_REGISTER: _REGISTERED, "lithos_list": {"items": []}}
    )
    source = tmp_path / "demo.md"
    source.write_text("- [ ] T\n", encoding="utf-8")

    config = _write_config(tmp_path, vault=True)

    result = CliRunner().invoke(
        project_app, ["import", str(source), "-c", str(config), "--dry-run"]
    )

    assert result.exit_code == 0, result.output
    assert "NO CHANGES MADE" in result.output
    assert called == ["lithos_list"]


def test_doctor_reports_a_refused_registration_and_still_checks_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal is its own failed check, not ``lithos_unreachable``, and the
    project probe still runs: it only reads, so it never registers."""
    called = _fake_transport(
        monkeypatch, {_REGISTER: _REFUSED, "lithos_list": {"items": []}}
    )
    config = _write_config(tmp_path, projects=("demo",))

    result = CliRunner().invoke(app, ["doctor", "--config", str(config)])

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert "✗ agent_registration:" in result.output
    assert "agent_id_case_mismatch: Agent id 'test-agent'" in result.output
    assert "lithos_unreachable" not in result.output
    assert "toml_project[demo]" in result.output
    assert "FAIL:" in result.output
    # The task-graph probe writes, so it is skipped once registration fails.
    assert called == [_REGISTER, "lithos_list"]


def test_run_refuses_to_boot_when_lithos_refuses_the_agent_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = _fake_transport(monkeypatch, {_REGISTER: _REFUSED})
    constructed: list[object] = []
    monkeypatch.setattr(
        main_module, "Supervisor", lambda *a, **k: constructed.append(a)
    )

    result = CliRunner().invoke(app, ["run", "--config", str(_write_config(tmp_path))])

    assert result.exit_code == 1, result.output
    assert "✗ agent_registration:" in result.output
    assert "refusing to start: Lithos refused the agent id" in result.output
    assert constructed == []
    assert called == [_REGISTER]
