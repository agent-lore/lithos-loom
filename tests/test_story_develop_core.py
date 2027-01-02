"""Orchestration tests for ``develop()`` (T3: implement → review → fix loop).

Real git/worktree against a temp repo; the containers + turns are monkeypatched
so no Docker or agent is needed. A single fake ``run_turn`` plays both roles and
all rounds, branching on the container name and parsing the round number out of
the prompt, and writing the appropriate handoff files. Reviewer behaviour per
round is scripted via the ``reviews`` list.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from lithos_loom.plugins.story_develop import check_runner as check_runner_mod
from lithos_loom.plugins.story_develop import containers, engines, handoff, run_owner
from lithos_loom.plugins.story_develop import develop as develop_mod
from lithos_loom.plugins.story_develop import test_gate as test_gate_mod
from lithos_loom.plugins.story_develop import turns as turns_mod
from lithos_loom.plugins.story_develop.config import DevelopConfig, ReviewerSpec
from lithos_loom.plugins.story_develop.test_gate import GateResult
from lithos_loom.plugins.story_develop.turns import TurnResult
from lithos_loom.runner import git

# A passing review carries its acceptance-criteria evidence map (R5a).
_CRITERIA = (
    "## Criteria\n- id: AC-1\n  criterion: add a greeting file\n"
    "  evidence: greeting.txt\n  test: tests/test_greeting.py::test_exists\n"
    "  verdict: met\n"
)
_LGTM = "## Status: LGTM\n## Summary\nLooks correct and complete.\n" + _CRITERIA
# NEW findings carry a BLANK id — the orchestrator's ledger assigns f-001 etc.
_FINDINGS_MAJOR = (
    "## Status: FINDINGS\n## Summary\nOne issue.\n## Findings\n"
    "- finding_id:\n  severity: major\n  status: open\n"
    '  files: ["greeting.txt:1"]\n  rationale: needs work\n  coder_response:\n'
)
# Below the default threshold, so it passes — and a passing review maps its criteria.
_FINDINGS_MINOR = (
    _FINDINGS_MAJOR.replace("severity: major", "severity: minor") + _CRITERIA
)
# A re-review that keeps the (ledger-assigned) first finding open by id.
_FINDINGS_KEEP_F001 = (
    "## Status: FINDINGS\n## Summary\nStill not addressed.\n## Findings\n"
    "- finding_id: f-001\n  severity: major\n  status: open\n"
    '  files: ["greeting.txt:1"]\n  rationale: still needs work\n'
)
_GARBAGE = "this is not a valid handoff at all\n"


def _worktree_from_run_cmd(run_cmd) -> Path:
    # the worktree mount is "<src>:/workspace" (coder) or "<src>:/workspace:ro"
    # (reviewer); the handoff mount "<src>:/workspace/.handoff" must not match.
    for i, arg in enumerate(run_cmd):
        if arg == "-v":
            parts = run_cmd[i + 1].split(":")
            if len(parts) >= 2 and parts[1] == "/workspace":
                return Path(parts[0])
    raise AssertionError("no /workspace mount in run cmd")


def _round_from(prompt: str, kind: str) -> int:
    m = re.search(rf"round_(\d+)_{kind}", prompt)
    assert m is not None, f"no {kind} round marker in prompt:\n{prompt}"
    return int(m.group(1))


# codex mints a fresh thread_id on turn 1 (even a turn that then usage-limits);
# the orchestrator must rebind to it and resume the SAME session by THAT handle,
# not the stale pre-mint uuid.
_MINTED_CODEX_THREAD = "0199a213-81c0-7800-8aa1-minted0thread"


def _write_survived_transcript(engine, coder_config_dir: Path, key: str) -> None:
    """Simulate a session transcript surviving an interruption, in *engine*'s layout.

    Keyed by *key* — the handle the orchestrator will actually resume by (the
    minted thread_id for codex, the echoed uuid for claude).
    """
    if engine.mints_session_handle:  # codex: sessions/YYYY/MM/DD/rollout-…-<id>.jsonl
        day = coder_config_dir / "sessions" / "2026" / "07" / "06"
        day.mkdir(parents=True, exist_ok=True)
        (day / f"rollout-2026-07-06T00-00-00-{key}.jsonl").write_text("{}\n")
    else:  # claude: projects/<cwd-hash>/<uuid>.jsonl
        pdir = coder_config_dir / "projects" / "-workspace"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / f"{key}.jsonl").write_text("{}\n")


def _install_fakes(
    monkeypatch: pytest.MonkeyPatch,
    config: DevelopConfig,
    *,
    coder_ok: bool = True,
    write_source: bool = True,
    write_coder_handoff: bool = True,
    reviews: list[dict] | dict[str, list[dict]] | None = None,
    source_rounds: set[int] | None = None,
    gates: list[bool | str] | None = None,
    coder_results: list[str] | None = None,
    coder_transcript_on_limit: bool = False,
    coder_handoffs: dict[int, str] | None = None,
    skip_coder_handoff_until_nudge: bool = False,
    nudge_fails: bool = False,
) -> dict:
    """Install fake container + turn + gate machinery.

    ``reviews`` scripts the reviewer per round (0-based; the last entry repeats
    for any further rounds). Each entry: ``{text, ok, retry_text, retry_ok}``.
    ``text`` is what the first review turn writes (None = write nothing);
    ``retry_text`` is what the malformed-handoff re-prompt writes.
    ``source_rounds`` limits which rounds the coder writes source in (None =
    every round). ``gates`` scripts the gate result per gate run (last repeats;
    ``True``/``False`` = green/red, ``"error"`` = simulated infra failure); the
    gate only actually runs when the config carries a ``test_command``.

    T5 limit scripting: ``coder_results`` is consumed per coder call (last
    repeats; ``"ok"`` or ``"limit"``); a review entry's ``limit_first: N``
    makes that round's first N reviewer calls fail usage-limited.
    ``coder_transcript_on_limit`` simulates the partial session transcript
    surviving the interruption (drives the resume-vs-fresh retry choice).
    ``_sleep`` is captured into ``state["sleeps"]`` — tests never sleep.
    """
    reviews = reviews if reviews is not None else [{"text": _LGTM}]
    state: dict = {
        "stopped": [],
        "starts": 0,
        "coder_calls": [],
        "coder_prompts": [],
        "review_calls": [],
        "review_prompts": [],
        "review_attempts": {},
        "gate_calls": [],
        "sleeps": [],
        "tools": [],
        "models": [],
        "efforts": [],
        "start_cmds": [],
    }

    def fake_start(run_cmd) -> str:
        state["worktree"] = _worktree_from_run_cmd(run_cmd)
        state["start_cmds"].append(list(run_cmd))
        state["starts"] += 1
        return "cid"

    def _limit_turn(session_id: str = "") -> TurnResult:
        # *session_id* is the handle the turn hands back — "" for claude (a limited
        # turn yields no usable handle), the minted thread_id for codex.
        return TurnResult(
            exit_code=1,
            succeeded=False,
            completed=False,
            session_id=session_id,
            result_text="Claude AI usage limit reached|1750000000",
            cost_usd=0.001,
            raw={"is_error": True},
            stderr="",
        )

    def _entry(rnd: int, rev_name: str) -> dict:
        # `reviews` is a list (shared by all reviewers — the single-reviewer
        # style) or a dict keyed by reviewer name (multi-reviewer scripting).
        seq = reviews[rev_name] if isinstance(reviews, dict) else reviews
        return seq[min(rnd - 1, len(seq) - 1)]

    def fake_run_turn(
        *,
        container,
        prompt,
        engine,
        session_id,
        resume=False,
        timeout,
        model=None,
        effort=None,
    ):
        wt = state["worktree"]
        state["tools"].append(engine.name)
        state["models"].append((container, model))
        state["efforts"].append((container, effort))
        if "-coder" in container:
            # a continuation retry has no round marker; reuse the last round
            if "coder_done" in prompt:
                rnd = _round_from(prompt, "coder_done")
                state["last_coder_round"] = rnd
            else:
                rnd = state.get("last_coder_round", 1)
            state["coder_calls"].append((rnd, resume))
            state["coder_prompts"].append(prompt)
            if coder_results is not None:
                idx = len(state["coder_calls"]) - 1
                action = coder_results[min(idx, len(coder_results) - 1)]
                if action == "auth":
                    return _auth_failed_turn(session_id)
                if action == "limit":
                    # codex mints a fresh thread_id on the limited turn; claude
                    # echoes the supplied uuid. The retry resumes by THAT handle,
                    # so the surviving transcript is written keyed by it.
                    resume_key = (
                        _MINTED_CODEX_THREAD if engine.mints_session_handle else ""
                    )
                    if coder_transcript_on_limit:
                        _write_survived_transcript(
                            engine, config.coder_config_dir, resume_key or session_id
                        )
                    return _limit_turn(resume_key)
            if write_source and (source_rounds is None or rnd in source_rounds):
                (wt / "greeting.txt").write_text(f"hello round {rnd}\n")
            # #114 salvage: when scripted, the initial coder turn leaves work but
            # no handoff; only the orchestrator's nudge turn writes it.
            is_nudge = "never wrote your handoff" in prompt
            if skip_coder_handoff_until_nudge:
                write_handoff_now = is_nudge
            else:
                write_handoff_now = write_coder_handoff
            if write_handoff_now:
                default = f"## Status: LGTM\n## Summary\nRound {rnd}: did the work.\n"
                text = (coder_handoffs or {}).get(rnd, default)
                (config.handoff_dir / handoff.coder_handoff_name(rnd)).write_text(text)
            # #114: a nudge can write the handoff yet still exit failed — that is
            # NOT a clean recovery, so the round must still fail.
            turn_ok = coder_ok and not (is_nudge and nudge_fails)
            return TurnResult(
                exit_code=0 if turn_ok else 1,
                succeeded=turn_ok,
                completed=turn_ok,
                session_id=session_id,
                result_text="",
                cost_usd=0.01,
                raw={"is_error": not turn_ok},
                stderr="",
            )
        # reviewer turn — derive WHICH reviewer from the container name
        rev_name = container.split("-review-", 1)[1]
        if "review" in prompt and re.search(r"round_\d+_review", prompt):
            rnd = _round_from(prompt, "review")
            state[f"last_review_round_{rev_name}"] = rnd
        else:  # continuation retry carries no filename marker
            rnd = state.get(f"last_review_round_{rev_name}", 1)
        is_correction = "was not valid" in prompt
        state["review_calls"].append((rnd, resume, is_correction))
        state["review_prompts"].append(prompt)
        entry = _entry(rnd, rev_name)
        attempts = state["review_attempts"].get((rnd, rev_name), 0)
        state["review_attempts"][(rnd, rev_name)] = attempts + 1
        if attempts < entry.get("limit_first", 0):
            return _limit_turn()
        review_path = config.handoff_dir / handoff.reviewer_handoff_name(rnd, rev_name)
        if is_correction:
            text, ok = entry.get("retry_text"), entry.get("retry_ok", True)
        else:
            text, ok = entry.get("text"), entry.get("ok", True)
        if text is not None:
            review_path.write_text(text)
        return TurnResult(
            exit_code=0 if ok else 1,
            succeeded=ok,
            completed=ok,
            session_id=session_id,
            result_text="",
            cost_usd=0.02,
            raw={"is_error": not ok},
            stderr="",
        )

    def fake_gate_container(gate_cmd, *, name, command, timeout):
        seq = gates if gates is not None else [True]
        val = seq[min(len(state["gate_calls"]), len(seq) - 1)]
        state["gate_calls"].append(name)
        if isinstance(val, str):  # "error" -> simulated infra failure
            raise RuntimeError("simulated gate infra failure")
        ok = val
        return GateResult(
            command=command,
            exit_code=0 if ok else 1,
            passed=ok,
            output_tail="2 failed, 10 passed" if not ok else "12 passed",
        )

    monkeypatch.setattr(containers, "start_container", fake_start)
    monkeypatch.setattr(
        containers, "stop_container", lambda name: state["stopped"].append(name)
    )
    monkeypatch.setattr(turns_mod, "run_turn", fake_run_turn)
    monkeypatch.setattr(test_gate_mod, "run_gate_container", fake_gate_container)
    monkeypatch.setattr(time, "sleep", lambda s: state["sleeps"].append(s))
    return state


@pytest.fixture
def config(tmp_git_repo: Path, tmp_path: Path) -> DevelopConfig:
    cfg_dir = tmp_path / "fake-claude"
    cfg_dir.mkdir()
    return DevelopConfig(
        repo=tmp_git_repo,
        description="Add a greeting file",
        work_dir=tmp_path / "work",
        claude_config_dir=cfg_dir,
    )


def _auth_failed_turn(session_id: str) -> TurnResult:
    # The 2026-09-12 lens#82 shape: the container's OAuth refresh failed.
    return TurnResult(
        exit_code=1,
        succeeded=False,
        completed=False,
        session_id=session_id,
        result_text=(
            "Failed to authenticate: OAuth session expired and could not be refreshed"
        ),
        cost_usd=0.0,
        raw={"is_error": True, "terminal_reason": "api_error"},
        stderr="",
    )


def _commit_count_since_base(result) -> int:
    out = subprocess.run(
        ["git", "rev-list", "--count", f"{result.base_sha}..HEAD"],
        cwd=result.worktree,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return int(out or 0)


def test_build_run_cmd_mounts_git_common_dir(config: DevelopConfig) -> None:
    """#109: every agent container gets the linked worktree's shared .git (RO).

    End-to-end lock-in over the real-worktree wiring: guards against the
    ``git_common_dir=`` kwarg silently dropping out of ``build_run_cmd``.
    """
    from lithos_loom.plugins.story_develop.agent_session import build_run_cmd
    from lithos_loom.runner import worktree

    config.worktree_parent.mkdir(parents=True, exist_ok=True)
    wt = worktree.create(
        config.repo, config.base_branch, "t", parent=config.worktree_parent
    )
    _name, cmd = build_run_cmd(
        config,
        agent="coder",
        engine=engines.get_engine("claude"),
        config_dir=config.coder_config_dir,
        wt=wt,
        read_only=False,
    )
    common = worktree.git_common_dir(wt)
    assert f"{common}:{common}:ro" in cmd


# --- happy paths ------------------------------------------------------------


def test_run_dir_names_its_owner_before_the_worktree_is_built(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """The owner stamp must land BEFORE the worktree.

    ``worktree.create`` starts with an unbounded fetch + checkout, and the run
    has no agent container at all until it returns — so for that whole phase
    the marker is the ONLY thing telling the operator's `develop prune` that
    the run dir belongs to a live process rather than to a corpse.
    """
    seen: dict[str, bool] = {}
    real_create = develop_mod.worktree.create

    def spy(repo, base_branch, description, *, parent):
        seen["stamped"] = run_owner.owner_recorded(config.run_dir)
        return real_create(repo, base_branch, description, parent=parent)

    monkeypatch.setattr(develop_mod.worktree, "create", spy)
    _install_fakes(monkeypatch, config, reviews=[{"text": _LGTM}])

    result = develop_mod.develop(config)

    assert result.status == "approved"
    assert seen["stamped"] is True
    identity = run_owner.read_owner(config.run_dir)
    assert identity is not None and identity.pid == os.getpid()


def test_a_start_sha_cuts_the_coder_at_exactly_that_commit(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """604fb936: the brief review checked ONE commit; the coder must start
    there, never at a base tip that moved after the review fetched it."""
    import dataclasses
    import subprocess

    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=config.repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    config = dataclasses.replace(config, start_sha=sha)
    seen: dict[str, str] = {}
    real = develop_mod.worktree.create_on_branch

    def spy(repo, start_point, name, *, parent=None):
        seen["start"] = start_point
        return real(repo, start_point, name, parent=parent)

    def moving_base(*args, **kwargs):
        raise AssertionError("cut at the base tip instead of the reviewed commit")

    monkeypatch.setattr(develop_mod.worktree, "create_on_branch", spy)
    monkeypatch.setattr(develop_mod.worktree, "create", moving_base)
    _install_fakes(monkeypatch, config, reviews=[{"text": _LGTM}])

    result = develop_mod.develop(config)

    assert result.status == "approved"
    assert seen["start"] == sha


def test_approved_in_round_one_on_lgtm(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    state = _install_fakes(monkeypatch, config, reviews=[{"text": _LGTM}])
    result = develop_mod.develop(config)

    assert result.status == "approved"
    assert result.approved is True and result.succeeded is True
    assert result.rounds == 1
    assert len(result.commits) == 1
    assert result.review is not None and result.review.status == "LGTM"
    # both containers torn down
    assert any("-coder" in n for n in state["stopped"])
    assert any("-review-" in n for n in state["stopped"])
    # only one round of each agent; both started fresh (no resume)
    assert state["coder_calls"] == [(1, False)]
    assert state["review_calls"] == [(1, False, False)]
    # committed file present
    assert (
        subprocess.run(
            ["git", "show", "HEAD:greeting.txt"],
            cwd=result.worktree,
            capture_output=True,
            text=True,
        ).stdout
        == "hello round 1\n"
    )


def test_daemon_path_measures_ranges_from_the_live_base_ref(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """S5c: develop() carries a RangeBase — the recorded start sha PLUS the live
    base ref — and resolves the fork point at use, so a base merge mid-run moves
    the range instead of leaking the base's commits into the review."""
    from lithos_loom.runner import git

    _install_fakes(monkeypatch, config, reviews=[{"text": _LGTM}])
    start = git.base_sha(config.repo)
    seen: list[git.RangeBase] = []
    real_fork_point = git.fork_point

    def spy(wt: Path, base: git.RangeBase) -> str:
        seen.append(base)
        return real_fork_point(wt, base)

    monkeypatch.setattr(git, "fork_point", spy)
    result = develop_mod.develop(config)

    assert result.status == "approved"
    assert result.base_sha == start
    assert seen, "no range was resolved through fork_point"
    # the fixture repo has no origin, so the local base branch is the live ref
    assert {b for b in seen} == {git.RangeBase(start_sha=start, ref="main")}
    # the panel (round 1) and the final commit count both went through it
    assert len(seen) >= 2


