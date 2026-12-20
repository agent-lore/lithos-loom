"""A LithosClient registers its agent id before the id's first write (task e0d12aeb).

Lithos refuses a write by an unregistered id (``agent_not_registered``) and
checks nothing on a read, so the client registers just before its first
write: a command that only reads (a dry run, a preview) leaves Lithos's agent
registry alone. The registration is remembered per process and per server,
so the many short-lived clients a story-develop run opens register once
between them.

The SDK is faked the way the keeper lifecycle tests fake it: ``_establish``
installs a mock session, and the keeper task and queue plumbing are real.
Each test uses its own base URL, because the per-process memory is
module-level and must not leak between tests.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult, TextContent

from lithos_loom import lithos_client as lithos_client_module
from lithos_loom.agent_ids import (
    AGENT_TYPE,
    TOOLS_NEEDING_REGISTRATION,
    TOOLS_NOT_NEEDING_REGISTRATION,
    agent_display_name,
)
from lithos_loom.errors import LithosClientError
from lithos_loom.lithos_client import LithosClient

_REGISTER = "lithos_agent_register"
_REGISTERED = {"success": True, "created": False, "warnings": []}
_AGENT = "lithos-loom-samsara"

# Checked at import, so the run stops at collection: the client registers
# through ``_invoke``, so a registration counted as a write would wait on its
# own lock, and every test that writes would hang instead of failing.
if _REGISTER in TOOLS_NEEDING_REGISTRATION:
    raise AssertionError(f"{_REGISTER} must not need registration itself")


def _content(data: dict[str, Any]) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(data))])


def _fresh_url() -> str:
    return f"http://lithos-{uuid.uuid4().hex[:8]}.test:8765"


def _session(by_tool: dict[str, dict[str, Any] | list[dict[str, Any]]]) -> AsyncMock:
    """A session whose ``call_tool`` answers per tool and refuses any other.

    A list answers successive calls in turn. Each call yields to the event
    loop first, as a real round trip does, so concurrent callers interleave.
    """
    session = AsyncMock()

    async def _route(tool: str, *, arguments: dict[str, Any] | None = None) -> Any:
        await asyncio.sleep(0)
        if tool not in by_tool:
            raise AssertionError(f"unexpected tool call: {tool!r}")
        answer = by_tool[tool]
        return _content(answer.pop(0) if isinstance(answer, list) else answer)

    session.call_tool.side_effect = _route
    return session


def _client(url: str, agent_id: str | None, session: AsyncMock) -> LithosClient:
    """A client whose connect installs ``session``."""
    client = LithosClient(url, agent_id=agent_id)

    async def fake_establish() -> None:
        client._session_ctx = AsyncMock()
        client._session = session

    client._establish = fake_establish  # type: ignore[method-assign]
    return client


def _tools_called(session: AsyncMock) -> list[str]:
    return [c.args[0] for c in session.call_tool.await_args_list]


async def test_a_client_that_only_reads_registers_nothing() -> None:
    session = _session({"lithos_list": {"items": []}})

    async with _client(_fresh_url(), _AGENT, session) as client:
        await client.note_list(path_prefix="projects/")

    assert _tools_called(session) == ["lithos_list"]


async def test_the_first_write_registers_the_id_with_a_name_and_type_first() -> None:
    session = _session(
        {_REGISTER: _REGISTERED, "lithos_finding_post": {"finding_id": "f-1"}}
    )

    async with _client(_fresh_url(), _AGENT, session) as client:
        await client.finding_post(task_id="t-1", summary="hello")

    assert _tools_called(session) == [_REGISTER, "lithos_finding_post"]
    assert session.call_tool.await_args_list[0].kwargs["arguments"] == {
        "id": _AGENT,
        "name": agent_display_name(_AGENT),
        "type": AGENT_TYPE,
    }


async def test_later_writes_do_not_register_again() -> None:
    session = _session(
        {_REGISTER: _REGISTERED, "lithos_finding_post": {"finding_id": "f-1"}}
    )

    async with _client(_fresh_url(), _AGENT, session) as client:
        await client.finding_post(task_id="t-1", summary="one")
        await client.finding_post(task_id="t-1", summary="two")

    assert _tools_called(session) == [
        _REGISTER,
        "lithos_finding_post",
        "lithos_finding_post",
    ]


async def test_a_second_client_in_the_same_process_does_not_register_again() -> None:
    url = _fresh_url()
    first = _session(
        {_REGISTER: _REGISTERED, "lithos_finding_post": {"finding_id": "f-1"}}
    )
    second = _session({"lithos_finding_post": {"finding_id": "f-2"}})

    async with _client(url, "lithos-loom-story-develop", first) as client:
        await client.finding_post(task_id="t-1", summary="one")
    async with _client(url, "lithos-loom-story-develop", second) as client:
        await client.finding_post(task_id="t-1", summary="two")

    assert _tools_called(first) == [_REGISTER, "lithos_finding_post"]
    assert _tools_called(second) == ["lithos_finding_post"]


async def test_each_id_and_each_server_registers_separately() -> None:
    url = _fresh_url()
    sessions = []
    for client_url, agent_id in (
        (url, _AGENT),
        (url, "lithos-loom-samsara-deliver"),
        (_fresh_url(), _AGENT),
    ):
        session = _session(
            {_REGISTER: _REGISTERED, "lithos_finding_post": {"finding_id": "f"}}
        )
        async with _client(client_url, agent_id, session) as client:
            await client.finding_post(task_id="t-1", summary="hello")
        sessions.append(session)

    for session in sessions:
        assert _tools_called(session) == [_REGISTER, "lithos_finding_post"]


async def test_a_client_without_an_agent_id_registers_nothing() -> None:
    session = _session({"lithos_task_create": {"task_id": "t-1"}})

    async with _client(_fresh_url(), None, session) as client:
        await client._invoke("lithos_task_create", {"title": "x", "agent": "someone"})

    assert _tools_called(session) == ["lithos_task_create"]


async def test_concurrent_first_writes_register_once() -> None:
    session = _session(
        {_REGISTER: _REGISTERED, "lithos_finding_post": {"finding_id": "f"}}
    )

    async with _client(_fresh_url(), _AGENT, session) as client:
        await asyncio.gather(
            client.finding_post(task_id="t-1", summary="one"),
            client.finding_post(task_id="t-1", summary="two"),
        )

    assert _tools_called(session).count(_REGISTER) == 1


async def test_a_refused_registration_fails_the_write_and_is_not_remembered() -> None:
    refused = {
        "status": "error",
        "code": "agent_id_case_mismatch",
        "message": "use 'lithos-loom-samsara'",
    }
    session = _session(
        {
            _REGISTER: [refused, _REGISTERED],
            "lithos_finding_post": {"finding_id": "f-1"},
        }
    )

    async with _client(_fresh_url(), _AGENT, session) as client:
        with pytest.raises(LithosClientError) as exc:
            await client.finding_post(task_id="t-1", summary="refused")
        assert exc.value.code == "agent_id_case_mismatch"
        assert any(_AGENT in note for note in exc.value.__notes__)
        # The refused write was never sent; the next write tries again.
        assert _tools_called(session) == [_REGISTER]
        await client.finding_post(task_id="t-1", summary="retried")

    assert _tools_called(session) == [_REGISTER, _REGISTER, "lithos_finding_post"]


@pytest.mark.parametrize(
    "answer",
    [
        {"success": False, "created": False, "warnings": []},
        {"created": True, "warnings": []},
        {},
    ],
    ids=["success-false", "success-missing", "empty"],
)
async def test_a_registration_without_success_true_is_not_remembered(
    answer: dict[str, Any],
) -> None:
    session = _session(
        {_REGISTER: [answer, _REGISTERED], "lithos_finding_post": {"finding_id": "f"}}
    )

    async with _client(_fresh_url(), _AGENT, session) as client:
        with pytest.raises(LithosClientError) as exc:
            await client.finding_post(task_id="t-1", summary="unconfirmed")
        assert exc.value.code == "agent_register_failed"
        await client.finding_post(task_id="t-1", summary="retried")
        await client.finding_post(task_id="t-1", summary="remembered")

    assert _tools_called(session) == [
        _REGISTER,
        _REGISTER,
        "lithos_finding_post",
        "lithos_finding_post",
    ]


async def test_registration_warnings_are_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    warned = {
        "success": True,
        "created": True,
        "warnings": ["name 'Lithos Loom' is already used by agent 'x'"],
    }
    session = _session({_REGISTER: warned, "lithos_finding_post": {"finding_id": "f"}})

    with caplog.at_level(logging.WARNING, logger="lithos_loom.lithos_client"):
        async with _client(_fresh_url(), _AGENT, session) as client:
            await client.finding_post(task_id="t-1", summary="hello")

    assert _AGENT in caplog.text
    assert "already used by agent 'x'" in caplog.text


async def test_ensure_registered_registers_without_a_write() -> None:
    """Doctor and the boot gate register explicitly to report the result."""
    session = _session(
        {_REGISTER: _REGISTERED, "lithos_finding_post": {"finding_id": "f"}}
    )

    async with _client(_fresh_url(), _AGENT, session) as client:
        await client.ensure_registered()
        await client.finding_post(task_id="t-1", summary="hello")

    assert _tools_called(session) == [_REGISTER, "lithos_finding_post"]


@pytest.mark.parametrize("tool", sorted(TOOLS_NEEDING_REGISTRATION))
async def test_every_write_tool_registers_first(tool: str) -> None:
    session = _session({_REGISTER: _REGISTERED, tool: {}})

    async with _client(_fresh_url(), _AGENT, session) as client:
        await client._invoke(tool, {})

    assert _tools_called(session) == [_REGISTER, tool]


@pytest.mark.parametrize("tool", sorted(TOOLS_NOT_NEEDING_REGISTRATION - {_REGISTER}))
async def test_no_other_tool_registers(tool: str) -> None:
    session = _session({tool: {}})

    async with _client(_fresh_url(), _AGENT, session) as client:
        await client._invoke(tool, {})

    assert _tools_called(session) == [tool]


_TOOL_CALLERS = frozenset({"_call", "_invoke", "_call_for_write_result"})


def test_every_tool_the_client_invokes_is_classified() -> None:
    """A tool the client starts calling must be put in one of the two sets:
    an unlisted write would reach Lithos unregistered, an unlisted read
    would never be checked against this rule at all."""
    source = Path(lithos_client_module.__file__).read_text(encoding="utf-8")
    literals: set[str] = set()
    other_arguments: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _TOOL_CALLERS
            and node.args
        ):
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            literals.add(first.value)
        else:
            other_arguments.add(ast.unparse(first))

    # Only the wrappers pass a tool name through; every caller names its tool.
    assert other_arguments == {"tool"}
    assert TOOLS_NEEDING_REGISTRATION.isdisjoint(TOOLS_NOT_NEEDING_REGISTRATION)
    assert literals == TOOLS_NEEDING_REGISTRATION | TOOLS_NOT_NEEDING_REGISTRATION
