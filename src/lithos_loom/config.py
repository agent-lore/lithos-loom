"""Configuration loading for lithos-loom.

Loom is configured by a TOML file (typically ``~/.config/lithos-loom/config.toml``).
This module defines the in-memory representation of that file, validates it on load,
and applies environment-variable overrides so that env beats file beats default.

Per-environment configs are supported via ``LITHOS_LOOM_ENVIRONMENT``: when set to
e.g. ``dev`` or ``prod``, the loader looks for ``config.<env>.toml`` first before
falling back to plain ``config.toml``. This lets a single workstation host multiple
Loom configurations (e.g. one targeting a production Lithos, one targeting a
local-development Lithos) and switch between them by exporting one env var.

The TOML schema is documented in ``docs/SPECIFICATION.md`` §3.1; the shape is:

    [orchestrator]
    agent_id = "lithos-orchestrator-<host>"
    lithos_url = "http://localhost:8765"
    work_dir = "/tmp/lithos-loom"

    [projects.<name>]
    repo = "/path/to/local/repo"
    claude_config = "/path/to/.claude-lithos"
    codex_config = "/path/to/.codex-lithos"

    [[routes]]
    name = "<route-name>"
    command = "<plugin invocation>"
    [routes.match]
    tags = ["<tag>", ...]
"""

from __future__ import annotations

import logging
import math
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, cast, overload

from dotenv import dotenv_values

from lithos_loom.agent_ids import agent_id_problem, dispatch_hold_agent
from lithos_loom.errors import ConfigError

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_CONFIG_FILENAME",
    "DEFAULT_GITHUB_WATCHER_COORD_DOC",
    "DEFAULT_GITHUB_WATCHER_POLL_INTERVAL",
    "DEFAULT_GITHUB_WATCHER_RECONCILE_INTERVAL_MINUTES",
    "DEFAULT_GITHUB_WATCHER_RESOLVED_REPLAY_DAYS",
    "DEFAULT_LOG_LEVEL",
    "DEFAULT_OBSIDIAN_AWAITING_REVIEW_FILE",
    "DEFAULT_OBSIDIAN_PROJECTS_DIR",
    "DEFAULT_OBSIDIAN_RESOLVED_TTL_DAYS",
    "DEFAULT_OBSIDIAN_TASKS_FILE",
    "DEFAULT_WORK_DIR",
    "Backoff",
    "GitHubWatcherConfig",
    "LogLevel",
    "LoomConfig",
    "ObsidianSyncConfig",
    "OnPersistentFailure",
    "OrchestratorConfig",
    "ProjectConfig",
    "RetryPolicy",
    "RouteConfig",
    "RouteMatch",
    "StoryDevelopConfig",
    "SubscriptionConfig",
    "find_config_path",
    "load_config",
    "parse_log_level",
]

# ── Literal types + validators ─────────────────────────────────────────

LogLevel = Literal["debug", "info", "warning", "error"]
Backoff = Literal["exponential", "linear"]
OnPersistentFailure = Literal["friction", "ignore"]

_VALID_LOG_LEVEL: set[str] = {"debug", "info", "warning", "error"}
_VALID_BACKOFF: set[str] = {"exponential", "linear"}
_VALID_ON_PERSISTENT_FAILURE: set[str] = {"friction", "ignore"}


# ── Defaults ───────────────────────────────────────────────────────────

DEFAULT_CONFIG_FILENAME = "config.toml"
DEFAULT_WORK_DIR = Path("/tmp/lithos-loom")  # noqa: S108 — operator-overridable default work dir on a single-operator host, not a secret-bearing temp file  # nosec B108
DEFAULT_LOG_LEVEL: LogLevel = "info"
DEFAULT_OBSIDIAN_TASKS_FILE = Path("_lithos/tasks.md")
DEFAULT_OBSIDIAN_RESOLVED_TTL_DAYS = 7
DEFAULT_OBSIDIAN_PROJECTS_DIR = Path("_lithos/projects")
DEFAULT_OBSIDIAN_AWAITING_REVIEW_FILE = Path("_lithos/awaiting-review.md")
DEFAULT_GITHUB_WATCHER_POLL_INTERVAL = 60
DEFAULT_GITHUB_WATCHER_COORD_DOC = (
    "projects/_lithos-loom-internal/github-watcher-state.md"
)
DEFAULT_GITHUB_WATCHER_RESOLVED_REPLAY_DAYS = 7
DEFAULT_GITHUB_WATCHER_RECONCILE_INTERVAL_MINUTES = 60


def parse_log_level(value: str) -> LogLevel:
    """Validate and narrow a string to a ``LogLevel`` literal."""
    if value not in _VALID_LOG_LEVEL:
        raise ConfigError(
            f"Invalid log level {value!r}. Valid values: {sorted(_VALID_LOG_LEVEL)}"
        )
    return cast(LogLevel, value)


# ── Dataclasses ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class OrchestratorConfig:
    agent_id: str
    lithos_url: str
    work_dir: Path = DEFAULT_WORK_DIR
    log_level: LogLevel = DEFAULT_LOG_LEVEL
    retain_failed_workdirs: bool = True
    max_open_delivered_prs: int = 1
    """Serial admission (PRD pr-reconciliation S6): how many open ``pr``
    gates — delivered-but-unmerged PRs, escalated ones excluded — a project
    may hold before a PR-producing route stops claiming its ready stories.
    ``0`` = unlimited. Per-project override: the same key in the context
    doc's metadata."""
    shutdown_grace_seconds: float = 30.0
    """How long the supervisor lets a child finish its shutdown before SIGKILL
    (#407 slice 2a). A stopping watcher terminates the run it dispatched,
    waits for that run to tear its containers down, then refunds the budget
    round it killed — none of which fits the old 5 s fuse on a loaded docker
    host, and a SIGKILL mid-refund strands the round the fix exists to
    return."""
    max_open_delivered_prs_total: int = 3
    """The looser backstop: open ``pr`` gates INCLUDING escalated ones.
    Reaching it stops dispatch and posts ``[AdmissionHeld]``. ``0`` =
    unlimited; otherwise must be ``>= max_open_delivered_prs``."""


@dataclass(frozen=True)
class ProjectConfig:
    name: str
    repo: Path
    claude_config: Path | None = None
    codex_config: Path | None = None


@dataclass(frozen=True)
class RouteMatch:
    tags: tuple[str, ...]


