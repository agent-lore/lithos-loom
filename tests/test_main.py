"""Smoke tests for the Typer CLI dispatcher."""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent
from typing import Any

import pytest
from typer.testing import CliRunner

from lithos_loom import main as main_module
from lithos_loom.errors import LithosClientError
from lithos_loom.lithos_client import Task
from lithos_loom.main import app
from lithos_loom.subscriptions.dispatch_guards import READY_QUERY_LIMIT
from tests.support import FakeLithosClient

runner = CliRunner()


def test_help_lists_subcommands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for sub in ("run", "doctor", "validate-config", "config"):
        assert sub in result.stdout


def test_validate_config_succeeds(loom_config_env: Path) -> None:
    result = runner.invoke(app, ["validate-config"])
    assert result.exit_code == 0
    assert "lithos-orchestrator-test" in result.stdout
    assert "prd-decompose" in result.stdout


def test_validate_config_fails_clearly_when_missing(tmp_path: Path) -> None:
    """A bogus config path must exit non-zero with a useful message."""
    result = runner.invoke(
        app, ["validate-config", "--config", str(tmp_path / "nope.toml")]
    )
    assert result.exit_code != 0


# ── validate-config --dry-run ──────────────────────────────────────────


def _task(
    id_: str,
    *,
    tags: tuple[str, ...] = (),
    status: str = "open",
    title: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> Task:
    return Task(
        id=id_,
        title=title or f"Task {id_}",
        status=status,
        tags=tags,
        metadata=metadata or {},
        claims=(),
    )


def _patch_client(monkeypatch: pytest.MonkeyPatch, fake: FakeLithosClient) -> None:
    """Patch the LithosClient symbol the CLI imports with a factory."""

    def factory(*args: object, **kwargs: object) -> FakeLithosClient:
        return fake

    monkeypatch.setattr(main_module, "LithosClient", factory)


def test_dry_run_lists_matched_routes_per_task(
    loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task whose tags match a configured route is reported as 'would fire'."""
    fake = FakeLithosClient(
        tasks=[_task("abc123", tags=("trigger:prd-decompose",), title="Decompose me")]
    )
    _patch_client(monkeypatch, fake)

    result = runner.invoke(app, ["validate-config", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "abc123" in result.output
    assert "route:prd-decompose" in result.output
    assert fake.calls_to("task_list") == [
        {
            "status": "open",
            "with_claims": True,
            "resolved_since": None,
            "tags": None,
            "metadata_match": None,
            "task_type": None,
        }
    ]


def test_dry_run_flags_orphan_tasks(
    loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open task with no matching route or subscription is listed as orphan."""
    fake = FakeLithosClient(
        tasks=[_task("orph-1", tags=("unrouted",), title="Nobody wants me")]
    )
    _patch_client(monkeypatch, fake)

    result = runner.invoke(app, ["validate-config", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "orph-1" in result.output
    assert "orphan" in result.output.lower()


def test_dry_run_flags_dead_routes(
    loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured route that matches no open task is flagged as dead config."""
    fake = FakeLithosClient(tasks=[])  # no open tasks → every route is dead
    _patch_client(monkeypatch, fake)

    result = runner.invoke(app, ["validate-config", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "dead" in result.output.lower()
    assert "prd-decompose" in result.output


def test_dry_run_does_not_call_mutating_lithos_methods(
    loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--dry-run is non-mutating: no claim, complete, update, release, finding_post."""
    fake = FakeLithosClient(tasks=[_task("abc123", tags=("trigger:prd-decompose",))])
    _patch_client(monkeypatch, fake)

    result = runner.invoke(app, ["validate-config", "--dry-run"])

    assert result.exit_code == 0, result.output
    forbidden = {
        "task_claim",
        "task_release",
        "task_renew",
        "task_complete",
        "task_update",
        "finding_post",
    }
    assert not (set(fake.mutating_calls) & forbidden), fake.mutating_calls


def test_dry_run_rejects_unknown_subscription_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A misspelled subscription action fails the dry-run loudly.

    The dry-run validates each config action against SUBSCRIPTION_ACTIONS
    (via build_runners' handler-map check), so a typo like
    ``obsidian-projction`` surfaces as an unknown handler + non-zero exit
    instead of a silently inert subscription (ARCH-6)."""
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        dedent(
            f"""
            [orchestrator]
            agent_id = "typo-test"
            lithos_url = "http://localhost:8765"
            work_dir = "{tmp_path / "work"}"
            log_level = "info"

            [[subscriptions]]
            name = "typo-sub"
            on = ["lithos.task.created"]
            action = "obsidian-projction"
            """
        )
    )
    _patch_client(monkeypatch, FakeLithosClient(tasks=[]))

    result = runner.invoke(
        app, ["validate-config", "--dry-run", "--config", str(config_path)]
    )

    assert result.exit_code == 1, result.output
    assert "unknown handler" in result.stderr
    assert "obsidian-projction" in result.stderr


def test_dry_run_clear_error_when_lithos_unreachable(
    loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the Lithos session cannot be opened, fail with a clear message that
    points the operator at ``lithos-loom doctor`` for follow-up.
    """

    _patch_client(
        monkeypatch, FakeLithosClient(fail_connect=OSError("connection refused"))
    )

    result = runner.invoke(app, ["validate-config", "--dry-run"])
    assert result.exit_code != 0
    assert "doctor" in result.output.lower() or "doctor" in (
        result.stderr if result.stderr else ""
    )


def test_dry_run_matches_subscription_with_where_predicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Subscriptions with a where expression are evaluated during dry-run.

    Pins that the dry-run uses the same matcher machinery the bus uses at
    runtime, so the table reflects what would actually fire.
    """
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        dedent(
            """
            [orchestrator]
            agent_id = "lithos-orchestrator-test"
            lithos_url = "http://localhost:8765"

            [[subscriptions]]
            name = "high-priority-only"
            on = "lithos.task.created"
            action = "noop"
            where = "task.get('title') == 'urgent'"
            """
        )
    )
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    fake = FakeLithosClient(
        tasks=[
            _task("hi", title="urgent"),
            _task("lo", title="meh"),
        ]
    )
    _patch_client(monkeypatch, fake)

    result = runner.invoke(app, ["validate-config", "--dry-run"])

    assert result.exit_code == 0, result.output
    # The where predicate fires for "hi" but not for "lo".
    lines = result.output.splitlines()
    high_lines = [
        line for line in lines if "hi" in line and "high-priority-only" in line
    ]
    low_lines = [
        line for line in lines if "lo" in line and "high-priority-only" in line
    ]
    assert any("would fire" in line.lower() or "✓" in line for line in high_lines)
    # "lo" appears in the orphan list, but should NOT show a "would fire"
    # against the where-gated subscription.
    for line in low_lines:
        assert "would fire" not in line.lower() and "✓" not in line


def test_dry_run_subscription_with_updated_event_type_fires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subscription with on='lithos.task.updated' must show as 'would fire'
    when its filter matches the task — the dry-run must test the sub
    against every type in its on-list, not hard-code lithos.task.created.
    """
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        dedent(
            """
            [orchestrator]
            agent_id = "lithos-orchestrator-test"
            lithos_url = "http://localhost:8765"

            [[subscriptions]]
            name = "updated-only"
            on = "lithos.task.updated"
            action = "noop"
            match.tags = ["any-tag"]
            """
        )
    )
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    fake = FakeLithosClient(tasks=[_task("t1", tags=("any-tag",))])
    _patch_client(monkeypatch, fake)

    result = runner.invoke(app, ["validate-config", "--dry-run"])

    assert result.exit_code == 0, result.output
    sub_lines = [
        line
        for line in result.output.splitlines()
        if "subscription:updated-only" in line
    ]
    assert sub_lines, result.output
    assert any("would fire" in line.lower() or "✓" in line for line in sub_lines)


def _route_row(output: str, task_id: str, route: str = "prd-decompose") -> str:
    """The route row printed under ``task_id``'s heading."""
    lines = output.splitlines()
    idx = next(i for i, line in enumerate(lines) if line.startswith(task_id))
    return next(line for line in lines[idx + 1 : idx + 5] if f"route:{route}" in line)


def test_dry_run_route_deferred_when_task_is_blocked(
    loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """US7: a tag-matching open task Lithos does not consider ready must NOT
    be reported as 'would fire'. Readiness comes from lithos_task_ready — the
    dry-run no longer mirrors the scheduler client-side (US5)."""
    fake = FakeLithosClient(
        tasks=[
            _task("blocked", tags=("trigger:prd-decompose",)),
            _task("upstream", status="open"),
        ],
    )
    fake.add_edge(from_task_id="upstream", to_task_id="blocked", type="blocks")
    _patch_client(monkeypatch, fake)

    result = runner.invoke(app, ["validate-config", "--dry-run"])

    assert result.exit_code == 0, result.output
    row = _route_row(result.output, "blocked")
    assert "✓" not in row, row
    assert "deferred" in row.lower(), row
    # The dry-run asked Lithos rather than resolving deps itself.
    assert fake.called("task_ready")
    assert not fake.called("task_get")


def test_dry_run_shows_structured_blocker_reason(
    loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """US7: the operator sees WHICH predecessor holds the task, and of what
    kind — not a flat 'deps not complete' string."""
    fake = FakeLithosClient(
        tasks=[
            _task("blocked", tags=("trigger:prd-decompose",)),
            _task("upstream", status="open"),
        ],
    )
    fake.add_edge(from_task_id="upstream", to_task_id="blocked", type="blocks")
    _patch_client(monkeypatch, fake)

    result = runner.invoke(app, ["validate-config", "--dry-run"])

    # kind + which predecessor + its status — not a flat "deps not complete".
    assert "deferred (task: upstream (open))" in _route_row(result.output, "blocked")


def test_dry_run_cancelled_blocker_reported_as_unsatisfiable(
    loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The epic-G precondition, surfaced to the operator: a CANCELLED blocker
    keeps its dependent blocked, and the reason says it needs intervention
    rather than looking like an ordinary wait."""
    fake = FakeLithosClient(
        tasks=[
            _task("blocked", tags=("trigger:prd-decompose",)),
            _task("upstream", status="cancelled"),
        ],
    )
    fake.add_edge(from_task_id="upstream", to_task_id="blocked", type="blocks")
    _patch_client(monkeypatch, fake)

    result = runner.invoke(app, ["validate-config", "--dry-run"])

    row = _route_row(result.output, "blocked")
    assert "✓" not in row, row
    # Distinct from an ordinary wait: this one needs intervention.
    assert "deferred (blocker_unsatisfiable: upstream (cancelled))" in row, row


def _summary_lines(output: str, header: str) -> list[str]:
    """The indented entries under a Summary section header (``[]`` if absent)."""
    lines = output.splitlines()
    start = next((i for i, line in enumerate(lines) if header in line), None)
    if start is None:
        return []
    entries: list[str] = []
    for line in lines[start + 1 :]:
        if not line.startswith("    "):
            break
        entries.append(line.strip())
    return entries


def test_dry_run_deferred_task_is_not_an_orphan_and_its_route_is_not_dead(
    loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A blocked task IS routed — it's waiting on the ready-queue, not missing
    config. Counting it as unmatched would report it as an orphan and its route
    as dead config, telling the operator to fix routing when the truth is
    'not ready yet'. `upstream` (no trigger tag) is the genuine orphan here.
    """
    fake = FakeLithosClient(
        tasks=[
            _task("blocked", tags=("trigger:prd-decompose",)),
            _task("upstream", status="open"),
        ],
    )
    fake.add_edge(from_task_id="upstream", to_task_id="blocked", type="blocks")
    _patch_client(monkeypatch, fake)

    result = runner.invoke(app, ["validate-config", "--dry-run"])

    assert result.exit_code == 0, result.output
    orphans = _summary_lines(result.output, "orphan tasks")
    assert any(line.startswith("upstream") for line in orphans), orphans
    assert not any(line.startswith("blocked") for line in orphans), orphans
    assert "prd-decompose" not in _summary_lines(result.output, "dead routes")


def test_dry_run_readiness_sweeps_are_bounded_and_claim_free(
    loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither sweep has a per-task filter, so both must be explicitly capped
    (the default limit of 50 would silently truncate); and the ready sweep
    shouldn't pay to fetch claims the report never reads."""
    fake = FakeLithosClient(tasks=[_task("ready", tags=("trigger:prd-decompose",))])
    _patch_client(monkeypatch, fake)

    runner.invoke(app, ["validate-config", "--dry-run"])

    ready_call = fake.calls_to("task_ready")[0]
    assert ready_call["limit"] == READY_QUERY_LIMIT
    assert ready_call["with_claims"] is False
    assert fake.calls_to("task_blocked")[0]["limit"] == READY_QUERY_LIMIT


def test_dry_run_route_fires_when_task_is_ready(
    loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate doesn't over-correct: an unblocked task still fires."""
    fake = FakeLithosClient(tasks=[_task("ready", tags=("trigger:prd-decompose",))])
    _patch_client(monkeypatch, fake)

    result = runner.invoke(app, ["validate-config", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "✓" in _route_row(result.output, "ready")


# Sentinel that keeps LithosClientError importable in this module so tests
# referencing it don't lose to import pruning even when the symbol isn't
# actively used.
_ = LithosClientError


# ── doctor CLI integration (US15) ──────────────────────────────────────


def _write_doctor_config(
    tmp_path: Path,
    *,
    vault_path: Path | None,
    projects: tuple[str, ...] = (),
) -> Path:
    """Write a minimal config.toml; include [obsidian_sync] only when
    ``vault_path`` is provided, and one ``[projects.<slug>]`` per slug."""
    config_path = tmp_path / "config.toml"
    parts = [
        "[orchestrator]",
        'agent_id = "lithos-orchestrator-test"',
        'lithos_url = "http://localhost:8765"',
        f'work_dir = "{tmp_path / "work"}"',
        "",
    ]
    if vault_path is not None:
        parts.extend(
            [
                "[obsidian_sync]",
                f'vault_path = "{vault_path}"',
                'tasks_file = "_lithos/tasks.md"',
                "",
            ]
        )
    for slug in projects:
        parts.extend([f"[projects.{slug}]", f'repo = "{tmp_path / slug}"', ""])
    config_path.write_text("\n".join(parts))
    return config_path


def test_doctor_succeeds_on_healthy_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All three vault checks + the task-graph probe pass."""
    vault = tmp_path / "vault"
    vault.mkdir()
    config = _write_doctor_config(tmp_path, vault_path=vault)
    _patch_client(monkeypatch, FakeLithosClient())

    result = runner.invoke(app, ["doctor", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert "vault_path_exists" in result.output
    assert "lithos_subdir_creatable" in result.output
    assert "probe_write_read_roundtrip" in result.output
    assert "✓ agent_registration" in result.output
    assert "task_graph_extension" in result.output
    assert "OK: 5 passed, 0 failed" in result.output
    # Probe file cleaned up.
    assert not (vault / "_lithos" / ".doctor-probe.tmp").exists()


def test_doctor_fails_with_exit_1_on_missing_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """vault_path pointing at a nonexistent dir → ✗ + FAIL + exit 1
    (task-graph probe still passes against the fake)."""
    missing_vault = tmp_path / "no-such-vault"
    config = _write_doctor_config(tmp_path, vault_path=missing_vault)
    _patch_client(monkeypatch, FakeLithosClient())

    result = runner.invoke(app, ["doctor", "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert "vault_path_exists" in result.output
    assert "does not exist" in result.output
    assert "FAIL: 2 passed, 1 failed" in result.output


def test_doctor_skips_vault_probes_when_no_obsidian_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No [obsidian_sync] → skip vault; the Lithos checks still run."""
    config = _write_doctor_config(tmp_path, vault_path=None)
    _patch_client(monkeypatch, FakeLithosClient())

    result = runner.invoke(app, ["doctor", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert "vault probe skipped" in result.output
    assert "OK: 2 passed, 0 failed" in result.output


def test_doctor_skips_project_probe_when_no_projects_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slice 4 replaced the US-35 placeholder with the actual project
    probe. When ``[projects]`` is empty the probe is skipped cleanly
    (no Lithos round-trip, no failure) — the operator sees a clear
    ⊘ line rather than a fail-cascade."""
    config = _write_doctor_config(tmp_path, vault_path=None)
    _patch_client(monkeypatch, FakeLithosClient())
    result = runner.invoke(app, ["doctor", "--config", str(config)])
    assert "project probe skipped" in result.output
    assert "[projects] table is empty" in result.output


def test_doctor_fails_with_exit_nonzero_on_missing_config(tmp_path: Path) -> None:
    """Bogus config path → exit ≠ 0 via _load_or_exit (matches
    validate-config behavior)."""
    result = runner.invoke(
        app, ["doctor", "--config", str(tmp_path / "no-such-config.toml")]
    )
    assert result.exit_code != 0


# ── doctor task-graph probe + run boot gate (Epic G US1) ───────────────


def test_doctor_fails_when_task_graph_extension_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Lithos that errors on the graph tools fails the doctor run (exit 1)."""
    config = _write_doctor_config(tmp_path, vault_path=None)
    fake = FakeLithosClient()
    fake.raise_on["task_ready"] = LithosClientError("unknown_tool", "no such tool")
    _patch_client(monkeypatch, fake)

    result = runner.invoke(app, ["doctor", "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert "task_graph_extension" in result.output
    assert "FAIL" in result.output


def test_doctor_reports_lithos_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connect failure surfaces as lithos_unreachable, not a crash."""
    config = _write_doctor_config(tmp_path, vault_path=None)
    _patch_client(monkeypatch, FakeLithosClient(fail_connect=OSError("refused")))

    result = runner.invoke(app, ["doctor", "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert "lithos_unreachable" in result.output


# The real connect failure is the second shape: anyio wraps the transport error
# in a group whose own message names only the group (#472).
_CONNECT_FAILURES = [
    pytest.param(OSError("All connection attempts failed"), id="oserror"),
    pytest.param(
        ExceptionGroup(
            "unhandled errors in a TaskGroup",
            [ConnectionError("All connection attempts failed")],
        ),
        id="exception-group",
    ),
]


@pytest.mark.parametrize("failure", _CONNECT_FAILURES)
def test_doctor_reports_lithos_unreachable_with_projects_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """#472: the project probe's own connect failing is a failed check too,
    not a traceback that swallows doctor's summary."""
    config = _write_doctor_config(tmp_path, vault_path=None, projects=("demo",))
    _patch_client(monkeypatch, FakeLithosClient(fail_connect=failure))

    result = runner.invoke(app, ["doctor", "--config", str(config)])

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.output.count("✗ lithos_unreachable:") == 2
    assert "FAIL: 0 passed, 2 failed" in result.output


@pytest.mark.parametrize("failure", _CONNECT_FAILURES)
def test_lithos_unreachable_names_the_underlying_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    config = _write_doctor_config(tmp_path, vault_path=None, projects=("demo",))
    _patch_client(monkeypatch, FakeLithosClient(fail_connect=failure))

    result = runner.invoke(app, ["doctor", "--config", str(config)])

    unreachable = [
        line
        for line in result.output.splitlines()
        if line.lstrip().startswith("✗ lithos_unreachable:")
    ]
    assert len(unreachable) == 2, result.output
    for line in unreachable:
        assert line.endswith(
            "could not reach Lithos at http://localhost:8765: "
            "All connection attempts failed"
        ), line


def _stub_supervisor(monkeypatch: pytest.MonkeyPatch) -> list:
    """Replace Supervisor with a stub recording construction; ``run()`` → 0.

    Lets the boot-gate tests assert whether ``run`` reached the supervisor
    without spawning real child processes."""
    constructed: list = []

    class _StubSupervisor:
        def __init__(self, *args: object, **kwargs: object) -> None:
            constructed.append((args, kwargs))

        async def run(self) -> int:
            return 0

    monkeypatch.setattr(main_module, "Supervisor", _StubSupervisor)
    return constructed


def test_run_refuses_to_boot_without_task_graph_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _write_doctor_config(tmp_path, vault_path=None)
    fake = FakeLithosClient()
    fake.raise_on["task_ready"] = LithosClientError("unknown_tool", "no such tool")
    _patch_client(monkeypatch, fake)
    constructed = _stub_supervisor(monkeypatch)

    result = runner.invoke(app, ["run", "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert "refusing to start" in result.output
    assert constructed == []  # never reached the supervisor


def test_run_refuses_to_boot_when_lithos_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _write_doctor_config(tmp_path, vault_path=None)
    # Model the real connect failure: LithosClient.__aenter__ re-raises the
    # anyio-wrapped ExceptionGroup (not a bare OSError), so the boot gate must
    # catch that too rather than crash with an unhandled exception.
    boom = ExceptionGroup("connect failed", [ConnectionError("refused")])
    _patch_client(monkeypatch, FakeLithosClient(fail_connect=boom))
    constructed = _stub_supervisor(monkeypatch)

    result = runner.invoke(app, ["run", "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert "lithos_unreachable" in result.output
    assert constructed == []


def test_run_boots_when_task_graph_extension_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _write_doctor_config(tmp_path, vault_path=None)
    _patch_client(monkeypatch, FakeLithosClient())
    constructed = _stub_supervisor(monkeypatch)

    result = runner.invoke(app, ["run", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert len(constructed) == 1  # boot gate passed → supervisor started


def test_eval_group_is_mounted_with_its_commands() -> None:
    """Registration goes through the REAL top-level app, not `review.cli`.

    Importing `eval_app` from `review.cli` would register the commands as a side
    effect of the import itself, so a test doing that proves nothing about
    `main.py`. Since the group now lives in `review.app` and each command module
    registers onto it on import, dropping the side-effect import from `main.py`
    has to fail here.
    """
    result = runner.invoke(app, ["eval", "--help"])
    assert result.exit_code == 0
    assert "review" in result.output
    assert "rescore" in result.output
    assert "triage" in result.output


def test_run_reaps_orphaned_containers_before_spawning_children(
    loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #407 slice 2a: the previous daemon's runs died with it, but their --rm
    # containers did not — they are reaped at boot, before any child could
    # start a run beside them
    order: list[str] = []
    monkeypatch.setattr(
        main_module, "_require_task_graph_or_exit", lambda cfg: order.append("gate")
    )
    monkeypatch.setattr(
        main_module.orphans,
        "reap_orphaned_containers",
        lambda: order.append("reap") or ["loom-develop-dead-coder"],
    )

    grace: list[float] = []

    class _Sup:
        def __init__(self, cfg, categories, *, shutdown_grace_seconds):
            order.append("supervisor")
            grace.append(shutdown_grace_seconds)

        async def run(self):
            return 0

    monkeypatch.setattr(main_module, "Supervisor", _Sup)
    result = runner.invoke(app, ["run"])
    assert result.exit_code == 0, result.output
    # the reap needs nothing from Lithos, and "Lithos is down, restart loom"
    # is exactly the boot where the old containers are still around — so it
    # runs before the boot gate can refuse (opus round 1)
    assert order == ["reap", "gate", "supervisor"]
    assert grace == [30.0]


# ── the supervisor's pidfile (#407 slice 3) ──────────────────────────────


def _pidfile_stub_supervisor(monkeypatch: pytest.MonkeyPatch, path: Path) -> list:
    """A Supervisor stub whose run() records what the pidfile said mid-run."""
    from lithos_loom.runner import pidfile

    seen: list = []

    class _Sup:
        def __init__(self, *a: object, **kw: object) -> None:
            pass

        async def run(self) -> int:
            seen.append((pidfile.read_pidfile(path), pidfile.holder_alive(path)))
            return 0

    monkeypatch.setattr(main_module, "Supervisor", _Sup)
    return seen


def test_run_holds_the_pidfile_for_its_lifetime_and_releases_it_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lithos_loom.runner import pidfile

    config = _write_doctor_config(tmp_path, vault_path=None)
    _patch_client(monkeypatch, FakeLithosClient())
    path = pidfile.pidfile_path(tmp_path / "work")
    seen = _pidfile_stub_supervisor(monkeypatch, path)

    result = runner.invoke(app, ["run", "--config", str(config)])
    assert result.exit_code == 0, result.output
    ((identity, held),) = seen
    assert identity is not None and identity.pid == __import__("os").getpid()
    assert held is True  # locked while the supervisor ran
    assert path.exists() and pidfile.holder_alive(path) is False  # released after


def test_run_releases_the_pidfile_when_the_supervisor_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lithos_loom.runner import pidfile

    config = _write_doctor_config(tmp_path, vault_path=None)
    _patch_client(monkeypatch, FakeLithosClient())
    path = pidfile.pidfile_path(tmp_path / "work")

    class _Sup:
        def __init__(self, *a: object, **kw: object) -> None:
            pass

        async def run(self) -> int:
            raise RuntimeError("boom")

    monkeypatch.setattr(main_module, "Supervisor", _Sup)
    result = runner.invoke(app, ["run", "--config", str(config)])
    assert result.exit_code != 0
    assert pidfile.holder_alive(path) is False


def test_run_refuses_to_boot_beside_a_live_daemon_on_the_same_work_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The claim is the first thing `run` does — before the reap and the
    boot gate — and a refused boot touches neither containers nor Lithos."""
    from lithos_loom.runner import pidfile

    config = _write_doctor_config(tmp_path, vault_path=None)
    touched: list[str] = []
    monkeypatch.setattr(
        main_module.orphans, "reap_orphaned_containers", lambda: touched.append("reap")
    )
    monkeypatch.setattr(
        main_module, "_require_task_graph_or_exit", lambda cfg: touched.append("gate")
    )
    constructed = _stub_supervisor(monkeypatch)
    path = pidfile.pidfile_path(tmp_path / "work")
    holder = pidfile.claim_pidfile(path)  # this very process, holding the lock
    assert holder is not None
    try:
        result = runner.invoke(app, ["run", "--config", str(config)])
    finally:
        holder.release()
    assert result.exit_code == 1, result.output
    assert (
        "already running" in result.output and str(holder.identity.pid) in result.output
    )
    assert touched == [] and constructed == []
    assert pidfile.read_pidfile(path) == holder.identity  # the holder's file, untouched


def test_run_boots_over_a_stale_pidfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A previous daemon's file — released, whatever it names — is claimed over."""
    from lithos_loom.runner import pidfile

    config = _write_doctor_config(tmp_path, vault_path=None)
    _patch_client(monkeypatch, FakeLithosClient())
    constructed = _stub_supervisor(monkeypatch)
    path = pidfile.pidfile_path(tmp_path / "work")
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"pid": 4242, "start_ticks": 1, "host_boot": "another-boot"}', encoding="utf-8"
    )

    result = runner.invoke(app, ["run", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert len(constructed) == 1
    assert pidfile.read_pidfile(path) is not None
    assert pidfile.read_pidfile(path).pid == __import__("os").getpid()  # type: ignore[union-attr]


def test_run_refuses_to_boot_when_the_pidfile_cannot_be_claimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #418 review (Medium): the pidfile is the singleton boundary, not
    an operability aid — a claim that cannot be established fails the boot
    closed, with a diagnostic, rather than starting a daemon nobody can
    drain beside one that may already be running."""
    config = _write_doctor_config(tmp_path, vault_path=None)
    _patch_client(monkeypatch, FakeLithosClient())
    constructed = _stub_supervisor(monkeypatch)
    (tmp_path / "work").write_text("a file where the work dir should be")

    result = runner.invoke(app, ["run", "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert "could not claim the daemon pidfile" in result.output
    assert "refusing to start" in result.output
    assert constructed == []


def test_run_releases_the_pidfile_when_the_boot_gate_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lithos_loom.runner import pidfile

    config = _write_doctor_config(tmp_path, vault_path=None)
    fake = FakeLithosClient()
    fake.raise_on["task_ready"] = LithosClientError("unknown_tool", "no such tool")
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["run", "--config", str(config)])
    assert result.exit_code != 0
    assert pidfile.holder_alive(pidfile.pidfile_path(tmp_path / "work")) is False
