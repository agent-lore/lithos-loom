"""Tests for the TOML config loader."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

import lithos_loom
from lithos_loom.config import (
    DEFAULT_GITHUB_WATCHER_COORD_DOC,
    DEFAULT_GITHUB_WATCHER_POLL_INTERVAL,
    DEFAULT_OBSIDIAN_AWAITING_REVIEW_FILE,
    DEFAULT_OBSIDIAN_PROJECTS_DIR,
    DEFAULT_OBSIDIAN_RESOLVED_TTL_DAYS,
    DEFAULT_OBSIDIAN_TASKS_FILE,
    LoomConfig,
    find_config_path,
    load_config,
)
from lithos_loom.errors import ConfigError


def test_load_config_parses_orchestrator_projects_routes(loom_config_env: Path) -> None:
    cfg = load_config()
    assert isinstance(cfg, LoomConfig)
    assert cfg.orchestrator.agent_id == "lithos-orchestrator-test"
    assert cfg.orchestrator.lithos_url == "http://localhost:8765"
    assert "lithos-lens" in cfg.projects
    assert len(cfg.routes) == 1
    assert cfg.routes[0].name == "prd-decompose"
    assert cfg.routes[0].match.tags == ("trigger:prd-decompose",)


def test_lithos_url_env_override_wins(
    loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LITHOS_URL", "http://override:9999")
    cfg = load_config()
    assert cfg.orchestrator.lithos_url == "http://override:9999"


@pytest.mark.parametrize(
    ("dotenv", "environ", "expected"),
    [
        (None, {}, "http://from-config"),
        ("LITHOS_URL=http://from-dotenv", {}, "http://from-dotenv"),
        (
            "LITHOS_URL=http://from-dotenv",
            {"LITHOS_URL": "http://from-environ"},
            "http://from-environ",
        ),
    ],
)
def test_dotenv_is_read_from_the_current_directory_only(
    tmp_path: Path, dotenv: str | None, environ: dict[str, str], expected: str
) -> None:
    """#486: never from a directory above the install or above the current one,
    where any stray ``.env`` would redirect the daemon.

    Runs the real command from a copied install: inside pytest, or under
    ``python -c``, python-dotenv can choose its starting directory differently.
    """
    install = tmp_path / "install"
    shutil.copytree(Path(lithos_loom.__file__).parent, install / "lithos_loom")
    (tmp_path / ".env").write_text("LITHOS_URL=http://from-above")
    (tmp_path / "config.toml").write_text(
        '[orchestrator]\nagent_id = "a"\nlithos_url = "http://from-config"\n'
    )
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    if dotenv is not None:
        (cwd / ".env").write_text(dotenv)
    config = str(tmp_path / "config.toml")
    done = subprocess.run(
        [sys.executable, "-m", "lithos_loom", "validate-config", "--config", config],
        cwd=cwd,
        env={**os.environ, "PYTHONPATH": str(install), **environ},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert f"lithos_url: {expected}\n" in done.stdout


def test_dotenv_of_a_project_checkout_sets_only_lithos_names(
    tmp_path: Path, loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commands run from a project's checkout, whose own settings must not
    reach the processes loom starts."""
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "LOOM_TEST_PROJECT_HOST=project\nLITHOS_URL=http://${LOOM_TEST_PROJECT_HOST}\n"
    )
    cfg = load_config(loom_config_env)
    assert "LOOM_TEST_PROJECT_HOST" not in os.environ
    # Not expanded: the skipped name would otherwise still steer loom.
    assert cfg.orchestrator.lithos_url == "http://${LOOM_TEST_PROJECT_HOST}"