@dataclass(frozen=True)
class RouteConfig:
    name: str
    command: str
    match: RouteMatch
    human_blocking: bool = False
    """Whether this route requires human action.

    Read by ``is_human_actionable``: a task whose tags match a route
    with ``human_blocking=True`` is projected into the operator's
    Obsidian view; routes with ``human_blocking=False`` are treated as
    autonomous (the daemon will handle them; hide from operator).
    """
    max_runtime_seconds: int | None = None
    completes_task: bool = True
    """Whether a successful plugin run completes the task.

    Default ``True``: a ``status:"succeeded"`` result completes the task
    (and, for github-linked tasks, closes the issue via the watcher).

    Set ``False`` for PR-producing routes (e.g. ``story-develop``) where
    success means "a reviewed branch + PR exist, awaiting human merge", not
    "done". The runner then creates a ``pr`` gate (Epic H) that blocks the story
    until merge and *releases* the claim; the gate keeps the story off the ready
    frontier so a daemon restart does not re-develop it. Completion happens on
    PR merge — the github-watcher resolves the gate (see #87, US11).
    """


@dataclass(frozen=True)
class RetryPolicy:
    """Per-subscription retry shape.

    ``initial_delay_seconds`` and ``max_delay_seconds`` are the bounds for
    the chosen backoff curve. ``exponential`` doubles each attempt up to
    ``max_delay_seconds``; ``linear`` adds ``initial_delay_seconds``.
    """

    attempts: int = 5
    backoff: Backoff = "exponential"
    initial_delay_seconds: float = 0.5
    max_delay_seconds: float = 30.0


@dataclass(frozen=True)
class SubscriptionConfig:
    name: str
    event_types: tuple[str, ...]
    action: str
    match: Mapping[str, Any] | None = None
    where: str | None = None
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    on_persistent_failure: OnPersistentFailure = "friction"


@dataclass(frozen=True)
class ObsidianSyncConfig:
    """Vault-host configuration for the obsidian-sync child.

    Presence of this section on a host's TOML declares "this is the
    vault host." The supervisor uses ``cfg.obsidian_sync is not None``
    as its spawn gate; operators omit the section on headless hosts.

    ``tasks_file`` is stored as a relative path and joined with
    ``vault_path`` only at use time. Existence of the vault is not
    checked at parse time — that's ``lithos-loom doctor``.

    Projection filter knobs (``include_blocked``, ``exclude_tags``) are
    operator-level controls that ``is_human_actionable`` reads alongside
    the route-author's ``human_blocking`` flag.
    """

    vault_path: Path
    tasks_file: Path = field(default=DEFAULT_OBSIDIAN_TASKS_FILE)
    resolved_ttl_days: int = DEFAULT_OBSIDIAN_RESOLVED_TTL_DAYS
    include_blocked: bool = True
    """Project tasks whose ``metadata.depends_on`` is non-empty.
    Operators who don't want blocked work in their daily view can set
    this to ``false``."""
    exclude_tags: tuple[str, ...] = ()
    """Tags whose presence on a task suppresses projection. Generic
    operator-level denylist; matched against ``task.tags`` membership."""
    projects_dir: Path = field(default=DEFAULT_OBSIDIAN_PROJECTS_DIR)
    """Where the project-context projection writes per-project docs
    under the vault. Default ``_lithos/projects`` mirrors the Lithos-side
    ``knowledge/projects/<slug>/<filename>.md`` layout one-to-one so
    the slug + filename map straight across. Stored as a relative path;
    joined with ``vault_path`` only at use time (same shape as
    ``tasks_file``)."""
    awaiting_review_file: Path = field(default=DEFAULT_OBSIDIAN_AWAITING_REVIEW_FILE)
    """#113: the dedicated 'PRs awaiting review' note — open tasks carrying
    ``metadata.develop_pr_url`` (delivered, awaiting merge). Relative to
    ``vault_path`` (same shape as ``tasks_file``)."""


