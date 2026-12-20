"""Block real network connections in tests, and fail any test that opens one (#474).

The CLI tests' configs point at ``http://localhost:8765``, which on the dev
host is the production Lithos. They stay hermetic only because each test
patches ``LithosClient`` in the module that builds it, so moving that
construction silently sends them to production: on 2026-12-20 a draft of
#473 did, and ~16 doctor/boot test runs probed prod Lithos.

:func:`block_real_network` patches ``socket.socket.connect`` (and
``connect_ex``) for TCP (IPv4 and IPv6), so the MCP SSE client
(``LithosClient``), the ``/events`` streams, the GitHub client and any other
real connection are all caught. Mocks that never open a socket (``respx``,
``httpx.MockTransport``) are unaffected, and Unix sockets, which asyncio uses
internally, pass through. A blocked connect raises ``ConnectionRefusedError``,
so nothing leaves the process, and the test fails at teardown naming the
address: raising alone would not do, since the client and the CLI report a
failed connect as "could not reach Lithos", which a test could swallow and pass.

A test that must reach the network opts out with ``@pytest.mark.live_network``.
"""

from __future__ import annotations

import errno
import socket
from collections.abc import Iterator
from typing import Any, NoReturn

import pytest

LIVE_NETWORK_MARKER = "live_network"

_TCP_FAMILIES = (socket.AF_INET, socket.AF_INET6)
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


def _where(address: Any) -> str:
    if isinstance(address, tuple) and len(address) >= 2:
        host, port = address[0], address[1]
        return f"[{host}]:{port}" if ":" in str(host) else f"{host}:{port}"
    return str(address)


@pytest.fixture(autouse=True)
def block_real_network(request: pytest.FixtureRequest) -> Iterator[None]:
    """The guard. It patches through its own ``MonkeyPatch``, not the test's
    ``monkeypatch`` fixture, so a test that calls ``monkeypatch.undo()`` cannot
    take the guard down with its own patches."""
    if request.node.get_closest_marker(LIVE_NETWORK_MARKER) is not None:
        yield
        return
    blocked: list[str] = []

    def refuse(where: str) -> NoReturn:
        blocked.append(where)
        raise ConnectionRefusedError(
            errno.ECONNREFUSED,
            f"hermetic test blocked a real network connection to {where}",
        )

    def connect(sock: socket.socket, address: Any) -> None:
        if sock.family in _TCP_FAMILIES:
            refuse(_where(address))
        _real_connect(sock, address)

    def connect_ex(sock: socket.socket, address: Any) -> int:
        if sock.family not in _TCP_FAMILIES:
            return _real_connect_ex(sock, address)
        blocked.append(_where(address))
        return errno.ECONNREFUSED

    with pytest.MonkeyPatch.context() as guard:
        guard.setattr(socket.socket, "connect", connect)
        guard.setattr(socket.socket, "connect_ex", connect_ex)
        yield
    if blocked:
        pytest.fail(
            "this test opened a real network connection to "
            + ", ".join(dict.fromkeys(blocked))
            + ": fake the transport (e.g. patch LithosClient where the code "
            "under test builds it, or LithosClient._establish) or mark the test "
            f"@pytest.mark.{LIVE_NETWORK_MARKER} (#474)",
            pytrace=False,
        )