def test_undecodable_dotenv_is_a_config_error_naming_the_file(
    tmp_path: Path, loom_config_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_bytes(b"NAME=\xff\xfe\n")
    with pytest.raises(ConfigError, match=str(tmp_path / ".env")):
        load_config(loom_config_env)


def test_lithos_url_env_override_preserves_obsidian_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: setting LITHOS_URL must not drop the [obsidian_sync] block.

    Before this guard, the env-override path rebuilt LoomConfig field by field
    and silently omitted obsidian_sync, disabling the Obsidian bridge for any
    operator who followed the README's "set LITHOS_URL" quick start.
    """
    vault = tmp_path / "vault"
    vault.mkdir()
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        dedent(
            f"""
            [orchestrator]
            agent_id = "lithos-orchestrator-test"
            lithos_url = "http://config:8765"

            [obsidian_sync]
            vault_path = "{vault}"
            """
        )
    )
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    monkeypatch.setenv("LITHOS_URL", "http://override:9999")

    cfg = load_config()

    assert cfg.orchestrator.lithos_url == "http://override:9999"
    assert cfg.obsidian_sync is not None
    assert cfg.obsidian_sync.vault_path == vault


def test_missing_config_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(tmp_path / "nope.toml"))
    with pytest.raises(ConfigError, match="LITHOS_LOOM_CONFIG points at"):
        find_config_path()


def test_environment_picks_per_env_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LITHOS_LOOM_ENVIRONMENT=prod selects config.prod.toml from the search dirs."""
    cfg_dir = tmp_path / "lithos-loom"
    cfg_dir.mkdir()
    (cfg_dir / "config.prod.toml").write_text(
        dedent(
            """
            [orchestrator]
            agent_id = "lithos-orchestrator-prod"
            lithos_url = "http://prod:8765"
            """
        )
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("LITHOS_LOOM_ENVIRONMENT", "prod")
    monkeypatch.delenv("LITHOS_LOOM_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)  # so cwd doesn't accidentally hit a config.toml

    cfg = load_config()
    assert cfg.orchestrator.agent_id == "lithos-orchestrator-prod"
    assert cfg.environment == "prod"


def test_removed_max_concurrency_key_is_ignored_with_a_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#85: the knob was parsed for four months and never enforced; an old
    config that still sets it must keep loading, with a one-line warning."""
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        dedent(
            f"""
            [orchestrator]
            agent_id = "stale-key"
            lithos_url = "http://localhost:8765"
            work_dir = "{tmp_path / "work"}"
            max_concurrency = 4
            """
        )
    )
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    with caplog.at_level("WARNING", logger="lithos_loom.config"):
        cfg = load_config()
    assert cfg.orchestrator.agent_id == "stale-key"
    assert not hasattr(cfg.orchestrator, "max_concurrency")
    assert "max_concurrency is no longer read" in caplog.text


def test_invalid_toml_surfaces_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "config.toml"
    bad.write_text("not = valid = toml")
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(bad))
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config()


# ── orchestrator.agent_id is a Lithos agent id (e0d12aeb) ──────────────


def _orchestrator_toml(agent_id: str) -> str:
    return dedent(
        f"""
        [orchestrator]
        agent_id = "{agent_id}"
        lithos_url = "http://localhost:8765"
        """
    )


@pytest.mark.parametrize(
    "agent_id",
    ["Lithos-Loom-Samsara", "lithos_loom", "lithos.loom", "lithos loom", "loom-"],
)
def test_agent_id_lithos_would_refuse_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_id: str
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(_orchestrator_toml(agent_id))
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))

    with pytest.raises(ConfigError) as exc:
        load_config()

    message = str(exc.value)
    assert "orchestrator.agent_id" in message
    assert repr(agent_id) in message
    assert "lowercase letters, digits and hyphens" in message


def test_agent_id_whose_deliver_hold_is_too_long_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host id itself fits, but `develop deliver` claims as
    `<id>-deliver`, which Lithos would refuse at more than 64 characters."""
    agent_id = "x" * 57
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(_orchestrator_toml(agent_id))
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))

    with pytest.raises(ConfigError) as exc:
        load_config()

    message = str(exc.value)
    assert f"{agent_id}-deliver" in message
    assert "develop deliver" in message


def test_longest_agent_id_whose_deliver_hold_fits_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id = "x" * 56
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(_orchestrator_toml(agent_id))
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))

    assert load_config().orchestrator.agent_id == agent_id