@dataclass(frozen=True)
class GitHubWatcherConfig:
    """Per-host gate for the github-issue-watcher child.

    Presence of this section with ``enabled = true`` declares "this host
    runs the watcher". Only one host should have it enabled at a time
    (D50); multi-host coordination is the operator's responsibility.

    ``coord_doc_path`` is the Lithos doc the watcher uses to persist its
    per-repo ``updated_at`` cursors. Defaults to a daemon-owned doc under
    ``projects/_lithos-loom-internal/`` so the project-context-projection
    picks it up read-only for visibility.
    """

    enabled: bool = False
    poll_interval_seconds: int = DEFAULT_GITHUB_WATCHER_POLL_INTERVAL
    coord_doc_path: str = DEFAULT_GITHUB_WATCHER_COORD_DOC
    resolved_replay_days: int = DEFAULT_GITHUB_WATCHER_RESOLVED_REPLAY_DAYS
    """How far back the LithosEventStream replays terminal task events at
    bootstrap. Closes a Lithos task while the watcher is down → the next
    daemon start replays the ``task.completed`` event and the push handler
    closes the corresponding GH issue. The handler is idempotent so a
    too-large window only costs extra harmless re-checks; the default
    (7 days) tracks the obsidian-sync TTL convention. Set to 0 to disable
    replay (push handler only fires for events that arrive while the
    watcher is live).
    """
    reconcile_interval_minutes: int = DEFAULT_GITHUB_WATCHER_RECONCILE_INTERVAL_MINUTES
    """Cadence of the periodic Lithos→GH reconciliation sweep.

    PR-review finding 4 (round 5, 2026-05-30): the push consumer's
    in-memory retry budget tops out at ~3 minutes (waits
    2/4/8/16/32/60/60 s ≈ 182 s). A GH outage longer than that drops
    the event entirely, with recovery only on next daemon restart
    inside ``resolved_replay_days``. The sweep closes that gap while
    the daemon keeps running: every interval (default 60 min), scan
    Lithos for open + recently-resolved tasks carrying
    ``metadata.github_issue_url`` and replay each one through the push
    handler. The handler is idempotent (re-fetches GH before PATCH)
    so the sweep is harmless when everything is already in sync. Set
    to 0 to disable the sweep entirely.
    """
    pr_merge_poll_enabled: bool = True
    """Whether the reconcile sweep also resolves ``pr`` gates on merge (#87, Epic H).

    When on (default), the sweep checks every open ``pr`` gate (``task_type=gate``,
    ``gate_type=pr``): a merged PR completes the blocked story then the gate; a
    closed-unmerged or deleted PR supersedes the gate with a loom ``human`` gate
    on the story and completes it (04c2448b — ``[DeliveredPRClosed]`` +
    ``[NeedsHuman]`` on the story), and that human gate then polls the PR so a
    reopen-and-merge still resolves the story. Piggybacks the
    ``reconcile_interval_minutes`` cadence. Set ``false`` to run the watcher for
    issue sync only without the gate resolver (loom human gates whose waiter is
    already resolved are still tidied up).
    """
    external_reviews_enabled: bool = True
    """Whether the sweep also ingests external review activity on still-open
    ``pr`` gates (PRD S2 detection): new PR reviews and inline review comments
    post a one-shot ``[ExternalReview]`` finding on the blocked story, de-duped
    by high-water marks on the gate. Requires ``pr_merge_poll_enabled`` (it
    rides the same per-gate pass). Set ``false`` to keep the merge poll without
    review ingestion.
    """
    trusted_bots: tuple[str, ...] = ("copilot-pull-request-reviewer[bot]",)
    """Bot logins whose review findings may seed automated remediation
    (ADR 0011 decision 8). Detection ingests *every* reviewer's activity; this
    allowlist (plus humans with repo write/admin) only gates which findings the
    remediation slices may hand to a coder — comment bodies are third-party
    text on a prompt path.
    """
    merge_gate_enabled: bool = True
    """PRD S3 (watcher half): on every still-open ``pr`` gate the sweep
    re-gates the PR against its base's CURRENT tip whenever the pair
    ``(head_sha, base_sha)`` or the story's resolved gate settings change —
    ``develop merge-gate --story`` as a subprocess, zero agent tokens, one
    in-flight run per project. Green records and pushes the merge commit
    when the PR was behind (append-only); red / errored posts
    ``[MergeGateFailed]``; a conflict widens ``[PRConflicted]`` with the
    paths. ``false`` keeps the sweep to detection. Per-project opt-out:
    context-doc ``develop_merge_gate = false``.
    """
    conflict_resolve_enabled: bool = True
    """PRD S5 (watcher half): on a still-open ``pr`` gate whose merge-gate
    record says ``conflict`` for the current ``(head, base)``, dispatch
    ``develop converge --resolve-conflicts --story <id>`` once per sha pair —
    a coder resolves the merge, the composed tree is gated + reviewed, an
    approved merge commit is pushed; anything else raises a needs-human gate.
    Per-project opt-out: context-doc metadata ``develop_conflict_resolve``.
    """
    external_remediation_budget: int = 2
    """PRD S5b: max autonomous ``develop converge --from-github`` dispatches
    per delivered PR. The sweep-owned counter on the gate never resets on a
    loom-authored push (the two-bot ping-pong this bounds) and resets when a
    human pushes (head moved to a sha loom didn't push — the operator took
    ownership). Exhaustion stops *dispatch* only — ``[ExternalReview]``
    detection keeps posting, with the exhaustion stated in the finding. ``0``
    disables autonomous dispatch entirely (operator-triggered converge is
    unaffected).
    """


@dataclass(frozen=True)
class StoryDevelopConfig:
    """Host-wide ``story-develop`` defaults (the ``[story_develop]`` section).

    ``default_models`` maps an agent *tool* (``"claude"`` / ``"codex"``) to the
    model used by every story-develop agent running that tool when nothing more
    specific pins one. It is the lowest-priority EXPLICIT layer of the
    model-resolution precedence (below project-context metadata, per-task
    overrides, and the route-level ``--coder-model`` / ``--reviewer-model``
    fallbacks); an agent with no model from any layer fails the run closed
    (#304 — there is no silent agent-CLI-default tail) — see
    SPECIFICATION.md §5.5.

    Per-*tool* (not per-role) because a heterogeneous panel (#94) mixes claude
    and codex agents in one run, so a single tool-blind default can't serve
    both: a codex reviewer and a claude coder each pick up the default for
    their own tool. Consumed by EVERY agent-running surface — daemon-mode
    runs, the standalone plugin CLI, ``develop review`` / ``converge``, and
    the eval harness (panel + judge) — as the layer below any per-agent pin;
    an agent whose model resolves nowhere fails its run closed (#304).

    ``operator_github_login`` (#113): when set, a delivered PR requests this
    GitHub user as a reviewer so native notifications fire. ``None`` → no human
    reviewer is requested (today's behaviour).

    ``default_review_profile`` (#139): the host-wide Review Profile selected when
    neither the task nor the project sets one — the lowest layer of the profile
    precedence (``None`` → built-in ``standard``). ``unknown_profile`` is the host
    policy for an explicit-but-unknown profile name: ``"halt"`` (default) fails the
    run closed with a blocking ``[Friction]``; ``"strongest"`` falls back to the
    strongest configured profile + friction (never weaker). See SPECIFICATION.md
    §5.5 and ``story_develop.profiles``.
    """

    default_models: Mapping[str, str] = field(default_factory=dict)
    operator_github_login: str | None = None
    default_review_profile: str | None = None
    unknown_profile: str = "halt"


@dataclass(frozen=True)
class NotificationsConfig:
    """Push channels for loom-raised ``human`` gates (the ``[notifications]``
    section, b91177d2 design D6).

    Every other surface a needs-human gate reaches — Obsidian ``tasks.md``,
    lens's Gates section, ``lithos-loom gates``, the ``[NeedsHuman]`` finding —
    is *pull*: the operator has to look. These are the channels that
    *interrupt* them, fired once by the route-runner (and the github-watcher,
    for a stranded PR) right after the gate is created. All best-effort: a
    sink failure is noted on the finding and never blocks the escalation.
    The section is optional; its absence means the defaults below.

    ``desktop_toast`` — ``notify-send`` on the daemon's host (skipped silently
    when the binary is not on PATH). ``github_mention`` — an ``@<login>``
    comment on the story's linked GitHub issue (``metadata.github_issue_url``)
    or delivered PR (``develop_pr_url``), so GitHub's own notifications fire —
    reuses ``[story_develop].operator_github_login`` (#113) and needs ``gh``;
    only stories that carry a GitHub link reach this channel.
    ``on_needs_human`` — a shell command run with the notice as JSON on stdin:
    the transport-agnostic escape hatch (``curl`` to ntfy / Pushover / Slack,
    ``mail``, …). Later sinks (Discord, Twilio, …) are one key + one function
    each in this same flat section.
    """

    desktop_toast: bool = True
    github_mention: bool = True
    on_needs_human: str | None = None