def test_model_and_effort_threaded_to_agents(
    monkeypatch: pytest.MonkeyPatch, tmp_git_repo: Path, tmp_path: Path
) -> None:
    """#93: each agent's model + reasoning effort reach its run_turn calls."""
    cfg_dir = tmp_path / "fake-claude"
    cfg_dir.mkdir()
    cfg = DevelopConfig(
        repo=tmp_git_repo,
        description="Add a greeting file",
        work_dir=tmp_path / "work",
        claude_config_dir=cfg_dir,
        coder_model="opus",
        coder_effort="xhigh",
        reviewers=(ReviewerSpec(name="code-quality", model="sonnet", effort="high"),),
    )
    state = _install_fakes(monkeypatch, cfg, reviews=[{"text": _LGTM}])
    result = develop_mod.develop(cfg)
    assert result.status == "approved"

    # model + effort threaded per agent through run_turn (per-turn exec flags)
    assert {m for c, m in state["models"] if "-coder" in c} == {"opus"}
    assert {e for c, e in state["efforts"] if "-coder" in c} == {"xhigh"}
    assert {m for c, m in state["models"] if "-review-" in c} == {"sonnet"}
    assert {e for c, e in state["efforts"] if "-review-" in c} == {"high"}


def test_below_threshold_findings_pass_immediately(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    _install_fakes(monkeypatch, config, reviews=[{"text": _FINDINGS_MINOR}])
    result = develop_mod.develop(config)
    assert result.status == "approved"  # minor < major threshold
    assert result.rounds == 1
    assert result.review is not None and result.review.max_severity == "minor"
    assert result.review.passed is True


def test_findings_then_fix_then_approved(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    state = _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _LGTM}],
    )
    result = develop_mod.develop(config)

    assert result.status == "approved"
    assert result.rounds == 2
    assert len(result.commits) == 2  # a commit per round (distinct content)
    # round 2 resumed BOTH sessions — the headline session-persistence proof
    assert state["coder_calls"] == [(1, False), (2, True)]
    assert state["review_calls"] == [(1, False, False), (2, True, False)]
    assert result.review is not None and result.review.status == "LGTM"


# --- bounded termination ----------------------------------------------------


def test_max_rounds_stops_unapproved(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    cfg = DevelopConfig(
        repo=config.repo,
        description=config.description,
        work_dir=config.work_dir,
        claude_config_dir=config.claude_config_dir,
        max_rounds=2,
    )
    _install_fakes(
        monkeypatch,
        cfg,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _FINDINGS_KEEP_F001}],
    )
    result = develop_mod.develop(cfg)

    assert result.status == "max_rounds"
    assert result.succeeded is False
    assert result.rounds == 2
    assert len(result.commits) == 2
    assert result.review is not None and result.review.status == "FINDINGS"
    assert result.review.passed is False
    assert "max_rounds" in result.message