# ── RouteConfig.human_blocking (Slice 1 US8) ───────────────────────────


def _route_toml(human_blocking: str | None = None) -> str:
    """Minimal config with one route; optional human_blocking line."""
    extra = f"            human_blocking = {human_blocking}\n" if human_blocking else ""
    return (
        dedent(
            """
        [orchestrator]
        agent_id = "lithos-orchestrator-test"
        lithos_url = "http://localhost:8765"

        [[routes]]
        name = "r1"
        command = "echo hi"
        """
        )
        + extra
        + dedent(
            """
            [routes.match]
            tags = ["trigger:r1"]
        """
        )
    )


def test_route_human_blocking_defaults_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A route stanza without human_blocking parses with default False —
    preserves backwards compatibility with all Slice 0 configs."""
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(_route_toml())
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    cfg = load_config()
    assert cfg.routes[0].human_blocking is False


def test_route_human_blocking_true_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(_route_toml(human_blocking="true"))
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    cfg = load_config()
    assert cfg.routes[0].human_blocking is True


def test_route_human_blocking_must_be_bool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(_route_toml(human_blocking='"yes"'))
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    with pytest.raises(ConfigError, match="human_blocking must be a boolean"):
        load_config()


# ── RouteConfig.completes_task (#90) ───────────────────────────────────


def _route_toml_completes(value: str | None = None) -> str:
    """Minimal config with one route; optional completes_task line."""
    extra = f"        completes_task = {value}\n" if value is not None else ""
    return (
        dedent(
            """
        [orchestrator]
        agent_id = "lithos-orchestrator-test"
        lithos_url = "http://localhost:8765"

        [[routes]]
        name = "r1"
        command = "echo hi"
        """
        )
        + extra
        + dedent(
            """
            [routes.match]
            tags = ["trigger:r1"]
        """
        )
    )


def test_route_completes_task_defaults_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Absent completes_task defaults to True — existing routes still complete
    their tasks on success (backwards compatible)."""
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(_route_toml_completes())
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    assert load_config().routes[0].completes_task is True


def test_route_completes_task_false_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(_route_toml_completes("false"))
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    assert load_config().routes[0].completes_task is False


def test_route_completes_task_must_be_bool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(_route_toml_completes('"no"'))
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    with pytest.raises(ConfigError, match="completes_task must be a boolean"):
        load_config()


# ── [obsidian_sync] section (Slice 1 US7) ──────────────────────────────


_MINIMAL_ORCHESTRATOR_TOML = dedent(
    """
    [orchestrator]
    agent_id = "lithos-orchestrator-test"
    lithos_url = "http://localhost:8765"
    """
)


def _write_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(_MINIMAL_ORCHESTRATOR_TOML + body)
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    return cfg_path


def test_obsidian_sync_absent_yields_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No [obsidian_sync] section → cfg.obsidian_sync is None.

    This is the supervisor's spawn gate: the obsidian-sync child is
    only forked when the section is present.
    """
    _write_config(tmp_path, monkeypatch, "")
    cfg = load_config()
    assert cfg.obsidian_sync is None


def test_obsidian_sync_minimal_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """vault_path alone is sufficient; other fields use documented defaults."""
    vault = tmp_path / "vault"
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            """
        ),
    )
    cfg = load_config()
    assert cfg.obsidian_sync is not None
    assert cfg.obsidian_sync.vault_path == vault
    assert cfg.obsidian_sync.tasks_file == DEFAULT_OBSIDIAN_TASKS_FILE
    assert cfg.obsidian_sync.resolved_ttl_days == DEFAULT_OBSIDIAN_RESOLVED_TTL_DAYS
    # D6 revised default: blocked tasks project.
    assert cfg.obsidian_sync.include_blocked is True
    assert cfg.obsidian_sync.exclude_tags == ()
    assert cfg.obsidian_sync.projects_dir == DEFAULT_OBSIDIAN_PROJECTS_DIR
    assert (
        cfg.obsidian_sync.awaiting_review_file == DEFAULT_OBSIDIAN_AWAITING_REVIEW_FILE
    )


