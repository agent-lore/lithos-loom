"""A LithosClient opened with an agent id registers it (task e0d12aeb).

Lithos refuses a write by an unregistered id (``agent_not_registered``), so
the client registers its own id when it connects, before anything can write.
The registration is remembered per process and per server, so the many
short-lived clients a story-develop run opens register once between them.

The SDK is faked the way the keeper lifecycle tests fake it: ``_establish``
installs a mock session, and the keeper task and queue plumbing are real.
Each test uses its own base URL, because the per-process memory is
module-level and must not leak between tests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult, TextContent

from lithos_loom.agent_ids import AGENT_TYPE, agent_display_name
from lithos_loom.errors import LithosClientError
from lithos_loom.lithos_client import LithosClient


def _content(data: dict[str, Any]) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(data))])


def _fresh_url() -> str:
    return f"http://lithos-{uuid.uuid4().hex[:8]}.test:8765"


def _session(by_tool: dict[str, dict[str, Any]]) -> AsyncMock:
    """A session whose ``call_tool`` answers per tool and refuses any other."""
    session = AsyncMock()

    async def _route(tool: str, *, arguments: dict[str, Any] | None = None) -> Any:
        if tool not in by_tool:
            raise AssertionError(f"unexpected tool call: {tool!r}")
        return _content(by_tool[tool])

    session.call_tool.side_effect = _route
    return session


def _client(url: str, agent_id: str | None, session: AsyncMock) -> LithosClient:
    """A client whose connect installs ``session`` and records teardown."""
    client = LithosClient(url, agent_id=agent_id)
    session_ctx = AsyncMock()
    keeper_tasks: list[asyncio.Task[Any] | None] = []

    async def fake_establish() -> None:
        keeper_tasks.append(asyncio.current_task())
        client._session_ctx = session_ctx
        client._session = session

    client._establish = fake_establish  # type: ignore[method-assign]
    client.session_ctx_for_test = session_ctx  # type: ignore[attr-defined]
    client.keeper_tasks_for_test = keeper_tasks  # type: ignore[attr-defined]
    return client


def _tools_called(session: AsyncMock) -> list[str]:
    return [c.args[0] for c in session.call_tool.await_args_list]


_REGISTERED = {"success": True, "created": False, "warnings": []}


async def test_connect_registers_the_agent_id_with_a_name_and_type() -> None:
    session = _session({"lithos_agent_register": _REGISTERED})
    client = _client(_fresh_url(), "lithos-loom-samsara", session)

    async with client:
        pass

    session.call_tool.assert_awaited_once_with(
        "lithos_agent_register",
        arguments={
            "id": "lithos-loom-samsara",
            "name": agent_display_name("lithos-loom-samsara"),
            "type": AGENT_TYPE,
        },
    )


async def test_registration_comes_before_the_first_write() -> None:
    session = _session(
        {
            "lithos_agent_register": _REGISTERED,
            "lithos_finding_post": {"finding_id": "f-1"},
        }
    )
    client = _client(_fresh_url(), "lithos-loom-samsara", session)

    async with client:
        await client.finding_post(task_id="t-1", summary="hello")

    assert _tools_called(session) == ["lithos_agent_register", "lithos_finding_post"]


async def test_a_second_client_in_the_same_process_does_not_register_again() -> None:
    url = _fresh_url()
    first = _session({"lithos_agent_register": _REGISTERED})
    second = _session({})

    async with _client(url, "lithos-loom-story-develop", first):
        pass
    async with _client(url, "lithos-loom-story-develop", second):
        pass

    assert _tools_called(first) == ["lithos_agent_register"]
    assert _tools_called(second) == []


async def test_each_id_and_each_server_registers_separately() -> None:
    url = _fresh_url()
    host = _session({"lithos_agent_register": _REGISTERED})
    hold = _session({"lithos_agent_register": _REGISTERED})
    other_server = _session({"lithos_agent_register": _REGISTERED})

    async with _client(url, "lithos-loom-samsara", host):
        pass
    async with _client(url, "lithos-loom-samsara-deliver", hold):
        pass
    async with _client(_fresh_url(), "lithos-loom-samsara", other_server):
        pass

    assert _tools_called(host) == ["lithos_agent_register"]
    assert _tools_called(hold) == ["lithos_agent_register"]
    assert _tools_called(other_server) == ["lithos_agent_register"]


async def test_a_client_without_an_agent_id_registers_nothing() -> None:
    session = _session({})
    client = _client(_fresh_url(), None, session)

    async with client:
        pass

    assert _tools_called(session) == []


async def test_a_refused_registration_fails_the_connect_and_closes_the_session() -> (
    None
):
    url = _fresh_url()
    refused = {
        "status": "error",
        "code": "agent_id_case_mismatch",
        "message": "use 'lithos-loom-samsara'",
    }
    session = _session({"lithos_agent_register": refused})
    client = _client(url, "lithos-loom-samsara", session)

    with pytest.raises(LithosClientError) as exc:
        await client.__aenter__()

    assert exc.value.code == "agent_id_case_mismatch"
    assert any("lithos-loom-samsara" in note for note in exc.value.__notes__)
    (keeper,) = client.keeper_tasks_for_test  # type: ignore[attr-defined]
    assert keeper is not None and keeper.done()
    client.session_ctx_for_test.__aexit__.assert_awaited_once()  # type: ignore[attr-defined]

    # Not remembered as registered: the next connect tries again.
    retry = _session({"lithos_agent_register": _REGISTERED})
    async with _client(url, "lithos-loom-samsara", retry):
        pass
    assert _tools_called(retry) == ["lithos_agent_register"]


async def test_a_registration_lithos_reports_unsuccessful_fails_the_connect() -> None:
    """Lithos answers with the error envelope today; a ``success: false``
    answer must not be remembered as a registration either."""
    url = _fresh_url()
    session = _session(
        {"lithos_agent_register": {"success": False, "created": False, "warnings": []}}
    )
    client = _client(url, "lithos-loom-samsara", session)

    with pytest.raises(LithosClientError) as exc:
        await client.__aenter__()

    assert exc.value.code == "agent_register_failed"
    (keeper,) = client.keeper_tasks_for_test  # type: ignore[attr-defined]
    assert keeper is not None and keeper.done()
    retry = _session({"lithos_agent_register": _REGISTERED})
    async with _client(url, "lithos-loom-samsara", retry):
        pass
    assert _tools_called(retry) == ["lithos_agent_register"]


async def test_registration_warnings_are_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    warned = {
        "success": True,
        "created": True,
        "warnings": ["name 'Lithos Loom' is already used by agent 'x'"],
    }
    session = _session({"lithos_agent_register": warned})
    client = _client(_fresh_url(), "lithos-loom-samsara", session)

    with caplog.at_level(logging.WARNING, logger="lithos_loom.lithos_client"):
        async with client:
            pass

    assert "lithos-loom-samsara" in caplog.text
    assert "already used by agent 'x'" in caplog.text
