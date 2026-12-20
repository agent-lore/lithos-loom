"""The ids loom writes to Lithos as, and the rule Lithos holds them to.

Lithos refuses a write whose ``agent`` is not in its agent registry
(``agent_not_registered``), and refuses to register an id that breaks its id
rule (``invalid_agent_id``) or differs only in case from a registered one
(``agent_id_case_mismatch``). Loom writes as three ids:

* the configured orchestrator id (``[orchestrator].agent_id``): the daemon's
  children and the CLI;
* :data:`STORY_DEVELOP_AGENT_ID`: the story-develop plugin's subprocess;
* :func:`dispatch_hold_agent` of the orchestrator id: ``develop deliver``'s
  dispatch hold.

Each is written through a :class:`~lithos_loom.lithos_client.LithosClient`
opened with that id, and the client registers its id just before its first
call to one of :data:`TOOLS_NEEDING_REGISTRATION`, so no call site registers
anything itself and a command that only reads leaves the registry alone. The
configured id, and the hold id derived from it, are checked against
:func:`agent_id_problem` when the config loads.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = [
    "AGENT_ID_MAX_LENGTH",
    "AGENT_TYPE",
    "STORY_DEVELOP_AGENT_ID",
    "TOOLS_NEEDING_REGISTRATION",
    "TOOLS_NOT_NEEDING_REGISTRATION",
    "agent_display_name",
    "agent_id_problem",
    "dispatch_hold_agent",
]

# Every Lithos tool LithosClient calls is in exactly one of these two sets
# (tests/test_lithos_client_agent_registration.py holds them to that).
TOOLS_NEEDING_REGISTRATION: Final = frozenset(
    {
        "lithos_delete",
        "lithos_finding_post",
        "lithos_task_cancel",
        "lithos_task_claim",
        "lithos_task_complete",
        "lithos_task_create",
        "lithos_task_edge_upsert",
        "lithos_task_release",
        "lithos_task_renew",
        "lithos_task_spawn",
        "lithos_task_update",
        "lithos_write",
    }
)
"""The tools Lithos refuses from an unregistered agent id: its writes, whose
handlers call ``ensure_agent_known``."""

TOOLS_NOT_NEEDING_REGISTRATION: Final = frozenset(
    {
        "lithos_agent_register",
        "lithos_list",
        "lithos_read",
        "lithos_task_blocked",
        "lithos_task_children",
        "lithos_task_edge_list",
        "lithos_task_get",
        "lithos_task_list",
        "lithos_task_ready",
        "lithos_task_status",
    }
)
"""The reads, which Lithos answers whoever asks, and the registration itself,
which must stay here: LithosClient registers through the same call path, so
counting it as a write would have registration wait on itself."""

AGENT_ID_MAX_LENGTH: Final = 64
# Lithos's own rule (lithos ``agent_registry._AGENT_ID_RE``): kebab-case,
# starting and ending with a letter or digit.
_AGENT_ID_RE: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")

AGENT_TYPE: Final = "orchestrator"
"""The ``type`` every loom id is registered with; the name tells them apart."""

STORY_DEVELOP_AGENT_ID: Final = "lithos-loom-story-develop"
"""The story-develop plugin's id. Not per run and not per host, so operator
queries can filter every story-develop posting at once."""

_DISPATCH_HOLD_SUFFIX: Final = "-deliver"


def agent_id_problem(agent_id: str) -> str | None:
    """Why Lithos would refuse ``agent_id`` as a new id, or ``None`` if it would not."""
    if len(agent_id) <= AGENT_ID_MAX_LENGTH and _AGENT_ID_RE.fullmatch(agent_id):
        return None
    return (
        "a Lithos agent id is lowercase letters, digits and hyphens, starting "
        f"and ending with a letter or digit, at most {AGENT_ID_MAX_LENGTH} "
        f"characters (this one has {len(agent_id)})"
    )


def agent_display_name(agent_id: str) -> str:
    """The ``name`` loom registers ``agent_id`` with.

    It carries the id because Lithos warns when a new id registers with a
    name another active agent already uses, and two hosts' orchestrator ids
    would otherwise share one."""
    return f"Lithos Loom ({agent_id})"


def dispatch_hold_agent(agent: str) -> str:
    """The identity the **dispatch hold** is taken under — deliberately NOT
    the host's own agent id.

    A claim only excludes *another agent*: ``LithosClient.task_claim`` reports
    ``claim_failed`` when the aspect is held by someone else, and a same-agent
    claim is a re-claim that succeeds (its own docstring recommends
    process-unique ids for exactly this reason). The daemon runs under the
    configured id, so a hold taken under that id would exclude nothing — the
    route would claim straight through it and dispatch the story this delivery
    is gating.
    """
    return f"{agent}{_DISPATCH_HOLD_SUFFIX}"