def test_obsidian_sync_full_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All fields override their defaults, including the projection filter knobs."""
    vault = tmp_path / "vault"
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            tasks_file = "loom/inbox.md"
            resolved_ttl_days = 14
            include_blocked = false
            exclude_tags = ["debug:trace", "internal"]
            projects_dir = "loom/projects"
            awaiting_review_file = "loom/review.md"
            """
        ),
    )
    cfg = load_config()
    assert cfg.obsidian_sync is not None
    assert cfg.obsidian_sync.vault_path == vault
    assert cfg.obsidian_sync.tasks_file == Path("loom/inbox.md")
    assert cfg.obsidian_sync.resolved_ttl_days == 14
    assert cfg.obsidian_sync.include_blocked is False
    assert cfg.obsidian_sync.exclude_tags == ("debug:trace", "internal")
    assert cfg.obsidian_sync.projects_dir == Path("loom/projects")
    assert cfg.obsidian_sync.awaiting_review_file == Path("loom/review.md")


def test_obsidian_sync_rejects_absolute_awaiting_review_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            awaiting_review_file = "/etc/passwd"
            """
        ),
    )
    with pytest.raises(ConfigError, match="awaiting_review_file"):
        load_config()


def test_obsidian_sync_vault_path_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Section present but missing vault_path → ConfigError naming the field."""
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [obsidian_sync]
            tasks_file = "_lithos/tasks.md"
            """
        ),
    )
    with pytest.raises(ConfigError, match="obsidian_sync.vault_path"):
        load_config()


def test_obsidian_sync_vault_path_expanded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """vault_path runs through Path.expanduser() like other path fields."""
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [obsidian_sync]
            vault_path = "~/Obsidian/Vault"
            """
        ),
    )
    cfg = load_config()
    assert cfg.obsidian_sync is not None
    assert "~" not in str(cfg.obsidian_sync.vault_path)
    assert cfg.obsidian_sync.vault_path == Path("~/Obsidian/Vault").expanduser()


def test_obsidian_sync_tasks_file_must_be_relative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tasks_file is joined with vault_path at use time, so absolute or
    parent-escape paths are config errors at parse time."""
    vault = tmp_path / "vault"

    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            tasks_file = "/etc/tasks.md"
            """
        ),
    )
    with pytest.raises(ConfigError, match="tasks_file must be relative"):
        load_config()

    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            tasks_file = "../escape.md"
            """
        ),
    )
    with pytest.raises(ConfigError, match="tasks_file must be relative"):
        load_config()


def test_obsidian_sync_projects_dir_must_be_relative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``projects_dir`` is joined with vault_path at use time —
    same constraints as ``tasks_file``: must be relative, no ``..``
    escapes. Pins the equivalent guards for the Slice 4 knob."""
    vault = tmp_path / "vault"

    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            projects_dir = "/etc/projects"
            """
        ),
    )
    with pytest.raises(ConfigError, match="projects_dir must be relative"):
        load_config()

    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            projects_dir = "../escape"
            """
        ),
    )
    with pytest.raises(ConfigError, match="projects_dir must be relative"):
        load_config()


def test_obsidian_sync_projects_dir_must_be_non_empty_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empty string / wrong type → config error rather than silently
    falling back to the default. Operators who explicitly set the
    field expect it to apply or fail loudly."""
    vault = tmp_path / "vault"

    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            projects_dir = ""
            """
        ),
    )
    with pytest.raises(ConfigError, match="projects_dir must be a non-empty"):
        load_config()


