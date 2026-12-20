"""Loom's Lithos agent ids and the id rule Lithos enforces (task e0d12aeb)."""

from __future__ import annotations

import pytest

from lithos_loom.agent_ids import (
    AGENT_ID_MAX_LENGTH,
    STORY_DEVELOP_AGENT_ID,
    agent_display_name,
    agent_id_problem,
    dispatch_hold_agent,
)
from lithos_loom.plugins.story_develop.lithos_io import AGENT_ID


@pytest.mark.parametrize(
    "agent_id",
    [
        "lithos-loom-samsara",
        "lithos-orchestrator-test",
        "a",
        "loom2",
        "x" * AGENT_ID_MAX_LENGTH,
    ],
)
def test_valid_ids_have_no_problem(agent_id: str) -> None:
    assert agent_id_problem(agent_id) is None


@pytest.mark.parametrize(
    "agent_id",
    [
        "",
        "Lithos-Loom",
        "lithos_loom",
        "lithos.loom",
        "lithos loom",
        "-lithos-loom",
        "lithos-loom-",
        "x" * (AGENT_ID_MAX_LENGTH + 1),
    ],
)
def test_ids_lithos_refuses_are_named_with_the_rule(agent_id: str) -> None:
    problem = agent_id_problem(agent_id)

    assert problem is not None
    assert "lowercase letters, digits and hyphens" in problem
    assert f"at most {AGENT_ID_MAX_LENGTH} characters" in problem


def test_story_develop_writes_under_a_valid_id() -> None:
    assert AGENT_ID == STORY_DEVELOP_AGENT_ID
    assert agent_id_problem(STORY_DEVELOP_AGENT_ID) is None


def test_dispatch_hold_is_its_own_id_derived_from_the_host_id() -> None:
    hold = dispatch_hold_agent("lithos-loom-samsara")

    assert hold == "lithos-loom-samsara-deliver"
    assert hold != "lithos-loom-samsara"
    assert agent_id_problem(hold) is None


def test_dispatch_hold_of_a_long_host_id_can_exceed_the_limit() -> None:
    longest_that_fits = "x" * (AGENT_ID_MAX_LENGTH - len("-deliver"))

    assert agent_id_problem(dispatch_hold_agent(longest_that_fits)) is None
    assert agent_id_problem(dispatch_hold_agent(longest_that_fits + "x")) is not None


def test_display_names_are_distinct_per_id() -> None:
    ids = (
        "lithos-loom-samsara",
        dispatch_hold_agent("lithos-loom-samsara"),
        STORY_DEVELOP_AGENT_ID,
    )

    names = {agent_display_name(agent_id) for agent_id in ids}

    assert len(names) == len(ids)
    assert all(name.startswith("Lithos Loom") for name in names)
