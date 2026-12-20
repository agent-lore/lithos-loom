"""A LithosClient that cannot connect raises one readable error (#472).

anyio wraps a refused connect in an ``ExceptionGroup`` whose own message is
"unhandled errors in a TaskGroup (1 sub-exception)", and the leaf
(``httpx.ConnectError``) is no ``OSError``. ``__aenter__`` turns any ordinary
connect failure into :class:`LithosUnreachableError`, a ``ConnectionError``
whose message is the underlying error, so every ``except OSError`` that
reports "could not reach Lithos" catches it and prints the cause.

The SDK is faked the way the keeper lifecycle tests fake it: ``_establish``
raises, and the keeper task and queue plumbing are real.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from lithos_loom.errors import LithosLoomError, LithosUnreachableError, error_text
from lithos_loom.lithos_client import LithosClient


def _client(failure: BaseException) -> LithosClient:
    client = LithosClient("http://lithos.test:8765", agent_id="lithos-loom-test")

    async def failing_establish() -> None:
        raise failure

    client._establish = failing_establish  # type: ignore[method-assign]
    return client


_REFUSED = "All connection attempts failed"


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        pytest.param(
            ExceptionGroup(
                "unhandled errors in a TaskGroup", [httpx.ConnectError(_REFUSED)]
            ),
            _REFUSED,
            id="anyio-group",
        ),
        pytest.param(OSError("Connection refused"), "Connection refused", id="oserror"),
        pytest.param(httpx.ConnectError(_REFUSED), _REFUSED, id="bare-httpx"),
    ],
)
async def test_a_failed_connect_raises_lithos_unreachable_naming_the_cause(
    failure: Exception, expected: str
) -> None:
    with pytest.raises(LithosUnreachableError) as exc:
        async with _client(failure):
            pass

    assert isinstance(exc.value, OSError)
    assert not isinstance(exc.value, LithosLoomError)
    assert str(exc.value) == expected
    assert exc.value.__cause__ is failure


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(asyncio.CancelledError(), id="cancelled"),
        pytest.param(KeyboardInterrupt(), id="keyboard-interrupt"),
        pytest.param(
            BaseExceptionGroup("cancelled", [asyncio.CancelledError()]),
            id="cancelled-group",
        ),
    ],
)
async def test_cancellation_and_interrupts_pass_through_unchanged(
    failure: BaseException,
) -> None:
    with pytest.raises(type(failure)) as exc:
        async with _client(failure):
            pass

    assert exc.value is failure


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        pytest.param(OSError("Connection refused"), "Connection refused", id="plain"),
        pytest.param(
            ExceptionGroup("unhandled errors in a TaskGroup", [OSError("refused")]),
            "refused",
            id="group",
        ),
        pytest.param(
            ExceptionGroup(
                "outer",
                [ExceptionGroup("inner", [OSError("a")]), ValueError("b")],
            ),
            "a; b",
            id="nested-group",
        ),
        pytest.param(TimeoutError(), "TimeoutError", id="no-message"),
    ],
)
def test_error_text_names_the_underlying_errors(
    exc: BaseException, expected: str
) -> None:
    assert error_text(exc) == expected