def test_obsidian_sync_resolved_ttl_days_must_be_non_negative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            resolved_ttl_days = -1
            """
        ),
    )
    with pytest.raises(ConfigError, match="resolved_ttl_days must be >= 0"):
        load_config()


def test_obsidian_sync_rejects_unknown_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Typos like `vault_paths` (or fields slated for later slices like
    `fs_debounce_ms`) raise so the operator catches them at parse time."""
    vault = tmp_path / "vault"
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            vault_paths = "{vault}"
            """
        ),
    )
    with pytest.raises(ConfigError, match="unknown key.*vault_paths"):
        load_config()


def test_obsidian_sync_include_blocked_must_be_bool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            include_blocked = "yes"
            """
        ),
    )
    with pytest.raises(ConfigError, match="include_blocked must be a boolean"):
        load_config()


def test_obsidian_sync_exclude_tags_must_be_string_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """exclude_tags rejects non-list inputs and any non-string / empty entries."""
    vault = tmp_path / "vault"

    # Not a list at all.
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            exclude_tags = "debug:trace"
            """
        ),
    )
    with pytest.raises(ConfigError, match="exclude_tags must be a list of strings"):
        load_config()

    # List with a non-string element.
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            exclude_tags = ["debug:trace", 42]
            """
        ),
    )
    with pytest.raises(ConfigError, match="exclude_tags must be a list of strings"):
        load_config()

    # List with an empty-string element.
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            f"""
            [obsidian_sync]
            vault_path = "{vault}"
            exclude_tags = ["debug:trace", ""]
            """
        ),
    )
    with pytest.raises(ConfigError, match="exclude_tags entries must be non-empty"):
        load_config()


# ── [github_watcher] section (Slice 7.1) ───────────────────────────────


def test_github_watcher_absent_yields_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No [github_watcher] section → cfg.github_watcher is None.

    Mirrors the obsidian_sync spawn-gate pattern: the supervisor only
    forks the watcher child when the section is present AND enabled=true.
    """
    _write_config(tmp_path, monkeypatch, "")
    cfg = load_config()
    assert cfg.github_watcher is None


def test_github_watcher_minimal_parses_with_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty [github_watcher] table is valid — all fields have defaults."""
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            """
        ),
    )
    cfg = load_config()
    assert cfg.github_watcher is not None
    assert cfg.github_watcher.enabled is False
    poll = cfg.github_watcher.poll_interval_seconds
    assert poll == DEFAULT_GITHUB_WATCHER_POLL_INTERVAL
    assert cfg.github_watcher.coord_doc_path == DEFAULT_GITHUB_WATCHER_COORD_DOC
    assert cfg.github_watcher.pr_merge_poll_enabled is True  # #87: default on


def test_github_watcher_pr_merge_poll_can_be_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            pr_merge_poll_enabled = false
            """
        ),
    )
    cfg = load_config()
    assert cfg.github_watcher is not None
    assert cfg.github_watcher.pr_merge_poll_enabled is False


def test_github_watcher_full_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            enabled = true
            poll_interval_seconds = 30
            coord_doc_path = "projects/_internal/gh-state.md"
            """
        ),
    )
    cfg = load_config()
    assert cfg.github_watcher is not None
    assert cfg.github_watcher.enabled is True
    assert cfg.github_watcher.poll_interval_seconds == 30
    assert cfg.github_watcher.coord_doc_path == "projects/_internal/gh-state.md"


def test_github_watcher_external_reviews_defaults_and_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PRD S2: ingestion defaults on with the Copilot login trusted; both are
    operator-tunable."""
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            """
        ),
    )
    cfg = load_config()
    assert cfg.github_watcher is not None
    assert cfg.github_watcher.external_reviews_enabled is True
    assert cfg.github_watcher.trusted_bots == ("copilot-pull-request-reviewer[bot]",)

    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            external_reviews_enabled = false
            trusted_bots = ["github-code-quality[bot]"]
            """
        ),
    )
    cfg = load_config()
    assert cfg.github_watcher is not None
    assert cfg.github_watcher.external_reviews_enabled is False
    assert cfg.github_watcher.trusted_bots == ("github-code-quality[bot]",)


