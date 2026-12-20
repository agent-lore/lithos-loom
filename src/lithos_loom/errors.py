"""Exception hierarchy for lithos-loom.

All package-raised exceptions derive from :class:`LithosLoomError` so callers
can catch a single base type, except :class:`LithosUnreachableError` (see its
docstring). Exceptions surface task failures via Lithos findings and
structured outcome summaries rather than crashing the daemon.
"""

from __future__ import annotations


class LithosLoomError(Exception):
    """Base class for all lithos-loom exceptions."""


class ConfigError(LithosLoomError):
    """Raised when configuration is missing or invalid."""


class LithosUnreachableError(ConnectionError):
    """Raised by ``LithosClient.__aenter__`` when it cannot open a session.

    The message is the underlying error, via :func:`error_text`: anyio wraps a
    refused connect in an ``ExceptionGroup`` whose own message names only the
    group, and whose leaf (``httpx.ConnectError``) is no ``OSError``. The
    original is the ``__cause__``.

    A ``ConnectionError``, so every ``except OSError`` that reports "could not
    reach Lithos" catches it, and deliberately not a :class:`LithosLoomError`:
    callers catch that first and report it as a failed call (#472).
    """


class ProjectNotRegisteredError(LithosLoomError):
    """Raised when a task's ``metadata.project`` does not match any project entry."""


class PluginContractError(LithosLoomError):
    """Raised when a plugin's ``result.json`` violates the schema (US-3)."""


class ClaimError(LithosLoomError):
    """Raised when a Lithos task claim attempt fails."""


class LithosClientError(LithosLoomError):
    """Raised when a Lithos MCP tool returns a ``{status: "error", ...}`` envelope.

    ``code`` mirrors the canonical ``code`` discriminator on the envelope
    (e.g. ``"task_not_found"``, ``"invalid_input"``, ``"claim_failed"``).
    ``message`` carries the human-readable explanation.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def error_text(exc: BaseException) -> str:
    """``exc``'s message or, for an exception group, its leaves' messages
    joined with ``"; "``: anyio's group says only "unhandled errors in a
    TaskGroup". An empty message falls back to the class name."""
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(error_text(leaf) for leaf in exc.exceptions)
    return str(exc) or type(exc).__name__
