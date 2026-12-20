"""The test suite's network guard (#474) blocks and fails real connections.

The CLI tests' configs point at ``localhost:8765``, the dev host's production
Lithos, and stay hermetic only by patching ``LithosClient`` where it is built.
The guard in ``tests/support/network_guard.py`` refuses every real network
connection a test opens, and fails that test at teardown as well: the client
and the CLI turn a failed connect into "could not reach Lithos", which a test
could swallow and pass.

The guard is a fixture, so it is exercised on an inner suite run in a
subprocess, where its teardown failure shows up as that suite's result.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

_REPO = Path(__file__).resolve().parents[1]

_INNER_TESTS = """
import _socket
import socket

import httpx
import pytest
import respx


def test_sync_request():
    with pytest.raises(httpx.ConnectError):
        httpx.get("http://127.0.0.1:1/sync")


async def test_async_request():
    async with httpx.AsyncClient() as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("http://127.0.0.1:2/async")


def test_raw_socket():
    with pytest.raises(OSError, match="blocked a real network connection"):
        socket.create_connection(("127.0.0.1", 3))


def test_undoing_the_tests_own_patches_keeps_the_guard(monkeypatch):
    monkeypatch.setenv("UNRELATED", "1")
    monkeypatch.undo()
    with pytest.raises(OSError, match="blocked a real network connection"):
        socket.create_connection(("127.0.0.1", 4))


@pytest.mark.live_network
def test_live_network_marker_opts_out():
    assert socket.socket.connect is _socket.socket.connect
    assert socket.socket.connect_ex is _socket.socket.connect_ex


def test_mock_transport_is_not_blocked():
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    with httpx.Client(transport=transport) as client:
        assert client.get("http://lithos.test/").status_code == 200


@respx.mock
def test_respx_is_not_blocked():
    respx.get("https://api.github.com/repos/o/r").respond(200)
    assert httpx.get("https://api.github.com/repos/o/r").status_code == 200
"""


def _run_inner_suite(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    (tmp_path / "pytest.ini").write_text(
        dedent(
            """\
            [pytest]
            asyncio_mode = auto
            markers =
                live_network: may open real network connections
            """
        )
    )
    (tmp_path / "conftest.py").write_text(
        "from tests.support.network_guard import block_real_network  # noqa: F401\n"
    )
    (tmp_path / "test_inner.py").write_text(_INNER_TESTS)
    # A proxy would turn the probes' addresses into the proxy's own.
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    env["PYTHONPATH"] = str(_REPO)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-rE",
            "-p",
            "no:randomly",
            "-p",
            "no:cacheprovider",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        timeout=120,
    )


def test_the_guard_fails_real_connections_and_spares_marked_and_mocked_ones(
    tmp_path: Path,
) -> None:
    result = _run_inner_suite(tmp_path)
    out = result.stdout + result.stderr

    assert "7 passed, 4 errors" in out, out
    for where in ("127.0.0.1:1", "127.0.0.1:2", "127.0.0.1:3", "127.0.0.1:4"):
        assert f"real network connection to {where}" in out, out
    for name in (
        "test_sync_request",
        "test_async_request",
        "test_raw_socket",
        "test_undoing_the_tests_own_patches_keeps_the_guard",
    ):
        assert f"ERROR at teardown of {name}" in out, out
    summary = out.split("short test summary")[-1]
    for name in (
        "test_live_network_marker_opts_out",
        "test_mock_transport_is_not_blocked",
        "test_respx_is_not_blocked",
    ):
        assert name not in summary, out