@dataclass(frozen=True)
class LoomConfig:
    orchestrator: OrchestratorConfig
    projects: dict[str, ProjectConfig] = field(default_factory=dict)
    routes: tuple[RouteConfig, ...] = ()
    subscriptions: tuple[SubscriptionConfig, ...] = ()
    obsidian_sync: ObsidianSyncConfig | None = None
    github_watcher: GitHubWatcherConfig | None = None
    story_develop: StoryDevelopConfig | None = None
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)
    source_path: Path | None = None
    environment: str | None = None


# ── Discovery and loading ──────────────────────────────────────────────


def _config_dir() -> Path:
    """Return the user's lithos-loom config directory.

    Honours ``XDG_CONFIG_HOME`` per the XDG base-directory spec; falls back
    to ``~/.config/lithos-loom``.
    """
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "lithos-loom"


def _default_config_candidates(environment: str | None) -> list[Path]:
    """Return the filesystem candidates checked when ``LITHOS_LOOM_CONFIG`` is unset.

    Discovery order:

    1. ``./<config>.toml`` in CWD (project-local override)
    2. ``$XDG_CONFIG_HOME/lithos-loom/<config>.toml``

    where ``<config>`` is ``config.<environment>`` if ``environment`` is set,
    else ``config``. Per-environment configs let a single workstation host
    multiple Loom setups (dev / prod / etc) selectable via env var.
    """
    stem = f"config.{environment}" if environment else "config"
    filename = f"{stem}.toml"

    return [
        Path.cwd() / filename,
        _config_dir() / filename,
    ]


def _load_dotenv() -> None:
    """Apply the ``LITHOS_*`` settings of ``.env`` in the current directory.

    The real environment wins. Not ``load_dotenv()``, which without a path
    searches upward from this file, so any ``.env`` above the install would
    redirect the daemon. Other names are skipped, and ``${NAME}`` is not
    expanded: the current directory may be a project's checkout, whose settings
    must not reach loom or its subprocesses.
    """
    try:
        values = dotenv_values(".env", interpolate=False)
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Could not read {Path('.env').absolute()}: {exc}") from exc
    for name, value in values.items():
        if name.startswith("LITHOS_") and value is not None:
            os.environ.setdefault(name, value)


def find_config_path() -> Path:
    """Locate the active config file via env var, env-named lookup, or default name.

    Order:

    1. ``LITHOS_LOOM_CONFIG`` env var (explicit path)
    2. If ``LITHOS_LOOM_ENVIRONMENT`` is set, search for ``config.<env>.toml``
    3. Otherwise search for plain ``config.toml``
    """
    _load_dotenv()
    explicit = os.environ.get("LITHOS_LOOM_CONFIG", "")
    if explicit:
        p = Path(explicit).expanduser()
        if not p.exists():
            raise ConfigError(
                f"LITHOS_LOOM_CONFIG points at {p}, but no file exists there"
            )
        return p

    environment = os.environ.get("LITHOS_LOOM_ENVIRONMENT") or None
    candidates = _default_config_candidates(environment)
    for p in candidates:
        if p.exists():
            return p

    joined = "\n  ".join(str(p) for p in candidates)
    env_note = f" (LITHOS_LOOM_ENVIRONMENT={environment})" if environment else ""
    raise ConfigError(
        f"No lithos-loom config found{env_note}. "
        f"Set LITHOS_LOOM_CONFIG or create one of:\n  " + joined
    )


def load_config(path: Path | None = None) -> LoomConfig:
    """Load, validate, and return a :class:`LoomConfig`.

    When ``path`` is ``None`` the file is located via :func:`find_config_path`.
    Env-var overrides are applied after parsing.
    """
    _load_dotenv()
    config_path = path if path is not None else find_config_path()
    environment = os.environ.get("LITHOS_LOOM_ENVIRONMENT") or None

    try:
        with config_path.open("rb") as fh:
            raw: dict[str, Any] = tomllib.load(fh)
    except OSError as exc:
        raise ConfigError(f"Could not read {config_path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{config_path}: invalid TOML: {exc}") from exc

    orchestrator = _parse_orchestrator(raw.get("orchestrator", {}), config_path)
    projects = _parse_projects(raw.get("projects", {}), config_path)
    routes = _parse_routes(raw.get("routes", []), config_path)
    subscriptions = _parse_subscriptions(raw.get("subscriptions", []), config_path)
    obsidian_sync = _parse_obsidian_sync(raw.get("obsidian_sync"), config_path)
    github_watcher = _parse_github_watcher(raw.get("github_watcher"), config_path)
    story_develop = _parse_story_develop(raw.get("story_develop"), config_path)
    notifications = _parse_notifications(raw.get("notifications"), config_path)

    cfg = LoomConfig(
        orchestrator=orchestrator,
        projects=projects,
        routes=routes,
        subscriptions=subscriptions,
        obsidian_sync=obsidian_sync,
        github_watcher=github_watcher,
        story_develop=story_develop,
        notifications=notifications,
        source_path=config_path,
        environment=environment,
    )
    return _apply_env_overrides(cfg)


# ── Internal parsing helpers ───────────────────────────────────────────


