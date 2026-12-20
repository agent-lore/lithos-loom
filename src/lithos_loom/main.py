"""Top-level CLI dispatcher for the ``lithos-loom`` binary.

Subcommands:

* ``lithos-loom run`` — start the daemon (supervisor + child processes)
* ``lithos-loom doctor`` — verify the vault is writable, Lithos speaks
  the task-graph extension, and project TOML entries match Lithos
* ``lithos-loom validate-config`` — typecheck the TOML config
* ``lithos-loom validate-config --dry-run`` — also poll Lithos and print
  which routes / subscriptions would fire for each open task
* ``lithos-loom config --show`` — print the merged effective config
* ``lithos-loom drain`` — ask the running daemon to finish its in-flight
  runs and exit, so a restart is safe by construction (#407)
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Coroutine, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

import typer

from lithos_loom.bus import Event, EventBus
from lithos_loom.cli import develop_app, obsidian_sync_app, project_app, task_app
from lithos_loom.cli.brief_reviews import (
    brief_reviews_output,
    collect_brief_reviews,
    line_safe,
)
from lithos_loom.cli.drain import drain_daemon
from lithos_loom.cli.gates import collect_gate_rows, render_report
from lithos_loom.cli.gates_shadow import (
    collect_shadow_rows,
    parse_since,
    render_shadow_report,
)
from lithos_loom.config import (
    LoomConfig,
    RouteConfig,
    SubscriptionConfig,
    load_config,
)
from lithos_loom.doctor import (
    CheckResult,
    boot_refusal,
    format_results,
    run_lithos_checks,
    run_project_checks,
    run_vault_checks,
)
from lithos_loom.errors import LithosClientError, LithosLoomError
from lithos_loom.lithos_client import BlockedTask, Blocker, LithosClient, Task
from lithos_loom.runner import orphans, pidfile
from lithos_loom.subscriptions import (
    SUBSCRIPTION_ACTIONS,
    SubscriptionContext,
    build_runners,
)
from lithos_loom.subscriptions._noop import handle as _noop_handle
from lithos_loom.subscriptions.dispatch_guards import READY_QUERY_LIMIT
from lithos_loom.supervisor import Supervisor, default_categories

app = typer.Typer(
    name="lithos-loom",
    help="Workflow orchestration daemon for Lithos tasks.",
    no_args_is_help=True,
    add_completion=True,
)
app.add_typer(task_app, name="task")
app.add_typer(project_app, name="project")
app.add_typer(obsidian_sync_app, name="obsidian-sync")
app.add_typer(develop_app, name="develop")

# On-demand eval harnesses (#183) — not part of `make check`; host-only.
# Import the command modules for their registration side effects; the group
# itself lives in `app` so several commands can share its pre-paid checks.
from lithos_loom.evals.resolve import cli as _eval_resolve_cli  # noqa: E402,F401
from lithos_loom.evals.review import cli as _eval_review_cli  # noqa: E402,F401
from lithos_loom.evals.review import cli_rescore as _eval_rescore  # noqa: E402,F401
from lithos_loom.evals.review.app import eval_app  # noqa: E402
from lithos_loom.evals.triage import cli as _eval_triage_cli  # noqa: E402,F401

# The command modules register on import; naming them here keeps the
# registration greppable and stops linters reading the imports as dead.
_EVAL_COMMAND_MODULES = (
    _eval_review_cli,
    _eval_rescore,
    _eval_triage_cli,
    _eval_resolve_cli,
)
app.add_typer(eval_app, name="eval")


@app.command()
def run(
    config: Path | None = typer.Option(
        None,
        "--config",
        "-c",
        help="Explicit TOML config path (overrides LITHOS_LOOM_CONFIG).",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview matched tasks; no claims or writes.",
    ),
) -> None:
    """Start the daemon: poll Lithos, claim matching tasks, dispatch plugins."""
    cfg = _load_or_exit(config)
    if dry_run:
        # `lithos-loom run --dry-run` is shorthand for the dedicated
        # validate-config subcommand below, which is the canonical home
        # for the simulation logic. Forward and exit with its code.
        raise typer.Exit(_run_dry_run(cfg))
    # Configure root logging so the supervisor's own INFO/WARNING lines
    # (spawned child, [Friction] child crash, SIGKILL fallback) reach the
    # operator. Child processes call basicConfig themselves; this only
    # affects the parent. basicConfig is a no-op if pytest has already
    # attached its capture handler, so tests are unaffected.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs every MCP-over-SSE message at INFO, drowning out our own
    # operational logs. Demote to WARNING — connection failures still
    # surface, per-call traffic doesn't.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # #407 slice 3: one daemon per work dir. The pidfile is how `drain` finds
    # it, and its lock is the singleton boundary: a held one means a second
    # boot beside a running daemon (two route-runners claiming the same
    # tasks), refused before anything else — the reap and the boot gate
    # below open no window. A lock that cannot be established at all is a
    # refusal too (PR #418 review): without it the boundary cannot be proven.
    pidfile_path = pidfile.pidfile_path(cfg.orchestrator.work_dir)
    try:
        claim = pidfile.claim_pidfile(pidfile_path)
    except OSError as exc:
        typer.echo(
            f"lithos-loom run: could not claim the daemon pidfile {pidfile_path} "
            f"({exc}); refusing to start — one daemon per work_dir cannot be "
            "guaranteed without it (fix the work_dir, or point the config at one "
            "that can hold a lock)",
            err=True,
        )
        raise typer.Exit(1) from None
    if claim is None:
        holder = pidfile.read_pidfile(pidfile_path)
        typer.echo(
            f"lithos-loom run: a daemon (pid "
            f"{holder.pid if holder else '?'}) is already running on "
            f"work_dir {cfg.orchestrator.work_dir} — `lithos-loom drain` or "
            f"stop it first (pidfile {pidfile_path})",
            err=True,
        )
        raise typer.Exit(1)
    # Boot gate (Epic G US1): refuse to start against a Lithos that lacks the
    # task-graph extension — the runner's dependency scheduling relies on it, so
    # an incompatible server must surface at boot, not mid-PRD. This is a real
    # startup round-trip; if Lithos is unreachable / mid-restart the daemon also
    # won't start (re-run once Lithos is back).
    # #407: the previous daemon's runs died with it; their --rm containers did
    # not. Reap the ones whose owner is gone before any child starts a run —
    # and before the boot gate, which needs Lithos: "Lithos is down, restart
    # loom" is exactly the boot where the old containers are still around.
    try:
        reaped = orphans.reap_orphaned_containers()
        if reaped:
            logging.getLogger(__name__).warning(
                "reaped %d orphaned run container(s) from a previous daemon: %s",
                len(reaped),
                ", ".join(reaped),
            )
        _require_task_graph_or_exit(cfg)
        sup = Supervisor(
            cfg,
            default_categories(),
            shutdown_grace_seconds=cfg.orchestrator.shutdown_grace_seconds,
        )
        exit_code = asyncio.run(sup.run())
    finally:
        claim.release()  # the file stays; the released lock is what makes it stale
    raise typer.Exit(exit_code)


@app.command()
def drain(
    config: Path | None = typer.Option(
        None,
        "--config",
        "-c",
        help="Explicit TOML config path (overrides LITHOS_LOOM_CONFIG).",
    ),
    timeout: float = typer.Option(
        0.0,
        "--timeout",
        min=0.0,
        help="Seconds to wait for the daemon to exit; 0 waits without a deadline.",
    ),
) -> None:
    """Ask the running daemon to finish its in-flight runs and exit.

    Sends SIGUSR1 to the supervisor named by the pidfile under the
    configured work dir: every child stops admitting new dispatch (the
    route-runner claims nothing more; the watcher's remediation, merge-gate
    and conflict-resolve dispatchers answer `draining`), finishes what is in
    flight, and exits; the supervisor exits 0 when the last one has, and
    this command returns then — the restart is safe by construction and no
    run is killed. Exit codes: `0` the daemon exited; `1` no daemon to
    signal (no pidfile, a stale one, or the signal could not be sent); `2`
    `--timeout` ran out with the daemon still draining (it keeps draining;
    SIGTERM stops it now instead, refunding a killed remediation round).
    """
    cfg = _load_or_exit(config)
    outcome = drain_daemon(
        pidfile.pidfile_path(cfg.orchestrator.work_dir), timeout=timeout
    )
    typer.echo(outcome.message)
    raise typer.Exit(outcome.code)


@app.command()
def doctor(
    config: Path | None = typer.Option(
        None,
        "--config",
        "-c",
        help="Explicit TOML config path.",
    ),
) -> None:
    """Verify the vault is writable, Lithos accepts loom's agent id and speaks
    the task-graph extension, and project TOML entries match Lithos.

    Runs three vault probes (vault_path exists, ``_lithos/`` creatable,
    write+read round-trip), registers the orchestrator agent id, probes the
    Lithos task-graph extension end to end (the same checks the daemon boot
    gate requires — Epic G US1), and verifies every TOML ``[projects.<slug>]``
    entry has a matching Lithos project-context doc.

    Exit codes: 0 if all checks passed (or were skipped); 1 if any
    check failed; 2 if the config couldn't be loaded.
    """
    cfg = _load_or_exit(config)
    typer.echo(f"lithos-loom doctor: {cfg.source_path}")

    vault_results = run_vault_checks(cfg)
    if vault_results:
        for line in format_results(vault_results):
            typer.echo(line)
    else:
        typer.echo("  ⊘ vault probe skipped: no [obsidian_sync] in config")

    # Lithos task-graph capability: the same probe the daemon boot gate runs.
    # Always checked (it's a server capability, not project-dependent); a
    # connectivity failure surfaces as a single failing check, not a crash.
    task_graph_results = asyncio.run(_run_task_graph_checks_async(cfg))
    for line in format_results(task_graph_results):
        typer.echo(line)

    # TOML project entries must match Lithos project-context docs. Skip
    # cleanly when [projects] is empty; otherwise spin up a one-shot
    # LithosClient. Transport failures surface as a single failing
    # check rather than crashing the doctor run.
    project_results: list = []
    if cfg.projects:
        project_results = asyncio.run(_run_project_checks_async(cfg))
        for line in format_results(project_results):
            typer.echo(line)
    else:
        typer.echo("  ⊘ project probe skipped: [projects] table is empty")

    all_results = vault_results + task_graph_results + project_results
    failed = [r for r in all_results if not r.passed]
    passed = [r for r in all_results if r.passed]
    if failed:
        typer.echo(f"FAIL: {len(passed)} passed, {len(failed)} failed")
        raise typer.Exit(1)
    typer.echo(f"OK: {len(passed)} passed, 0 failed")


async def _run_project_checks_async(cfg: LoomConfig) -> list:
    """One-shot ``LithosClient`` wrapper around
    :func:`run_project_checks`. Mirrors the
    :func:`_create_task_async` pattern in ``cli/task.py``."""
    async with LithosClient(
        cfg.orchestrator.lithos_url, agent_id=cfg.orchestrator.agent_id
    ) as client:
        return await run_project_checks(cfg, client)


async def _run_task_graph_checks_async(cfg: LoomConfig) -> list[CheckResult]:
    """One-shot ``LithosClient`` wrapper around :func:`run_lithos_checks`
    (agent registration, then the task-graph probe).

    A failure to even connect (``async with`` entry raises) is classified as
    ``lithos_unreachable`` — distinct from the ``task_graph_extension`` failure
    the probe itself returns when the server is reachable but incompatible —
    so callers can word the message accordingly. Both still fail the boot gate.

    ``LithosClient.__aenter__`` surfaces a transport failure as whatever the
    MCP/anyio connect raised — a plain ``OSError`` or, when it happens inside a
    task group, an ``ExceptionGroup`` wrapping (e.g.) ``httpx.ConnectError`` —
    so the catch spans both, plus ``LithosClientError``. We catch
    ``ExceptionGroup`` (all-``Exception`` leaves) rather than the wider
    ``BaseExceptionGroup`` so a group carrying ``KeyboardInterrupt`` /
    ``SystemExit`` / bare ``CancelledError`` still propagates.
    """
    try:
        async with LithosClient(
            cfg.orchestrator.lithos_url, agent_id=cfg.orchestrator.agent_id
        ) as client:
            return await run_lithos_checks(client, agent=cfg.orchestrator.agent_id)
    except (LithosClientError, OSError, ExceptionGroup) as exc:
        return [
            CheckResult(
                "lithos_unreachable",
                False,
                f"could not reach Lithos at {cfg.orchestrator.lithos_url}: {exc}",
            )
        ]


def _require_task_graph_or_exit(cfg: LoomConfig) -> None:
    """Boot gate: register the agent id, run the task-graph probe, and refuse
    to start on any failure.

    Echoes each check line, then exits non-zero if Lithos refuses the agent
    id, the extension is missing / broken or Lithos is unreachable — every
    daemon write needs the id, and the daemon cannot schedule dependencies
    without the server-side ready-queue, so it must not start half-crippled.
    """
    results = asyncio.run(_run_task_graph_checks_async(cfg))
    for line in format_results(results):
        typer.echo(line)
    refusal = boot_refusal(results)
    if refusal is not None:
        typer.echo(refusal)
        raise typer.Exit(1)


@app.command("validate-config")
def validate_config(
    config: Path | None = typer.Option(
        None,
        "--config",
        "-c",
        help="Explicit TOML config path.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        "-n",
        help=(
            "Connect to Lithos and simulate routing against the current "
            "open-task list; print which routes/subscriptions would fire. "
            "Non-mutating."
        ),
    ),
) -> None:
    """Typecheck the TOML; with ``--dry-run`` also simulate routing."""
    cfg = _load_or_exit(config)
    typer.echo(f"OK: {cfg.source_path}")
    typer.echo(f"  orchestrator.agent_id: {cfg.orchestrator.agent_id}")
    typer.echo(f"  orchestrator.lithos_url: {cfg.orchestrator.lithos_url}")
    typer.echo(f"  projects: {sorted(cfg.projects)}")
    typer.echo(f"  routes: {[r.name for r in cfg.routes]}")
    typer.echo(f"  subscriptions: {[s.name for s in cfg.subscriptions]}")
    if cfg.environment:
        typer.echo(f"  environment: {cfg.environment}")
    if dry_run:
        raise typer.Exit(_run_dry_run(cfg))


@app.command("config")
def show_config(
    config: Path | None = typer.Option(
        None,
        "--config",
        "-c",
        help="Explicit TOML config path.",
    ),
    show: bool = typer.Option(
        False, "--show", help="Print the merged effective config."
    ),
) -> None:
    """Inspect the loaded configuration."""
    if not show:
        typer.echo("Use --show to print the merged effective config.")
        raise typer.Exit(2)
    cfg = _load_or_exit(config)
    typer.echo(repr(cfg))


@app.command("gates")
def gates(
    config: Path | None = typer.Option(
        None,
        "--config",
        "-c",
        help="Explicit TOML config path (overrides LITHOS_LOOM_CONFIG).",
    ),
    shadow: bool = typer.Option(
        False,
        "--shadow",
        help="Report the shadow auto-merge reading instead: per pr gate, when "
        "loom would have merged and what the operator did, with the agreement "
        "rate per project and overall (open and resolved gates).",
    ),
    since: str | None = typer.Option(
        None,
        "--since",
        help="With --shadow: only gates delivered at or after this — <N>d "
        "(N×24h back) or YYYY-MM-DD (UTC midnight).",
    ),
    project: str | None = typer.Option(
        None, "--project", help="With --shadow: only this project's gates."
    ),
) -> None:
    """List open gates and each gate's waiter health (read-only).

    A gate blocks its story by a ``waits_on_gate`` edge: a ``pr`` gate models
    "PR raised, awaiting human merge" (Epic H); a loom-raised ``human`` gate
    models "loom stopped and needs a decision" (b91177d2) and shows its
    escalation reason + summary. This command enumerates every open gate
    and, for each, the story it blocks plus a one-word *health* (``ok`` /
    ``orphan`` / ``malformed`` / ``waiter-gone`` / ``waiter-resolved``)
    classifying the wiring the resolvers depend on — so a stuck gate is
    diagnosable without touching GitHub or mutating anything.

    ``--shadow`` reports the review-convergence M1 reading instead (see
    :mod:`lithos_loom.cli.gates_shadow`).

    Non-mutating: one open-task sweep plus a per-gate edge/waiter read. Exit
    codes: `0` on a successful listing (regardless of gate health); `1` if the
    config can't load or Lithos is unreachable; `2` on a bad flag.
    """
    window = _shadow_window(shadow, since, project)
    cfg = _load_or_exit(config)
    for line in _listing_or_exit(
        cfg, "listing gates", _gates_lines_async(cfg, shadow, window, project)
    ):
        typer.echo(line)


@app.command("brief-reviews")
def brief_reviews(
    config: Path | None = typer.Option(None, "--config", "-c", help="TOML config."),
    project: str | None = typer.Option(None, "--project", help="Only this project."),
    since: str | None = typer.Option(
        None, "--since", help="Only entries drafted since <N>d or YYYY-MM-DD (UTC)."
    ),
    as_json: bool = typer.Option(False, "--json", help="One JSON row per entry."),
) -> None:
    """Report the stories' brief-review records (read-only; SPEC §4.4b).
    Exit `0` on a report, `1` on no config or Lithos, `2` on a bad flag."""
    window = _shadow_window(True, since, project)
    cfg = _load_or_exit(config)

    async def _rows() -> list[dict[str, Any]]:
        async with LithosClient(
            cfg.orchestrator.lithos_url, agent_id=cfg.orchestrator.agent_id
        ) as client:
            return await collect_brief_reviews(client, project=project, since=window)

    rows = _listing_or_exit(cfg, "reading brief reviews", _rows())
    for line in brief_reviews_output(rows, as_json=as_json):
        typer.echo(line)


def _listing_or_exit[T](cfg: LoomConfig, what: str, coro: Coroutine[Any, Any, T]) -> T:
    """Run a read-only listing; exit 1 when Lithos is unreachable or errors."""
    try:
        return asyncio.run(coro)
    except (OSError, ExceptionGroup) as exc:
        # LithosClient.__aenter__ surfaces a connect failure as a plain OSError
        # or, when it happens inside a task group, an ExceptionGroup wrapping
        # (e.g.) httpx.ConnectError — same rationale as _run_task_graph_checks_async.
        # ExceptionGroup (not BaseExceptionGroup) so KeyboardInterrupt / SystemExit
        # / bare CancelledError still propagate.
        typer.echo(
            f"lithos-loom: could not reach Lithos at "
            f"{cfg.orchestrator.lithos_url} ({exc}); "
            "run `lithos-loom doctor` to diagnose connectivity",
            err=True,
        )
        raise typer.Exit(1) from exc
    except LithosClientError as exc:
        typer.echo(line_safe(f"lithos-loom: {what} failed: {exc}"), err=True)
        raise typer.Exit(1) from exc


def _shadow_window(
    shadow: bool, since: str | None, project: str | None
) -> datetime | None:
    """Validate the ``--shadow`` flags before any I/O; exit 2 on misuse."""
    if not shadow and (since is not None or project is not None):
        typer.echo("lithos-loom: --since / --project need --shadow", err=True)
        raise typer.Exit(2)
    if since is None:
        return None
    try:
        return parse_since(since)
    except ValueError as exc:
        typer.echo(f"lithos-loom: {exc}", err=True)
        raise typer.Exit(2) from exc


async def _gates_lines_async(
    cfg: LoomConfig, shadow: bool, since: datetime | None, project: str | None
) -> list[str]:
    """One-shot ``LithosClient`` wrapper around :func:`collect_gate_rows` (or
    :func:`collect_shadow_rows` for ``--shadow``), rendered.

    Mirrors the ``_create_task_async`` / ``_rows_from_lithos`` pattern: the
    client is an async context manager, so the sync Typer command wraps it in
    ``asyncio.run``."""
    async with LithosClient(
        cfg.orchestrator.lithos_url, agent_id=cfg.orchestrator.agent_id
    ) as client:
        if shadow:
            rows = await collect_shadow_rows(client, since=since, project=project)
            return render_shadow_report(rows)
        return render_report(await collect_gate_rows(client))


def _load_or_exit(config: Path | None) -> LoomConfig:
    try:
        return load_config(config)
    except LithosLoomError as exc:
        typer.echo(f"lithos-loom: {exc}", err=True)
        sys.exit(1)


# ── --dry-run simulation ───────────────────────────────────────────────


def _run_dry_run(cfg: LoomConfig) -> int:
    """Execute the dry-run simulation and return a CLI exit code."""
    try:
        return asyncio.run(_dry_run_async(cfg))
    except OSError as exc:
        typer.echo(
            f"lithos-loom: could not reach Lithos at "
            f"{cfg.orchestrator.lithos_url} ({exc}); "
            "run `lithos-loom doctor` to diagnose connectivity",
            err=True,
        )
        return 2
    except LithosLoomError as exc:
        typer.echo(f"lithos-loom: dry-run failed: {exc}", err=True)
        return 1


async def _dry_run_async(cfg: LoomConfig) -> int:
    async with LithosClient(
        cfg.orchestrator.lithos_url, agent_id=cfg.orchestrator.agent_id
    ) as client:
        tasks = await client.task_list(status="open", with_claims=True)
        # US7: readiness and the reasons behind it are Lithos's answer. The
        # dry-run asks the same ready-queue the runner dispatches off (US4),
        # rather than re-deriving it from metadata.depends_on (the mirror
        # US5 deletes) — so the report can't drift from the runtime.
        ready = await client.task_ready(limit=READY_QUERY_LIMIT, with_claims=False)
        blocked = await client.task_blocked(limit=READY_QUERY_LIMIT)
    _print_dry_run_report(cfg, tasks, _Readiness.from_queries(ready, blocked))
    return 0


@dataclass(frozen=True)
class _Readiness:
    """Lithos's answer to "what can run, and why not" (US7).

    Bundles one ``task_ready`` + one ``task_blocked`` sweep so the report can
    render each task's outcome without a per-task round-trip.
    """

    ready_ids: frozenset[str]
    blockers: Mapping[str, tuple[Blocker, ...]]
    truncated: bool

    @classmethod
    def from_queries(cls, ready: list[Task], blocked: list[BlockedTask]) -> _Readiness:
        return cls(
            ready_ids=frozenset(task.id for task in ready),
            blockers={bt.task.id: bt.blockers for bt in blocked},
            # Neither query has a per-task filter, so a full page means the
            # sweep was cut short and rows below may be wrong. Say so rather
            # than printing a confidently incomplete picture.
            truncated=(
                len(ready) >= READY_QUERY_LIMIT or len(blocked) >= READY_QUERY_LIMIT
            ),
        )

    def defer_reason(self, task_id: str) -> str:
        """Why ``task_id`` isn't dispatchable, in Lithos's own terms."""
        blockers = self.blockers.get(task_id, ())
        if blockers:
            return "; ".join(_format_blocker(b) for b in blockers)
        # Ready-queue omissions that aren't blocker-shaped: a gate/epic task
        # (never dispatchable work) or a frontier this sweep didn't see.
        return "not on Lithos's ready frontier"


def _format_blocker(blocker: Blocker) -> str:
    """Render one structured blocker reason for the dry-run table.

    ``kind`` is the machine-meaningful part (``task`` — just waiting; ``gate``;
    ``blocker_unsatisfiable`` — the predecessor was cancelled, so this needs
    intervention; ``cycle``), and the id + status say WHICH predecessor. Falls
    back to the server's own message when there's no id to name.
    """
    if blocker.task_id:
        status = f" ({blocker.status})" if blocker.status else ""
        return f"{blocker.kind}: {blocker.task_id}{status}"
    return f"{blocker.kind}: {blocker.message}" if blocker.message else blocker.kind


def _print_dry_run_report(
    cfg: LoomConfig,
    tasks: list[Task],
    readiness: _Readiness,
) -> int:
    """Emit the dry-run table + orphan / dead-config summary."""
    typer.echo("")
    typer.echo("── Dry-run simulation ──────────────────────────────────")
    typer.echo(f"  open tasks:     {len(tasks)}")
    typer.echo(f"  routes:         {len(cfg.routes)}")
    typer.echo(f"  subscriptions:  {len(cfg.subscriptions)}")
    if readiness.truncated:
        typer.echo(
            f"  ⚠ the ready/blocked sweep hit its {READY_QUERY_LIMIT}-task query "
            "limit; rows below may be incomplete"
        )
    typer.echo("")

    # Tag-matched (whether or not ready) vs would-claim-now. Orphan / dead
    # config are *routing* questions, so they key off MATCHED: a deferred task
    # is routed and waiting on the ready-queue, not missing config, and saying
    # otherwise would send the operator to fix routing that is already correct.
    matched_routes: set[str] = set()
    fired_subs: set[str] = set()
    orphan_tasks: list[Task] = []
    deferred_tasks: list[Task] = []

    sub_predicates = _build_subscription_predicates(cfg.subscriptions)

    if not tasks:
        typer.echo("  (no open tasks; nothing to simulate)")
    for task in tasks:
        any_match = False
        route_fired = False
        route_matched = False
        title_summary = f"{task.id}  {task.title!r}"
        typer.echo(title_summary)
        for route in cfg.routes:
            would_fire, defer_reason = _route_outcome(route, task, readiness)
            if would_fire:
                marker = "✓ (claim)"
            elif defer_reason:
                marker = f"deferred ({defer_reason})"
            else:
                marker = "—"
            typer.echo(f"    route:{route.name:<30} {marker}")
            if would_fire or defer_reason:
                matched_routes.add(route.name)
                route_matched = True
                any_match = True
            route_fired = route_fired or would_fire
        for spec in cfg.subscriptions:
            would_fire = sub_predicates[spec.name](task)
            marker = "✓ (would fire)" if would_fire else "—"
            typer.echo(f"    subscription:{spec.name:<23} {marker}")
            if would_fire:
                fired_subs.add(spec.name)
                any_match = True
        if not any_match:
            orphan_tasks.append(task)
        elif route_matched and not route_fired:
            deferred_tasks.append(task)

    typer.echo("")
    typer.echo("── Summary ─────────────────────────────────────────────")
    if orphan_tasks:
        typer.echo(f"  orphan tasks ({len(orphan_tasks)}):")
        for task in orphan_tasks:
            typer.echo(f"    {task.id}  {task.title!r}")
    else:
        typer.echo("  no orphan tasks")

    if deferred_tasks:
        # Not a config problem — surfaced so the shorter orphan list doesn't
        # read as "nothing to do here". Per-task reasons are in the table.
        typer.echo(
            f"  deferred tasks ({len(deferred_tasks)}) — routed, waiting on "
            "Lithos's ready-queue:"
        )
        for task in deferred_tasks:
            typer.echo(f"    {task.id}  {task.title!r}")

    dead_routes = [r.name for r in cfg.routes if r.name not in matched_routes]
    dead_subs = [s.name for s in cfg.subscriptions if s.name not in fired_subs]
    if dead_routes:
        typer.echo(f"  dead routes ({len(dead_routes)}):")
        for name in dead_routes:
            typer.echo(f"    {name}")
    if dead_subs:
        typer.echo(f"  dead subscriptions ({len(dead_subs)}):")
        for name in dead_subs:
            typer.echo(f"    {name}")
    if not dead_routes and not dead_subs:
        typer.echo("  no dead config (every route + subscription matched ≥1 task)")

    return 0


def _route_outcome(
    route: RouteConfig,
    task: Task,
    readiness: _Readiness,
) -> tuple[bool, str | None]:
    """Mirror :class:`RouteRunner`: status + tags + Lithos's ready frontier.

    Returns ``(would_fire, defer_reason)``. The defer reason is non-None when
    the tag filter passes but Lithos doesn't consider the task ready — the
    operator should see "deferred" *and why* (which predecessor, which gate,
    or a cycle), not just "—", so "doesn't match" and "matches-but-blocked"
    stay distinguishable.
    """
    if task.status != "open":
        return False, None
    if not set(route.match.tags).issubset(set(task.tags)):
        return False, None
    if task.id in readiness.ready_ids:
        return True, None
    return False, readiness.defer_reason(task.id)


def _build_subscription_predicates(
    subs: Iterable[SubscriptionConfig],
) -> dict[str, Any]:
    """Compile each subscription into a callable ``(task) -> bool`` predicate.

    Uses :func:`build_runners` so the dry-run uses exactly the matcher
    machinery the runtime would — same structural-match semantics, same
    where-expression scope, same handler-action validation.

    The handler map is every known action bound to the stateless ``noop``
    handler: the dry-run never dispatches (``lithos=None``), so the handler
    body is irrelevant — the map exists only so ``build_runners`` can
    validate each config action against :data:`SUBSCRIPTION_ACTIONS` and
    reject a typo'd action as an unknown handler.
    """
    handlers: dict[str, Any] = dict.fromkeys(SUBSCRIPTION_ACTIONS, _noop_handle)
    bus = EventBus()
    ctx = SubscriptionContext(
        lithos=None,  # never invoked: dry-run does not dispatch handlers
        logger=logging.getLogger("lithos_loom.dry_run"),
        agent_id="dry-run",
    )
    runners = build_runners(bus=bus, specs=tuple(subs), handlers=handlers, ctx=ctx)
    sub_to_test: dict[str, Any] = {}
    for runner in runners:
        sub = runner.subscription

        def _predicate(task: Task, sub_local: Any = sub) -> bool:
            # A subscription "would fire" for this task iff there is at
            # least one event type in its on-list whose synthetic event
            # for this task passes the structural match + where predicate.
            # Hard-coding type="lithos.task.created" would silently report
            # `on = "lithos.task.updated"` subscriptions as never firing.
            payload = MappingProxyType(
                {
                    "id": task.id,
                    "title": task.title,
                    "status": task.status,
                    "tags": list(task.tags),
                    "metadata": dict(task.metadata),
                    "claims": [dict(c) for c in task.claims],
                }
            )
            timestamp = datetime.now(UTC)
            for event_type in sub_local.event_types:
                evt = Event(type=event_type, timestamp=timestamp, payload=payload)
                if sub_local.matches(evt):
                    return True
            return False

        sub_to_test[runner.spec.name] = _predicate
    return sub_to_test


if __name__ == "__main__":
    app()
