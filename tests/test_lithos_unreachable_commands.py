"""Commands report an unreachable Lithos in one readable line (#472).

Only the MCP transport is faked, so each command's real client and its real
error handling run. Lithos fails either at the connect (``_establish`` raises
what a refused connect raises in production: anyio's ``ExceptionGroup``
around ``httpx.ConnectError``) or mid-command (the connect works, then every
call fails with that group, which the client re-raises after its retries).
Before #472, commands that caught only ``OSError`` crashed with a traceback
and the rest printed the group's own message.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from typer.testing import CliRunner

from lithos_loom import lithos_client
from lithos_loom.lithos_client import LithosClient
from lithos_loom.main import app

_URL = "http://127.0.0.1:8799"
_CAUSE = "All connection attempts failed"


def _refused() -> ExceptionGroup:
    return ExceptionGroup(
        "unhandled errors in a TaskGroup", [httpx.ConnectError(_CAUSE)]
    )


@pytest.fixture(params=["at-connect", "mid-command"])
def refused_transport(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    if request.param == "at-connect":

        async def establish(self: LithosClient) -> None:
            raise _refused()

    else:
        monkeypatch.setattr(lithos_client, "_RECONNECT_BACKOFF_SECONDS", 0)

        async def refuse_call(*args: Any, **kwargs: Any) -> Any:
            raise _refused()

        async def establish(self: LithosClient) -> None:
            self._session_ctx = AsyncMock()
            self._session = AsyncMock()
            self._session.call_tool.side_effect = refuse_call

    monkeypatch.setattr(LithosClient, "_establish", establish)


def _config(tmp_path: Path) -> Path:
    (tmp_path / "demo").mkdir()
    config = tmp_path / "config.toml"
    config.write_text(
        "\n".join(
            [
                "[orchestrator]",
                'agent_id = "lithos-loom-test"',
                f'lithos_url = "{_URL}"',
                f'work_dir = "{tmp_path / "work"}"',
                "",
                "[projects.demo]",
                f'repo = "{tmp_path / "demo"}"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    return config


@pytest.mark.parametrize(
    ("args", "exit_code"),
    [
        pytest.param(["project", "list"], 1, id="project-list"),
        pytest.param(
            ["task", "create", "--project", "demo", "--title", "T", "--no-insert"],
            1,
            id="task-create",
        ),
        pytest.param(["brief-reviews"], 1, id="brief-reviews"),
        pytest.param(["run", "--dry-run"], 2, id="run-dry-run"),
        pytest.param(["project", "enable-github", "demo"], 1, id="enable-github"),
        pytest.param(
            ["project", "migrate-github-tags", "--dry-run"], 1, id="migrate-tags"
        ),
        pytest.param(["doctor"], 1, id="doctor"),
    ],
)
@pytest.mark.usefixtures("refused_transport")
def test_a_command_reports_an_unreachable_lithos_without_a_traceback(
    tmp_path: Path, args: list[str], exit_code: int
) -> None:
    result = CliRunner().invoke(app, [*args, "-c", str(_config(tmp_path))])

    assert result.exit_code == exit_code, result.output
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert f"could not reach Lithos at {_URL}" in result.output
    assert _CAUSE in result.output
    assert "TaskGroup" not in result.output