def test_github_watcher_trusted_bots_must_be_string_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            trusted_bots = [""]
            """
        ),
    )
    with pytest.raises(ConfigError, match="trusted_bots"):
        load_config()


def test_github_watcher_merge_gate_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PRD S3 (watcher half): the base-move re-gate defaults on; false keeps
    the sweep to detection; a non-bool is rejected."""
    _write_config(tmp_path, monkeypatch, "[github_watcher]\n")
    cfg = load_config()
    assert cfg.github_watcher is not None
    assert cfg.github_watcher.merge_gate_enabled is True

    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            merge_gate_enabled = false
            """
        ),
    )
    cfg = load_config()
    assert cfg.github_watcher is not None
    assert cfg.github_watcher.merge_gate_enabled is False

    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            merge_gate_enabled = "yes"
            """
        ),
    )
    with pytest.raises(ConfigError, match="merge_gate_enabled"):
        load_config()


def test_github_watcher_conflict_resolve_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PRD S3 (watcher half): the base-move re-gate defaults on; false keeps
    the sweep to detection; a non-bool is rejected."""
    _write_config(tmp_path, monkeypatch, "[github_watcher]\n")
    cfg = load_config()
    assert cfg.github_watcher is not None
    assert cfg.github_watcher.conflict_resolve_enabled is True

    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            conflict_resolve_enabled = false
            """
        ),
    )
    cfg = load_config()
    assert cfg.github_watcher is not None
    assert cfg.github_watcher.conflict_resolve_enabled is False

    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            conflict_resolve_enabled = "yes"
            """
        ),
    )
    with pytest.raises(ConfigError, match="conflict_resolve_enabled"):
        load_config()


def test_github_watcher_external_remediation_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PRD S5b: the per-PR remediation-round budget defaults to 2; 0 disables
    autonomous dispatch (detection unaffected); negative / non-int rejected."""
    _write_config(tmp_path, monkeypatch, "[github_watcher]\n")
    cfg = load_config()
    assert cfg.github_watcher is not None
    assert cfg.github_watcher.external_remediation_budget == 2

    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            external_remediation_budget = 0
            """
        ),
    )
    cfg = load_config()
    assert cfg.github_watcher is not None
    assert cfg.github_watcher.external_remediation_budget == 0

    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            external_remediation_budget = -1
            """
        ),
    )
    with pytest.raises(ConfigError, match="external_remediation_budget"):
        load_config()


def test_github_watcher_rejects_unknown_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            enabled = true
            poll_interval = 30
            """
        ),
    )
    with pytest.raises(ConfigError, match="github_watcher.*poll_interval"):
        load_config()


def test_github_watcher_enabled_must_be_bool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            enabled = "yes"
            """
        ),
    )
    with pytest.raises(ConfigError, match="github_watcher.enabled"):
        load_config()


def test_github_watcher_poll_interval_must_be_positive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            poll_interval_seconds = 0
            """
        ),
    )
    with pytest.raises(ConfigError, match="poll_interval_seconds must be >= 1"):
        load_config()


def test_github_watcher_coord_doc_path_must_be_relative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            coord_doc_path = "/etc/passwd"
            """
        ),
    )
    with pytest.raises(ConfigError, match="must be a relative"):
        load_config()


def test_github_watcher_coord_doc_path_must_be_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [github_watcher]
            coord_doc_path = 42
            """
        ),
    )
    with pytest.raises(ConfigError, match="coord_doc_path must be a non-empty string"):
        load_config()


def test_lithos_url_env_override_preserves_github_watcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression-style guard mirroring the obsidian_sync preservation test.

    `_apply_env_overrides` uses `dataclasses.replace`, so adding new top-level
    LoomConfig fields automatically survives the env override. This test
    locks that behaviour in for the new github_watcher field.
    """
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        dedent(
            """
            [orchestrator]
            agent_id = "lithos-orchestrator-test"
            lithos_url = "http://config:8765"

            [github_watcher]
            enabled = true
            """
        )
    )
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    monkeypatch.setenv("LITHOS_URL", "http://override:9999")

    cfg = load_config()

    assert cfg.orchestrator.lithos_url == "http://override:9999"
    assert cfg.github_watcher is not None
    assert cfg.github_watcher.enabled is True