def _parse_orchestrator(data: Any, config_path: Path) -> OrchestratorConfig:
    if not isinstance(data, dict):
        raise ConfigError(f"{config_path}: [orchestrator] must be a table")
    agent_id = _required_str(data, "agent_id", config_path, "orchestrator")
    _check_agent_id(agent_id, config_path)
    lithos_url = _required_str(data, "lithos_url", config_path, "orchestrator")
    work_dir = _optional_path(
        data, "work_dir", DEFAULT_WORK_DIR, config_path, "orchestrator"
    )
    if "max_concurrency" in data:
        # Removed 2026-09-29 (#85): parsed since May and never enforced —
        # concurrency is the number of loom workers, and serial admission
        # (max_open_delivered_prs) is the cap that binds. Ignored, not an
        # error, so an existing config keeps loading.
        logger.warning(
            "%s: orchestrator.max_concurrency is no longer read; remove it",
            config_path,
        )
    log_level_raw = data.get("log_level", DEFAULT_LOG_LEVEL)
    if not isinstance(log_level_raw, str):
        raise ConfigError(f"{config_path}: orchestrator.log_level must be a string")
    log_level = parse_log_level(log_level_raw)
    retain_failed = _optional_bool(
        data, "retain_failed_workdirs", True, config_path, "orchestrator"
    )
    max_open = _optional_count(
        data, "max_open_delivered_prs", 1, config_path, "orchestrator"
    )
    max_open_total = _optional_count(
        data, "max_open_delivered_prs_total", 3, config_path, "orchestrator"
    )
    if max_open_total and max_open and max_open_total < max_open:
        raise ConfigError(
            f"{config_path}: orchestrator.max_open_delivered_prs_total must be 0 "
            "or >= max_open_delivered_prs"
        )
    raw_grace = data.get("shutdown_grace_seconds", 30.0)
    # TOML spells nan and inf (PR #415 review): nan makes wait_for time out at
    # once — straight to SIGKILL, stranding the refund the grace exists for —
    # and inf disables the SIGKILL fallback for a child that never exits.
    if (
        isinstance(raw_grace, bool)
        or not isinstance(raw_grace, int | float)
        or not math.isfinite(raw_grace)
        or raw_grace < 0
    ):
        raise ConfigError(
            f"{config_path}: orchestrator.shutdown_grace_seconds must be a "
            f"finite non-negative number (got {raw_grace!r})"
        )
    return OrchestratorConfig(
        agent_id=agent_id,
        lithos_url=lithos_url,
        work_dir=work_dir,
        log_level=log_level,
        retain_failed_workdirs=retain_failed,
        max_open_delivered_prs=max_open,
        max_open_delivered_prs_total=max_open_total,
        shutdown_grace_seconds=float(raw_grace),
    )


def _parse_projects(data: Any, config_path: Path) -> dict[str, ProjectConfig]:
    if not isinstance(data, dict):
        raise ConfigError(f"{config_path}: [projects] must be a table")
    out: dict[str, ProjectConfig] = {}
    for name, entry in data.items():
        if not isinstance(entry, dict):
            raise ConfigError(f"{config_path}: [projects.{name}] must be a table")
        repo = _required_path(entry, "repo", config_path, f"projects.{name}")
        claude_config = _optional_path(
            entry, "claude_config", None, config_path, f"projects.{name}"
        )
        codex_config = _optional_path(
            entry, "codex_config", None, config_path, f"projects.{name}"
        )
        out[name] = ProjectConfig(
            name=name,
            repo=repo,
            claude_config=claude_config,
            codex_config=codex_config,
        )
    return out


def _parse_routes(data: Any, config_path: Path) -> tuple[RouteConfig, ...]:
    if not isinstance(data, list):
        raise ConfigError(f"{config_path}: [[routes]] must be an array of tables")
    routes: list[RouteConfig] = []
    for idx, entry in enumerate(data):
        if not isinstance(entry, dict):
            raise ConfigError(f"{config_path}: routes[{idx}] must be a table")
        scope = f"routes[{idx}]"
        name = _required_str(entry, "name", config_path, scope)
        command = _required_str(entry, "command", config_path, scope)
        match_raw = entry.get("match", {})
        if not isinstance(match_raw, dict):
            raise ConfigError(f"{config_path}: {scope}.match must be a table")
        tags_raw = match_raw.get("tags", [])
        if not isinstance(tags_raw, list) or not all(
            isinstance(t, str) for t in tags_raw
        ):
            raise ConfigError(
                f"{config_path}: {scope}.match.tags must be a list of strings"
            )
        max_runtime = entry.get("max_runtime_seconds")
        if max_runtime is not None and not isinstance(max_runtime, int):
            raise ConfigError(
                f"{config_path}: {scope}.max_runtime_seconds must be an integer"
            )
        human_blocking = _optional_bool(
            entry, "human_blocking", False, config_path, scope
        )
        completes_task = _optional_bool(
            entry, "completes_task", True, config_path, scope
        )
        routes.append(
            RouteConfig(
                name=name,
                command=command,
                match=RouteMatch(tags=tuple(tags_raw)),
                human_blocking=human_blocking,
                max_runtime_seconds=max_runtime,
                completes_task=completes_task,
            )
        )
    return tuple(routes)


def _parse_subscriptions(
    data: Any, config_path: Path
) -> tuple[SubscriptionConfig, ...]:
    if not isinstance(data, list):
        raise ConfigError(
            f"{config_path}: [[subscriptions]] must be an array of tables"
        )
    out: list[SubscriptionConfig] = []
    for idx, entry in enumerate(data):
        if not isinstance(entry, dict):
            raise ConfigError(f"{config_path}: subscriptions[{idx}] must be a table")
        scope = f"subscriptions[{idx}]"
        name = _required_str(entry, "name", config_path, scope)
        action = _required_str(entry, "action", config_path, scope)
        on_raw = entry.get("on")
        if isinstance(on_raw, str):
            event_types: tuple[str, ...] = (on_raw,)
        elif isinstance(on_raw, list) and all(isinstance(x, str) for x in on_raw):
            event_types = tuple(on_raw)
        else:
            raise ConfigError(
                f"{config_path}: {scope}.on must be a string or a list of strings"
            )
        if not event_types:
            raise ConfigError(
                f"{config_path}: {scope}.on must list at least one event type"
            )

        match_raw = entry.get("match")
        if match_raw is not None and not isinstance(match_raw, dict):
            raise ConfigError(f"{config_path}: {scope}.match must be a table")
        match: Mapping[str, Any] | None = match_raw if match_raw else None

        where_raw = entry.get("where")
        if where_raw is not None and not isinstance(where_raw, str):
            raise ConfigError(f"{config_path}: {scope}.where must be a string")
        where: str | None = where_raw

        retry = _parse_retry_policy(entry.get("retry"), config_path, scope)

        opf_raw = entry.get("on_persistent_failure", "friction")
        if opf_raw not in _VALID_ON_PERSISTENT_FAILURE:
            raise ConfigError(
                f"{config_path}: {scope}.on_persistent_failure must be one of "
                f"{sorted(_VALID_ON_PERSISTENT_FAILURE)} (got {opf_raw!r})"
            )
        opf = cast(OnPersistentFailure, opf_raw)

        out.append(
            SubscriptionConfig(
                name=name,
                event_types=event_types,
                action=action,
                match=match,
                where=where,
                retry=retry,
                on_persistent_failure=opf,
            )
        )
    return tuple(out)


_OBSIDIAN_SYNC_KEYS: frozenset[str] = frozenset(
    {
        "vault_path",
        "tasks_file",
        "resolved_ttl_days",
        "include_blocked",
        "exclude_tags",
        "projects_dir",
        "awaiting_review_file",
    }
)