def test_final_round_parity_failure_named_in_result(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # #273 review: reviewers LGTM but the candidate-stage repo-parity check goes red
    # on the only round. Parity is raw-exit (no ledger finding) and not the test
    # gate, so without DevelopResult.blocking_checks the failure would vanish from
    # the outcome ("max_rounds; last reviews pass"). Assert it is named.
    cfg = DevelopConfig(
        repo=config.repo,
        description=config.description,
        work_dir=config.work_dir,
        claude_config_dir=config.claude_config_dir,
        parity_command="make check",
        max_rounds=1,
    )
    _install_fakes(monkeypatch, cfg, reviews=[{"text": _LGTM}])

    def name_aware_gate(gate_cmd, *, name, command, timeout) -> GateResult:
        # Everything green except the parity command — isolate parity as the sole
        # blocker. `name` is the container name; key on the command instead.
        red = command == "make check"
        return GateResult(
            command=command,
            exit_code=1 if red else 0,
            passed=not red,
            output_tail="make: *** [check] Error 1" if red else "ok",
        )

    monkeypatch.setattr(test_gate_mod, "run_gate_container", name_aware_gate)

    result = develop_mod.develop(cfg)

    assert result.status == "max_rounds"
    assert result.succeeded is False
    # The blocking parity check is named in the structured field + the run message.
    assert [c.name for c in result.blocking_checks] == ["repo-parity"]
    assert result.blocking_checks[0].verdict == "RED"
    assert "repo-parity" in result.message
    assert "make check" in result.message


def test_state_json_records_every_check_that_held_approval(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """The durable record must name every check the FLOOR blocked on, not only
    the raw-exit ones `DevelopResult.blocking_checks` carries (#273).

    A required `typecheck` (pyright) is neither the legacy `test` gate nor a
    raw-exit override, so a record built from those two says "test GREEN,
    nothing blocked" for a run that stopped precisely because typecheck was
    red — and that record is what `develop converge-push` reports to the
    operator deciding whether to push an unapproved run's rounds.
    """
    from dataclasses import replace

    from lithos_loom.plugins.story_develop.check_set import (
        Check,
        CheckResult,
        CheckSetResult,
    )

    typecheck = Check("typecheck", "pyright", "required", "fast")
    test = Check("test", "fake-tests", "required", "fast")
    monkeypatch.setattr(
        check_runner_mod, "build_check_set", lambda cfg, wt: (typecheck, test)
    )

    def fake_run_check_set(cfg, wt, sha, round_no, checks, gate_ledger=None):
        return CheckSetResult(
            tuple(
                CheckResult(
                    c,
                    "ran",
                    GateResult(
                        command=c.command,
                        exit_code=1 if c.name == "typecheck" else 0,
                        passed=c.name != "typecheck",
                        output_tail="error: x is not str"
                        if c.name == "typecheck"
                        else "ok",
                    ),
                )
                for c in checks
            )
        )

    monkeypatch.setattr(check_runner_mod, "run_check_set", fake_run_check_set)
    cfg = replace(config, max_rounds=1)
    _install_fakes(monkeypatch, cfg, reviews=[{"text": _LGTM}], source_rounds={1})

    result = develop_mod.develop(cfg)

    assert result.status == "max_rounds"  # reviewers passed; the floor did not
    # the raw-exit view is unchanged: pyright is not a raw-exit check
    assert result.blocking_checks == ()
    data = json.loads((cfg.run_dir / "state.json").read_text())
    assert data["test_gate"] == {"verdict": "GREEN", "command": "fake-tests"}
    assert [c["name"] for c in data["blocking_checks"]] == ["typecheck"]
    assert data["blocking_checks"][0]["verdict"] == "RED"
    assert data["blocking_checks"][0]["command"] == "pyright"


def test_state_json_failure_reason_none_for_max_rounds(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # #188/#192 review: a max_rounds run DID run rounds, so the offline `attach`
    # summary must NOT show the "no rounds ran" sentinel. max_rounds describes
    # itself, so state.json records no failure_reason for it (only the genuine
    # failure statuses carry one).
    cfg = DevelopConfig(
        repo=config.repo,
        description=config.description,
        work_dir=config.work_dir,
        claude_config_dir=config.claude_config_dir,
        max_rounds=2,
    )
    _install_fakes(
        monkeypatch,
        cfg,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _FINDINGS_KEEP_F001}],
    )
    result = develop_mod.develop(cfg)
    assert result.status == "max_rounds" and result.rounds == 2  # rounds ran
    data = json.loads((cfg.run_dir / "state.json").read_text())
    assert data["failure_reason"] is None  # not the stale "no rounds ran"


# --- malformed / failed review handling -------------------------------------


def test_malformed_review_is_reprompted_and_recovers(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    state = _install_fakes(
        monkeypatch, config, reviews=[{"text": _GARBAGE, "retry_text": _LGTM}]
    )
    result = develop_mod.develop(config)
    assert result.status == "approved"  # the re-prompt fixed it
    # the correction was a resumed turn on the same reviewer session
    assert state["review_calls"] == [(1, False, False), (1, True, True)]


def test_review_invalid_when_never_well_formed(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    _install_fakes(
        monkeypatch, config, reviews=[{"text": _GARBAGE, "retry_text": _GARBAGE}]
    )
    result = develop_mod.develop(config)
    assert result.status == "failed"
    assert result.review is not None and result.review.status == "invalid"
    assert result.review.passed is False


def test_failed_turn_with_valid_handoff_is_salvaged(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # #298 artifact-first salvage: a reviewer turn that dies on infra (non-
    # usage-limit) AFTER writing a valid handoff no longer discards the round —
    # the artifact is authoritative, and no correction retry burns a turn.
    state = _install_fakes(monkeypatch, config, reviews=[{"text": _LGTM, "ok": False}])
    result = develop_mod.develop(config)
    assert result.status == "approved"
    assert result.review is not None and result.review.status == "LGTM"
    assert state["review_calls"] == [(1, False, False)]  # no extra turn


def test_failed_retry_turn_with_valid_rewrite_is_salvaged(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # #298: the correction retry rewrote a valid handoff and THEN died — the
    # rewritten artifact is re-read rather than discarded with the retry.
    _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _GARBAGE, "retry_text": _LGTM, "retry_ok": False}],
    )
    result = develop_mod.develop(config)
    assert result.status == "approved"
    assert result.review is not None and result.review.status == "LGTM"


def test_a_dead_container_is_never_salvaged_into_the_next_phase(tmp_path: Path) -> None:
    # #412 (opus round 1 Medium): moving a dead container into the `retry`
    # class made it salvage-eligible — but a container that is gone cannot
    # be re-entered by the next coder turn, so salvaging the handoff and
    # continuing buys a full panel + gate before the same escalation.
    # Exit 137 with the container alive (the agent OOM-killed) still is.
    from lithos_loom.plugins.story_develop import coder_salvage

    done = tmp_path / "round_01_coder_done.md"
    done.write_text("## Status: DONE\n\nwrote the fix")
    dead = engines.TurnResult(
        exit_code=255,
        succeeded=False,
        completed=False,
        session_id="",
        result_text="",
        cost_usd=0.0,
        raw=None,
        stderr="",
        container_running=False,
    )
    assert coder_salvage.written_by_dying_attempt(dead, done, None) is False
    killed = dataclasses.replace(dead, exit_code=137, container_running=True)
    assert coder_salvage.written_by_dying_attempt(killed, done, None) is True


# --- coder failure modes (no review, no commit) -----------------------------


def test_failed_when_coder_turn_fails(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    state = _install_fakes(monkeypatch, config, coder_ok=False)
    result = develop_mod.develop(config)
    assert result.status == "failed"
    assert result.review is None  # never got to review
    assert state["review_calls"] == []
    assert result.commits == []
    assert _commit_count_since_base(result) == 0


def test_failed_when_coder_makes_no_commit(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    _install_fakes(monkeypatch, config, write_source=False)
    result = develop_mod.develop(config)
    assert result.status == "failed"
    assert result.review is None
    assert _commit_count_since_base(result) == 0


# --- coder handoff salvage (#114) -------------------------------------------


def test_coder_reprompted_to_write_handoff_recovers(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """#114: a clean coder turn that left work but no handoff is nudged once;
    the nudge writes the handoff and the round proceeds to review + approval."""
    state = _install_fakes(
        monkeypatch,
        config,
        write_source=True,
        skip_coder_handoff_until_nudge=True,
        reviews=[{"text": _LGTM}],
    )
    result = develop_mod.develop(config)

    assert result.status == "approved"
    assert result.rounds == 1
    # initial coder turn + the resume nudge, both for round 1
    assert state["coder_calls"] == [(1, False), (1, True)]
    assert "never wrote your handoff" in state["coder_prompts"][1]
    # the salvaged work was committed and the reviewer ran
    assert _commit_count_since_base(result) == 1
    assert state["review_calls"]


def test_coder_no_handoff_and_no_changes_fails_without_reprompt(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """#114: with no uncommitted work there is nothing to salvage, so the coder
    is NOT re-prompted — the round fails on the first (only) turn."""
    state = _install_fakes(
        monkeypatch,
        config,
        write_source=False,
        write_coder_handoff=False,
    )
    result = develop_mod.develop(config)

    assert result.status == "failed"
    assert "no coder handoff file" in result.message
    assert state["coder_calls"] == [(1, False)]  # no wasted nudge turn
    assert state["review_calls"] == []


def test_coder_reprompt_still_no_handoff_fails(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """#114: the salvage nudge is one-shot — if the coder still writes no
    handoff after the nudge, the round fails as before (after exactly one
    re-prompt)."""
    state = _install_fakes(
        monkeypatch,
        config,
        write_source=True,
        write_coder_handoff=False,  # never writes, even on the nudge
    )
    result = develop_mod.develop(config)

    assert result.status == "failed"
    assert "no coder handoff file" in result.message
    assert state["coder_calls"] == [(1, False), (1, True)]  # nudged exactly once
    assert state["review_calls"] == []


def test_coder_nudge_writes_handoff_but_fails_does_not_recover(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """#114: recovery is judged on the NUDGE's own outcome. A nudge that writes
    the handoff but then exits failed is not a clean recovery — the round fails
    (it does not proceed to commit/gate/review on a failed turn)."""
    state = _install_fakes(
        monkeypatch,
        config,
        write_source=True,
        skip_coder_handoff_until_nudge=True,  # the nudge writes the handoff...
        nudge_fails=True,  # ...but the nudge turn exits failed
    )
    result = develop_mod.develop(config)

    assert result.status == "failed"
    assert "coder turn failed" in result.message
    assert state["coder_calls"] == [(1, False), (1, True)]
    assert state["review_calls"] == []
    assert _commit_count_since_base(result) == 0


# --- artifacts --------------------------------------------------------------


def test_conversation_log_written_per_round(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _LGTM}],
    )
    result = develop_mod.develop(config)
    assert result.conversation_log is not None
    log = result.conversation_log.read_text()
    assert "## Round 1" in log and "## Round 2" in log
    # both the coder's and the reviewer's handoffs are inlined
    assert "Coder" in log and f"Reviewer [{config.reviewer}]" in log
    # handoff bodies are blockquoted so their own "## Status" headings don't
    # become siblings of the log's "## Round N" structure
    assert "> ## Status:" in log
    assert "\n## Status:" not in log


# --- per-round checkpoint + resume (5dbeb0c8 slice C) -----------------------


def test_every_round_boundary_is_checkpointed(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """The resumable point is the round boundary, terminal round included.

    Before this, ``state.json`` was written only at run END, so a run the host
    killed mid-loop said nothing about the rounds already committed on its
    branch and could only be re-developed from scratch.
    """
    from dataclasses import replace

    from lithos_loom.plugins.story_develop import checkpoint as checkpoint_mod
    from lithos_loom.plugins.story_develop import rounds as rounds_mod

    boundaries: list[int] = []
    real_record = checkpoint_mod.record_round_checkpoint

    def spy(run_dir, **kwargs):
        boundaries.append(kwargs["round_no"])
        real_record(run_dir, **kwargs)

    monkeypatch.setattr(rounds_mod.checkpoint, "record_round_checkpoint", spy)
    cfg = replace(config, max_rounds=2)
    _install_fakes(
        monkeypatch,
        cfg,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _FINDINGS_KEEP_F001}],
    )

    result = develop_mod.develop(cfg)

    assert result.status == "max_rounds"  # the terminal round is round 2
    assert boundaries == [1, 2]  # every boundary, the last one included
    cp = checkpoint_mod.round_checkpoint(cfg.run_dir)
    assert cp is not None
    assert cp.round == 2 and cp.branch == result.branch
    assert cp.base_sha == result.base_sha
    assert cp.head_sha == git.commit_sha(result.worktree)
    assert cp.commit == result.commits[-1]  # round 2's own commit
    assert cp.repo == str(cfg.repo) and cp.worktree == str(result.worktree)
    assert cp.cost_usd == pytest.approx(result.total_cost_usd, abs=0.0001)
    # nothing carried: this run IS the branch so far
    assert (cp.branch_rounds, cp.branch_cost_usd) == (2, cp.cost_usd)


def test_a_resumed_run_continues_the_branch_the_budget_and_the_findings(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """The whole point of slice C: the paid rounds are USED, not re-bought.

    Run 1 lands two rounds and stops; the resume enters on its head, so the new
    branch carries both commits, the coder is cold-started from the last review
    round's findings, and the remaining budget is what run 1 left of the
    branch's ceiling — not a fresh one.
    """
    from dataclasses import replace

    from lithos_loom.plugins.story_develop import checkpoint as checkpoint_mod
    from lithos_loom.plugins.story_develop.resume import prepare_resume

    first = replace(config, max_rounds=2, max_cost_usd=10.0)
    _install_fakes(
        monkeypatch,
        first,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _FINDINGS_KEEP_F001}],
    )
    dead = develop_mod.develop(first)
    assert dead.status == "max_rounds" and len(dead.commits) == 2

    # The re-dispatch: the SAME ceilings (they are the route's / project's), a
    # fresh run id, and the dead run's dir as the thing to continue.
    fresh = replace(config, max_rounds=5, max_cost_usd=10.0, run_id="resumed1")
    resumption, refused = prepare_resume(fresh, first.run_dir)
    assert refused == "" and resumption is not None
    # the REMAINDER, not a fresh budget
    assert resumption.config.max_rounds == 3
    assert resumption.config.max_cost_usd == pytest.approx(
        round(10.0 - dead.total_cost_usd, 4)
    )
    # a story-develop run continuing: the needs-decision escape stays live
    assert resumption.entry.decisions_enabled is True

    state = _install_fakes(monkeypatch, resumption.config, reviews=[{"text": _LGTM}])
    revived = develop_mod.develop(resumption.config, entry=resumption.entry)

    assert revived.status == "approved"
    # a NEW branch (the dead worktree still has the old one checked out) whose
    # history contains the dead run's commits
    assert revived.branch != dead.branch
    log = subprocess.run(
        ["git", "log", "--format=%H", "-n", "10"],
        cwd=revived.worktree,
        capture_output=True,
        text=True,
    ).stdout.split()
    assert dead.commits[-1] in log and dead.commits[0] in log
    # the coder was cold-started from the resume prompt: the brief names what it
    # is picking up, and the last review round's finding rides along
    prompt = " ".join(state["coder_prompts"][0].split())
    assert "being resumed" in prompt
    assert "ran 2 round(s)" in prompt and "3 round(s) left" in prompt
    assert "still needs work" in prompt  # round 2's finding, by its text
    # …and its own checkpoints record the BRANCH's rounds/spend, not just its own
    cp = checkpoint_mod.round_checkpoint(resumption.config.run_dir)
    assert cp is not None
    assert cp.round == 1 and cp.branch_rounds == 3
    assert cp.branch_cost_usd == pytest.approx(
        dead.total_cost_usd + revived.total_cost_usd, abs=0.0001
    )
    # provenance for the operator's surfaces
    from lithos_loom.plugins.story_develop.resume import record_resumed_from

    record_resumed_from(resumption.config.run_dir, resumption.plan)
    recorded = json.loads((resumption.config.run_dir / "state.json").read_text())
    assert recorded["resumed_from"]["run_id"] == first.run_id
    assert recorded["resumed_from"]["rounds"] == 2
    assert recorded["status"] == "approved"  # the loop's own verdict survives


def test_a_round_that_dies_before_committing_records_no_commit(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """correctness/f-003: the boundary's ``commit`` is THIS round's, or nothing.

    The common infra shape — round 1 lands, round 2's coder dies on an expired
    credential before ``commit_phase`` runs — used to leave round 1's sha in the
    round-scoped field, so the round-2 checkpoint published it as round 2's own
    commit.
    """
    from dataclasses import replace

    from lithos_loom.plugins.story_develop import checkpoint as checkpoint_mod

    cfg = replace(config, max_rounds=3)
    _install_fakes(
        monkeypatch,
        cfg,
        reviews=[{"text": _FINDINGS_MAJOR}],
        coder_results=["ok", "auth"],  # round 2's coder auth-dies, twice
    )

    result = develop_mod.develop(cfg)

    assert result.status == "infra_failed" and result.rounds == 2
    cp = checkpoint_mod.round_checkpoint(cfg.run_dir)
    assert cp is not None and cp.round == 2
    assert cp.commit == ""  # round 2 committed nothing…
    assert cp.head_sha == result.commits[-1]  # …and the head is still round 1's
    assert cp.next_round == 0  # the run stopped here; no round 3 began


def test_the_entered_round_is_published_by_the_round_that_enters_it(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """correctness/f-004 (round 2): the claim belongs to the round making it.

    Publishing ``next_round`` at the round-N boundary meant a SIGKILL in the
    window between that write and ``run_round(N+1)`` left a permanent "round N+1
    began" — a number nobody can correct, since the dead run writes nothing else.
    So round N's boundary lands as N, and round N+1 amends it as its own first
    act: the coder of round 2 observes the checkpoint already saying so, and the
    boundary observed before it does not.
    """
    from dataclasses import replace

    from lithos_loom.plugins.story_develop import checkpoint as checkpoint_mod
    from lithos_loom.plugins.story_develop import rounds as rounds_mod

    cfg = replace(config, max_rounds=2)
    seen: list[tuple[int, int, int]] = []  # (round, next_round, reviewed_round)

    def watch(ctx, round_no):  # the boundary, as the loop leaves round N
        real(ctx, round_no)
        cp = checkpoint_mod.round_checkpoint(cfg.run_dir)
        assert cp is not None
        seen.append((cp.round, cp.next_round, cp.reviewed_round))

    real = rounds_mod.record_boundary
    monkeypatch.setattr(rounds_mod, "record_boundary", watch)
    _install_fakes(
        monkeypatch,
        cfg,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _LGTM}],
    )
    entered: list[tuple[int, int]] = []
    real_turn = turns_mod.run_turn  # the fake just installed

    def watching_turn(**kw):
        if "-coder" in kw["container"]:
            cp = checkpoint_mod.round_checkpoint(cfg.run_dir)
            entered.append((cp.round, cp.next_round) if cp else (0, 0))
        return real_turn(**kw)

    monkeypatch.setattr(turns_mod, "run_turn", watching_turn)

    result = develop_mod.develop(cfg)

    assert result.status == "approved" and result.rounds == 2
    # at each boundary the loop had entered NO next round yet…
    assert seen == [(1, 0, 1), (2, 0, 2)]
    # …and round 2's coder ran with the round-1 boundary amended to name it
    assert entered == [(0, 0), (1, 2)]


def test_a_crashed_round_records_a_boundary_that_entered_no_next_round(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """correctness/f-004: exit L records the boundary but never a next round.

    ``develop attach`` / ``develop list`` render the checkpoint's round, and a
    crashed run writes nothing else ever — so a boundary that claimed "the loop
    entered round N+1" would pin that phantom round on every later poll.
    """
    from dataclasses import replace

    from lithos_loom.plugins.story_develop import checkpoint as checkpoint_mod

    cfg = replace(config, max_rounds=4)
    _install_fakes(monkeypatch, cfg, reviews=[{"text": _LGTM}])
    monkeypatch.setattr(
        develop_mod,
        "run_panel_round",
        lambda *a, **k: 1 / 0,  # noqa: ARG005
    )

    with pytest.raises(ZeroDivisionError):
        develop_mod.develop(cfg)

    cp = checkpoint_mod.round_checkpoint(cfg.run_dir)
    assert cp is not None and cp.round == 1
    assert cp.next_round == 0  # nothing followed — the process is gone
    assert cp.commit  # …but round 1's commit is on the branch, and named


# --- test gate (T4) ---------------------------------------------------------


def _gated_config(config: DevelopConfig, **overrides) -> DevelopConfig:
    from dataclasses import replace

    return replace(config, test_command="fake-tests", **overrides)


def test_gate_skipped_when_no_command_detected(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # fixture repo has no Makefile/pytest markers -> detection finds nothing
    state = _install_fakes(monkeypatch, config)
    result = develop_mod.develop(config)
    assert result.status == "approved"
    assert result.test_gate is None
    assert state["gate_calls"] == []


def test_gate_green_recorded_on_approval(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    cfg = _gated_config(config)
    state = _install_fakes(monkeypatch, cfg, gates=[True])
    result = develop_mod.develop(cfg)
    assert result.status == "approved"
    assert result.test_gate is not None and result.test_gate.passed
    assert result.test_gate.command == "fake-tests"
    assert "test gate GREEN" in result.message
    assert len(state["gate_calls"]) == 1
    # the gate output artifact is preserved per round
    assert (cfg.gate_dir / "round_01" / "output.txt").is_file()


def test_gate_red_blocking_loops_and_feeds_coder(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # #140: the default `standard` profile makes `test` required, so a RED test gate
    # blocks approval with no `block_on_red` knob (removed).
    cfg = _gated_config(config)
    state = _install_fakes(monkeypatch, cfg, gates=[False, True])
    result = develop_mod.develop(cfg)

    # round 1: review LGTM but gate RED -> blocked; round 2: gate GREEN -> approved
    assert result.status == "approved"
    assert result.rounds == 2
    assert len(state["gate_calls"]) == 2
    # the round-2 coder prompt carried the gate failure + its output tail
    r2_prompt = state["coder_prompts"][1]
    assert "Independent test gate (FAILED)" in r2_prompt
    assert "2 failed, 10 passed" in r2_prompt
    assert result.test_gate is not None and result.test_gate.passed


def test_gate_red_blocking_exhausts_rounds(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    cfg = _gated_config(config, max_rounds=2)
    _install_fakes(monkeypatch, cfg, gates=[False])
    result = develop_mod.develop(cfg)
    assert result.status == "max_rounds"
    assert result.succeeded is False
    assert "test gate RED" in result.message


def test_gate_not_rerun_without_new_commit(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # round 1 commits (gate runs); round 2 the coder only disputes (no commit,
    # no new tree) -> the gate must not re-run.
    cfg = _gated_config(config)
    state = _install_fakes(
        monkeypatch,
        cfg,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _LGTM}],
        source_rounds={1},
        gates=[True],
    )
    result = develop_mod.develop(cfg)
    assert result.status == "approved"
    assert result.rounds == 2
    assert len(state["gate_calls"]) == 1  # only the round-1 commit was gated


def test_gate_infra_error_clears_stale_red(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # Round 1: gate RED (required test floor) -> blocked despite LGTM review.
    # Round 2: NEW commit but the gate errors (infra) -> the stale round-1 RED
    # must NOT stand in for this commit; with no gate result the review's pass
    # approves the run (the gate is an independent check, not a dependency).
    cfg = _gated_config(config)
    state = _install_fakes(monkeypatch, cfg, gates=[False, "error"])
    result = develop_mod.develop(cfg)

    assert result.status == "approved"
    assert result.rounds == 2
    assert len(state["gate_calls"]) == 2  # round 2 did attempt its own gate
    assert result.test_gate is None  # no result for the approved commit
    assert "test gate" not in result.message  # no stale verdict reported


def test_gate_disabled_by_config(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from dataclasses import replace

    cfg = replace(config, test_command="fake-tests", test_gate=False)
    state = _install_fakes(monkeypatch, cfg, gates=[True])
    result = develop_mod.develop(cfg)
    assert result.test_gate is None
    assert state["gate_calls"] == []


def test_auto_format_pass_commits_separately_before_review(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """#134/ADR §4: after the coder's commit, the formatter runs in the sandbox and
    its change lands as a SEPARATE commit, so the gate + reviewers see the formatted
    tree. Here the fake formatter rewrites the coder's file; the run must end with two
    commits (coder + auto-format), the latter holding the reformatted content."""
    from lithos_loom.plugins.story_develop import autoformat as autoformat_mod

    monkeypatch.setattr(
        autoformat_mod, "resolve_formatters", lambda config, wt: ["ruff format"]
    )
    _install_fakes(monkeypatch, config, reviews=[{"text": _LGTM}])

    def fake_formatter(gate_cmd, *, name, command, timeout):
        # A real formatter rewrites the ISOLATED export (the /workspace mount), not the
        # live worktree; the host applies a successful run's result back.
        for i, arg in enumerate(gate_cmd):
            if arg == "-v":
                host, _, mount = gate_cmd[i + 1].rpartition(":")
                if mount == "/workspace":
                    (Path(host) / "greeting.txt").write_text("HELLO ROUND 1\n")
        return GateResult(command=command, exit_code=0, passed=True, output_tail="")

    monkeypatch.setattr(test_gate_mod, "run_gate_container", fake_formatter)

    result = develop_mod.develop(config)

    assert result.status == "approved"
    # Two commits on the branch: the coder's round commit, then the auto-format commit.
    assert _commit_count_since_base(result) == 2
    subj = subprocess.run(
        ["git", "log", "-1", "--format=%s"],
        cwd=result.worktree,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert "auto-format" in subj
    assert (Path(result.worktree) / "greeting.txt").read_text() == "HELLO ROUND 1\n"


def test_auto_format_pass_noop_leaves_single_commit(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """A markerless fixture repo resolves no formatters, so the pass never runs a
    container and the round keeps exactly the coder's single commit."""
    state = _install_fakes(monkeypatch, config, reviews=[{"text": _LGTM}])

    def _boom(*a, **k):
        raise AssertionError("no formatter should run for a markerless repo")

    monkeypatch.setattr(test_gate_mod, "run_gate_container", _boom)

    result = develop_mod.develop(config)

    assert result.status == "approved"
    assert _commit_count_since_base(result) == 1
    assert state["gate_calls"] == []


def test_candidate_checks_run_only_on_the_approval_candidate(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """#140/ADR §4: fast checks run every round for tight coder feedback; the
    expensive candidate-staged checks run only on the approval candidate (the
    round that would otherwise pass), not on every churning commit."""
    from lithos_loom.plugins.story_develop.check_set import (
        Check,
        CheckResult,
        CheckSetResult,
    )

    fast = Check("lint", "ruff check --x", "informational", "fast")
    candidate = Check("dep-audit", "pip-audit --x", "informational", "candidate")
    monkeypatch.setattr(
        check_runner_mod, "build_check_set", lambda config, wt: (fast, candidate)
    )
    calls: list[tuple[int, tuple[str, ...]]] = []

    def fake_run_check_set(config, wt, sha, round_no, checks, gate_ledger=None):
        calls.append((round_no, tuple(c.name for c in checks)))
        return CheckSetResult(
            tuple(
                CheckResult(
                    c,
                    "ran",
                    GateResult(
                        command=c.command, exit_code=0, passed=True, output_tail="ok"
                    ),
                )
                for c in checks
            )
        )

    monkeypatch.setattr(check_runner_mod, "run_check_set", fake_run_check_set)
    # Round 1 FINDINGS (not approved) then round 2 LGTM (approved): proves the
    # fast gate runs both rounds while the candidate gate fires only at approval.
    _install_fakes(
        monkeypatch, config, reviews=[{"text": _FINDINGS_MAJOR}, {"text": _LGTM}]
    )
    result = develop_mod.develop(config)
    assert result.status == "approved"
    assert result.rounds == 2
    fast_rounds = sorted(r for r, names in calls if names == ("lint",))
    candidate_calls = [(r, names) for r, names in calls if names == ("dep-audit",)]
    assert fast_rounds == [1, 2]  # every round
    assert candidate_calls == [(2, ("dep-audit",))]  # approval candidate only


def test_required_adapter_red_exit_without_findings_blocks_as_failed_run(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """#167 floor-liveness: a *required* adapter check (ruff `lint`) that exits RED
    with NO ledger finding FAILED TO RUN — adapters use `--exit-zero`, so a red exit
    is a spawn/crash, not findings, and must BLOCK, not pass on the empty ledger. (A
    red exit *with* a finding still defers to severity: the tool ran.) With no commit
    that can fix an unrunnable tool, the run stalls."""
    from lithos_loom.plugins.story_develop.check_set import (
        Check,
        CheckResult,
        CheckSetResult,
    )

    lint = Check("lint", "ruff check --x", "required", "fast")
    monkeypatch.setattr(check_runner_mod, "build_check_set", lambda config, wt: (lint,))

    def fake_run_check_set(config, wt, sha, round_no, checks, gate_ledger=None):
        # RED exit with an EMPTY ledger: the adapter failed to run, so the floor blocks
        # via the liveness rule (#167), not the severity read.
        return CheckSetResult(
            tuple(
                CheckResult(
                    c,
                    "ran",
                    GateResult(
                        command=c.command, exit_code=1, passed=False, output_tail="x"
                    ),
                )
                for c in checks
            )
        )

    monkeypatch.setattr(check_runner_mod, "run_check_set", fake_run_check_set)
    _install_fakes(monkeypatch, config, reviews=[{"text": _LGTM}], source_rounds={1})
    result = develop_mod.develop(config)
    assert result.status == "stalled"
    assert result.succeeded is False


def test_required_candidate_red_exit_blocks_approval(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """#140 floor: a *required* no-adapter candidate check (e.g. `coverage`) that runs
    RED on the approval candidate blocks approval even when reviewers LGTM. With no new
    commit to fix it, the run stalls rather than sealing approval over a blocking
    floor — the candidate stage gains teeth (previously informational-only)."""
    from lithos_loom.plugins.story_develop.check_set import (
        Check,
        CheckResult,
        CheckSetResult,
    )

    fast = Check("lint", "ruff check --x", "required", "fast")
    candidate = Check("coverage", "coverage report", "required", "candidate")
    monkeypatch.setattr(
        check_runner_mod, "build_check_set", lambda config, wt: (fast, candidate)
    )

    def fake_run_check_set(config, wt, sha, round_no, checks, gate_ledger=None):
        return CheckSetResult(
            tuple(
                CheckResult(
                    c,
                    "ran",
                    GateResult(
                        command=c.command,
                        exit_code=0 if c.name != "coverage" else 1,
                        passed=c.name != "coverage",
                        output_tail="x",
                    ),
                )
                for c in checks
            )
        )

    monkeypatch.setattr(check_runner_mod, "run_check_set", fake_run_check_set)
    # LGTM from round 1, but the coder commits only in round 1 -> the blocking required
    # candidate can never be fixed -> the stall guard terminates the run.
    _install_fakes(monkeypatch, config, reviews=[{"text": _LGTM}], source_rounds={1})
    result = develop_mod.develop(config)
    assert result.status == "stalled"
    assert result.succeeded is False


# --- termination guards (T7) ---------------------------------------------------

_CODER_DISPUTE = (
    "## Status: LGTM\n## Summary\nI disagree with f-001; see dispute.\n"
    "## Findings\n- finding_id: f-001\n  severity: major\n  status: disputed\n"
    "  coder_response: the current behaviour is intentional and documented\n"
)
_UNKNOWN_ID_FINDINGS = (
    "## Status: FINDINGS\n## Summary\nIssue.\n## Findings\n"
    "- finding_id: f-999\n  severity: major\n  status: open\n  rationale: x\n"
)


def test_stall_guard_stops_on_unchanged_blocking_findings(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # Coder commits every round, but the reviewer keeps the SAME finding open
    # by id: rounds 2 and 3 have identical blocking signatures -> stalled.
    _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _FINDINGS_KEEP_F001}],
    )
    result = develop_mod.develop(config)
    assert result.status == "stalled"
    assert result.rounds == 3  # strikes at r2 and r3
    assert "stalled" in result.message
    assert result.succeeded is False
    # stalled is reason-bearing: the reason reaches state.json.
    reason = json.loads((config.run_dir / "state.json").read_text())["failure_reason"]
    assert reason and "stalled" in reason


def test_stall_guard_stops_on_empty_round_commits(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # The coder stops changing code after round 1 while findings stay open:
    # two commit-less rounds -> stalled, even though statuses keep moving.
    _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _FINDINGS_KEEP_F001}],
        source_rounds={1},
    )
    result = develop_mod.develop(config)
    assert result.status == "stalled"
    assert result.rounds == 3


def test_stall_guard_resets_on_progress(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # r2: same signature (strike); r3: reviewer accepts f-001 but raises a NEW
    # finding (signature changes -> strike resets); r4: LGTM -> approved.
    fix_then_new = (
        "## Status: FINDINGS\n## Summary\nOld fixed; new issue.\n## Findings\n"
        "- finding_id: f-001\n  severity: major\n  status: fixed\n"
        "- finding_id:\n  severity: major\n  status: open\n  rationale: new\n"
    )
    _install_fakes(
        monkeypatch,
        config,
        reviews=[
            {"text": _FINDINGS_MAJOR},
            {"text": _FINDINGS_KEEP_F001},
            {"text": fix_then_new},
            {"text": _LGTM},
        ],
    )
    result = develop_mod.develop(config)
    assert result.status == "approved"
    assert result.rounds == 4


def test_dispute_deadlock_stops_with_breadcrumb(
    monkeypatch: pytest.MonkeyPatch,
    config: DevelopConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # r1: finding raised. r2: coder formally disputes; reviewer keeps blocking
    # (disputed-block #1). r3: reviewer blocks again (#2) -> dispute deadlock.
    _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _FINDINGS_KEEP_F001}],
        coder_handoffs={2: _CODER_DISPUTE, 3: _CODER_DISPUTE},
    )
    with caplog.at_level("WARNING"):
        result = develop_mod.develop(config)
    assert result.status == "disputed"
    assert result.rounds == 3
    assert "dispute deadlock" in result.message and "f-001" in result.message
    assert any("[ReviewDispute]" in r.message for r in caplog.records)
    # disputed is reason-bearing: the breadcrumb reaches state.json.
    reason = json.loads((config.run_dir / "state.json").read_text())["failure_reason"]
    assert reason and "dispute deadlock" in reason


# 9d5ebca6: the coder's round-2 handoff marks the finding needs-decision —
# the a90bb640 shape ("the acceptance names a display Lens does not have").
_CODER_NEEDS_DECISION = (
    "## Status: LGTM\n## Summary\nf-001 is out of this story's reach.\n"
    "## Findings\n- finding_id: f-001\n  severity: major\n"
    "  status: needs-decision\n"
    "  coder_response: Lens has no effective-config display to print\n"
    "  decision_question: Add the effective-config display, or drop the "
    "criterion?\n"
    "  decision_options: (a) build it — a second story; (b) drop it — this "
    "story lands as reviewed\n"
)
# The reviewer's contest: it keeps f-001 open AND cites the acceptance line.
_REVIEW_CONTESTS_F001 = _FINDINGS_KEEP_F001.rstrip("\n") + (
    "\n  decision_verdict: contest"
    "\n  decision_contest: AC 2 — 'the command prints the resolved config'\n"
)
# The reviewer's concession: it cannot show the finding is in scope, so the
# question is the operator's. An EXPLICIT answer is mandatory while a decision
# is open (security/f-003) — silence is re-prompted, never read as consent.
_REVIEW_CONCEDES_F001 = _FINDINGS_KEEP_F001.rstrip("\n") + (
    "\n  decision_verdict: concede\n"
)


def test_needs_decision_stops_after_the_same_review_round(
    monkeypatch: pytest.MonkeyPatch,
    config: DevelopConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # r1: finding raised. r2: the coder marks it needs-decision and the
    # reviewer keeps it blocking WITHOUT contesting — that was its one turn, so
    # the run stops there. The dispute-deadlock twin above needs r3 to reach
    # the same human; this is the round (and coder turn) that is saved.
    _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _REVIEW_CONCEDES_F001}],
        coder_handoffs={2: _CODER_NEEDS_DECISION},
    )
    with caplog.at_level("WARNING"):
        result = develop_mod.develop(config)

    assert result.status == "needs_decision"
    assert result.rounds == 2  # not 3 — no further coder turn is paid
    assert result.succeeded is False
    (decision,) = result.decisions
    assert decision.label == "code-quality/f-001"
    assert decision.question.startswith("Add the effective-config display")
    assert "(b) drop it" in decision.options
    assert decision.conceded is True  # an answered decision, not a silence
    assert "needs-decision" in result.message
    assert any("[ReviewDispute]" in r.message for r in caplog.records)
    # needs_decision is reason-bearing — and the reason is LOOM-authored: the
    # coder's prose must not ride the channel that is published as an
    # `@operator` GitHub comment (security/f-002). It says where to read it.
    reason = json.loads((config.run_dir / "state.json").read_text())["failure_reason"]
    assert reason and "code-quality/f-001" in reason
    assert "Add the effective-config display" not in reason
    assert "[ReviewDispute]" in reason
    # security/f-004: and it names what the reviewer did — this run's reviewer
    # conceded, so the operator is not left reading a silence as an answer
    assert "code-quality/f-001 (reviewer: conceded)" in reason


def _converge_entry(config: DevelopConfig):
    """A LoopEntry positioned at a PR head — the converge path
    (``entry is not None``), where the cheap escalation is deliberately off."""
    from lithos_loom.plugins.story_develop.develop import LoopEntry
    from lithos_loom.runner import git, worktree

    base = git.base_sha(config.repo)
    (config.repo / "pr.txt").write_text("pr change\n")
    subprocess.run(
        ["git", "add", "-A"], cwd=config.repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "the PR commit"],
        cwd=config.repo,
        check=True,
        capture_output=True,
    )
    head = git.base_sha(config.repo)
    return LoopEntry(
        worktree_factory=lambda cfg: worktree.create_on_branch(
            cfg.repo, head, cfg.description, parent=cfg.worktree_parent
        ),
        base_override=git.RangeBase(base),
        intake_reviews=[],
        intake_check_set=None,
    )


def test_converge_records_a_needs_decision_as_an_ordinary_dispute(
    monkeypatch: pytest.MonkeyPatch,
    config: DevelopConfig,
) -> None:
    # correctness/f-003: `develop converge` shares this loop but has no
    # needs-decision surface behind it — `converge_pr` flattens every
    # unapproved run to `not_converged`, which both watcher consumers branch
    # on, so an escalation raised here would be a question nobody is asked.
    # Same script as the story-develop twin above: the mark keeps its dispute
    # half and the unchanged two-round guard stops the run in r3 instead.
    entry = _converge_entry(config)
    state = _install_fakes(
        monkeypatch,
        config,
        reviews=[
            {"text": _FINDINGS_MAJOR},
            {"text": _REVIEW_CONCEDES_F001},
            {"text": _FINDINGS_KEEP_F001},
        ],
        coder_handoffs={2: _CODER_NEEDS_DECISION},
    )
    result = develop_mod.develop(config, entry=entry)

    assert result.status == "disputed"  # not needs_decision, and not in r2
    assert result.rounds == 3
    assert result.decisions == ()
    assert result.decisions_not_admitted == ()
    assert "dispute deadlock" in result.message
    # ...and the coder was never offered the escape it cannot cash in
    assert all("needs-decision" not in p for p in state["coder_prompts"])


def test_an_unanswered_needs_decision_re_prompts_the_reviewer(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # security/f-003: the abuse guard is adjudicated from a prompt that quotes
    # the coder's own words, so an injected "say nothing this round" must not
    # buy an escalation. A review that leaves the decision unanswered is
    # rejected and re-prompted; only the explicit answer escalates.
    _install_fakes(
        monkeypatch,
        config,
        reviews=[
            {"text": _FINDINGS_MAJOR},
            {"text": _FINDINGS_KEEP_F001, "retry_text": _REVIEW_CONCEDES_F001},
        ],
        coder_handoffs={2: _CODER_NEEDS_DECISION},
    )
    result = develop_mod.develop(config)

    assert result.status == "needs_decision"  # after the CORRECTION, not before
    assert result.rounds == 2
    assert result.decisions and result.decisions[0].conceded is True


def test_contested_needs_decision_falls_back_to_the_dispute_guard(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # The abuse guard end-to-end: the reviewer cites the acceptance line the
    # finding meets, so nothing escalates early and the existing two-round
    # dispute guard runs unchanged — the r3 stop the deadlock test pins.
    _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _REVIEW_CONTESTS_F001}],
        coder_handoffs={2: _CODER_NEEDS_DECISION, 3: _CODER_DISPUTE},
    )
    result = develop_mod.develop(config)

    assert result.status == "disputed"
    assert result.rounds == 3
    assert result.decisions == ()


# Two findings, so two decisions can be raised in one coder handoff — the
# shape correctness/f-005 / security/f-008 showed the per-finding ask failing
# on (the single correction retry was spent on the first id, so the second
# rejected the handoff and the run stopped `reviewer_failed`).
_FINDINGS_TWO = (
    "## Status: FINDINGS\n## Summary\nTwo issues.\n## Findings\n"
    "- finding_id:\n  severity: major\n  status: open\n"
    '  files: ["greeting.txt:1"]\n  rationale: needs work\n'
    "- finding_id:\n  severity: major\n  status: open\n"
    '  files: ["greeting.txt:2"]\n  rationale: also needs work\n'
)
_REVIEW_KEEPS_BOTH = (
    "## Status: FINDINGS\n## Summary\nStill not addressed.\n## Findings\n"
    "- finding_id: f-001\n  severity: major\n  status: open\n"
    "  rationale: still needs work\n"
    "- finding_id: f-002\n  severity: major\n  status: open\n"
    "  rationale: still needs work\n"
)
_CODER_TWO_DECISIONS = (
    "## Status: LGTM\n## Summary\nBoth are out of this story's reach.\n"
    "## Findings\n"
    "- finding_id: f-001\n  severity: major\n  status: needs-decision\n"
    "  coder_response: Lens has no effective-config display\n"
    "  decision_question: Add the display, or drop the criterion?\n"
    "  decision_options: (a) build it — a second story; (b) drop it\n"
    "- finding_id: f-002\n  severity: major\n  status: needs-decision\n"
    "  coder_response: Lithos has no compare-and-set on task_update\n"
    "  decision_question: Accept an at-most-once marker, or block on Lithos?\n"
    "  decision_options: (a) accept the marker; (b) block — this cannot land\n"
)


# A self-contradicting answer: it concedes AND cites the acceptance line the
# finding meets. The validator rejects it once; the correction retry lands
# unvalidated (one ask per turn), so the APPLY rule has to be total.
_REVIEW_CONTRADICTS_F001 = _FINDINGS_KEEP_F001.rstrip("\n") + (
    "\n  decision_verdict: concede"
    "\n  decision_contest: AC 2 — 'the command prints the resolved config'\n"
)


def test_a_contradictory_answer_repeated_through_the_retry_is_uncontested(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # correctness/f-007 + correctness/f-001 end to end: a reviewer that
    # concedes while still citing why the finding is in scope has shown
    # nothing — the verdict says it cannot demonstrate scope and the citation
    # says it can. It is not a contest, so it does not stop the escalation;
    # what it does NOT do is get recorded as a considered concession.
    _install_fakes(
        monkeypatch,
        config,
        reviews=[
            {"text": _FINDINGS_MAJOR},
            {
                "text": _REVIEW_CONTRADICTS_F001,
                "retry_text": _REVIEW_CONTRADICTS_F001,
            },
        ],
        coder_handoffs={2: _CODER_NEEDS_DECISION},
    )
    result = develop_mod.develop(config)

    assert result.status == "needs_decision"
    assert result.rounds == 2  # and no third coder turn was paid
    (decision,) = result.decisions
    assert decision.label == "code-quality/f-001"
    assert decision.conceded is False  # a contradiction is not an act


def test_two_unanswered_decisions_still_cost_only_one_correction(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # correctness/f-005 + security/f-008: `_review_turn` allows ONE correction,
    # so an ask per finding meant two pending decisions consumed two
    # rejections — the second failed the handoff and the run stopped
    # `reviewer_failed`, telling the operator a reviewer broke when what
    # happened is the coder raised two questions. One ask per TURN names both;
    # the retry LANDS, and both unanswered decisions are uncontested.
    _install_fakes(
        monkeypatch,
        config,
        reviews=[
            {"text": _FINDINGS_TWO},
            {"text": _REVIEW_KEEPS_BOTH, "retry_text": _REVIEW_KEEPS_BOTH},
        ],
        coder_handoffs={2: _CODER_TWO_DECISIONS},
    )
    result = develop_mod.develop(config)

    assert result.status == "needs_decision"  # NOT failed / reviewer_failed
    assert [d.finding_id for d in result.decisions] == ["f-001", "f-002"]
    assert "f-001" in result.message and "f-002" in result.message


def test_two_conceded_decisions_are_both_carried_whole(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # The other half of correctness/f-002 end to end: what the run claims it
    # has is what it publishes — both questions and both option lists.
    concedes_both = _REVIEW_KEEPS_BOTH.replace(
        "  rationale: still needs work\n", "  decision_verdict: concede\n"
    )
    _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _FINDINGS_TWO}, {"text": concedes_both}],
        coder_handoffs={2: _CODER_TWO_DECISIONS},
    )
    result = develop_mod.develop(config)

    assert result.status == "needs_decision"
    assert [d.finding_id for d in result.decisions] == ["f-001", "f-002"]
    assert result.decisions_not_admitted == ()
    assert result.decisions[1].question.startswith("Accept an at-most-once marker")
    assert "(b) drop it" in result.decisions[0].options


def test_a_never_answered_decision_escalates_without_failing_the_reviewer(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # The two rules meet end to end. security/f-008: the mandatory answer must
    # not let the coder — the party the guard adjudicates — convert its own
    # scope dispute into a `reviewer_failed` stop, so the reviewer is
    # re-prompted once and its review then LANDS whatever it says.
    # correctness/f-001: a landed review that did not contest is uncontested,
    # and the acceptance criteria stop the run there. Previously the decision
    # lapsed instead and the two-round dispute guard paid a third coder turn
    # to reach the same human — the delay this story exists to remove.
    state = _install_fakes(
        monkeypatch,
        config,
        reviews=[
            {"text": _FINDINGS_MAJOR},
            {"text": _FINDINGS_KEEP_F001, "retry_text": _FINDINGS_KEEP_F001},
        ],
        coder_handoffs={2: _CODER_NEEDS_DECISION},
    )
    result = develop_mod.develop(config)

    assert result.status == "needs_decision"  # NOT failed/reviewer_failed
    assert result.rounds == 2
    (decision,) = result.decisions
    assert decision.label == "code-quality/f-001"
    assert decision.conceded is False  # a silence, and recorded as one
    # the reviewer WAS re-prompted before the run stopped on its silence
    assert state["review_attempts"][(2, "code-quality")] == 2
    # ...and no third coder turn was paid
    assert [r for r, _ in state["coder_calls"]] == [1, 2]


def test_cost_ceiling_stops_run(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from dataclasses import replace

    # fake costs: coder 0.01/turn, reviewer 0.02/turn -> r1 total 0.03
    cfg = replace(config, max_cost_usd=0.025)
    _install_fakes(monkeypatch, cfg, reviews=[{"text": _FINDINGS_MAJOR}])
    result = develop_mod.develop(cfg)
    assert result.status == "cost_exceeded"
    assert result.rounds == 1
    assert "cost ceiling" in result.message
    # cost_exceeded is reason-bearing: the exact POST-review (J) reason reaches
    # state.json. Same template as the PRE-review (D) site — see
    # test_cost_ceiling_stops_before_reviews_when_coder_exceeds.
    reason = json.loads((cfg.run_dir / "state.json").read_text())["failure_reason"]
    assert re.fullmatch(
        r"round \d+: cost ceiling reached \(\$\d+\.\d\d >= \$\d+\.\d\d\)", reason
    )


def test_approval_beats_cost_ceiling_in_the_same_round(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from dataclasses import replace

    # The round's reviews push spend past the ceiling AND all pass: approval
    # wins. The ceiling stops FURTHER spend on unfinished work; the spend has
    # already happened, and discarding a finished approved branch protects
    # nothing. (Deliberate precedence — see the develop() comment.)
    cfg = replace(config, max_cost_usd=0.025)  # coder 0.01 + review 0.02 = 0.03
    _install_fakes(monkeypatch, cfg, reviews=[{"text": _LGTM}])
    result = develop_mod.develop(cfg)
    assert result.status == "approved"
    assert result.total_cost_usd >= 0.025


def test_cost_ceiling_stops_before_reviews_when_coder_exceeds(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from dataclasses import replace

    # The coder phase alone crosses the ceiling -> stop BEFORE spending on
    # reviews (no reviewer calls at all).
    cfg = replace(config, max_cost_usd=0.01)
    state = _install_fakes(monkeypatch, cfg, reviews=[{"text": _LGTM}])
    result = develop_mod.develop(cfg)
    assert result.status == "cost_exceeded"
    assert state["review_calls"] == []
    # Pin the PRE-review (D) reason text; it shares the exact template with the
    # POST-review (J) site (test_cost_ceiling_stops_run), so the round-pipeline
    # refactor cannot diverge the two cost-ceiling messages.
    reason = json.loads((cfg.run_dir / "state.json").read_text())["failure_reason"]
    assert re.fullmatch(
        r"round \d+: cost ceiling reached \(\$\d+\.\d\d >= \$\d+\.\d\d\)", reason
    )


# --- cost-metering visibility (ARCH-2.E4, #102) -----------------------------


def test_max_cost_warns_once_when_a_participant_cannot_meter_usd(
    monkeypatch: pytest.MonkeyPatch,
    config: DevelopConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #102: max_cost_usd bounds USD, but codex reports tokens not USD
    # (meters_cost_usd=False) so its turns add $0.00 to the ceiling — the knob
    # silently meters claude spend only. Warn once at run start.
    from dataclasses import replace

    cfg = replace(config, coder="codex", max_cost_usd=5.0)
    _install_fakes(monkeypatch, cfg)
    with caplog.at_level("WARNING"):
        develop_mod.develop(cfg)
    warnings = [
        r.getMessage() for r in caplog.records if "max_cost_usd" in r.getMessage()
    ]
    assert len(warnings) == 1  # exactly one, not per-round
    assert "codex" in warnings[0] and "#102" in warnings[0]


def test_no_cost_warning_when_all_participants_meter_usd(
    monkeypatch: pytest.MonkeyPatch,
    config: DevelopConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from dataclasses import replace

    cfg = replace(config, max_cost_usd=5.0)  # all-claude default → all meter USD
    _install_fakes(monkeypatch, cfg)
    with caplog.at_level("WARNING"):
        develop_mod.develop(cfg)
    assert not any("max_cost_usd" in r.getMessage() for r in caplog.records)


def test_no_cost_warning_when_ceiling_unset(
    monkeypatch: pytest.MonkeyPatch,
    config: DevelopConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from dataclasses import replace

    cfg = replace(config, coder="codex")  # codex participant but no ceiling
    _install_fakes(monkeypatch, cfg)
    with caplog.at_level("WARNING"):
        develop_mod.develop(cfg)
    assert not any("max_cost_usd" in r.getMessage() for r in caplog.records)


def test_max_cost_warning_scans_fallback_chains_and_skips_unsupported(
    monkeypatch: pytest.MonkeyPatch,
    config: DevelopConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The scan covers every participant's fallback_chain, not just active tools:
    # a supported non-metering fallback (codex) trips the warning even with an
    # all-claude active panel, while an unsupported entry (opencode) is skipped —
    # it can never run, so it can't affect spend.
    from dataclasses import replace

    cfg = replace(
        config,
        max_cost_usd=5.0,  # coder + reviewer both default to claude (metering)
        reviewer_fallback_chain=("codex", "opencode"),
    )
    _install_fakes(monkeypatch, cfg)
    with caplog.at_level("WARNING"):
        develop_mod.develop(cfg)
    warnings = [
        r.getMessage() for r in caplog.records if "max_cost_usd" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "codex" in warnings[0]  # supported non-metering fallback → named
    assert "opencode" not in warnings[0]  # unsupported → skipped, never runs


def test_lifecycle_unknown_id_is_reprompted_and_recovers(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # The reviewer invents an id -> lifecycle validation rejects -> the same
    # session is re-prompted with the correction and writes a valid review.
    state = _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _UNKNOWN_ID_FINDINGS, "retry_text": _LGTM}],
    )
    result = develop_mod.develop(config)
    assert result.status == "approved"
    corrections = [c for (_, _, c) in state["review_calls"] if c]
    assert len(corrections) == 1  # exactly one correction re-prompt


def test_lifecycle_dropped_id_never_fixed_fails(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # r2 review drops the open f-001 (new blank-id finding instead) and the
    # correction retry repeats the mistake -> invalid -> failed.
    _install_fakes(
        monkeypatch,
        config,
        reviews=[
            {"text": _FINDINGS_MAJOR},
            {"text": _FINDINGS_MAJOR, "retry_text": _FINDINGS_MAJOR},
        ],
    )
    result = develop_mod.develop(config)
    assert result.status == "failed"
    assert "invalid" in result.message


def test_rereview_prompt_carries_open_findings_ledger(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    state = _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _LGTM}],
    )
    result = develop_mod.develop(config)
    assert result.status == "approved"
    r2_prompt = state["review_prompts"][1]
    assert "Your open findings" in r2_prompt
    assert "finding_id: f-001" in r2_prompt  # the ledger-assigned id


def test_develop_rejects_bad_max_cost(tmp_git_repo: Path, tmp_path: Path) -> None:
    from dataclasses import replace

    base = DevelopConfig(
        repo=tmp_git_repo,
        description="x",
        work_dir=tmp_path / "work",
        claude_config_dir=tmp_path / "fake-claude",
    )
    with pytest.raises(ValueError, match="max_cost_usd"):
        develop_mod.develop(replace(base, max_cost_usd=0))


# --- multi-reviewer panel (T6) ------------------------------------------------


def _panel_config(config: DevelopConfig, *specs) -> DevelopConfig:
    from dataclasses import replace

    return replace(config, reviewers=tuple(specs))


def test_panel_both_lgtm_approved_round_one(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from lithos_loom.plugins.story_develop.config import ReviewerSpec

    cfg = _panel_config(
        config,
        ReviewerSpec(name="code-quality", block_threshold="major"),
        ReviewerSpec(
            name="security",
            block_threshold="minor",
            system_prompt="Hunt for injection, authz and secret handling issues.",
        ),
    )
    state = _install_fakes(
        monkeypatch,
        cfg,
        reviews={"code-quality": [{"text": _LGTM}], "security": [{"text": _LGTM}]},
    )
    result = develop_mod.develop(cfg)

    assert result.status == "approved"
    assert result.rounds == 1
    assert [r.reviewer for r in result.reviews] == ["code-quality", "security"]
    assert all(r.passed for r in result.reviews)
    assert state["starts"] == 3  # coder + 2 reviewer containers
    # each reviewer wrote its own handoff file
    assert (cfg.handoff_dir / "round_01_review_code-quality.md").is_file()
    assert (cfg.handoff_dir / "round_01_review_security.md").is_file()
    # the security reviewer's prompt carried its focus brief
    security_prompt = state["review_prompts"][1]
    assert "Your focus" in security_prompt and "injection" in security_prompt
    # conversation log includes both panel members
    assert result.conversation_log is not None
    log = result.conversation_log.read_text()
    assert "Reviewer [code-quality]" in log and "Reviewer [security]" in log


def test_panel_mixed_claude_and_codex_reviewers(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """#94: a heterogeneous panel (codex + claude reviewers) — each reviewer's
    container is built for its own tool, and the tool is threaded to each turn.
    """
    from lithos_loom.plugins.story_develop.config import ReviewerSpec

    cfg = _panel_config(
        config,
        ReviewerSpec(name="code-quality", tool="codex"),
        ReviewerSpec(name="security", tool="claude"),
    )
    state = _install_fakes(
        monkeypatch,
        cfg,
        reviews={"code-quality": [{"text": _LGTM}], "security": [{"text": _LGTM}]},
    )
    result = develop_mod.develop(cfg)

    assert result.status == "approved"
    assert state["starts"] == 3  # coder + 2 reviewers
    # both tools reached the exec layer (coder=claude + the two reviewers)
    assert "codex" in state["tools"] and "claude" in state["tools"]
    # each reviewer container was built for its own tool
    cq_cmd = next(
        c for c in state["start_cmds"] if "review-code-quality" in " ".join(c)
    )
    sec_cmd = next(c for c in state["start_cmds"] if "review-security" in " ".join(c))
    assert "CODEX_HOME=/codex_home" in cq_cmd
    assert "CLAUDE_CONFIG_DIR=/claude_config" in sec_cmd
    # state.json records both reviewers
    data = json.loads((cfg.run_dir / "state.json").read_text())
    assert set(data["reviewers"]) == {"code-quality", "security"}


def test_panel_per_reviewer_thresholds(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from lithos_loom.plugins.story_develop.config import ReviewerSpec

    # The SAME minor finding: code-quality (threshold major) passes;
    # security (threshold minor) blocks -> round 2 needed.
    cfg = _panel_config(
        config,
        ReviewerSpec(name="code-quality", block_threshold="major"),
        ReviewerSpec(name="security", block_threshold="minor"),
    )
    state = _install_fakes(
        monkeypatch,
        cfg,
        reviews={
            "code-quality": [{"text": _FINDINGS_MINOR}, {"text": _LGTM}],
            "security": [{"text": _FINDINGS_MINOR}, {"text": _LGTM}],
        },
    )
    result = develop_mod.develop(cfg)

    assert result.status == "approved"
    assert result.rounds == 2
    # round 1 verdicts: same severity, different thresholds
    # (final_reviews only holds round 2; check via the coder's fix prompt)
    fix_prompt = state["coder_prompts"][1]
    # consolidated findings, labelled per reviewer, ids qualified
    assert "From the code-quality reviewer" in fix_prompt
    assert "From the security reviewer" in fix_prompt
    assert "[security/f-001]" in fix_prompt


def test_panel_approval_requires_all_pass_same_round(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from lithos_loom.plugins.story_develop.config import ReviewerSpec

    # cq blocks r1 / passes r2+; security passes r1, blocks r2, passes r3.
    # Approval must only land in round 3 when BOTH pass together.
    cfg = _panel_config(
        config,
        ReviewerSpec(name="cq", block_threshold="major"),
        ReviewerSpec(name="security", block_threshold="minor"),
    )
    _install_fakes(
        monkeypatch,
        cfg,
        reviews={
            "cq": [{"text": _FINDINGS_MAJOR}, {"text": _LGTM}, {"text": _LGTM}],
            "security": [{"text": _LGTM}, {"text": _FINDINGS_MINOR}, {"text": _LGTM}],
        },
    )
    result = develop_mod.develop(cfg)
    assert result.status == "approved"
    assert result.rounds == 3


def test_panel_invalid_reviewer_fails_run(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from lithos_loom.plugins.story_develop.config import ReviewerSpec

    cfg = _panel_config(
        config,
        ReviewerSpec(name="cq"),
        ReviewerSpec(name="security"),
    )
    _install_fakes(
        monkeypatch,
        cfg,
        reviews={
            "cq": [{"text": _LGTM}],
            "security": [{"text": _GARBAGE, "retry_text": _GARBAGE}],
        },
    )
    result = develop_mod.develop(cfg)
    assert result.status == "failed"
    assert "security" in result.message and "invalid" in result.message


def test_panel_duplicate_names_rejected(tmp_git_repo: Path, tmp_path: Path) -> None:
    from lithos_loom.plugins.story_develop.config import ReviewerSpec

    cfg = DevelopConfig(
        repo=tmp_git_repo,
        description="x",
        work_dir=tmp_path / "work",
        reviewers=(ReviewerSpec(name="cq"), ReviewerSpec(name="cq")),
        claude_config_dir=tmp_path / "fake-claude",
    )
    with pytest.raises(ValueError, match="duplicate reviewer names"):
        develop_mod.develop(cfg)


# --- usage limits (T5) -------------------------------------------------------


def test_coder_limit_pauses_and_retries_fresh(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # No transcript survived -> the retry re-issues the ORIGINAL prompt fresh.
    state = _install_fakes(monkeypatch, config, coder_results=["limit", "ok"])
    result = develop_mod.develop(config)
    assert result.status == "approved"
    assert state["sleeps"] == [300]  # one poll-interval pause (5 min default)
    assert [r for r, _ in state["coder_calls"]] == [1, 1]  # same round, twice
    assert state["coder_calls"][1][1] is False  # fresh, not resumed
    assert "coder_done" in state["coder_prompts"][1]  # original prompt re-sent
    # the failed turn was captured as a G4 fixture
    fixture = config.failures_dir / "round_01_coder.json"
    assert "usage limit" in fixture.read_text()


def test_coder_limit_resumes_when_transcript_survived(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    state = _install_fakes(
        monkeypatch,
        config,
        coder_results=["limit", "ok"],
        coder_transcript_on_limit=True,
    )
    result = develop_mod.develop(config)
    assert result.status == "approved"
    assert state["coder_calls"][1][1] is True  # resumed the SAME session
    assert "interrupted by a provider usage limit" in state["coder_prompts"][1]


def test_codex_coder_limit_resumes_when_transcript_survived(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # #94 (ARCH-2.E2): a codex coder MINTS its session handle (thread_id) on the
    # limited turn — the retry must rebind to that minted handle and glob the
    # survived transcript by IT (codex sessions/ layout), not the stale pre-mint
    # uuid. If the resume globbed the old uuid it would miss the minted-id
    # transcript and re-issue fresh, silently losing the in-session context.
    #
    # This exercises the ORCHESTRATION resume mechanics with a SYNTHETIC already-
    # classified usage-limit (the fake returns a classified limit turn). It does
    # NOT prove live codex limit *classification* — a real codex limit arrives as
    # a raw JSONL turn.failed event that classify_failure does not yet read; that
    # G4 boundary is pinned by
    # test_story_develop_limits.test_codex_raw_limit_events_are_not_yet_classified.
    from dataclasses import replace

    cfg = replace(config, coder="codex")
    state = _install_fakes(
        monkeypatch,
        cfg,
        coder_results=["limit", "ok"],
        coder_transcript_on_limit=True,
    )
    result = develop_mod.develop(cfg)
    assert result.status == "approved"
    assert state["tools"][0] == "codex"  # the coder actually ran on codex
    assert state["coder_calls"][1][1] is True  # resumed the SAME (minted) session
    assert "interrupted by a provider usage limit" in state["coder_prompts"][1]


def test_coder_limit_budget_exhausted_interrupts(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from dataclasses import replace

    cfg = replace(config, max_pause_minutes=0)
    state = _install_fakes(monkeypatch, cfg, coder_results=["limit"])
    result = develop_mod.develop(cfg)
    assert result.status == "interrupted"
    assert result.succeeded is False
    assert "INTERRUPTED" in result.message and "usage-limited" in result.message
    assert state["sleeps"] == []  # zero budget -> no pointless wait
    state_file = json.loads((cfg.run_dir / "state.json").read_text())
    assert state_file["status"] == "interrupted"
    assert state_file["coder_session"]  # resume handle preserved
    # interrupted is reason-bearing: the "why" reaches state.json (the offline
    # `attach` summary), not just the status.
    assert (
        state_file["failure_reason"] and "usage-limited" in state_file["failure_reason"]
    )


def test_reviewer_limit_pauses_when_no_fallback(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    state = _install_fakes(
        monkeypatch, config, reviews=[{"text": _LGTM, "limit_first": 1}]
    )
    result = develop_mod.develop(config)
    assert result.status == "approved"
    assert state["sleeps"] == [300]
    assert len(state["review_calls"]) == 2  # limited attempt + retry
    assert state["starts"] == 2  # no container replacement happened


def test_reviewer_limit_switches_to_fallback_tool(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from dataclasses import replace

    # codex is natively supported (#94) — no _tool_supported monkeypatch needed.
    cfg = replace(config, reviewer_fallback_chain=("codex",))
    state = _install_fakes(
        monkeypatch, cfg, reviews=[{"text": _LGTM, "limit_first": 1}]
    )
    result = develop_mod.develop(cfg)

    assert result.status == "approved"
    assert state["sleeps"] == []  # switch, not pause
    assert state["starts"] == 3  # coder + reviewer + replacement reviewer
    # the replacement was reseeded: fresh session, takeover prompt with the
    # handoff-history payload
    reseed = state["review_prompts"][1]
    assert "taking over" in reseed
    assert "acceptance criteria" in reseed.lower()
    # the switched tool is actually threaded through to the exec layer
    assert state["tools"][-1] == "codex"
    # the replacement container was REBUILT for codex (CODEX_HOME, not the
    # original claude env) — #94
    assert "CODEX_HOME=/codex_home" in state["start_cmds"][-1]
    assert "CLAUDE_CONFIG_DIR=/claude_config" not in state["start_cmds"][-1]
    state_file = json.loads((cfg.run_dir / "state.json").read_text())
    assert state_file["reviewers"][cfg.reviewer]["tool"] == "codex"


def test_reviewer_limit_skips_unsupported_fallback_and_pauses(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from dataclasses import replace

    # An unsupported tool is in the chain (claude + codex run; opencode does
    # not, #94) -> fall through to the pause path rather than a broken switch.
    cfg = replace(config, reviewer_fallback_chain=("opencode",))
    state = _install_fakes(
        monkeypatch, cfg, reviews=[{"text": _LGTM, "limit_first": 1}]
    )
    result = develop_mod.develop(cfg)
    assert result.status == "approved"
    assert state["sleeps"] == [300]
    assert state["starts"] == 2  # no replacement container


def test_reviewer_limit_budget_exhausted_interrupts(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from dataclasses import replace

    cfg = replace(config, max_pause_minutes=0)
    _install_fakes(monkeypatch, cfg, reviews=[{"text": _LGTM, "limit_first": 99}])
    result = develop_mod.develop(cfg)
    assert result.status == "interrupted"
    assert "reviewer usage-limited" in result.message


def test_duplicate_primary_in_fallback_chain_does_not_self_switch(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from dataclasses import replace

    # --reviewer-fallback claude --reviewer-fallback codex: the duplicated
    # primary must not trap the reviewer in a claude->claude self-switch loop
    # that never reaches codex.
    cfg = replace(config, reviewer_fallback_chain=("claude", "codex"))
    # both claude + codex are natively supported (#94), so no is_supported patch
    # is needed — the dedup (chain becomes claude->codex) is what prevents the
    # claude->claude self-switch loop.
    state = _install_fakes(
        monkeypatch, cfg, reviews=[{"text": _LGTM, "limit_first": 1}]
    )
    result = develop_mod.develop(cfg)

    assert result.status == "approved"
    assert state["starts"] == 3  # exactly ONE replacement, straight to codex
    assert state["tools"][-1] == "codex"
    state_file = json.loads((cfg.run_dir / "state.json").read_text())
    assert state_file["reviewers"][cfg.reviewer]["tool"] == "codex"


def test_develop_rejects_bad_pause_poll(tmp_git_repo: Path, tmp_path: Path) -> None:
    from dataclasses import replace

    base = DevelopConfig(
        repo=tmp_git_repo,
        description="x",
        work_dir=tmp_path / "work",
        claude_config_dir=tmp_path / "fake-claude",
    )
    with pytest.raises(ValueError, match="pause_poll_minutes"):
        develop_mod.develop(replace(base, pause_poll_minutes=0))
    with pytest.raises(ValueError, match="max_pause_minutes"):
        develop_mod.develop(replace(base, max_pause_minutes=-1))


def test_state_json_written_on_success(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    _install_fakes(monkeypatch, config)
    result = develop_mod.develop(config)
    data = json.loads((config.run_dir / "state.json").read_text())
    assert data["status"] == "approved"
    assert data["branch"] == result.branch
    assert data["rounds"] == result.rounds
    # Review-metadata record (ADR 0003 §11): the durable run-state carries the
    # SAME profile + panel + findings-by-severity written to Lithos metadata, so
    # the local record is sufficient for outcome correlation.
    assert data["review_profile"] == config.review_profile
    assert data["review_panel"] == [r.reviewer for r in result.reviews]
    assert data["findings_by_severity"] == develop_mod.findings_by_severity(
        result.reviews
    )
    # #188: an approved run carries no failure reason (the field is for the
    # terminal summary on a non-approved exit).
    assert data["failure_reason"] is None


def test_state_json_records_failure_reason_on_failure(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    # #188: the failure reason `develop()` builds must reach `state.json` so the
    # offline `attach` summary can show *why* a run failed, not just "failed".
    _install_fakes(monkeypatch, config, write_source=False)  # coder makes no commit
    result = develop_mod.develop(config)
    assert result.status == "failed"
    data = json.loads((config.run_dir / "state.json").read_text())
    assert data["failure_reason"] == "round 1: coder produced no commit"


# --- validation -------------------------------------------------------------


def test_develop_rejects_invalid_reviewer_name(
    tmp_git_repo: Path, tmp_path: Path
) -> None:
    cfg = DevelopConfig(
        repo=tmp_git_repo,
        description="x",
        work_dir=tmp_path / "work",
        reviewer="code quality",  # space -> invalid container/path/filename
        claude_config_dir=tmp_path / "fake-claude",
    )
    with pytest.raises(ValueError, match="invalid reviewer name"):
        develop_mod.develop(cfg)


def test_develop_rejects_unsupported_coder(tmp_git_repo: Path, tmp_path: Path) -> None:
    # claude + codex are supported (#94); anything else is rejected up front.
    cfg = DevelopConfig(
        repo=tmp_git_repo,
        description="x",
        work_dir=tmp_path / "work",
        coder="opencode",
        claude_config_dir=tmp_path / "fake-claude",
    )
    with pytest.raises(ValueError, match="unsupported coder tool"):
        develop_mod.develop(cfg)


def test_develop_rejects_bad_max_rounds(tmp_git_repo: Path, tmp_path: Path) -> None:
    cfg = DevelopConfig(
        repo=tmp_git_repo,
        description="x",
        work_dir=tmp_path / "work",
        max_rounds=0,
        claude_config_dir=tmp_path / "fake-claude",
    )
    with pytest.raises(ValueError, match="max_rounds"):
        develop_mod.develop(cfg)


# --- resume_after surface (T10) ----------------------------------------------


def test_interrupted_coder_run_carries_resume_after(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """An interrupted run exposes WHEN to retry — on the result AND in
    state.json (the daemon re-dispatch surface). The fake's epoch hint is in
    the past (= noise), so the fixed fallback delay applies."""
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    cfg = replace(config, max_pause_minutes=0)
    _install_fakes(monkeypatch, cfg, coder_results=["limit"])
    before = datetime.now(UTC)
    result = develop_mod.develop(cfg)
    assert result.status == "interrupted"
    assert result.resume_after is not None
    delta = result.resume_after - before
    assert timedelta(minutes=55) < delta < timedelta(minutes=65)
    state_file = json.loads((cfg.run_dir / "state.json").read_text())
    assert state_file["resume_after"] == result.resume_after.isoformat(
        timespec="seconds"
    )


def test_interrupted_reviewer_run_carries_resume_after(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    from dataclasses import replace

    cfg = replace(config, max_pause_minutes=0)
    _install_fakes(monkeypatch, cfg, reviews=[{"text": _LGTM, "limit_first": 99}])
    result = develop_mod.develop(cfg)
    assert result.status == "interrupted"
    assert result.resume_after is not None
    # The panel-path resume_after (1745) reaches state.json too, not only the
    # coder-path one — the daemon re-dispatch surface needs both.
    state_file = json.loads((cfg.run_dir / "state.json").read_text())
    assert state_file["resume_after"] == result.resume_after.isoformat(
        timespec="seconds"
    )


def test_non_interrupted_run_has_no_resume_after(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    _install_fakes(monkeypatch, config)
    result = develop_mod.develop(config)
    assert result.status == "approved"
    assert result.resume_after is None
    state_file = json.loads((config.run_dir / "state.json").read_text())
    assert state_file["resume_after"] is None


def test_resume_after_uses_provider_reset_hint_when_future() -> None:
    """A parseable FUTURE epoch sentinel becomes the resume time verbatim."""
    from datetime import UTC, datetime

    from lithos_loom.plugins.story_develop.agent_session import resume_after_from
    from lithos_loom.plugins.story_develop.turns import TurnResult

    future_epoch = int(datetime.now(UTC).timestamp()) + 7200  # +2h
    turn = TurnResult(
        exit_code=1,
        succeeded=False,
        completed=False,
        session_id="",
        result_text=f"Claude AI usage limit reached|{future_epoch}",
        cost_usd=0.0,
        raw={"is_error": True},
        stderr="",
    )
    resumed = resume_after_from(turn)
    assert int(resumed.timestamp()) == future_epoch


# --- ARCH-1.S1: exit-path characterisation net -------------------------------
# Pins the develop() exits the existing suite left uncovered, so the round/phase
# seam refactor (ARCH-1.S6) cannot silently drop one. The cost-ceiling message
# text, the state.json reason-bearing filter, and the reviewer resume_after
# round-trip are pinned inline on their existing terminal tests above.


def test_develop_rejects_unsupported_reviewer_tool(
    tmp_git_repo: Path, tmp_path: Path
) -> None:
    # The reviewer-tool validation branch (distinct from the coder-tool one): a
    # reviewer whose engine is neither claude nor codex is rejected up front,
    # before any container starts.
    from lithos_loom.plugins.story_develop.config import ReviewerSpec

    cfg = DevelopConfig(
        repo=tmp_git_repo,
        description="x",
        work_dir=tmp_path / "work",
        reviewers=(ReviewerSpec(name="sec", tool="opencode"),),
        claude_config_dir=tmp_path / "fake-claude",
    )
    with pytest.raises(ValueError, match=r"unsupported tool .* for reviewer"):
        develop_mod.develop(cfg)


def test_uncaught_exception_propagates_and_tears_down_containers(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """A phase raising mid-loop propagates out of develop() while the ``finally``
    still stops every started container, and the epilogue (conversation log /
    state.json / DevelopResult) is skipped. Pins the try/finally teardown
    contract the round-pipeline refactor must preserve — the only exit the
    existing suite never exercised."""
    state = _install_fakes(monkeypatch, config)

    def boom(*args, **kwargs):
        raise RuntimeError("boom in panel")

    # run_panel_round is called directly in the loop body with no local handler,
    # so it reaches only the outer try/finally — a clean injection point that is
    # past both container-start calls.
    monkeypatch.setattr(develop_mod, "run_panel_round", boom)

    with pytest.raises(RuntimeError, match="boom in panel"):
        develop_mod.develop(config)

    # finally tore down every started container exactly once — identity, not just
    # count: a teardown that stopped the coder twice and skipped a reviewer would
    # satisfy a bare count check.
    stopped = state["stopped"]
    assert state["starts"] >= 2  # coder + >=1 reviewer
    assert len(stopped) == state["starts"]
    assert len(stopped) == len(set(stopped))  # each container stopped exactly once
    assert sum(1 for n in stopped if n.endswith("-coder")) == 1  # the coder
    assert any("-review-" in n for n in stopped)  # at least one reviewer
    # The epilogue is skipped: no VERDICT is written on an uncaught exception —
    # but the round boundary is still checkpointed (5dbeb0c8 slice C: a crashed
    # run is precisely the one with no other record, and its commits are on the
    # branch), so state.json exists carrying only that block.
    from lithos_loom.plugins.story_develop import checkpoint as checkpoint_mod

    written = json.loads((config.run_dir / "state.json").read_text())
    assert "status" not in written  # no verdict, no rounds, no cost
    assert set(written) == {checkpoint_mod.CHECKPOINT_KEY}
    assert checkpoint_mod.round_checkpoint(config.run_dir) is not None


def test_candidate_stage_dedups_per_committed_sha(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """#140 dedup: the expensive candidate stage runs at most once per committed
    tree. When the approval branch is re-entered across rounds on the SAME
    ``gated_sha`` (reviews keep passing but a required candidate blocks and no new
    commit lands), the candidate checks are NOT re-run — pins
    ``candidate_ran_for_sha != gated_sha``. Without the guard the candidate would
    fire every round."""
    from dataclasses import replace

    from lithos_loom.plugins.story_develop.check_set import (
        Check,
        CheckResult,
        CheckSetResult,
    )

    fast = Check("lint", "ruff check --x", "required", "fast")
    candidate = Check("coverage", "coverage report", "required", "candidate")
    monkeypatch.setattr(
        check_runner_mod, "build_check_set", lambda config, wt: (fast, candidate)
    )
    calls: list[tuple[int, tuple[str, ...]]] = []

    def fake_run_check_set(config, wt, sha, round_no, checks, gate_ledger=None):
        calls.append((round_no, tuple(c.name for c in checks)))
        return CheckSetResult(
            tuple(
                CheckResult(
                    c,
                    "ran",
                    GateResult(
                        command=c.command,
                        # coverage (candidate) is RED and required -> blocks
                        # approval; lint (fast) is green so only the candidate
                        # holds the run.
                        exit_code=0 if c.name != "coverage" else 1,
                        passed=c.name != "coverage",
                        output_tail="x",
                    ),
                )
                for c in checks
            )
        )

    monkeypatch.setattr(check_runner_mod, "run_check_set", fake_run_check_set)
    # LGTM every round (approval branch entered each round), but the coder commits
    # ONLY in round 1 (source_rounds={1}), so gated_sha never changes: rounds 2/3
    # re-enter approval on the same sha. The blocking candidate can never be
    # fixed -> the run stalls.
    cfg = replace(config, max_rounds=3)
    _install_fakes(monkeypatch, cfg, reviews=[{"text": _LGTM}], source_rounds={1})
    result = develop_mod.develop(cfg)

    assert result.status == "stalled"
    candidate_calls = [(r, n) for r, n in calls if n == ("coverage",)]
    fast_calls = [(r, n) for r, n in calls if n == ("lint",)]
    # candidate ran exactly once (round 1), not on the same-sha re-entries.
    assert candidate_calls == [(1, ("coverage",))]
    # the fast gate likewise runs only on the round that produced a new commit.
    assert fast_calls == [(1, ("lint",))]


def test_candidate_stage_reruns_on_a_new_committed_sha(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """#140 dedup is keyed by the committed sha, NOT a one-shot boolean: when a
    LATER approval candidate lands on a DIFFERENT gated_sha, the candidate stage
    re-runs and approval is gated on the FRESH result. Companion to
    test_candidate_stage_dedups_per_committed_sha — together they pin
    ``candidate_ran_for_sha != gated_sha``. A bare ``candidate_ran`` boolean would
    pass the same-sha dedup half but fail this one (it would approve round 2's new
    tree on round 1's stale RED candidate, or never re-run to clear it)."""
    from dataclasses import replace

    from lithos_loom.plugins.story_develop.check_set import (
        Check,
        CheckResult,
        CheckSetResult,
    )

    fast = Check("lint", "ruff check --x", "required", "fast")
    candidate = Check("coverage", "coverage report", "required", "candidate")
    monkeypatch.setattr(
        check_runner_mod, "build_check_set", lambda config, wt: (fast, candidate)
    )
    calls: list[tuple[int, str, tuple[str, ...]]] = []

    def fake_run_check_set(config, wt, sha, round_no, checks, gate_ledger=None):
        calls.append((round_no, sha, tuple(c.name for c in checks)))
        return CheckSetResult(
            tuple(
                CheckResult(
                    c,
                    "ran",
                    GateResult(
                        command=c.command,
                        # coverage (candidate) blocks in round 1 and clears from
                        # round 2, so approval must wait for the SECOND candidate
                        # run on the new sha — not the stale round-1 result.
                        exit_code=0 if (c.name != "coverage" or round_no >= 2) else 1,
                        passed=c.name != "coverage" or round_no >= 2,
                        output_tail="x",
                    ),
                )
                for c in checks
            )
        )

    monkeypatch.setattr(check_runner_mod, "run_check_set", fake_run_check_set)
    # LGTM every round; the coder commits a DIFFERENT tree each round (default
    # write_source writes "hello round N"), so round 2's approval candidate has a
    # new gated_sha and the guard must let it re-run.
    cfg = replace(config, max_rounds=3)
    _install_fakes(monkeypatch, cfg, reviews=[{"text": _LGTM}])
    result = develop_mod.develop(cfg)

    assert result.status == "approved"
    assert result.rounds == 2  # approved on the round the fresh candidate cleared
    candidate_calls = [(r, sha) for r, sha, n in calls if n == ("coverage",)]
    # candidate re-ran on BOTH committed trees (a boolean guard would skip round 2).
    assert [r for r, _ in candidate_calls] == [1, 2]
    assert candidate_calls[0][1] != candidate_calls[1][1]  # distinct gated_sha


@pytest.mark.parametrize(
    ("verdicts", "status", "blocking"),
    [
        # RED, then fixed by round 2's commit: nothing holds approval any more.
        ([False, True], "approved", []),
        # round 2's panel files a finding, so round 2's tree never got a full
        # build; round 3's GREEN is the only verdict its tree has.
        ([False, None, True], "approved", []),
        # RED throughout: each tree's own failure still blocks, named once.
        ([False, False], "max_rounds", ["repo-parity"]),
    ],
)
def test_a_lone_candidate_check_is_judged_on_the_current_commit_only(
    monkeypatch: pytest.MonkeyPatch,
    config: DevelopConfig,
    verdicts: list[bool | None],
    status: str,
    blocking: list[str],
) -> None:
    """A project whose parity command is its ONLY check has no fast gate to
    replace the check-set on a new commit. An earlier commit's RED must still be
    dropped: kept, it blocks every later round however green the tree is."""
    from dataclasses import replace

    from lithos_loom.plugins.story_develop.check_set import (
        Check,
        CheckResult,
        CheckSetResult,
    )

    parity = Check("repo-parity", "make check", "required", "candidate", raw_exit=True)
    monkeypatch.setattr(check_runner_mod, "build_check_set", lambda cfg, wt: (parity,))
    ran: list[int] = []

    def fake_run_check_set(cfg, wt, sha, round_no, checks, gate_ledger=None):
        ran.append(round_no)
        passed = verdicts[round_no - 1]
        assert checks == (parity,) and passed is not None
        gate = GateResult(
            command=parity.command,
            exit_code=0 if passed else 2,
            passed=passed,
            output_tail="x",
        )
        return CheckSetResult((CheckResult(parity, "ran", gate),))

    monkeypatch.setattr(check_runner_mod, "run_check_set", fake_run_check_set)
    cfg = replace(config, max_rounds=len(verdicts))
    reviews = [{"text": _FINDINGS_MAJOR if v is None else _LGTM} for v in verdicts]
    _install_fakes(monkeypatch, cfg, reviews=reviews)
    result = develop_mod.develop(cfg)

    assert result.status == status
    assert result.rounds == len(verdicts)
    assert ran == [n for n, v in enumerate(verdicts, 1) if v is not None]
    assert [c.name for c in result.blocking_checks] == blocking


# --- converge entry: parameterized loop on an existing PR branch --------------


def test_converge_entry_seeds_round_one_and_reuses_loop(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """converge enters develop() on an EXISTING PR branch via LoopEntry: round-1
    coder gets the cold-start CONVERGE prompt seeded from the intake review, the
    worktree is a committable branch at the PR head, base is the PR merge-base,
    and the round loop is reused verbatim (approves on the fixed head)."""
    from lithos_loom.plugins.story_develop.check_set import (
        Check,
        CheckResult,
        CheckSetResult,
    )
    from lithos_loom.plugins.story_develop.develop import LoopEntry
    from lithos_loom.plugins.story_develop.handoff import Finding
    from lithos_loom.plugins.story_develop.panel import ReviewOutcome
    from lithos_loom.plugins.story_develop.test_gate import GateResult
    from lithos_loom.runner import git, worktree

    # a PR head on top of the base commit
    base = git.base_sha(config.repo)
    (config.repo / "pr.txt").write_text("pr change\n")
    subprocess.run(
        ["git", "add", "-A"], cwd=config.repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "the PR commit"],
        cwd=config.repo,
        check=True,
        capture_output=True,
    )
    head = git.base_sha(config.repo)

    state = _install_fakes(monkeypatch, config, reviews=[{"text": _LGTM}])

    # A concrete intake review (one finding) + a failing intake gate, so the test
    # proves the seed DATA is rendered — not merely that the template is selected.
    intake = [
        ReviewOutcome(
            reviewer="correctness",
            status="FINDINGS",
            passed=False,
            max_severity="major",
            findings=[
                Finding(
                    finding_id="f-001",
                    severity="major",
                    status="open",
                    files=["helper.py:12"],
                    rationale="the helper leaks a file handle on error",
                )
            ],
        )
    ]
    intake_check_set = CheckSetResult(
        results=(
            CheckResult(
                check=Check(
                    name="lint", command="ruff check", state="required", stage="fast"
                ),
                execution_outcome="ran",
                gate=GateResult(
                    command="ruff check",
                    exit_code=1,
                    passed=False,
                    output_tail="2 failed, 10 passed",
                ),
            ),
        )
    )
    entry = LoopEntry(
        worktree_factory=lambda cfg: worktree.create_on_branch(
            cfg.repo, head, cfg.description, parent=cfg.worktree_parent
        ),
        base_override=git.RangeBase(base),
        intake_reviews=intake,
        intake_check_set=intake_check_set,
    )

    result = develop_mod.develop(config, entry=entry)

    assert result.status == "approved"
    # base is the PR merge-base (the override), NOT the worktree HEAD
    assert result.base_sha == base
    # round-1 coder got the CONVERGE cold-start prompt (not coder_init), resume=False
    assert state["coder_calls"][0] == (1, False)
    prompt0 = " ".join(state["coder_prompts"][0].split())  # robust to line-wrapping
    assert "did not author" in prompt0  # converge cold-start, not coder_init/coder_fix
    # the load-bearing seed data is actually wired in, not just the template:
    assert "leaks a file handle" in prompt0  # intake finding (render_panel_findings)
    assert "the PR commit" in prompt0  # PR commit log (git.log_between base..head)
    assert "2 failed" in prompt0  # intake gate summary (render_check_summary)
    # the worktree is a committable real branch at the PR head, not detached.
    # check=True so a failed rev-parse raises instead of yielding "" (which would
    # still satisfy `!= "HEAD"` and false-pass the detachment check).
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=result.worktree,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert branch and branch != "HEAD"


_NO_CHANGE_HANDOFF = (
    "## Status: LGTM\n## Summary\nNothing to change.\n"
    "## External findings\n- f-001: NO CHANGE NEEDED — an approval verdict\n"
)


def _no_change_entry(config: DevelopConfig):
    """A LoopEntry on a PR head one commit past the base whose round-1 coder
    is expected to claim no change (the external-mode #380 shape)."""
    from lithos_loom.plugins.story_develop.develop import LoopEntry
    from lithos_loom.runner import git, worktree

    base = git.base_sha(config.repo)
    (config.repo / "pr.txt").write_text("pr change\n")
    subprocess.run(
        ["git", "add", "-A"], cwd=config.repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "the PR commit"],
        cwd=config.repo,
        check=True,
        capture_output=True,
    )
    head = git.base_sha(config.repo)
    return LoopEntry(
        worktree_factory=lambda cfg: worktree.create_on_branch(
            cfg.repo, head, cfg.description, parent=cfg.worktree_parent
        ),
        base_override=git.RangeBase(base),
        intake_reviews=[],
        intake_check_set=None,
        no_change_claim=lambda round_no: True,
    )


def test_a_no_change_round_one_is_judged_by_the_gate_and_panel(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #396 review (High): in external mode the round-1 coder may commit
    nothing because every injected finding needs no change (#380) — a CLAIM
    about the PR head. The loop admits the empty round and the fast checks +
    the panel judge the unchanged head: approval is the loop's, never the
    coder's word alone."""
    from dataclasses import replace

    cfg = replace(config, test_command="fake-tests")
    state = _install_fakes(
        monkeypatch,
        cfg,
        write_source=False,  # the coder changes nothing
        coder_handoffs={1: _NO_CHANGE_HANDOFF},
        reviews=[{"text": _LGTM}],
    )
    entry = _no_change_entry(cfg)

    result = develop_mod.develop(cfg, entry=entry)

    assert result.status == "approved" and result.rounds == 1
    assert state["gate_calls"]  # the fast checks ran on the unchanged head
    assert [c[0] for c in state["review_calls"]] == [1]  # the panel judged it
    assert _commit_count_since_base(result) == 1  # the PR's own commit only
    # opus round 2 (High): the panel must SEE the claim it is asked to
    # judge — the round-1 reviewer prompt carries the coder's acknowledgement
    # lines, not just its Summary paragraph
    assert "NO CHANGE NEEDED — an approval verdict" in state["review_prompts"][0]


def test_a_no_change_claim_the_panel_rejects_ends_the_run_with_its_rationale(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The regression the review asked for: the panel disagrees with the
    coder's NO CHANGE NEEDED (a real defect mislabelled) — the run is NOT
    approved on the coder's word. The admitted round is a VALIDATION pass,
    not an entry to the fix loop (opus round 2): a rejected claim ends the
    run right there with the panel's rationale, so a trigger that asked for
    nothing never drives paid rounds or unrelated pushes onto a delivered
    PR."""
    state = _install_fakes(
        monkeypatch,
        config,
        write_source=False,
        coder_handoffs={1: _NO_CHANGE_HANDOFF},
        reviews=[{"text": _FINDINGS_MAJOR}],
    )
    entry = _no_change_entry(config)

    result = develop_mod.develop(config, entry=entry)

    assert result.status == "failed" and result.rounds == 1
    assert "rejected the coder's no-change claim" in result.failure_reason
    assert "needs work" in result.failure_reason  # the panel's rationale
    assert [c[0] for c in state["coder_calls"]] == [1]  # no round 2
    assert _commit_count_since_base(result) == 1  # nothing was ever committed


def test_a_no_change_claim_under_a_red_required_check_ends_the_run(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the panel passes but a required check is red on the unchanged head:
    # the floor holds approval, and the validation pass ends the run naming
    # the check rather than looping
    from dataclasses import replace

    cfg = replace(config, test_command="fake-tests")
    _install_fakes(
        monkeypatch,
        cfg,
        write_source=False,
        coder_handoffs={1: _NO_CHANGE_HANDOFF},
        reviews=[{"text": _LGTM}],
        gates=[False],
    )
    entry = _no_change_entry(cfg)

    result = develop_mod.develop(cfg, entry=entry)

    assert result.status == "failed" and result.rounds == 1
    assert "required check" in result.failure_reason
    assert _commit_count_since_base(result) == 1


def _pr_entry(config: DevelopConfig, post_commit_pass):
    """A LoopEntry on a PR head one commit past the base (the converge shape),
    carrying *post_commit_pass* — the S4 resolve-mode regenerate seam."""
    from lithos_loom.plugins.story_develop.develop import LoopEntry
    from lithos_loom.runner import git, worktree

    base = git.base_sha(config.repo)
    (config.repo / "pr.txt").write_text("pr change\n")
    subprocess.run(
        ["git", "add", "-A"], cwd=config.repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "the PR commit"],
        cwd=config.repo,
        check=True,
        capture_output=True,
    )
    head = git.base_sha(config.repo)
    return LoopEntry(
        worktree_factory=lambda cfg: worktree.create_on_branch(
            cfg.repo, head, cfg.description, parent=cfg.worktree_parent
        ),
        base_override=git.RangeBase(base),
        intake_reviews=[],
        intake_check_set=None,
        post_commit_pass=post_commit_pass,
    )


def _regenerate_row(*, passed: bool):
    from lithos_loom.plugins.story_develop.check_set import Check, CheckResult

    return CheckResult(
        check=Check(
            name="regenerate", command="make diagrams", state="required", raw_exit=True
        ),
        execution_outcome="ran",
        gate=GateResult(
            command="make diagrams",
            exit_code=0 if passed else 2,
            passed=passed,
            output_tail="ok" if passed else "guardrail: orphan module src/new.py",
        ),
    )


def test_resolve_mode_cannot_deliver_while_the_regenerate_pass_fails(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #388 review (High): a project need not have a parity / drift check,
    so approving reviewers alone must never seal a tree whose generated paths
    the generator could not rebuild. The pass's red row is a required check:
    every round holds, the next coder prompt carries the generator's output,
    and the run ends unapproved with the check named in the outcome."""
    from lithos_loom.plugins.story_develop.loop_entry import PostCommitOutcome

    cfg = DevelopConfig(
        repo=config.repo,
        description=config.description,
        work_dir=config.work_dir,
        claude_config_dir=config.claude_config_dir,
        max_rounds=2,
    )
    state = _install_fakes(monkeypatch, cfg, reviews=[{"text": _LGTM}])
    seen: list[int] = []

    def failing_pass(wt: Path, round_no: int) -> PostCommitOutcome:
        seen.append(round_no)
        return PostCommitOutcome(row=_regenerate_row(passed=False))

    result = develop_mod.develop(cfg, entry=_pr_entry(cfg, failing_pass))

    assert result.status == "max_rounds"
    assert result.succeeded is False
    assert seen == [1, 2]  # every round commit was passed through the generator
    assert [c.name for c in result.blocking_checks] == ["regenerate"]
    assert result.blocking_checks[0].verdict == "RED"
    assert "regenerate RED (`make diagrams`)" in result.message
    # the round-2 coder was told, with the generator's own output
    prompt1 = state["coder_prompts"][1]
    assert "regenerate gate (FAILED)" in prompt1
    assert "guardrail: orphan module src/new.py" in prompt1


def test_resolve_mode_delivers_once_the_regenerate_pass_goes_green(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fix loop, not a dead end: a later commit the generator accepts
    replaces the red row with a green one and approval seals."""
    from lithos_loom.plugins.story_develop.loop_entry import PostCommitOutcome

    cfg = DevelopConfig(
        repo=config.repo,
        description=config.description,
        work_dir=config.work_dir,
        claude_config_dir=config.claude_config_dir,
        max_rounds=3,
    )
    _install_fakes(monkeypatch, cfg, reviews=[{"text": _LGTM}])

    def recovering_pass(wt: Path, round_no: int) -> PostCommitOutcome:
        return PostCommitOutcome(row=_regenerate_row(passed=round_no >= 2))

    result = develop_mod.develop(cfg, entry=_pr_entry(cfg, recovering_pass))

    assert result.status == "approved"
    assert result.rounds == 2
    assert result.blocking_checks == ()


def test_resolve_mode_ends_infra_failed_when_the_regenerate_pass_cannot_run(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #388 review (High), the other half: a pass that could not run at all
    is no verdict on the tree — the run is terminal ``infra_failed`` with the
    host action, never a delivery and never rounds burnt on the coder."""
    from lithos_loom.plugins.story_develop.loop_entry import PostCommitOutcome

    state = _install_fakes(monkeypatch, config, reviews=[{"text": _LGTM}])

    def dead_pass(wt: Path, round_no: int) -> PostCommitOutcome:
        return PostCommitOutcome(
            infra_error="regenerate pass could not run (`make diagrams`): docker: no",
            host_action="check docker on the host, then complete the gate",
        )

    result = develop_mod.develop(config, entry=_pr_entry(config, dead_pass))

    assert result.status == "infra_failed"
    assert result.succeeded is False
    assert result.rounds == 1
    assert "docker: no" in result.message
    assert result.host_action == "check docker on the host, then complete the gate"
    assert state["review_calls"] == []  # nothing was reviewed


def test_external_ack_contract_rides_into_every_coder_round(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#387: the per-id acknowledgement is answered from the FINAL coder
    handoff, so the contract must reach the round-2+ coder prompt too — not
    only round 1's cold start."""
    state = _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _LGTM}],
    )
    entry = dataclasses.replace(
        _pr_entry(config, None), external_ack="## External findings (ack f-002)"
    )

    result = develop_mod.develop(config, entry=entry)

    assert result.status == "approved" and result.rounds == 2
    assert "ack f-002" in state["coder_prompts"][0]
    assert "ack f-002" in state["coder_prompts"][1]


def test_develop_without_entry_uses_fresh_worktree_off_base(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression guard: entry=None is byte-for-byte the story-develop path —
    round-1 coder gets coder_init (implement the task), not the converge prompt."""
    state = _install_fakes(monkeypatch, config, reviews=[{"text": _LGTM}])
    result = develop_mod.develop(config)
    assert result.status == "approved"
    assert "did not author" not in state["coder_prompts"][0]
    assert "Add a greeting file" in state["coder_prompts"][0]  # coder_init description


# ── out-of-scope deferral (819370e5) ───────────────────────────────────

_FINDINGS_DEFER_F001 = (
    "## Status: FINDINGS\n## Summary\nReal, but not this story's.\n## Findings\n"
    "- finding_id: f-001\n  severity: major\n  status: out-of-scope\n"
    '  files: ["greeting.txt:1"]\n'
    "  deferral_reason: pre-existing on the base; belongs to its own task\n" + _CRITERIA
)


def test_out_of_scope_deferral_approves_and_records(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """The escape end-to-end (819370e5): round 1 files a major finding; round 2
    the reviewer marks it out-of-scope (with the required rationale). The run
    APPROVES — the deferral does not count toward the threshold — and the
    finding is carried on DevelopResult.deferred_findings off the LEDGER, not
    the final round's outcomes (where a resolved finding would be invisible
    to the summary's is_open filter)."""
    _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _FINDINGS_MAJOR}, {"text": _FINDINGS_DEFER_F001}],
    )
    result = develop_mod.develop(config)

    assert result.status == "approved"
    assert result.rounds == 2
    assert len(result.deferred_findings) == 1
    d = result.deferred_findings[0]
    assert d.finding_id == "f-001"
    assert d.severity == "major"
    # PR #342 review P1: the disposition rationale must not overwrite the
    # defect description — the spawned task needs BOTH what the defect is
    # (the round-1 rationale) and why it was deferred.
    assert d.rationale == "needs work"
    assert "pre-existing on the base" in d.deferral_reason
    assert d.files == ("greeting.txt:1",)


# --- slice B: infra reactions end to end ------------------------------------


def test_transient_auth_failure_is_retried_and_the_run_delivers(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    """The 2026-09-12 loss, replayed: one auth death, a 20 s backoff, the
    resumed turn finishes, review approves — no human involved."""
    state = _install_fakes(
        monkeypatch, config, coder_results=["auth", "ok"], reviews=[{"text": _LGTM}]
    )
    result = develop_mod.develop(config)

    assert result.status == "approved"
    assert state["sleeps"] == [20.0]
    assert state["coder_calls"] == [(1, False), (1, False)]  # no transcript -> fresh
    assert _commit_count_since_base(result) == 1


def test_persistent_auth_failure_ends_infra_failed(
    monkeypatch: pytest.MonkeyPatch, config: DevelopConfig
) -> None:
    state = _install_fakes(monkeypatch, config, coder_results=["auth"])
    result = develop_mod.develop(config)

    assert result.status == "infra_failed"
    assert result.approved is False
    assert state["sleeps"] == [20.0]
    assert state["coder_calls"] == [(1, False), (1, False)]
    assert state["review_calls"] == []
    assert result.failure_reason.startswith(
        "round 1: coder auth_failed persisted after 2 attempts"
    )
    assert "complete the gate" not in result.failure_reason
    assert "complete the gate" in result.host_action
    assert result.message.startswith("INFRA FAILURE: ")
    assert result.host_action in result.message
    assert "sessions + handoffs preserved" in result.message


# --- R5a: approval carries a verified acceptance-criteria map ----------------

_CODER_TWO_CRITERIA = (
    "## Status: LGTM\n## Summary\nRound 1: did the work.\n"
    "## Criteria\n"
    "- id: AC-1\n  criterion: add a greeting file\n  evidence: greeting.txt\n"
    "  test: tests/test_greeting.py::test_exists\n"
    "- id: AC-2\n  criterion: the greeting says hello\n  evidence: greeting.txt:1\n"
    "  test: none: wording, read in the diff\n"
)
_BARE_LGTM = "## Status: LGTM\n## Summary\nLooks correct and complete.\n"


def test_the_coders_criteria_map_reaches_and_binds_the_round_one_review(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5a: the round-1 reviewer sees the coder's map, and an LGTM that skips
    one of its ids is corrected before the run may approve."""
    full = _LGTM + (
        "- id: AC-2\n  criterion: the greeting says hello\n"
        "  evidence: greeting.txt:1\n  test: none: wording\n  verdict: met\n"
    )
    state = _install_fakes(
        monkeypatch,
        config,
        coder_handoffs={1: _CODER_TWO_CRITERIA},
        reviews=[{"text": _LGTM, "retry_text": full}],
    )

    result = develop_mod.develop(config)

    assert result.status == "approved"
    first = state["review_prompts"][0]
    assert "Criteria map (the coder's claims)" in first
    assert "AC-2" in first
    # quoted as agent input, like the coder's decision text
    assert "criterion> the greeting says hello" in first
    corrections = [p for p in state["review_prompts"] if "was not valid" in p]
    assert corrections and "AC-2" in corrections[0]


def test_an_lgtm_that_never_maps_its_criteria_fails_the_run(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5a: 'approved' always carries a map — a reviewer that will not write
    one is a malformed handoff (one correction, then invalid)."""
    _install_fakes(
        monkeypatch,
        config,
        reviews=[{"text": _BARE_LGTM, "retry_text": _BARE_LGTM}],
    )

    result = develop_mod.develop(config)

    assert result.status == "failed"


# --- R1: the operational model in the coder prompts --------------------------

_LOOM_SCOPE = (
    "Single operator. `lithos-loom develop …` and other hand-run commands are run "
    "by that operator, one at a time. Out of the model: a second host or a second "
    "daemon, two concurrent invocations of the same hand-run command, and a Lithos "
    "outage longer than the claim TTL."
)


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_story_develop_coder_prompts_carry_the_model_and_the_decision_route(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    cfg = replace(config, review_scope=_LOOM_SCOPE)
    state = _install_fakes(
        monkeypatch, cfg, reviews=[{"text": _FINDINGS_MAJOR}, {"text": _LGTM}]
    )

    develop_mod.develop(cfg)

    init, fix = state["coder_prompts"][0], state["coder_prompts"][1]
    assert _LOOM_SCOPE in init and "do not add protocol" in init
    assert "{review_scope}" not in init
    assert _LOOM_SCOPE in fix
    flat = _flat(fix)
    assert "Mark it `needs-decision`" in flat
    assert "in scope for" in flat
    assert "{scope_route}" not in fix


def test_converge_coder_prompt_routes_out_of_model_findings_to_a_dispute(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Converge has no operator gate behind it (decisions disabled): the exit
    # for an out-of-model finding is a dispute quoting the model.
    from dataclasses import replace

    cfg = replace(config, test_command="fake-tests", review_scope=_LOOM_SCOPE)
    state = _install_fakes(
        monkeypatch,
        cfg,
        write_source=False,
        coder_handoffs={1: _NO_CHANGE_HANDOFF},
        reviews=[{"text": _LGTM}],
    )

    develop_mod.develop(cfg, entry=_no_change_entry(cfg))

    flat = _flat(state["coder_prompts"][0])
    assert _LOOM_SCOPE in flat
    assert "mark it `disputed`" in flat
    assert "quote the operational model line" in flat
    assert "Mark it `needs-decision`" not in flat


def test_unset_scope_leaves_the_coder_prompts_unchanged(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _install_fakes(
        monkeypatch, config, reviews=[{"text": _FINDINGS_MAJOR}, {"text": _LGTM}]
    )

    develop_mod.develop(config)

    for prompt in state["coder_prompts"]:
        assert "Operational model" not in prompt
        assert "{review_scope}" not in prompt and "{scope_route}" not in prompt


_TRIPLE_FAILURE = (
    "## Status: FINDINGS\n## Summary\nResume settlement.\n## Findings\n"
    "- finding_id:\n  severity: critical\n  status: open\n"
    '  files: ["src/lithos_loom/plugins/story_develop/resume.py:200"]\n'
    "  rationale: an infra death, then the resumed run ends interrupted, then a "
    "scheduled usage retry that is not a resumed_from successor, then a second "
    "infra death leaves the resume chain unsettled\n"
)


def test_regression_a1817376_an_in_model_contract_depth_is_a_decision(
    config: DevelopConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1 fixture, run a1817376 (#433 remediation, $102, max_rounds): the late
    findings were IN the model — the story is about surviving infra deaths —
    but asked how deep the resume contract goes (a triple-failure lifecycle).
    The coder's exit is a needs-decision naming that depth, and the reviewer
    keeps full severity for a lifecycle the criteria name."""
    from dataclasses import replace

    cfg = replace(config, review_scope=_LOOM_SCOPE)
    state = _install_fakes(
        monkeypatch, cfg, reviews=[{"text": _TRIPLE_FAILURE}, {"text": _LGTM}]
    )

    develop_mod.develop(cfg)

    fix = _flat(state["coder_prompts"][1])
    assert "a scheduled usage retry that is not a resumed_from successor" in fix
    assert "how deep an in-model contract goes" in fix
    assert "How deep does <contract> go" in fix
    review = _flat(state["review_prompts"][-1])
    assert (
        "including a lifecycle the acceptance criteria describe — "
        "keeps its full severity" in review
    )


@pytest.mark.parametrize(
    ("template", "extra", "decisions", "route"),
    [
        (
            "resume_coder_init.md",
            {"description": "the story", "resume_brief": "resume here"},
            True,
            "Mark it `needs-decision`",
        ),
        (
            "resolve_coder_init.md",
            {"conflict_brief": "the conflicted paths"},
            False,
            None,  # merge-conflict resolution: the model, no finding route
        ),
    ],
)
def test_resume_and_resolve_coder_prompts_carry_the_model(
    config: DevelopConfig,
    monkeypatch: pytest.MonkeyPatch,
    template: str,
    extra: dict,
    decisions: bool,
    route: str | None,
) -> None:
    from dataclasses import replace

    cfg = replace(config, test_command="fake-tests", review_scope=_LOOM_SCOPE)
    state = _install_fakes(
        monkeypatch,
        cfg,
        write_source=False,
        coder_handoffs={1: _NO_CHANGE_HANDOFF},
        reviews=[{"text": _LGTM}],
    )
    entry = replace(
        _no_change_entry(cfg),
        coder_init_template=template,
        coder_init_extra=extra,
        decisions_enabled=decisions,
    )

    develop_mod.develop(cfg, entry=entry)

    prompt = state["coder_prompts"][0]
    assert _LOOM_SCOPE in prompt
    assert "{review_scope}" not in prompt and "{scope_route}" not in prompt
    if route:
        assert route in _flat(prompt)
    else:
        assert "A finding outside the operational model" not in prompt