# ── [story_develop] section (per-tool default models) ──────────────────


def test_story_develop_absent_yields_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No [story_develop] section → cfg.story_develop is None (agents use the
    tool's own default model)."""
    _write_config(tmp_path, monkeypatch, "")
    cfg = load_config()
    assert cfg.story_develop is None


def test_story_develop_default_models_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [story_develop.default_models]
            claude = "opus"
            codex  = " gpt-5-codex "
            """
        ),
    )
    cfg = load_config()
    assert cfg.story_develop is not None
    # values are stripped, like the plugin's parse_model
    assert cfg.story_develop.default_models == {
        "claude": "opus",
        "codex": "gpt-5-codex",
    }


def test_story_develop_empty_section_yields_empty_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A present-but-empty section is a no-op default map, not None."""
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [story_develop]
            """
        ),
    )
    cfg = load_config()
    assert cfg.story_develop is not None
    assert cfg.story_develop.default_models == {}


def test_story_develop_rejects_unknown_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [story_develop]
            default_model = "opus"
            """
        ),
    )
    with pytest.raises(ConfigError, match=r"story_develop.*default_model"):
        load_config()


def test_story_develop_operator_github_login_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [story_develop]
            operator_github_login = "  davesnowdon  "
            """
        ),
    )
    cfg = load_config()
    assert cfg.story_develop is not None
    assert cfg.story_develop.operator_github_login == "davesnowdon"


def test_story_develop_rejects_blank_operator_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [story_develop]
            operator_github_login = ""
            """
        ),
    )
    with pytest.raises(ConfigError, match=r"operator_github_login"):
        load_config()


def test_story_develop_default_models_must_be_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [story_develop]
            default_models = "opus"
            """
        ),
    )
    with pytest.raises(ConfigError, match="default_models must be a table"):
        load_config()


def test_story_develop_default_model_value_must_be_nonempty_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [story_develop.default_models]
            claude = "   "
            """
        ),
    )
    with pytest.raises(ConfigError, match="default_models.claude must be a non-empty"):
        load_config()


def test_story_develop_review_profile_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [story_develop]
            default_review_profile = "  thorough  "
            unknown_profile = "strongest"
            """
        ),
    )
    cfg = load_config()
    assert cfg.story_develop is not None
    assert cfg.story_develop.default_review_profile == "thorough"
    assert cfg.story_develop.unknown_profile == "strongest"


def test_story_develop_review_profile_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Absent profile keys → None profile + the fail-closed "halt" default."""
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [story_develop]
            """
        ),
    )
    cfg = load_config()
    assert cfg.story_develop is not None
    assert cfg.story_develop.default_review_profile is None
    assert cfg.story_develop.unknown_profile == "halt"


def test_story_develop_rejects_blank_review_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [story_develop]
            default_review_profile = ""
            """
        ),
    )
    with pytest.raises(ConfigError, match="default_review_profile"):
        load_config()


def test_story_develop_rejects_invalid_unknown_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [story_develop]
            unknown_profile = "weakest"
            """
        ),
    )
    with pytest.raises(ConfigError, match="unknown_profile must be one of"):
        load_config()


# ── [notifications] (b91177d2 design D6) ────────────────────────────────


def test_notifications_absent_yields_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No section → toast + github mention on, no command. The push channels
    default ON: a needs-human gate nobody is told about is August's failure
    mode, so silence has to be opted into."""
    _write_config(tmp_path, monkeypatch, "")
    cfg = load_config()
    assert cfg.notifications.desktop_toast is True
    assert cfg.notifications.github_mention is True
    assert cfg.notifications.on_needs_human is None