def _parse_obsidian_sync(data: Any, config_path: Path) -> ObsidianSyncConfig | None:
    """Parse the optional ``[obsidian_sync]`` section.

    Absence of the section is the supervisor's spawn gate: returning
    ``None`` means no obsidian-sync child is spawned on this host.
    """
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ConfigError(f"{config_path}: [obsidian_sync] must be a table")

    unknown = set(data.keys()) - _OBSIDIAN_SYNC_KEYS
    if unknown:
        raise ConfigError(
            f"{config_path}: [obsidian_sync] has unknown key(s) "
            f"{sorted(unknown)}; valid keys: {sorted(_OBSIDIAN_SYNC_KEYS)}"
        )

    vault_path = _required_path(data, "vault_path", config_path, "obsidian_sync")

    tasks_file_raw = data.get("tasks_file")
    if tasks_file_raw is None:
        tasks_file = DEFAULT_OBSIDIAN_TASKS_FILE
    else:
        if not isinstance(tasks_file_raw, str) or not tasks_file_raw:
            raise ConfigError(
                f"{config_path}: obsidian_sync.tasks_file must be a non-empty "
                f"path string"
            )
        tasks_file = Path(tasks_file_raw)
        if tasks_file.is_absolute() or any(part == ".." for part in tasks_file.parts):
            raise ConfigError(
                f"{config_path}: obsidian_sync.tasks_file must be relative to "
                f"vault_path and may not contain '..' (got {tasks_file_raw!r})"
            )

    resolved_ttl_days = _optional_int(
        data,
        "resolved_ttl_days",
        DEFAULT_OBSIDIAN_RESOLVED_TTL_DAYS,
        config_path,
        "obsidian_sync",
    )
    if resolved_ttl_days < 0:
        raise ConfigError(
            f"{config_path}: obsidian_sync.resolved_ttl_days must be >= 0 "
            f"(got {resolved_ttl_days})"
        )

    include_blocked = _optional_bool(
        data, "include_blocked", True, config_path, "obsidian_sync"
    )

    exclude_tags_raw = data.get("exclude_tags", [])
    if not isinstance(exclude_tags_raw, list) or not all(
        isinstance(t, str) for t in exclude_tags_raw
    ):
        raise ConfigError(
            f"{config_path}: obsidian_sync.exclude_tags must be a list of strings"
        )
    if any(not t for t in exclude_tags_raw):
        raise ConfigError(
            f"{config_path}: obsidian_sync.exclude_tags entries must be non-empty"
        )

    projects_dir_raw = data.get("projects_dir")
    if projects_dir_raw is None:
        projects_dir = DEFAULT_OBSIDIAN_PROJECTS_DIR
    else:
        if not isinstance(projects_dir_raw, str) or not projects_dir_raw:
            raise ConfigError(
                f"{config_path}: obsidian_sync.projects_dir must be a non-empty "
                f"path string"
            )
        projects_dir = Path(projects_dir_raw)
        if projects_dir.is_absolute() or any(
            part == ".." for part in projects_dir.parts
        ):
            raise ConfigError(
                f"{config_path}: obsidian_sync.projects_dir must be relative to "
                f"vault_path and may not contain '..' (got {projects_dir_raw!r})"
            )

    awaiting_review_raw = data.get("awaiting_review_file")
    if awaiting_review_raw is None:
        awaiting_review_file = DEFAULT_OBSIDIAN_AWAITING_REVIEW_FILE
    else:
        if not isinstance(awaiting_review_raw, str) or not awaiting_review_raw:
            raise ConfigError(
                f"{config_path}: obsidian_sync.awaiting_review_file must be a "
                f"non-empty path string"
            )
        awaiting_review_file = Path(awaiting_review_raw)
        if awaiting_review_file.is_absolute() or any(
            part == ".." for part in awaiting_review_file.parts
        ):
            raise ConfigError(
                f"{config_path}: obsidian_sync.awaiting_review_file must be "
                f"relative to vault_path and may not contain '..' "
                f"(got {awaiting_review_raw!r})"
            )

    return ObsidianSyncConfig(
        vault_path=vault_path,
        tasks_file=tasks_file,
        resolved_ttl_days=resolved_ttl_days,
        include_blocked=include_blocked,
        exclude_tags=tuple(exclude_tags_raw),
        projects_dir=projects_dir,
        awaiting_review_file=awaiting_review_file,
    )


_GITHUB_WATCHER_KEYS: frozenset[str] = frozenset(
    {
        "enabled",
        "poll_interval_seconds",
        "coord_doc_path",
        "resolved_replay_days",
        "reconcile_interval_minutes",
        "pr_merge_poll_enabled",
        "external_reviews_enabled",
        "trusted_bots",
        "external_remediation_budget",
        "merge_gate_enabled",
        "conflict_resolve_enabled",
    }
)