def test_notifications_full_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [notifications]
            desktop_toast = false
            github_mention = false
            on_needs_human = "  curl -d @- https://ntfy.sh/loom  "
            """
        ),
    )
    cfg = load_config()
    assert cfg.notifications.desktop_toast is False
    assert cfg.notifications.github_mention is False
    assert cfg.notifications.on_needs_human == "curl -d @- https://ntfy.sh/loom"


def test_notifications_rejects_unknown_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path,
        monkeypatch,
        dedent(
            """
            [notifications]
            discord_webhook = "https://discord.example/hook"
            """
        ),
    )
    with pytest.raises(ConfigError, match=r"unknown key\(s\) \['discord_webhook'\]"):
        load_config()


@pytest.mark.parametrize(
    "body",
    [
        '[notifications]\ndesktop_toast = "yes"\n',
        "[notifications]\ngithub_mention = 1\n",
        '[notifications]\non_needs_human = ""\n',
        "[notifications]\non_needs_human = 42\n",
    ],
)
def test_notifications_rejects_ill_typed_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    _write_config(tmp_path, monkeypatch, body)
    with pytest.raises(ConfigError, match="notifications"):
        load_config()


# ── serial admission dials (PRD pr-reconciliation S6) ────────────────────


def test_admission_dials_default_to_one_and_three(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, "")
    cfg = load_config()
    assert cfg.orchestrator.max_open_delivered_prs == 1
    assert cfg.orchestrator.max_open_delivered_prs_total == 3


def test_admission_dials_parse_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        _MINIMAL_ORCHESTRATOR_TOML.replace(
            'lithos_url = "http://localhost:8765"',
            'lithos_url = "http://localhost:8765"\n'
            "max_open_delivered_prs = 0\n"
            "max_open_delivered_prs_total = 6\n",
        )
    )
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    cfg = load_config()
    assert cfg.orchestrator.max_open_delivered_prs == 0
    assert cfg.orchestrator.max_open_delivered_prs_total == 6


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ("max_open_delivered_prs = -1\n", "max_open_delivered_prs must be"),
        ("max_open_delivered_prs = true\n", "max_open_delivered_prs must be"),
        ("max_open_delivered_prs_total = 2.5\n", "max_open_delivered_prs_total"),
        (
            "max_open_delivered_prs = 4\nmax_open_delivered_prs_total = 2\n",
            "max_open_delivered_prs_total must be 0 or >= max_open_delivered_prs",
        ),
    ],
)
def test_admission_dials_reject_bad_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, fragment: str
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        _MINIMAL_ORCHESTRATOR_TOML.replace(
            'lithos_url = "http://localhost:8765"',
            'lithos_url = "http://localhost:8765"\n' + body,
        )
    )
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    with pytest.raises(ConfigError, match=fragment):
        load_config()


def test_shutdown_grace_defaults_to_thirty_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #407 slice 2a: a stopped watcher tears the killed run's containers down
    # and refunds its round before exiting — the old 5 s SIGKILL fuse cut
    # that off on any loaded docker host
    _write_config(tmp_path, monkeypatch, "")
    assert load_config().orchestrator.shutdown_grace_seconds == 30.0


def test_shutdown_grace_parses_an_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        _MINIMAL_ORCHESTRATOR_TOML.replace(
            'lithos_url = "http://localhost:8765"',
            'lithos_url = "http://localhost:8765"\nshutdown_grace_seconds = 12\n',
        )
    )
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    assert load_config().orchestrator.shutdown_grace_seconds == 12.0


@pytest.mark.parametrize(
    "body",
    [
        "shutdown_grace_seconds = -1\n",
        'shutdown_grace_seconds = "x"\n',
        # Dave's review of PR #415: TOML spells both; nan makes wait_for time
        # out at once (straight to SIGKILL, stranding the refund), inf disables
        # the SIGKILL fallback for a child that never exits
        "shutdown_grace_seconds = nan\n",
        "shutdown_grace_seconds = inf\n",
    ],
)
def test_shutdown_grace_rejects_bad_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        _MINIMAL_ORCHESTRATOR_TOML.replace(
            'lithos_url = "http://localhost:8765"',
            'lithos_url = "http://localhost:8765"\n' + body,
        )
    )
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))
    with pytest.raises(ConfigError, match="shutdown_grace_seconds"):
        load_config()