def _parse_github_watcher(data: Any, config_path: Path) -> GitHubWatcherConfig | None:
    """Parse the optional ``[github_watcher]`` section.

    Absence of the section means no watcher child is spawned on this host.
    The supervisor's spawn gate further requires ``enabled = true`` so an
    operator can park the section in the file while turned off.
    """
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ConfigError(f"{config_path}: [github_watcher] must be a table")

    unknown = set(data.keys()) - _GITHUB_WATCHER_KEYS
    if unknown:
        raise ConfigError(
            f"{config_path}: [github_watcher] has unknown key(s) "
            f"{sorted(unknown)}; valid keys: {sorted(_GITHUB_WATCHER_KEYS)}"
        )

    enabled = _optional_bool(data, "enabled", False, config_path, "github_watcher")

    poll_interval = _optional_int(
        data,
        "poll_interval_seconds",
        DEFAULT_GITHUB_WATCHER_POLL_INTERVAL,
        config_path,
        "github_watcher",
    )
    if poll_interval < 1:
        raise ConfigError(
            f"{config_path}: github_watcher.poll_interval_seconds must be >= 1 "
            f"(got {poll_interval})"
        )

    coord_doc_raw = data.get("coord_doc_path", DEFAULT_GITHUB_WATCHER_COORD_DOC)
    if not isinstance(coord_doc_raw, str) or not coord_doc_raw:
        raise ConfigError(
            f"{config_path}: github_watcher.coord_doc_path must be a non-empty string"
        )
    # The coord doc lives in Lithos under projects/<...>/<file>.md; reject
    # paths with absolute prefixes or '..' parts that wouldn't address a
    # Lithos doc.
    coord_doc_path = Path(coord_doc_raw)
    has_dotdot = any(part == ".." for part in coord_doc_path.parts)
    if coord_doc_path.is_absolute() or has_dotdot:
        raise ConfigError(
            f"{config_path}: github_watcher.coord_doc_path must be a relative "
            f"Lithos doc path and may not contain '..' (got {coord_doc_raw!r})"
        )

    resolved_replay_days = _optional_int(
        data,
        "resolved_replay_days",
        DEFAULT_GITHUB_WATCHER_RESOLVED_REPLAY_DAYS,
        config_path,
        "github_watcher",
    )
    if resolved_replay_days < 0:
        raise ConfigError(
            f"{config_path}: github_watcher.resolved_replay_days must be >= 0 "
            f"(got {resolved_replay_days})"
        )

    reconcile_interval = _optional_int(
        data,
        "reconcile_interval_minutes",
        DEFAULT_GITHUB_WATCHER_RECONCILE_INTERVAL_MINUTES,
        config_path,
        "github_watcher",
    )
    if reconcile_interval < 0:
        raise ConfigError(
            f"{config_path}: github_watcher.reconcile_interval_minutes must be "
            f">= 0 (got {reconcile_interval})"
        )

    pr_merge_poll_enabled = _optional_bool(
        data, "pr_merge_poll_enabled", True, config_path, "github_watcher"
    )

    external_reviews_enabled = _optional_bool(
        data, "external_reviews_enabled", True, config_path, "github_watcher"
    )

    trusted_bots_raw = data.get("trusted_bots", list(GitHubWatcherConfig.trusted_bots))
    if not isinstance(trusted_bots_raw, list) or not all(
        isinstance(b, str) and b for b in trusted_bots_raw
    ):
        raise ConfigError(
            f"{config_path}: github_watcher.trusted_bots must be a list of "
            f"non-empty strings (bot logins)"
        )

    merge_gate_enabled = _optional_bool(
        data, "merge_gate_enabled", True, config_path, "github_watcher"
    )
    conflict_resolve_enabled = _optional_bool(
        data, "conflict_resolve_enabled", True, config_path, "github_watcher"
    )

    external_remediation_budget = _optional_int(
        data,
        "external_remediation_budget",
        GitHubWatcherConfig.external_remediation_budget,
        config_path,
        "github_watcher",
    )
    if external_remediation_budget < 0:
        raise ConfigError(
            f"{config_path}: github_watcher.external_remediation_budget must be "
            f">= 0 (0 disables autonomous dispatch; got "
            f"{external_remediation_budget})"
        )

    return GitHubWatcherConfig(
        enabled=enabled,
        poll_interval_seconds=poll_interval,
        coord_doc_path=coord_doc_raw,
        resolved_replay_days=resolved_replay_days,
        reconcile_interval_minutes=reconcile_interval,
        pr_merge_poll_enabled=pr_merge_poll_enabled,
        external_reviews_enabled=external_reviews_enabled,
        trusted_bots=tuple(trusted_bots_raw),
        external_remediation_budget=external_remediation_budget,
        merge_gate_enabled=merge_gate_enabled,
        conflict_resolve_enabled=conflict_resolve_enabled,
    )


_NOTIFICATIONS_KEYS: frozenset[str] = frozenset(
    {"desktop_toast", "github_mention", "on_needs_human"}
)


def _parse_notifications(data: Any, config_path: Path) -> NotificationsConfig:
    """Parse the optional ``[notifications]`` section (defaults when absent)."""
    if data is None:
        return NotificationsConfig()
    if not isinstance(data, dict):
        raise ConfigError(f"{config_path}: [notifications] must be a table")
    unknown = set(data.keys()) - _NOTIFICATIONS_KEYS
    if unknown:
        raise ConfigError(
            f"{config_path}: [notifications] has unknown key(s) {sorted(unknown)}; "
            f"valid keys: {sorted(_NOTIFICATIONS_KEYS)}"
        )
    desktop_toast = _optional_bool(
        data, "desktop_toast", True, config_path, "notifications"
    )
    github_mention = _optional_bool(
        data, "github_mention", True, config_path, "notifications"
    )
    raw_command = data.get("on_needs_human")
    if raw_command is not None and (
        not isinstance(raw_command, str) or not raw_command.strip()
    ):
        raise ConfigError(
            f"{config_path}: notifications.on_needs_human must be a non-empty "
            "shell command string (omit the key to disable)"
        )
    return NotificationsConfig(
        desktop_toast=desktop_toast,
        github_mention=github_mention,
        on_needs_human=raw_command.strip() if isinstance(raw_command, str) else None,
    )


_STORY_DEVELOP_KEYS: frozenset[str] = frozenset(
    {
        "default_models",
        "operator_github_login",
        "default_review_profile",
        "unknown_profile",
    }
)

# Host policy for an explicit-but-unknown develop_review_profile (#139). Mirrors
# profiles.UNKNOWN_PROFILE_POLICIES; kept local so the root config loader doesn't
# import plugin code.
_UNKNOWN_PROFILE_POLICIES: frozenset[str] = frozenset({"halt", "strongest"})


def _parse_story_develop(data: Any, config_path: Path) -> StoryDevelopConfig | None:
    """Parse the optional ``[story_develop]`` section (host-wide plugin defaults).

    Absence → ``None`` (no host-wide defaults — under the #304 explicit-model
    policy, any agent not pinned by a higher-precedence layer then fails its
    run closed). Model strings are NOT validated against a catalogue —
    model names drift and the plugin deliberately never hard-pins one — so this
    enforces shape only: a table of tool-name → non-empty model string. Unknown
    tool keys are accepted (forward-compatible with tools beyond claude/codex);
    a key that names no wired tool simply never matches an agent and is inert.
    """
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ConfigError(f"{config_path}: [story_develop] must be a table")

    unknown = set(data.keys()) - _STORY_DEVELOP_KEYS
    if unknown:
        raise ConfigError(
            f"{config_path}: [story_develop] has unknown key(s) "
            f"{sorted(unknown)}; valid keys: {sorted(_STORY_DEVELOP_KEYS)}"
        )

    raw_models = data.get("default_models", {})
    if not isinstance(raw_models, dict):
        raise ConfigError(
            f"{config_path}: story_develop.default_models must be a table of "
            f"tool-name → model string"
        )
    default_models: dict[str, str] = {}
    for tool, model in raw_models.items():
        if not isinstance(model, str) or not model.strip():
            raise ConfigError(
                f"{config_path}: story_develop.default_models.{tool} must be a "
                f"non-empty model string (got {model!r})"
            )
        default_models[tool] = model.strip()

    login = data.get("operator_github_login")
    if login is not None and (not isinstance(login, str) or not login.strip()):
        raise ConfigError(
            f"{config_path}: story_develop.operator_github_login must be a "
            f"non-empty string (got {login!r})"
        )

    profile = data.get("default_review_profile")
    if profile is not None and (not isinstance(profile, str) or not profile.strip()):
        raise ConfigError(
            f"{config_path}: story_develop.default_review_profile must be a "
            f"non-empty string (got {profile!r})"
        )

    unknown_profile = data.get("unknown_profile", "halt")
    if unknown_profile not in _UNKNOWN_PROFILE_POLICIES:
        raise ConfigError(
            f"{config_path}: story_develop.unknown_profile must be one of "
            f"{sorted(_UNKNOWN_PROFILE_POLICIES)} (got {unknown_profile!r})"
        )

    return StoryDevelopConfig(
        default_models=default_models,
        operator_github_login=login.strip() if isinstance(login, str) else None,
        default_review_profile=profile.strip() if isinstance(profile, str) else None,
        unknown_profile=unknown_profile,
    )


def _parse_retry_policy(data: Any, config_path: Path, scope: str) -> RetryPolicy:
    if data is None:
        return RetryPolicy()
    if not isinstance(data, dict):
        raise ConfigError(f"{config_path}: {scope}.retry must be a table")
    inner_scope = f"{scope}.retry"
    attempts = _optional_int(data, "attempts", 5, config_path, inner_scope)
    if attempts < 1:
        raise ConfigError(f"{config_path}: {inner_scope}.attempts must be >= 1")
    backoff_raw = data.get("backoff", "exponential")
    if backoff_raw not in _VALID_BACKOFF:
        raise ConfigError(
            f"{config_path}: {inner_scope}.backoff must be one of "
            f"{sorted(_VALID_BACKOFF)} (got {backoff_raw!r})"
        )
    backoff = cast(Backoff, backoff_raw)
    initial = _optional_float(
        data, "initial_delay_seconds", 0.5, config_path, inner_scope
    )
    if initial < 0:
        raise ConfigError(
            f"{config_path}: {inner_scope}.initial_delay_seconds must be >= 0 "
            f"(got {initial})"
        )
    max_delay = _optional_float(
        data, "max_delay_seconds", 30.0, config_path, inner_scope
    )
    if max_delay < 0:
        raise ConfigError(
            f"{config_path}: {inner_scope}.max_delay_seconds must be >= 0 "
            f"(got {max_delay})"
        )
    if max_delay < initial:
        raise ConfigError(
            f"{config_path}: {inner_scope}.max_delay_seconds ({max_delay}) "
            f"must be >= initial_delay_seconds ({initial})"
        )
    return RetryPolicy(
        attempts=attempts,
        backoff=backoff,
        initial_delay_seconds=initial,
        max_delay_seconds=max_delay,
    )


def _optional_float(
    d: dict[str, Any], key: str, default: float, path: Path, scope: str
) -> float:
    raw = d.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ConfigError(f"{path}: {scope}.{key} must be a number")
    return float(raw)


def _apply_env_overrides(cfg: LoomConfig) -> LoomConfig:
    """Apply env-var overrides for the small set of always-overridable fields.

    Uses ``dataclasses.replace`` rather than re-constructing both dataclasses
    explicitly so a future field added to ``LoomConfig`` or
    ``OrchestratorConfig`` can't be silently dropped here.
    """
    url = os.environ.get("LITHOS_URL", "")
    if not url:
        return cfg
    return replace(cfg, orchestrator=replace(cfg.orchestrator, lithos_url=url))


def _required_str(d: dict[str, Any], key: str, path: Path, scope: str) -> str:
    value = d.get(key)
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{path}: {scope}.{key} must be a non-empty string")
    return value


def _check_agent_id(agent_id: str, path: Path) -> None:
    """Refuse an ``orchestrator.agent_id`` Lithos would refuse to register.

    ``develop deliver`` also claims as an id derived from it, which can break
    the length limit when the configured id does not."""
    problem = agent_id_problem(agent_id)
    if problem is not None:
        raise ConfigError(f"{path}: orchestrator.agent_id {agent_id!r}: {problem}")
    hold = dispatch_hold_agent(agent_id)
    problem = agent_id_problem(hold)
    if problem is not None:
        raise ConfigError(
            f"{path}: orchestrator.agent_id {agent_id!r} is too long: `develop "
            f"deliver` claims as {hold!r}, and {problem}"
        )


def _required_path(d: dict[str, Any], key: str, path: Path, scope: str) -> Path:
    raw = d.get(key)
    if not isinstance(raw, str) or not raw:
        raise ConfigError(f"{path}: {scope}.{key} must be a non-empty path string")
    return Path(raw).expanduser()


def _optional_int(
    d: dict[str, Any], key: str, default: int, path: Path, scope: str
) -> int:
    raw = d.get(key, default)
    if not isinstance(raw, int):
        raise ConfigError(f"{path}: {scope}.{key} must be an integer")
    return raw


def _optional_count(
    d: dict[str, Any], key: str, default: int, path: Path, scope: str
) -> int:
    """A non-negative integer (``bool`` is an ``int`` subclass and is rejected)."""
    raw = d.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ConfigError(f"{path}: {scope}.{key} must be an integer >= 0")
    return raw


def _optional_bool(
    d: dict[str, Any], key: str, default: bool, path: Path, scope: str
) -> bool:
    raw = d.get(key, default)
    if not isinstance(raw, bool):
        raise ConfigError(f"{path}: {scope}.{key} must be a boolean")
    return raw


@overload
def _optional_path(
    d: dict[str, Any], key: str, default: Path, path: Path, scope: str
) -> Path: ...


@overload
def _optional_path(
    d: dict[str, Any], key: str, default: None, path: Path, scope: str
) -> Path | None: ...


def _optional_path(
    d: dict[str, Any],
    key: str,
    default: Path | None,
    path: Path,
    scope: str,
) -> Path | None:
    raw = d.get(key)
    if raw is None:
        return default
    if not isinstance(raw, str) or not raw:
        raise ConfigError(f"{path}: {scope}.{key} must be a non-empty path string")
    return Path(raw).expanduser()
