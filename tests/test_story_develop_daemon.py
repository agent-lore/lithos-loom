"""Tests for story-develop daemon mode (T10).

Covers the three ``daemon_io`` concerns — task.json parsing, the
project-context config lookup contract, result.json construction — plus the
``__main__`` daemon-mode wiring. Every produced result payload is validated
against ``src/lithos_loom/result-schema.json`` via the runner's own validator, so the
plugin and the runner cannot drift apart silently.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lithos_loom.lithos_client import Note
from lithos_loom.plugin_runner import validate_result_schema
from lithos_loom.plugins.story_develop.config import ReviewerSpec
from lithos_loom.plugins.story_develop.daemon_io import (
    BUILTIN_REVIEWERS,
    EXIT_BAD_INPUT,
    EXIT_FAILED,
    EXIT_INTERRUPTED,
    EXIT_SUCCEEDED,
    ProjectDevelopSettings,
    apply_cli_fallbacks,
    apply_review_profile,
    apply_tool_default_models,
    build_result_payload,
    load_review_profile_policy,
    load_tool_default_models,
    read_task_payload,
    resolve_project_settings,
)
from lithos_loom.plugins.story_develop.develop import DevelopResult
from tests.support import FakeLithosClient, make_note


@pytest.fixture(autouse=True)
def _default_models_for_daemon_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    # #304: daemon-mode main() fails closed when an agent resolves to no
    # explicit model, so every test that reaches the config build needs
    # per-tool defaults; tests exercising the policy itself re-patch this.
    from lithos_loom.plugins.story_develop import __main__ as main_mod

    monkeypatch.setattr(
        main_mod,
        "load_tool_default_models",
        lambda: ({"claude": "test-claude-model", "codex": "test-codex-model"}, ()),
    )


# ── read_task_payload ──────────────────────────────────────────────────


def _write_task_json(path: Path, task: dict[str, Any]) -> Path:
    path.write_text(json.dumps({"task": task}), encoding="utf-8")
    return path


def test_the_published_payload_carries_everything_the_brief_needs(
    tmp_path: Path,
) -> None:
    """Cross-module contract: what the event stream PUBLISHES must satisfy what
    the daemon brief READS.

    The route-runner writes the SSE payload verbatim as ``task.json``, so these
    two ends are a pair — and every other test here hand-writes a payload with
    a ``description`` the real projection did not emit. That fixture divergence
    is exactly why the daemon shipped title-only briefs: both halves passed,
    the relationship was never tested. Build the payload with the real
    projection, not by hand.
    """
    from lithos_loom.lithos_client import Task
    from lithos_loom.sources.lithos_event_stream import _event_payload

    body = "Render all four states. Acceptance: all four branches render."
    payload = _event_payload(
        Task(
            id="t-1",
            title="T1-S12: Empty/degraded states",
            status="open",
            tags=("trigger:story-develop",),
            metadata={},
            claims=(),
            description=body,
        )
    )
    ctx = read_task_payload(_write_task_json(tmp_path / "task.json", dict(payload)))

    assert ctx.title == "T1-S12: Empty/degraded states"
    assert ctx.description == body
    # The brief the coder is handed — and, via effective_acceptance_criteria,
    # the criteria the panel reviews against — must not collapse to the title.
    assert ctx.task_text == f"T1-S12: Empty/degraded states\n\n{body}"
    assert ctx.task_text != ctx.title


def test_read_task_payload_extracts_context(tmp_path: Path) -> None:
    p = _write_task_json(
        tmp_path / "task.json",
        {
            "id": "t-1",
            "title": "Add a flag",
            "description": "Body.",
            "metadata": {
                "project": "lithos-loom",
                "acceptance_criteria": "must have tests",
            },
        },
    )
    ctx = read_task_payload(p)
    assert ctx.task_id == "t-1"
    assert ctx.task_text == "Add a flag\n\nBody."
    assert ctx.acceptance_criteria == "must have tests"
    assert ctx.metadata["project"] == "lithos-loom"


def test_read_task_payload_blank_ac_is_none(tmp_path: Path) -> None:
    p = _write_task_json(
        tmp_path / "task.json",
        {"id": "t-1", "title": "T", "metadata": {"acceptance_criteria": "  "}},
    )
    assert read_task_payload(p).acceptance_criteria is None


@pytest.mark.parametrize(
    "task",
    [
        {"title": "no id"},
        {"id": "t-1"},  # no title
    ],
)
def test_read_task_payload_rejects_incomplete_task(
    tmp_path: Path, task: dict[str, Any]
) -> None:
    p = _write_task_json(tmp_path / "task.json", task)
    with pytest.raises(ValueError):
        read_task_payload(p)


def test_read_task_payload_rejects_missing_task_key(tmp_path: Path) -> None:
    p = tmp_path / "task.json"
    p.write_text(json.dumps({"not_task": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="task"):
        read_task_payload(p)


def test_read_task_payload_rejects_invalid_json(tmp_path: Path) -> None:
    p = tmp_path / "task.json"
    p.write_text("{nope", encoding="utf-8")
    with pytest.raises(ValueError):
        read_task_payload(p)


# ── resolve_project_settings ───────────────────────────────────────────


def _ctx_note(path: str, metadata: dict[str, Any]) -> Note:
    """A project-context doc seed for :class:`FakeLithosClient`.

    ``note_read`` matches by ``path`` and ``note_list`` filters on the
    ``project-context`` tag, so the seed carries both. The note id is the path
    (paths are unique) so ``note_list`` fallback candidates never collide.
    """
    return make_note(path, path=path, metadata=metadata, tags=("project-context",))


@dataclass
class _ContextSeed:
    """Mutable seed for the ``fake_client`` fixture: the canonical-path context
    doc (``note``), the fallback ``note_list`` candidates (``listing``), and an
    optional failure injected on ``async with`` entry (``fail_connect``)."""

    note: Note | None = None
    listing: list[Note] = field(default_factory=list)
    fail_connect: BaseException | None = None


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> _ContextSeed:
    """Patch ``daemon_io.LithosClient`` to yield a seeded ``FakeLithosClient``.

    Tests set ``.note`` / ``.listing`` / ``.fail_connect`` on the returned seed;
    each ``resolve_project_settings`` run then builds a fresh fake from the
    seed's current state.
    """
    seed = _ContextSeed()

    def _build(*_a: Any, **_k: Any) -> FakeLithosClient:
        notes = tuple(n for n in (seed.note, *seed.listing) if n is not None)
        return FakeLithosClient(notes=notes, fail_connect=seed.fail_connect)

    monkeypatch.setattr(
        "lithos_loom.plugins.story_develop.daemon_io.LithosClient", _build
    )
    return seed


def test_resolve_no_project_slug_uses_builtin_with_friction() -> None:
    settings = resolve_project_settings("http://x", {})
    assert settings.reviewers == BUILTIN_REVIEWERS
    assert any("metadata.project" in f for f in settings.frictions)


# ── Review Profile resolution (#139) ───────────────────────────────────


def test_resolve_review_profile_from_project(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_review_profile": "  thorough  "},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.review_profile_project == "thorough"


def test_resolve_invalid_review_profile_frictioned(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_review_profile": 123},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.review_profile_project is None
    assert any("develop_review_profile" in f for f in settings.frictions)


def test_resolve_review_profile_task_layer_rejected_structurally(
    fake_client,
) -> None:
    # PR #360 re-review 4: a malformed TASK profile must leave the same record
    # as a malformed project one — a friction and the key in rejected_keys —
    # never a silent fall-through to the inherited profile.
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_review_profile": "minimal"},
    )
    settings = resolve_project_settings(
        "http://x", {"project": "loom", "develop_review_profile": 123}
    )
    assert settings.review_profile_project == "minimal"
    assert settings.review_profile_task is None
    assert "develop_review_profile" in settings.rejected_keys
    assert any(
        f.startswith("task metadata.develop_review_profile:")
        for f in settings.frictions
    )


def test_apply_review_profile_precedence_task_project_host() -> None:
    # task wins over project + host
    s = apply_review_profile(
        ProjectDevelopSettings(
            review_profile_project="minimal", review_profile_task="thorough"
        ),
        host_default="standard",
        unknown_profile="halt",
    )
    assert s.review_profile == "thorough"
    assert s.review_profile_halt is False
    assert s.frictions == ()
    # project (settings layer) wins when the task is unset
    s = apply_review_profile(
        ProjectDevelopSettings(review_profile_project="minimal"),
        host_default="standard",
        unknown_profile="halt",
    )
    assert s.review_profile == "minimal"
    # host wins when task + project are both unset
    s = apply_review_profile(
        ProjectDevelopSettings(), host_default="thorough", unknown_profile="halt"
    )
    assert s.review_profile == "thorough"


def test_apply_review_profile_unknown_name_halts() -> None:
    s = apply_review_profile(
        ProjectDevelopSettings(review_profile_task="thorogh"),
        host_default=None,
        unknown_profile="halt",
    )
    assert s.review_profile_halt is True
    assert any("thorogh" in f for f in s.frictions)


def test_apply_review_profile_unset_inherits_standard_silently() -> None:
    s = apply_review_profile(
        ProjectDevelopSettings(), host_default=None, unknown_profile="halt"
    )
    assert s.review_profile == "standard"
    assert s.review_profile_halt is False
    assert s.frictions == ()


def test_load_review_profile_policy_reads_host_config(monkeypatch) -> None:
    fake_cfg = SimpleNamespace(
        story_develop=SimpleNamespace(
            default_review_profile="thorough", unknown_profile="strongest"
        )
    )
    monkeypatch.setattr("lithos_loom.config.load_config", lambda: fake_cfg)
    default, policy, frictions = load_review_profile_policy()
    assert default == "thorough"
    assert policy == "strongest"
    assert frictions == ()


def test_load_review_profile_policy_no_section_defaults(monkeypatch) -> None:
    monkeypatch.setattr(
        "lithos_loom.config.load_config", lambda: SimpleNamespace(story_develop=None)
    )
    default, policy, frictions = load_review_profile_policy()
    assert default is None
    assert policy == "halt"
    assert frictions == ()


# ── profile_panel + apply_review_profile_panel (#140 slice 2) ──────────────


def _names(specs) -> list[str]:
    return [s.name for s in specs]


def test_profile_panel_standard_is_correctness_and_security() -> None:
    from lithos_loom.plugins.story_develop.daemon_io import profile_panel
    from lithos_loom.plugins.story_develop.personas import canonical_personas

    frictions: list[str] = []
    panel = profile_panel("standard", frictions)
    # full ReviewerSpec equality: the personas' baked-in specs come through verbatim.
    assert panel == (
        canonical_personas()["correctness"],
        canonical_personas()["security"],
    )
    assert frictions == []


def test_profile_panel_thorough_is_the_five_personas() -> None:
    from lithos_loom.plugins.story_develop.daemon_io import profile_panel

    frictions: list[str] = []
    panel = profile_panel("thorough", frictions)
    assert panel is not None
    assert _names(panel) == [
        "correctness",
        "security",
        "architecture",
        "test-quality",
        "dependency-hygiene",
    ]
    assert frictions == []


def test_profile_panel_minimal_is_gate_only_none_with_friction() -> None:
    from lithos_loom.plugins.story_develop.daemon_io import profile_panel

    frictions: list[str] = []
    panel = profile_panel("minimal", frictions)
    assert panel is None  # gate-only -> caller keeps its default this slice
    assert frictions and "gate-only" in frictions[0].lower()


def test_profile_panel_skips_unknown_persona_with_friction(monkeypatch) -> None:
    # Defensive: a profile persona missing from the registry is skipped + frictioned.
    from lithos_loom.plugins.story_develop.daemon_io import (
        canonical_personas,
        profile_panel,
    )

    trimmed = {k: v for k, v in canonical_personas().items() if k != "security"}
    # Patch where profile_panel resolves the registry — its DEFINING module's globals
    # (daemon_io), not this test's namespace — so the trim actually takes effect.
    monkeypatch.setattr(
        "lithos_loom.plugins.story_develop.daemon_io.canonical_personas",
        lambda: trimmed,
    )
    frictions: list[str] = []
    panel = profile_panel("standard", frictions)
    assert _names(panel) == ["correctness"]  # security dropped
    assert any("security" in f for f in frictions)


def test_apply_review_profile_panel_substitutes_when_builtin() -> None:
    from lithos_loom.plugins.story_develop.daemon_io import apply_review_profile_panel

    s = ProjectDevelopSettings(review_profile="standard")  # reviewers == BUILTIN
    out = apply_review_profile_panel(s)
    assert _names(out.reviewers) == ["correctness", "security"]


def test_apply_review_profile_panel_preserves_explicit_selection() -> None:
    from lithos_loom.plugins.story_develop.daemon_io import apply_review_profile_panel

    explicit = (ReviewerSpec(name="security", block_threshold="minor"),)
    s = ProjectDevelopSettings(review_profile="standard", reviewers=explicit)
    out = apply_review_profile_panel(s)
    assert out.reviewers == explicit  # explicit wins; not escalated this slice


def test_apply_review_profile_panel_minimal_keeps_builtin_with_friction() -> None:
    from lithos_loom.plugins.story_develop.daemon_io import apply_review_profile_panel

    s = ProjectDevelopSettings(review_profile="minimal")  # reviewers == BUILTIN
    out = apply_review_profile_panel(s)
    assert out.reviewers is BUILTIN_REVIEWERS
    assert any("gate-only" in f.lower() for f in out.frictions)


def test_apply_review_profile_panel_noop_on_halt() -> None:
    from lithos_loom.plugins.story_develop.daemon_io import apply_review_profile_panel

    s = ProjectDevelopSettings(review_profile="standard", review_profile_halt=True)
    out = apply_review_profile_panel(s)
    assert out.reviewers is BUILTIN_REVIEWERS  # untouched on a fail-closed halt


def test_apply_review_profile_panel_skips_invalid_explicit_selection() -> None:
    from lithos_loom.plugins.story_develop.daemon_io import apply_review_profile_panel

    # An explicit-but-invalid selection resolved to the BUILTIN sentinel, but
    # `reviewers_explicit` records the attempt -> the profile panel must NOT
    # substitute (it stays the built-in single reviewer, matching the 'using
    # built-in' friction; the contract is panel-only-when-no-config).
    s = ProjectDevelopSettings(review_profile="standard", reviewers_explicit=True)
    out = apply_review_profile_panel(s)
    assert out.reviewers is BUILTIN_REVIEWERS


def test_resolve_lithos_unreachable_degrades(fake_client) -> None:
    fake_client.fail_connect = ConnectionError("lithos down")
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.reviewers == BUILTIN_REVIEWERS
    assert any("cannot read project-context" in f for f in settings.frictions)
    # PR #348 review F3: a FAILED read is not "read fine and unset" — the doc
    # may hold an explicit opt-out we could not see, and spend dials (the
    # Copilot request) must fail closed on it. A readable ABSENCE stays the
    # documented default (context_read_failed False below).
    assert settings.context_read_failed is True


def test_resolve_missing_doc_is_not_a_read_failure(fake_client) -> None:
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert any("no project-context doc" in f for f in settings.frictions)
    assert settings.context_read_failed is False


def test_resolve_task_metadata_survives_missing_doc_and_missing_slug(
    fake_client,
) -> None:
    """PR #348 re-review 2: the task's own metadata is in hand on EVERY path —
    an explicit task-level develop_copilot_review must win over the route
    flag even when no project doc (or no project slug) exists. The early
    degraded returns used to drop task metadata entirely."""
    # No context doc, task opts out explicitly.
    settings = resolve_project_settings(
        "http://x", {"project": "loom", "develop_copilot_review": False}
    )
    assert settings.copilot_review is False

    # No project slug at all, task opts in explicitly.
    settings = resolve_project_settings("http://x", {"develop_copilot_review": True})
    assert settings.copilot_review is True

    # Read FAILURE: the task's explicit value still wins (task metadata is
    # unaffected by the doc fetch); only the unset case fails closed.
    fake_client.fail_connect = ConnectionError("lithos down")
    settings = resolve_project_settings(
        "http://x", {"project": "loom", "develop_copilot_review": True}
    )
    assert settings.copilot_review is True
    assert settings.context_read_failed is True


def test_resolve_no_context_doc_degrades(fake_client) -> None:
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.reviewers == BUILTIN_REVIEWERS
    assert any("no project-context doc" in f for f in settings.frictions)


def test_resolve_falls_back_to_smallest_tagged_doc(fake_client) -> None:
    fake_client.listing = [
        _ctx_note(
            "projects/loom/b-context.md",
            {"develop_default_reviewers": ["never-this"]},
        ),
        _ctx_note(
            "projects/loom/a-context.md",
            {
                "develop_reviewers": [{"name": "security"}],
                "develop_default_reviewers": ["security"],
            },
        ),
    ]
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert [s.name for s in settings.reviewers] == ["security"]


def test_resolve_stale_doc_without_keys_is_builtin_no_friction(fake_client) -> None:
    """Enabling story-develop on a project is purely additive (contract #5)."""
    fake_client.note = _ctx_note("projects/loom/loom-project-context.md", {})
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.reviewers == BUILTIN_REVIEWERS
    assert settings.frictions == ()


def test_resolve_pool_without_defaults_is_builtin(fake_client) -> None:
    """Opting a reviewer into the pool does not auto-run it (contract #3/#5)."""
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_reviewers": [{"name": "security", "block_threshold": "minor"}]},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.reviewers == BUILTIN_REVIEWERS


def test_resolve_selects_canonical_persona_by_name(fake_client) -> None:
    # A name in develop_default_reviewers that is NOT in the project's explicit
    # pool resolves from the canonical registry (#137) — no prompt redefinition.
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_default_reviewers": ["correctness", "security"]},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert [s.name for s in settings.reviewers] == ["correctness", "security"]
    sec = next(s for s in settings.reviewers if s.name == "security")
    assert sec.tool == "claude"
    assert sec.block_threshold == "minor"
    assert sec.effort == "xhigh"
    assert sec.system_prompt is not None and "OWASP" in sec.system_prompt
    corr = next(s for s in settings.reviewers if s.name == "correctness")
    assert corr.tool == "codex"


def test_resolve_explicit_pool_entry_overrides_canonical(fake_client) -> None:
    # A project pool entry with a canonical name wins over the canonical persona.
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {
            "develop_reviewers": [{"name": "security", "block_threshold": "major"}],
            "develop_default_reviewers": ["security"],
        },
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    (sec,) = settings.reviewers
    assert sec.block_threshold == "major"  # project override, not canonical minor
    assert sec.system_prompt is None  # the explicit entry carried no prompt


def test_resolve_unknown_non_canonical_name_falls_back(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_default_reviewers": ["no-such-persona"]},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.reviewers == BUILTIN_REVIEWERS
    assert any("unknown reviewer" in f for f in settings.frictions)
    # #140 slice 2 (review fix): a selection WAS attempted (even if it resolved to no
    # known reviewers), so the profile panel must NOT replace the built-in fallback.
    assert settings.reviewers_explicit is True


def test_resolve_no_reviewer_config_is_not_explicit(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_coder": {"tool": "claude"}},  # no reviewer keys at all
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.reviewers == BUILTIN_REVIEWERS
    assert settings.reviewers_explicit is False  # nothing selected -> profile drives


def test_resolve_explicit_selection_is_marked_explicit(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_default_reviewers": ["security"]},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert _names(settings.reviewers) == ["security"]
    assert settings.reviewers_explicit is True


def test_resolve_full_config_with_task_override(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {
            "develop_reviewers": [
                {"name": "code-quality"},
                {"name": "security", "block_threshold": "minor"},
            ],
            "develop_default_reviewers": ["code-quality"],
            "develop_coder": {"tool": "claude"},
            "develop_fallback_chain": ["codex"],
            "develop_max_rounds": 3,
            "develop_max_cost_usd": 10,
        },
    )
    settings = resolve_project_settings(
        "http://x", {"project": "loom", "reviewers": ["security"]}
    )
    assert [s.name for s in settings.reviewers] == ["security"]
    assert settings.reviewers[0].block_threshold == "minor"
    assert settings.coder == "claude"
    assert settings.fallback_chain == ("codex",)
    assert settings.max_rounds == 3
    assert settings.max_cost_usd == 10.0
    assert settings.frictions == ()


def test_resolve_coder_model_and_effort_from_project(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_coder": {"tool": "claude", "model": "opus", "effort": "high"}},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.coder_model == "opus"
    assert settings.coder_effort == "high"
    assert settings.frictions == ()


def test_resolve_coder_model_without_tool_keeps_default_tool(fake_client) -> None:
    """develop_coder = {model = ...} is valid — tool stays the default, no friction."""
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_coder": {"model": "sonnet"}},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.coder == "claude"  # default
    assert settings.coder_model == "sonnet"
    assert settings.frictions == ()


def test_resolve_task_override_beats_project_coder_model(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_coder": {"model": "opus", "effort": "high"}},
    )
    settings = resolve_project_settings(
        "http://x",
        {"project": "loom", "develop_model": "haiku", "develop_effort": "low"},
    )
    assert settings.coder_model == "haiku"  # per-task wins
    assert settings.coder_effort == "low"
    assert settings.frictions == ()


def test_resolve_reviewer_model_and_effort_flow_through_pool(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {
            "develop_reviewers": [
                {"name": "security", "model": "opus", "effort": "xhigh"}
            ],
            "develop_default_reviewers": ["security"],
        },
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    (sec,) = settings.reviewers
    assert sec.model == "opus" and sec.effort == "xhigh"


def test_resolve_invalid_coder_model_effort_frictioned(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_coder": {"model": "", "effort": "ultra"}},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.coder_model is None
    assert settings.coder_effort is None
    joined = "\n".join(settings.frictions)
    assert "develop_coder.model" in joined
    assert "develop_coder.effort" in joined


def test_resolve_invalid_task_override_keeps_project_default(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_coder": {"model": "opus"}},
    )
    settings = resolve_project_settings(
        "http://x", {"project": "loom", "develop_model": ""}
    )
    assert settings.coder_model == "opus"  # bad override ignored, default kept
    assert any("develop_model" in f for f in settings.frictions)


def test_resolve_image_from_project(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_image": "ghcr.io/acme/dev:2026-06"},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.image == "ghcr.io/acme/dev:2026-06"
    assert settings.frictions == ()


def test_resolve_image_defaults_none_without_key(fake_client) -> None:
    fake_client.note = _ctx_note("projects/loom/loom-project-context.md", {})
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.image is None


def test_resolve_task_image_override_beats_project(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_image": "ghcr.io/acme/dev:2026-06"},
    )
    settings = resolve_project_settings(
        "http://x",
        {"project": "loom", "develop_image": "ghcr.io/acme/dev-cuda:2026-06"},
    )
    assert settings.image == "ghcr.io/acme/dev-cuda:2026-06"  # per-task wins
    assert settings.frictions == ()


def test_resolve_invalid_project_image_frictioned(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_image": ""},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.image is None
    assert any("develop_image" in f for f in settings.frictions)


def test_resolve_invalid_task_image_keeps_project_default(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_image": "ghcr.io/acme/dev:2026-06"},
    )
    settings = resolve_project_settings(
        "http://x", {"project": "loom", "develop_image": 7}
    )
    assert settings.image == "ghcr.io/acme/dev:2026-06"  # bad override ignored
    assert any("task metadata.develop_image" in f for f in settings.frictions)


# --- develop_test_command / develop_test_gate (#127; block_on_red removed #140) ---


def test_resolve_test_gate_keys_default_none(fake_client) -> None:
    fake_client.note = _ctx_note("projects/loom/loom-project-context.md", {})
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.test_command is None
    assert settings.test_gate is None


def test_resolve_test_command_from_project(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_test_command": "make check"},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.test_command == "make check"
    assert settings.frictions == ()


def test_resolve_task_test_command_override_beats_project(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_test_command": "make check"},
    )
    settings = resolve_project_settings(
        "http://x", {"project": "loom", "develop_test_command": "pytest -q"}
    )
    assert settings.test_command == "pytest -q"  # per-task wins
    assert settings.frictions == ()


def test_resolve_invalid_test_command_frictioned(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_test_command": ""},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.test_command is None
    assert any("develop_test_command" in f for f in settings.frictions)


def test_resolve_test_gate_from_project(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_test_gate": False},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.test_gate is False
    assert settings.frictions == ()


def test_resolve_task_test_gate_override_beats_project(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_test_gate": True},
    )
    settings = resolve_project_settings(
        "http://x", {"project": "loom", "develop_test_gate": False}
    )
    assert settings.test_gate is False  # per-task wins
    assert settings.frictions == ()


def test_resolve_invalid_test_gate_frictioned(fake_client) -> None:
    # TOML ``1`` / ``"yes"`` are not booleans — a mistyped flag frictions
    # rather than silently coercing.
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_test_gate": "yes"},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.test_gate is None
    assert any("develop_test_gate" in f for f in settings.frictions)


def test_resolve_deprecated_block_on_red_frictioned(fake_client) -> None:
    # #140: `develop_block_on_red` is removed (the `test` check's blocking is the
    # review profile's). A lingering key is inert but surfaces a deprecation friction
    # so the behaviour change is not silent.
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {"develop_block_on_red": True},
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert any(
        "develop_block_on_red" in f and "removed" in f for f in settings.frictions
    )


def test_resolve_unknown_override_name_skipped_with_friction(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {
            "develop_reviewers": [{"name": "code-quality"}],
            "develop_default_reviewers": ["code-quality"],
        },
    )
    settings = resolve_project_settings(
        "http://x", {"project": "loom", "reviewers": ["nonesuch", "code-quality"]}
    )
    assert [s.name for s in settings.reviewers] == ["code-quality"]
    assert any("nonesuch" in f for f in settings.frictions)


def test_resolve_all_unknown_selection_falls_back_to_builtin(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {
            "develop_reviewers": [{"name": "code-quality"}],
            "develop_default_reviewers": ["nonesuch"],
        },
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert settings.reviewers == BUILTIN_REVIEWERS
    assert any("resolved to no known reviewers" in f for f in settings.frictions)


def test_resolve_invalid_pool_entry_and_ceilings_frictioned(fake_client) -> None:
    fake_client.note = _ctx_note(
        "projects/loom/loom-project-context.md",
        {
            "develop_reviewers": [
                {"name": "BAD NAME"},
                {"name": "code-quality"},
            ],
            "develop_default_reviewers": ["code-quality"],
            "develop_coder": "claude",  # not an object
            "develop_max_rounds": 0,
            "develop_max_cost_usd": -1,
        },
    )
    settings = resolve_project_settings("http://x", {"project": "loom"})
    assert [s.name for s in settings.reviewers] == ["code-quality"]
    assert settings.max_rounds is None
    assert settings.max_cost_usd is None
    joined = "\n".join(settings.frictions)
    assert "invalid reviewer entry" in joined
    assert "develop_coder" in joined
    assert "develop_max_rounds" in joined
    assert "develop_max_cost_usd" in joined


# ── apply_cli_fallbacks ────────────────────────────────────────────────


def _fb(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = dict(
        coder_model=None,
        coder_effort=None,
        reviewer_model=None,
        reviewer_effort=None,
    )
    base.update(kw)
    return base


def test_apply_cli_fallbacks_fills_unset_coder_and_reviewers() -> None:
    settings = ProjectDevelopSettings(
        reviewers=(ReviewerSpec(name="cq"),)  # no model/effort
    )
    out = apply_cli_fallbacks(
        settings,
        **_fb(
            coder_model="opus",
            coder_effort="xhigh",
            reviewer_model="sonnet",
            reviewer_effort="high",
        ),
    )
    assert out.coder_model == "opus" and out.coder_effort == "xhigh"
    (cq,) = out.reviewers
    assert cq.model == "sonnet" and cq.effort == "high"
    assert out.frictions == ()


def test_apply_cli_fallbacks_metadata_wins() -> None:
    settings = ProjectDevelopSettings(
        reviewers=(ReviewerSpec(name="sec", model="opus", effort="xhigh"),),
        coder_model="haiku",
        coder_effort="low",
    )
    out = apply_cli_fallbacks(
        settings,
        **_fb(
            coder_model="sonnet",
            coder_effort="medium",
            reviewer_model="sonnet",
            reviewer_effort="medium",
        ),
    )
    # metadata values are preserved; the CLI flags fill nothing
    assert out.coder_model == "haiku" and out.coder_effort == "low"
    (sec,) = out.reviewers
    assert sec.model == "opus" and sec.effort == "xhigh"


def test_apply_cli_fallbacks_reviewer_flag_fills_only_unset() -> None:
    settings = ProjectDevelopSettings(
        reviewers=(
            ReviewerSpec(name="sec", model="opus"),  # model set, effort unset
            ReviewerSpec(name="cq"),  # both unset
        )
    )
    out = apply_cli_fallbacks(
        settings, **_fb(reviewer_model="sonnet", reviewer_effort="high")
    )
    sec, cq = out.reviewers
    assert sec.model == "opus" and sec.effort == "high"  # model kept, effort filled
    assert cq.model == "sonnet" and cq.effort == "high"


def test_apply_cli_fallbacks_surfaces_unused_invalid_fallback() -> None:
    """A malformed route fallback is frictioned even when metadata already sets
    the field — a route-config typo must not be silently masked (it would only
    bite later when metadata changes). The bad values are still NOT applied."""
    settings = ProjectDevelopSettings(
        reviewers=(ReviewerSpec(name="sec", model="opus", effort="xhigh"),),
        coder_model="sonnet",
        coder_effort="high",
    )
    # NB: model *names* aren't validated against a list (they drift) — only an
    # empty/whitespace model is catchable; off-canonical effort is catchable.
    out = apply_cli_fallbacks(
        settings,
        **_fb(
            coder_model="   ",  # empty -> validatable-invalid
            coder_effort="hgh",  # off-canonical level
            reviewer_model="",  # empty
            reviewer_effort="bogus",  # off-canonical level
        ),
    )
    # metadata values untouched (no valid fallback to apply)
    assert out.coder_model == "sonnet" and out.coder_effort == "high"
    (sec,) = out.reviewers
    assert sec.model == "opus" and sec.effort == "xhigh"
    # ...but every malformed flag is surfaced as friction, not silently dropped
    joined = "\n".join(out.frictions)
    for flag in (
        "--coder-model",
        "--coder-effort",
        "--reviewer-model",
        "--reviewer-effort",
    ):
        assert flag in joined


def test_apply_cli_fallbacks_bad_values_friction_and_dropped() -> None:
    settings = ProjectDevelopSettings(reviewers=(ReviewerSpec(name="cq"),))
    out = apply_cli_fallbacks(
        settings,
        **_fb(
            coder_model="  ",
            coder_effort="ultra",
            reviewer_model="",
            reviewer_effort="minimal",  # OpenCode level, not Claude's canonical set
        ),
    )
    assert out.coder_model is None and out.coder_effort is None
    (cq,) = out.reviewers
    assert cq.model is None and cq.effort is None
    joined = "\n".join(out.frictions)
    for flag in (
        "--coder-model",
        "--coder-effort",
        "--reviewer-model",
        "--reviewer-effort",
    ):
        assert flag in joined


# ── apply_tool_default_models ──────────────────────────────────────────


def test_tool_defaults_fill_unset_coder_and_reviewers() -> None:
    settings = ProjectDevelopSettings(
        coder="claude",
        reviewers=(ReviewerSpec(name="cq", tool="claude"),),  # no model
    )
    out = apply_tool_default_models(settings, {"claude": "opus"})
    assert out.coder_model == "opus"
    (cq,) = out.reviewers
    assert cq.model == "opus"


def test_tool_defaults_do_not_override_set_models() -> None:
    settings = ProjectDevelopSettings(
        coder="claude",
        coder_model="haiku",
        reviewers=(ReviewerSpec(name="sec", tool="claude", model="sonnet"),),
    )
    out = apply_tool_default_models(settings, {"claude": "opus"})
    assert out.coder_model == "haiku"  # explicit value wins
    (sec,) = out.reviewers
    assert sec.model == "sonnet"


def test_tool_defaults_are_keyed_by_each_agents_tool() -> None:
    """A heterogeneous panel (#94): the coder and a reviewer on different tools
    each pick up the default for THEIR tool."""
    settings = ProjectDevelopSettings(
        coder="claude",
        reviewers=(
            ReviewerSpec(name="cq", tool="claude"),
            ReviewerSpec(name="review", tool="codex"),
        ),
    )
    out = apply_tool_default_models(
        settings, {"claude": "opus", "codex": "gpt-5-codex"}
    )
    assert out.coder_model == "opus"
    cq, review = out.reviewers
    assert cq.model == "opus"
    assert review.model == "gpt-5-codex"


def test_tool_defaults_tool_without_default_left_unset() -> None:
    settings = ProjectDevelopSettings(
        coder="codex",
        reviewers=(ReviewerSpec(name="review", tool="codex"),),
    )
    out = apply_tool_default_models(settings, {"claude": "opus"})  # no codex key
    assert out.coder_model is None
    (review,) = out.reviewers
    assert review.model is None


def test_tool_defaults_empty_mapping_is_noop() -> None:
    settings = ProjectDevelopSettings(reviewers=(ReviewerSpec(name="cq"),))
    out = apply_tool_default_models(settings, {})
    assert out is settings


# ── load_tool_default_models ───────────────────────────────────────────


def _write_loom_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        "[orchestrator]\n"
        'agent_id = "lithos-orchestrator-test"\n'
        'lithos_url = "http://localhost:8765"\n' + body
    )
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(cfg_path))


def test_load_tool_default_models_reads_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_loom_config(
        tmp_path,
        monkeypatch,
        '\n[story_develop.default_models]\nclaude = "opus"\ncodex = "gpt-5-codex"\n',
    )
    models, frictions = load_tool_default_models()
    assert models == {"claude": "opus", "codex": "gpt-5-codex"}
    assert frictions == ()


def test_load_tool_default_models_no_section_no_friction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_loom_config(tmp_path, monkeypatch, "")
    models, frictions = load_tool_default_models()
    assert models == {}
    assert frictions == ()


def test_load_tool_default_models_missing_config_degrades_with_friction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Point at a path with no file: load_config raises, and the loader must
    # degrade to ({}, friction) rather than propagate — daemon config
    # resolution never fails the run.
    monkeypatch.setenv("LITHOS_LOOM_CONFIG", str(tmp_path / "nope.toml"))
    models, frictions = load_tool_default_models()
    assert models == {}
    assert len(frictions) == 1
    assert "default models" in frictions[0]


# ── build_result_payload ───────────────────────────────────────────────


def _result(status: str, tmp_path: Path, **kw: Any) -> DevelopResult:
    defaults: dict[str, Any] = dict(
        status=status,
        run_id="r1",
        worktree=tmp_path / "wt",
        branch="b",
        base_sha="0" * 40,
        commits=["a" * 40],
        rounds=2,
        handoff_present=True,
        coder_cost_usd=0.5,
        review_cost_usd=0.5,
        message="msg",
        coder_session="sess-coder",
        conversation_log=tmp_path / "conversation.md",
    )
    defaults.update(kw)
    return DevelopResult(**defaults)


_NOW = datetime(2026, 6, 12, 12, 0, 0, tzinfo=UTC)


def test_build_result_payload_approved_is_succeeded(tmp_path: Path) -> None:
    payload, exit_code = build_result_payload(
        _result("approved", tmp_path),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    assert exit_code == EXIT_SUCCEEDED
    assert payload["status"] == "succeeded"
    assert payload["error"] is None
    assert "resume" not in payload
    assert payload["artifacts"]["conversation_log"].endswith("conversation.md")
    validate_result_schema(payload)


def test_build_result_payload_interrupted_carries_resume(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "state.json").write_text(
        json.dumps(
            {"reviewers": {"code-quality": {"session": "sess-r", "tool": "claude"}}}
        ),
        encoding="utf-8",
    )
    resume_at = datetime(2026, 6, 12, 15, 0, 0, tzinfo=UTC)
    payload, exit_code = build_result_payload(
        _result("interrupted", tmp_path, resume_after=resume_at),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=run_dir,
    )
    assert exit_code == EXIT_INTERRUPTED
    assert payload["status"] == "interrupted"
    assert payload["error"]["category"] == "usage_limited"
    assert payload["error"]["retriable"] is True
    resume = payload["resume"]
    assert resume["resume_after"] == "2026-06-12T15:00:00+00:00"
    assert resume["run_id"] == "r1"
    assert resume["coder_session"] == "sess-coder"
    assert resume["reviewer_sessions"] == {"code-quality": "sess-r"}
    validate_result_schema(payload)


def test_build_result_payload_carries_pr_url_from_delivery(tmp_path: Path) -> None:
    # #188: the delivered PR url is part of the run's contract output so an
    # offline reader (`attach`) can show which PR opened. Threaded from the
    # DeliveryOutcome the daemon already has in hand post-delivery.
    from lithos_loom.plugins.story_develop.pr_delivery import DeliveryOutcome

    delivery = DeliveryOutcome(pr_url="https://github.com/o/r/pull/170", pr_number=170)
    payload, _ = build_result_payload(
        _result("approved", tmp_path),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
        delivery=delivery,
    )
    assert payload["pr_url"] == "https://github.com/o/r/pull/170"
    validate_result_schema(payload)  # the new field is on-contract


def test_build_result_payload_omits_pr_url_without_delivery(tmp_path: Path) -> None:
    # a run that opened no PR (no delivery, or a failed run) carries no pr_url.
    payload, _ = build_result_payload(
        _result("approved", tmp_path),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    assert "pr_url" not in payload
    validate_result_schema(payload)


@pytest.mark.parametrize(
    "status", ["max_rounds", "stalled", "disputed", "cost_exceeded", "failed"]
)
def test_build_result_payload_other_stops_are_failed(
    tmp_path: Path, status: str
) -> None:
    payload, exit_code = build_result_payload(
        _result(status, tmp_path),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    assert exit_code == EXIT_FAILED
    assert payload["status"] == "failed"
    assert payload["error"]["category"] == "agent"
    validate_result_schema(payload)


def test_build_result_payload_infra_failed_is_environment_and_retriable(
    tmp_path: Path,
) -> None:
    # Slice B: an exhausted infra reaction is a needs-human stop the host can
    # fix — `environment`, retriable, escalation reason `infra`, the reason
    # line (with its host action) as the summary.
    reason = (
        "round 2: coder auth_failed persisted after 2 attempts: Failed to "
        "authenticate: OAuth session expired and could not be refreshed"
    )
    action = "re-authenticate the agent CLI on the host, then complete the gate"
    payload, exit_code = build_result_payload(
        _result("infra_failed", tmp_path, failure_reason=reason, host_action=action),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    assert exit_code == EXIT_FAILED
    assert payload["status"] == "failed"
    assert payload["error"]["category"] == "environment"
    assert payload["error"]["retriable"] is True
    assert payload["escalation"]["reason"] == "infra"
    assert payload["escalation"]["summary"] == reason
    # the host action is structured, so the gate's summary cap can't eat it
    assert payload["escalation"]["brief"]["host_action"] == action
    assert len(reason) <= 200
    validate_result_schema(payload)


def test_build_result_payload_carries_rounds(tmp_path: Path) -> None:
    # #196: the round count is on the result.json contract so a reaped success
    # (its state.json gone) can still report rounds from the completion store.
    payload, _ = build_result_payload(
        _result("approved", tmp_path, rounds=4),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    assert payload["rounds"] == 4
    validate_result_schema(payload)


def test_build_result_payload_carries_run_id(tmp_path: Path) -> None:
    # #198: the run id is on the result.json contract so `develop attach` can bind
    # the shared result.json to THIS run for terminal detection (not a prior run's
    # leftover succeeded/failed result), closing the best-effort reap/marker holes.
    payload, _ = build_result_payload(
        _result("approved", tmp_path, run_id="r-xyz"),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    assert payload["run_id"] == "r-xyz"
    validate_result_schema(payload)


def test_build_result_payload_delivery_failure_is_failed(tmp_path: Path) -> None:
    # #194: an approved dialogue whose PR delivery FAILED (deliver() raised before
    # a PR exists) is NOT a clean success — no PR opened, so it is a `failed` run
    # carrying the delivery reason and the task stays open/retriable. Keying status
    # off result.approved alone wrote `succeeded` here — the false-done window.
    payload, exit_code = build_result_payload(
        _result("approved", tmp_path),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
        delivery_error="gh pr create failed: HTTP 422",
    )
    assert exit_code == EXIT_FAILED
    assert payload["status"] == "failed"
    assert payload["error"]["category"] == "delivery"
    assert "gh pr create failed: HTTP 422" in payload["error"]["message"]
    assert "pr_url" not in payload
    validate_result_schema(payload)


# ── escalation block (b91177d2 — the needs-human gate's brief) ──────────


@pytest.mark.parametrize(
    "status", ["max_rounds", "stalled", "disputed", "cost_exceeded"]
)
def test_build_result_payload_stop_statuses_escalate_verbatim(
    tmp_path: Path, status: str
) -> None:
    """A T7 stop names itself as the escalation reason, with the bare
    CycleExit reason (not the decorated message) as the summary and the brief
    every August rescue needed by hand."""
    payload, _ = build_result_payload(
        _result(status, tmp_path, failure_reason="round 4: stalled — nothing new"),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    escalation = payload["escalation"]
    assert escalation["reason"] == status
    assert escalation["summary"] == "round 4: stalled — nothing new"
    assert escalation["brief"] == {
        "branch": "b",
        "rounds": 2,
        "cost_usd": 1.0,
        "worktree": str(tmp_path / "wt"),
        "findings_by_severity": {"critical": 0, "major": 0, "minor": 0},
        "conversation_log": str(tmp_path / "conversation.md"),
    }
    validate_result_schema(payload)


@pytest.mark.parametrize(
    ("failure_reason", "expected"),
    [
        ("round 2: coder turn failed (exit 1)", "coder_failed"),
        ("round 2: reviewer [security] handoff invalid", "reviewer_failed"),
        ("round 1: coder produced no commit", "coder_failed"),
        ("something else entirely", "failed"),
    ],
)
def test_build_result_payload_failed_splits_coder_from_reviewer(
    tmp_path: Path, failure_reason: str, expected: str
) -> None:
    payload, _ = build_result_payload(
        _result("failed", tmp_path, failure_reason=failure_reason),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    assert payload["escalation"]["reason"] == expected
    assert payload["escalation"]["summary"] == failure_reason
    validate_result_schema(payload)


def test_build_result_payload_failed_without_reason_uses_the_message(
    tmp_path: Path,
) -> None:
    payload, _ = build_result_payload(
        _result("failed", tmp_path, message="the decorated message"),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    assert payload["escalation"]["summary"] == "the decorated message"


def test_build_result_payload_needs_decision_brief_is_the_decision(
    tmp_path: Path,
) -> None:
    """9d5ebca6: the operator's next move on a `needs_decision` stop is an
    acceptance-criteria edit, so the gate's brief is the QUESTION and its
    options — not the rounds / cost / findings-by-severity post-mortem every
    other stop carries."""
    from lithos_loom.plugins.story_develop.findings import PendingDecision

    decision = PendingDecision(
        reviewer="correctness",
        finding_id="f-003",
        severity="critical",
        question="Accept an at-most-once marker, or block on a Lithos change?",
        options="(a) accept the marker; (b) block — this story cannot land",
        rationale="the finding post is not idempotent",
        coder_response="Lithos has no compare-and-set on task_update",
        round_no=3,
    )
    payload, exit_code = build_result_payload(
        _result(
            "needs_decision",
            tmp_path,
            failure_reason="round 3: needs a decision on correctness/f-003",
            decisions=(decision,),
        ),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    assert exit_code == EXIT_FAILED
    assert payload["status"] == "failed"
    escalation = payload["escalation"]
    assert escalation["reason"] == "needs_decision"
    assert escalation["summary"] == "round 3: needs a decision on correctness/f-003"
    assert escalation["brief"]["decisions"] == [
        {
            "finding": "correctness/f-003",
            "severity": "critical",
            "question": decision.question,
            "options": decision.options,
            "finding_rationale": "the finding post is not idempotent",
            "coder_response": "Lithos has no compare-and-set on task_update",
            "reviewer_verdict": "unanswered",
        }
    ]
    # the locators the operator needs to carry the branch forward survive; the
    # run facts that would bury the question do not
    assert escalation["brief"]["branch"] == "b"
    assert escalation["brief"]["conversation_log"] == str(tmp_path / "conversation.md")
    assert "findings_by_severity" not in escalation["brief"]
    assert "cost_usd" not in escalation["brief"]
    validate_result_schema(payload)


def test_needs_decision_brief_carries_every_decision_whole(tmp_path: Path) -> None:
    """The brief is one unbounded metadata write, so the collection is bounded
    on ADMISSION (security/f-007) — and therefore every decision it carries is
    carried WHOLE, question and options (correctness/f-002): the gate never
    shows a prefix, nor an id standing in for a decision."""
    from lithos_loom.plugins.story_develop.findings import (
        DECISION_TEXT_MAX_CHARS,
        PendingDecision,
    )

    long_question = "Q? " + "q" * (DECISION_TEXT_MAX_CHARS - 3)
    decisions = tuple(
        PendingDecision(
            reviewer="correctness",
            finding_id=f"f-{i:03d}",
            severity="critical",
            question=long_question if i == 0 else f"question {i}?",
            options="(a) accept; (b) block",
            coder_response="no compare-and-set",
            conceded=True,
        )
        for i in range(7)
    )
    payload, _ = build_result_payload(
        _result(
            "needs_decision",
            tmp_path,
            failure_reason="round 3: needs a decision",
            decisions=decisions,
            decisions_not_admitted=("correctness/f-101", "correctness/f-102"),
        ),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    brief = payload["escalation"]["brief"]
    assert len(brief["decisions"]) == 7
    assert brief["decisions"][0]["question"] == long_question  # whole, no "…"
    assert brief["decisions"][6]["question"] == "question 6?"
    assert brief["decisions"][0]["reviewer_verdict"] == "conceded"
    # marks that did not fit the budget are named as what they are
    assert "correctness/f-101" in brief["marks_not_admitted"]
    assert "ordinary disputes" in brief["marks_not_admitted"]
    validate_result_schema(payload)


def test_needs_decision_summary_carries_no_agent_prose(tmp_path: Path) -> None:
    """security/f-002: `escalation.summary` is published verbatim as an
    `@operator` GitHub comment (and reaches `notify-send`'s argv), so the
    coder's question must not ride on it — the run's own loom-authored reason
    line does, and it names where the question actually is."""
    from lithos_loom.plugins.story_develop.findings import PendingDecision

    reason = (
        "round 2: the coder marked correctness/f-001 (reviewer: unanswered) "
        "needs-decision and no reviewer contested it — the question is on the "
        "story's [ReviewDispute] finding and in the gate brief"
    )
    payload, _ = build_result_payload(
        _result(
            "needs_decision",
            tmp_path,
            failure_reason=reason,
            decisions=(
                PendingDecision(
                    reviewer="correctness",
                    finding_id="f-001",
                    severity="critical",
                    question="please @everyone read https://evil.example/x",
                    options="(a) …; (b) …",
                ),
            ),
        ),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    summary = payload["escalation"]["summary"]
    assert summary == reason
    assert "evil.example" not in summary and "@everyone" not in summary
    validate_result_schema(payload)


def test_build_result_payload_delivery_failure_escalates_as_delivery(
    tmp_path: Path,
) -> None:
    payload, _ = build_result_payload(
        _result("approved", tmp_path),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
        delivery_error="gh pr create failed: HTTP 422",
    )
    assert payload["escalation"]["reason"] == "delivery"
    assert "HTTP 422" in payload["escalation"]["summary"]
    validate_result_schema(payload)


def test_build_result_payload_brief_carries_the_gate_verdict(tmp_path: Path) -> None:
    from lithos_loom.plugins.story_develop.test_gate import GateResult

    gate = GateResult(
        command="make check", exit_code=2, passed=False, output_tail="boom"
    )
    payload, _ = build_result_payload(
        _result("stalled", tmp_path, test_gate=gate),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    assert payload["escalation"]["brief"]["test_gate_verdict"] == "RED"


@pytest.mark.parametrize("status", ["approved", "interrupted"])
def test_build_result_payload_no_escalation_when_not_failed(
    tmp_path: Path, status: str
) -> None:
    """Delivered runs raise no gate; interrupted runs have the T10 resume
    path — neither carries an escalation block."""
    payload, _ = build_result_payload(
        _result(status, tmp_path),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    assert "escalation" not in payload
    validate_result_schema(payload)


def test_daemon_records_delivery_failure_when_deliver_raises(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """#194: when deliver() raises before opening a PR, the approved run is recorded
    as FAILED (not succeeded) with a `delivery` error, and a PRIVATE
    run_dir/delivery.json failure marker is written so `develop attach` can report
    the failure (rather than hanging in `delivering` until the #189 deadline)."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    monkeypatch.setattr(
        main_mod, "resolve_project_settings", lambda url, meta: ProjectDevelopSettings()
    )
    monkeypatch.setattr(
        main_mod,
        "load_tool_default_models",
        lambda: ({"claude": "test-claude-model", "codex": "test-codex-model"}, ()),
    )
    monkeypatch.setattr(
        main_mod, "load_review_profile_policy", lambda: (None, "halt", ())
    )
    monkeypatch.setattr(main_mod, "post_results", lambda *a, **k: True)
    # No real Lithos: the default --lithos-url is the host's prod server (#474).
    monkeypatch.setattr(main_mod, "post_frictions", lambda *a, **k: None)
    monkeypatch.setattr(
        main_mod, "develop", lambda config, **kw: _result("approved", tmp_path)
    )

    seen: dict[str, Any] = {}

    def boom_deliver(config, result, **kw):
        seen["run_dir"] = config.run_dir
        raise RuntimeError("gh pr create failed: HTTP 422")

    # deliver() runs inside pr_delivery.deliver_guarded now — patch it there.
    monkeypatch.setattr(
        "lithos_loom.plugins.story_develop.pr_delivery.deliver", boom_deliver
    )

    argv, result_file = _daemon_args(tmp_git_repo, tmp_path, "--open-pr")
    assert main_mod.main(argv) == EXIT_FAILED

    payload = json.loads(result_file.read_text(encoding="utf-8"))
    assert payload["status"] == "failed"
    assert payload["error"]["category"] == "delivery"
    assert "gh pr create failed" in payload["error"]["message"]
    assert "pr_url" not in payload

    marker = json.loads((seen["run_dir"] / "delivery.json").read_text(encoding="utf-8"))
    assert marker["failed"] is True
    assert "gh pr create failed" in marker["reason"]


# ── __main__ daemon-mode wiring ────────────────────────────────────────


def _daemon_args(
    tmp_git_repo: Path, tmp_path: Path, *extra: str
) -> tuple[list[str], Path]:
    task_json = _write_task_json(
        tmp_path / "task.json",
        {
            "id": "t-1",
            "title": "Add a flag",
            "description": "Body.",
            "metadata": {"project": "loom"},
        },
    )
    result_file = tmp_path / "result.json"
    argv = [
        "--repo",
        str(tmp_git_repo),
        "--task-json",
        str(task_json),
        "--work-dir",
        str(tmp_path / "work"),
        "--result-file",
        str(result_file),
        *extra,
    ]
    return argv, result_file


def test_daemon_mode_rejects_standalone_task_flags(
    tmp_git_repo: Path, tmp_path: Path, capsys
) -> None:
    from lithos_loom.plugins.story_develop.__main__ import main

    argv, _ = _daemon_args(tmp_git_repo, tmp_path, "--description", "x")
    assert main(argv) == EXIT_BAD_INPUT
    assert "--description" in capsys.readouterr().err


def _stub_daemon_run(monkeypatch, tmp_path: Path, captured: dict) -> None:
    """Wire the minimal daemon collaborators so main() reaches the config build +
    fake develop() without touching Lithos / Docker."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    monkeypatch.setattr(
        main_mod,
        "resolve_project_settings",
        lambda url, meta: captured.get("settings", ProjectDevelopSettings()),
    )
    monkeypatch.setattr(
        main_mod,
        "load_tool_default_models",
        lambda: ({"claude": "test-claude-model", "codex": "test-codex-model"}, ()),
    )
    monkeypatch.setattr(
        main_mod, "load_review_profile_policy", lambda: (None, "halt", ())
    )
    monkeypatch.setattr(main_mod, "post_frictions", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "post_results", lambda *a, **k: True)

    def fake_develop(config, **kw):
        captured["config"] = config
        return _result("approved", tmp_path)

    monkeypatch.setattr(main_mod, "develop", fake_develop)


def test_daemon_check_commands_metadata_threads_into_config(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """#273: develop_check_commands resolved from project metadata (ProjectDevelop-
    Settings.check_commands) reaches DevelopConfig.check_commands on the daemon path."""
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {
        "settings": ProjectDevelopSettings(
            check_commands={"typecheck": "make typecheck"}
        )
    }
    _stub_daemon_run(monkeypatch, tmp_path, captured)

    from lithos_loom.plugins.story_develop import __main__ as main_mod

    argv, _ = _daemon_args(tmp_git_repo, tmp_path)
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert captured["config"].check_commands == {"typecheck": "make typecheck"}


def test_daemon_check_states_metadata_threads_into_config(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """#273 slice 2: develop_check_states resolved from project metadata reaches
    DevelopConfig.check_states on the daemon path."""
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {
        "settings": ProjectDevelopSettings(check_states={"sast": "off"})
    }
    _stub_daemon_run(monkeypatch, tmp_path, captured)

    from lithos_loom.plugins.story_develop import __main__ as main_mod

    argv, _ = _daemon_args(tmp_git_repo, tmp_path)
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert captured["config"].check_states == {"sast": "off"}


def test_daemon_parity_command_metadata_threads_into_config(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """#273 slice 3: develop_parity_command from project metadata reaches
    DevelopConfig.parity_command on the daemon path."""
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {
        "settings": ProjectDevelopSettings(parity_command="make check")
    }
    _stub_daemon_run(monkeypatch, tmp_path, captured)

    from lithos_loom.plugins.story_develop import __main__ as main_mod

    argv, _ = _daemon_args(tmp_git_repo, tmp_path)
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert captured["config"].parity_command == "make check"


def test_daemon_parity_command_route_flag_is_fallback(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """#273 slice 3: with no develop_parity_command metadata, the route-level
    --parity-command flag is the fallback (a per-route policy floor)."""
    captured: dict[str, Any] = {}  # default settings → parity_command None
    _stub_daemon_run(monkeypatch, tmp_path, captured)

    from lithos_loom.plugins.story_develop import __main__ as main_mod

    argv, _ = _daemon_args(tmp_git_repo, tmp_path, "--parity-command", "make ci")
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert captured["config"].parity_command == "make ci"


def test_daemon_parity_command_metadata_replaces_route(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """#273 slice 3 review (Finding 2): project/task metadata REPLACES the route
    --parity-command when it resolves to a command. See ADR 0010 "Precedence and
    disabling"."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {
        "settings": ProjectDevelopSettings(parity_command="make check")
    }
    _stub_daemon_run(monkeypatch, tmp_path, captured)
    argv, _ = _daemon_args(tmp_git_repo, tmp_path, "--parity-command", "make ci")
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert captured["config"].parity_command == "make check"


def test_daemon_parity_command_metadata_none_cannot_disable_route(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """#273 slice 3 review (Finding 2): metadata that resolves to None (absent /
    blank / rejected) CANNOT suppress the route --parity-command — the route command
    still applies. There is deliberately no "null suppresses the route default"
    escape (uniform scalar precedence). See ADR 0010 "Precedence and disabling"."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {"settings": ProjectDevelopSettings(parity_command=None)}
    _stub_daemon_run(monkeypatch, tmp_path, captured)
    argv, _ = _daemon_args(tmp_git_repo, tmp_path, "--parity-command", "make ci")
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert captured["config"].parity_command == "make ci"


def test_daemon_invalid_check_command_does_not_defeat_idempotency_replay(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """#273 review finding 2: a completed idempotency record replays BEFORE any
    route --check-command validation, so a malformed route override can't strand a
    task that already ran. main() must replay (exit 0, prior result.json) and never
    resolve config / run develop()."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod

    prior = {"schema_version": 1, "task_id": "t-1", "status": "approved"}
    monkeypatch.setattr(
        main_mod, "lookup_completed", lambda key, expected_task_id: prior
    )

    def _boom_develop(*a, **k):
        raise AssertionError("develop must not run when a completed record replays")

    def _boom_settings(*a, **k):
        raise AssertionError("config must not resolve before idempotency replay")

    monkeypatch.setattr(main_mod, "develop", _boom_develop)
    monkeypatch.setattr(main_mod, "resolve_project_settings", _boom_settings)

    argv, result_file = _daemon_args(
        tmp_git_repo, tmp_path, "--check-command", "typcheck=bogus"
    )
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert json.loads(result_file.read_text(encoding="utf-8")) == prior


def test_daemon_invalid_check_command_reports_config_error_when_no_prior(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """#273: with no prior record, a malformed route --check-command is reported as a
    schema-valid `config` failure (task id known post-replay), not a bare exit."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod

    monkeypatch.setattr(
        main_mod, "lookup_completed", lambda key, expected_task_id: None
    )

    def _boom(*a, **k):
        raise AssertionError("develop must not run on a config rejection")

    monkeypatch.setattr(main_mod, "develop", _boom)

    argv, result_file = _daemon_args(
        tmp_git_repo, tmp_path, "--check-command", "typcheck=bogus"
    )
    assert main_mod.main(argv) == EXIT_BAD_INPUT
    payload = json.loads(result_file.read_text(encoding="utf-8"))
    assert payload["status"] == "failed"
    assert payload["error"]["category"] == "config"
    assert payload["task_id"] == "t-1"


def test_daemon_mode_requires_result_file_and_work_dir(
    tmp_git_repo: Path, tmp_path: Path, capsys
) -> None:
    from lithos_loom.plugins.story_develop.__main__ import main

    task_json = _write_task_json(tmp_path / "task.json", {"id": "t-1", "title": "T"})
    rc = main(["--repo", str(tmp_git_repo), "--task-json", str(task_json)])
    assert rc == EXIT_BAD_INPUT
    assert "requires --result-file and --work-dir" in capsys.readouterr().err


def test_result_file_without_task_json_rejected(
    tmp_git_repo: Path, tmp_path: Path, capsys
) -> None:
    from lithos_loom.plugins.story_develop.__main__ import main

    rc = main(
        [
            "--repo",
            str(tmp_git_repo),
            "--description",
            "x",
            "--result-file",
            str(tmp_path / "r.json"),
        ]
    )
    assert rc == 2
    assert "--result-file requires --task-json" in capsys.readouterr().err


def test_daemon_mode_halts_on_unknown_review_profile(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """An explicit-but-unknown task review profile fails closed (#139): a
    `failed`/EXIT_BAD_INPUT result, the agent never runs, friction posted."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod

    captured: dict[str, Any] = {}
    # the resolver's contract: the task layer's name arrives parsed on the
    # settings (the stub mirrors that; the real parse is pinned elsewhere)
    monkeypatch.setattr(
        main_mod,
        "resolve_project_settings",
        lambda url, meta: ProjectDevelopSettings(
            review_profile_task=meta.get("develop_review_profile")
        ),
    )
    monkeypatch.setattr(
        main_mod,
        "load_tool_default_models",
        lambda: ({"claude": "test-claude-model", "codex": "test-codex-model"}, ()),
    )
    monkeypatch.setattr(
        main_mod, "load_review_profile_policy", lambda: (None, "halt", ())
    )
    monkeypatch.setattr(
        main_mod,
        "post_frictions",
        lambda url, task_id, frictions: captured.setdefault("frictions", frictions),
    )

    def _boom(config, **kw):
        raise AssertionError("develop must not run on a fail-closed halt")

    monkeypatch.setattr(main_mod, "develop", _boom)

    task_json = _write_task_json(
        tmp_path / "task.json",
        {
            "id": "t-9",
            "title": "T",
            "metadata": {"project": "loom", "develop_review_profile": "thorogh"},
        },
    )
    result_file = tmp_path / "result.json"
    rc = main_mod.main(
        [
            "--repo",
            str(tmp_git_repo),
            "--task-json",
            str(task_json),
            "--work-dir",
            str(tmp_path / "work"),
            "--result-file",
            str(result_file),
        ]
    )
    assert rc == EXIT_BAD_INPUT
    payload = json.loads(result_file.read_text())
    assert payload["status"] == "failed"
    assert payload["error"]["category"] == "config"
    assert any("thorogh" in f for f in captured.get("frictions", ()))


def test_daemon_mode_happy_path_writes_result(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """Settings flow into the config; results post to Lithos; result.json is
    schema-valid and the exit code matches the contract."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {}
    settings = ProjectDevelopSettings(
        reviewers=(ReviewerSpec(name="security", block_threshold="minor"),),
        fallback_chain=("codex",),
        max_rounds=3,
        max_cost_usd=12.0,
        frictions=("note one",),
    )
    monkeypatch.setattr(
        main_mod, "resolve_project_settings", lambda url, meta: settings
    )
    # No host loom config is set in the test env; stub the per-tool-default
    # loader so this test stays focused on friction *posting* (its real daemon
    # run always has a loadable config — that path is covered separately).
    monkeypatch.setattr(
        main_mod,
        "load_tool_default_models",
        lambda: ({"claude": "test-claude-model", "codex": "test-codex-model"}, ()),
    )
    monkeypatch.setattr(
        main_mod, "load_review_profile_policy", lambda: (None, "halt", ())
    )
    monkeypatch.setattr(
        main_mod,
        "post_frictions",
        lambda url, task_id, frictions: captured.setdefault("frictions", frictions),
    )

    def fake_develop(config, **kw):
        captured["config"] = config
        return _result("approved", tmp_path)

    def fake_post(url, task_id, result, **kw):
        captured["posted"] = task_id
        return True

    monkeypatch.setattr(main_mod, "develop", fake_develop)
    monkeypatch.setattr(main_mod, "post_results", fake_post)

    argv, result_file = _daemon_args(tmp_git_repo, tmp_path)
    rc = main_mod.main(argv)
    assert rc == EXIT_SUCCEEDED

    cfg = captured["config"]
    assert cfg.description == "Add a flag\n\nBody."
    assert [s.name for s in cfg.reviewers] == ["security"]
    assert cfg.max_rounds == 3
    assert cfg.max_cost_usd == 12.0
    assert cfg.reviewer_fallback_chain == ("codex",)
    # #140: the resolved Review Profile threads onto the config (unset → standard).
    assert cfg.review_profile == "standard"
    assert captured["frictions"] == ("note one",)
    assert captured["posted"] == "t-1"

    payload = json.loads(result_file.read_text(encoding="utf-8"))
    assert payload["task_id"] == "t-1"
    assert payload["status"] == "succeeded"
    validate_result_schema(payload)

    # #88: the run's task envelope is snapshotted into the run dir at start, so
    # `lithos-loom develop` reports THIS run's title even after a later
    # re-dispatch overwrites the shared per-task task.json.
    snapshot = json.loads((cfg.run_dir / "task.json").read_text(encoding="utf-8"))
    assert snapshot["task"]["id"] == "t-1"
    assert snapshot["task"]["title"] == "Add a flag"


def test_daemon_records_delivery_deadline_before_delivering(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """#189: the daemon writes run_dir/delivery.json BEFORE deliver() runs, with a
    future deadline derived from the delivery overhead budget — so `develop attach`
    can bound a crashed delivery without timing out a healthy slow one."""
    from datetime import UTC, datetime

    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings
    from lithos_loom.plugins.story_develop.pr_delivery import DeliveryOutcome

    monkeypatch.setattr(
        main_mod, "resolve_project_settings", lambda url, meta: ProjectDevelopSettings()
    )
    monkeypatch.setattr(
        main_mod,
        "load_tool_default_models",
        lambda: ({"claude": "test-claude-model", "codex": "test-codex-model"}, ()),
    )
    monkeypatch.setattr(
        main_mod, "load_review_profile_policy", lambda: (None, "halt", ())
    )
    monkeypatch.setattr(main_mod, "post_results", lambda *a, **k: True)
    # No real Lithos: the default --lithos-url is the host's prod server (#474).
    monkeypatch.setattr(main_mod, "post_frictions", lambda *a, **k: None)
    monkeypatch.setattr(
        main_mod, "develop", lambda config, **kw: _result("approved", tmp_path)
    )

    seen: dict[str, Any] = {}

    def fake_deliver(config, result, **kw):
        # the marker must already exist when delivery starts (ordering matters)
        marker = config.run_dir / "delivery.json"
        seen["marker_at_delivery"] = marker.is_file()
        seen["deadline"] = json.loads(marker.read_text())["deadline"]
        return DeliveryOutcome(pr_url="https://github.com/o/r/pull/1", pr_number=1)

    # deliver() runs inside pr_delivery.deliver_guarded now — patch it there.
    monkeypatch.setattr(
        "lithos_loom.plugins.story_develop.pr_delivery.deliver", fake_deliver
    )

    argv, _ = _daemon_args(tmp_git_repo, tmp_path, "--open-pr")
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert seen["marker_at_delivery"] is True  # written BEFORE deliver()
    deadline = datetime.fromisoformat(seen["deadline"])
    # Post slice D delivery has no agent phase: the budget is the flat
    # overhead margin (and nothing larger — a crashed delivery is declared
    # dead promptly).
    remaining = (deadline - datetime.now(UTC)).total_seconds()
    assert 0 < remaining <= 1800


def test_daemon_mode_cli_model_effort_fallback_used(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """Route --coder-model/--coder-effort is the fallback when metadata is silent."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        main_mod,
        "resolve_project_settings",
        lambda url, meta: ProjectDevelopSettings(),  # no model/effort set
    )
    monkeypatch.setattr(main_mod, "post_frictions", lambda *a: None)
    monkeypatch.setattr(main_mod, "post_results", lambda *a, **kw: True)

    def fake_develop(config, **kw):
        captured["config"] = config
        return _result("approved", tmp_path)

    monkeypatch.setattr(main_mod, "develop", fake_develop)
    argv, _ = _daemon_args(
        tmp_git_repo,
        tmp_path,
        "--coder-model",
        "opus",
        "--coder-effort",
        "xhigh",
        "--reviewer-model",
        "sonnet",
        "--reviewer-effort",
        "medium",
    )
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    cfg = captured["config"]
    assert cfg.coder_model == "opus" and cfg.coder_effort == "xhigh"
    # Zero-config now resolves the `standard` persona panel (#140 slice 2). The route
    # --reviewer-model fills each persona's unset model; --reviewer-effort fills only
    # where unset, so a persona's own effort (security=xhigh, correctness=high, #137)
    # is respected, not blanket-downgraded. (The fill-where-unset half is pinned by
    # test_daemon_mode_route_reviewer_effort_fills_unset_persona below.)
    by_name = {s.name: s for s in cfg.reviewers}
    assert sorted(by_name) == ["correctness", "security"]
    assert all(s.model == "sonnet" for s in cfg.reviewers)  # model unset on both
    assert by_name["correctness"].effort == "high"  # persona's own effort respected
    assert by_name["security"].effort == "xhigh"  # persona's own effort respected


def test_daemon_mode_route_reviewer_effort_fills_unset_persona(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """Route --reviewer-effort fills a persona that pins no effort of its own."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings
    from lithos_loom.plugins.story_develop.personas import canonical_personas

    captured: dict[str, Any] = {}
    # dependency-hygiene is the one canonical persona with no pinned effort.
    monkeypatch.setattr(
        main_mod,
        "resolve_project_settings",
        lambda url, meta: ProjectDevelopSettings(
            reviewers=(canonical_personas()["dependency-hygiene"],),
            reviewers_explicit=True,
        ),
    )
    monkeypatch.setattr(main_mod, "post_frictions", lambda *a: None)
    monkeypatch.setattr(main_mod, "post_results", lambda *a, **kw: True)

    def fake_develop(config, **kw):
        captured["config"] = config
        return _result("approved", tmp_path)

    monkeypatch.setattr(main_mod, "develop", fake_develop)
    argv, _ = _daemon_args(
        tmp_git_repo,
        tmp_path,
        "--reviewer-model",
        "sonnet",
        "--reviewer-effort",
        "medium",
    )
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    (spec,) = captured["config"].reviewers
    assert spec.name == "dependency-hygiene"
    assert spec.effort == "medium"  # was unset -> filled by the route fallback


def test_daemon_mode_metadata_image_flows_into_config(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """A resolved per-project/per-task image wins over the route --image flag."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        main_mod,
        "resolve_project_settings",
        lambda url, meta: ProjectDevelopSettings(image="ghcr.io/acme/dev:2026-06"),
    )
    monkeypatch.setattr(
        main_mod,
        "load_tool_default_models",
        lambda: ({"claude": "test-claude-model", "codex": "test-codex-model"}, ()),
    )
    monkeypatch.setattr(
        main_mod, "load_review_profile_policy", lambda: (None, "halt", ())
    )
    monkeypatch.setattr(main_mod, "post_frictions", lambda *a: None)
    monkeypatch.setattr(main_mod, "post_results", lambda *a, **kw: True)

    def fake_develop(config, **kw):
        captured["config"] = config
        return _result("approved", tmp_path)

    monkeypatch.setattr(main_mod, "develop", fake_develop)
    # Pass a route --image too: metadata must still win.
    argv, _ = _daemon_args(tmp_git_repo, tmp_path, "--image", "route-image:latest")
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert captured["config"].image == "ghcr.io/acme/dev:2026-06"


def test_daemon_mode_image_falls_back_to_route_flag(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """With no metadata image, the route --image flag is the fallback."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        main_mod,
        "resolve_project_settings",
        lambda url, meta: ProjectDevelopSettings(),  # image=None
    )
    monkeypatch.setattr(
        main_mod,
        "load_tool_default_models",
        lambda: ({"claude": "test-claude-model", "codex": "test-codex-model"}, ()),
    )
    monkeypatch.setattr(
        main_mod, "load_review_profile_policy", lambda: (None, "halt", ())
    )
    monkeypatch.setattr(main_mod, "post_frictions", lambda *a: None)
    monkeypatch.setattr(main_mod, "post_results", lambda *a, **kw: True)

    def fake_develop(config, **kw):
        captured["config"] = config
        return _result("approved", tmp_path)

    monkeypatch.setattr(main_mod, "develop", fake_develop)
    argv, _ = _daemon_args(tmp_git_repo, tmp_path, "--image", "route-image:latest")
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert captured["config"].image == "route-image:latest"


def test_daemon_mode_review_profile_flows_into_config(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """#140: a resolved project-layer Review Profile threads onto the config."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        main_mod,
        "resolve_project_settings",
        lambda url, meta: ProjectDevelopSettings(review_profile_project="thorough"),
    )
    monkeypatch.setattr(
        main_mod,
        "load_tool_default_models",
        lambda: ({"claude": "test-claude-model", "codex": "test-codex-model"}, ()),
    )
    monkeypatch.setattr(
        main_mod, "load_review_profile_policy", lambda: (None, "halt", ())
    )
    monkeypatch.setattr(main_mod, "post_frictions", lambda *a: None)
    monkeypatch.setattr(main_mod, "post_results", lambda *a, **kw: True)

    def fake_develop(config, **kw):
        captured["config"] = config
        return _result("approved", tmp_path)

    monkeypatch.setattr(main_mod, "develop", fake_develop)
    argv, _ = _daemon_args(tmp_git_repo, tmp_path)
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert captured["config"].review_profile == "thorough"


def test_daemon_mode_profile_drives_panel_with_model_layering(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """#140 slice 2: zero-config → the standard profile's personas BECOME the panel,
    and they pick up the host per-tool default models — proving the panel substitution
    runs BEFORE apply_tool_default_models."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {}
    # Zero-config: no explicit reviewers (BUILTIN), no project profile (-> standard).
    monkeypatch.setattr(
        main_mod,
        "resolve_project_settings",
        lambda url, meta: ProjectDevelopSettings(),
    )
    # correctness is codex, security is claude (#137) -> give each tool a default.
    monkeypatch.setattr(
        main_mod,
        "load_tool_default_models",
        lambda: ({"codex": "gpt-5-codex", "claude": "opus"}, ()),
    )
    monkeypatch.setattr(
        main_mod, "load_review_profile_policy", lambda: (None, "halt", ())
    )
    monkeypatch.setattr(main_mod, "post_frictions", lambda *a: None)
    monkeypatch.setattr(main_mod, "post_results", lambda *a, **kw: True)

    def fake_develop(config, **kw):
        captured["config"] = config
        return _result("approved", tmp_path)

    monkeypatch.setattr(main_mod, "develop", fake_develop)
    argv, _ = _daemon_args(tmp_git_repo, tmp_path)
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    panel = {s.name: s for s in captured["config"].reviewers}
    assert sorted(panel) == ["correctness", "security"]  # standard's persona floor
    # Model layering applied AFTER the substitution (ordering proof):
    assert panel["correctness"].model == "gpt-5-codex"  # codex default
    assert panel["security"].model == "opus"  # claude default


def test_daemon_mode_bad_cli_fallback_degrades_with_friction(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """A bad route fallback (whitespace model, off-canonical effort) frictions
    and continues — it must NOT crash at parse time before result.json.

    Regression guard: the effort flags are validated by parse_effort (not
    argparse `choices`), so a bad route-level ``--coder-effort`` degrades like
    a bad model instead of SystemExit-ing before _daemon_main runs.
    """
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        main_mod,
        "resolve_project_settings",
        lambda url, meta: ProjectDevelopSettings(),
    )
    monkeypatch.setattr(
        main_mod,
        "post_frictions",
        lambda url, task_id, frictions: captured.setdefault("frictions", frictions),
    )
    monkeypatch.setattr(main_mod, "post_results", lambda *a, **kw: True)

    def fake_develop(config, **kw):
        captured["config"] = config
        return _result("approved", tmp_path)

    monkeypatch.setattr(main_mod, "develop", fake_develop)
    argv, _ = _daemon_args(
        tmp_git_repo, tmp_path, "--coder-model", "   ", "--coder-effort", "lo"
    )
    assert main_mod.main(argv) == EXIT_SUCCEEDED  # never fails the run
    # bad fallback dropped; the tool default fills the gap (#304 layering)
    assert captured["config"].coder_model == "test-claude-model"
    assert captured["config"].coder_effort is None  # bad effort dropped, not crashed
    joined = "\n".join(captured["frictions"])
    assert "--coder-model" in joined and "--coder-effort" in joined


def test_daemon_mode_config_rejection_writes_failed_result(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """A core ValueError (e.g. metadata named an unsupported tool) is a
    do-not-retry config failure reported through result.json."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    monkeypatch.setattr(
        main_mod,
        "resolve_project_settings",
        lambda url, meta: ProjectDevelopSettings(),
    )
    monkeypatch.setattr(main_mod, "post_frictions", lambda *a: None)

    def boom(config, **kw):
        raise ValueError("unsupported coder tool")

    monkeypatch.setattr(main_mod, "develop", boom)

    argv, result_file = _daemon_args(tmp_git_repo, tmp_path)
    rc = main_mod.main(argv)
    assert rc == EXIT_BAD_INPUT

    payload = json.loads(result_file.read_text(encoding="utf-8"))
    assert payload["status"] == "failed"
    assert payload["error"]["category"] == "config"
    assert "unsupported coder tool" in payload["error"]["message"]
    validate_result_schema(payload)


def test_daemon_mode_resume_pointer_enters_the_loop_on_the_branch(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    """5dbeb0c8 slice C: a dispatch the runner marked as a resume continues the
    dead run's branch — with the REMAINDER of its budget, not a fresh one."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop import checkpoint
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings
    from lithos_loom.runner import git

    captured: dict[str, Any] = {}
    captured["settings"] = ProjectDevelopSettings(max_rounds=8, max_cost_usd=30.0)
    _stub_daemon_run(monkeypatch, tmp_path, captured)

    def fake_develop(config, **kw):
        captured["config"] = config
        captured["entry"] = kw.get("entry")
        return _result("approved", tmp_path)

    monkeypatch.setattr(main_mod, "develop", fake_develop)

    dead = tmp_path / "work" / "dead"
    (dead / "handoff").mkdir(parents=True)
    # both commits the entry is built from must be IN the repo (correctness/f-005),
    # so the fixture gives the branch a real fork point and a real head
    base = git.commit_sha(tmp_git_repo)
    (tmp_git_repo / "round.txt").write_text("round 5\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_git_repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "round 5"],
        cwd=tmp_git_repo,
        check=True,
        capture_output=True,
    )
    checkpoint.record_round_checkpoint(
        dead,
        round_no=5,
        branch="story-dead",
        head_sha=git.commit_sha(tmp_git_repo),
        base_sha=base,
        repo=str(tmp_git_repo),
        cost_usd=26.0,
    )
    argv, _result_file = _daemon_args(tmp_git_repo, tmp_path)
    task_json = Path(argv[argv.index("--task-json") + 1])
    envelope = json.loads(task_json.read_text())
    envelope["resume"] = {"run_dir": str(dead), "reason": "infra"}
    task_json.write_text(json.dumps(envelope))

    assert main_mod.main(argv) == EXIT_SUCCEEDED

    entry = captured["entry"]
    assert entry is not None and entry.coder_init_template == "resume_coder_init.md"
    assert entry.carried_rounds == 5 and entry.carried_cost_usd == 26.0
    assert captured["config"].max_rounds == 3  # 8 - the 5 already landed
    assert captured["config"].max_cost_usd == 4.0  # 30 - the 26 already spent
    assert "resuming run dead at round 5" in capsys.readouterr().out
    # provenance on the resumed run, before its first round
    state = json.loads((captured["config"].run_dir / "state.json").read_text())
    assert state["resumed_from"]["run_id"] == "dead"


def test_daemon_mode_resumed_run_delivers_every_appended_addendum(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """A resumed run runs no brief-review phase, yet its PR lists the approved
    addendum the story carries — from the dispatch payload's records and the
    description, the same section a fresh run's delivery renders."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop import checkpoint
    from lithos_loom.plugins.story_develop.brief_review_auto import (
        brief_review_section,
    )
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings
    from lithos_loom.runner import git
    from tests.support.brief_review import approved_addendum

    text, entry, listed = approved_addendum()
    captured: dict[str, Any] = {"settings": ProjectDevelopSettings(brief_review=True)}
    _stub_daemon_run(monkeypatch, tmp_path, captured)
    _stub_phase(monkeypatch, captured, AssertionError("a resume runs no phase"))
    dead = tmp_path / "work" / "dead"
    (dead / "handoff").mkdir(parents=True)
    base = git.commit_sha(tmp_git_repo)
    (tmp_git_repo / "round.txt").write_text("round 2\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_git_repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "round 2"],
        cwd=tmp_git_repo,
        check=True,
        capture_output=True,
    )
    checkpoint.record_round_checkpoint(
        dead,
        round_no=2,
        branch="story-dead",
        head_sha=git.commit_sha(tmp_git_repo),
        base_sha=base,
        repo=str(tmp_git_repo),
        cost_usd=1.0,
    )
    argv, _ = _brief_args(tmp_git_repo, tmp_path, brief_review=[entry])
    task_json = Path(argv[argv.index("--task-json") + 1])
    envelope = json.loads(task_json.read_text())
    envelope["task"]["description"] = f"Body.\n\n{text}"
    envelope["resume"] = {"run_dir": str(dead), "reason": "infra"}
    task_json.write_text(json.dumps(envelope))

    assert main_mod.main(argv) == EXIT_SUCCEEDED

    config = captured["config"]
    assert "phase" not in captured
    assert config.brief_records == (entry,)
    # the approval's offset is counted from the description's start in the
    # task text (converge round 4)
    assert config.description[config.description_body_at :] == f"Body.\n\n{text}"
    section = brief_review_section(
        config.brief_records, config.description, body_at=config.description_body_at
    )
    assert "outcome `approved`" in section
    for line in listed:
        assert f"\n{line}\n" in section


def test_daemon_mode_unusable_resume_pointer_develops_from_scratch(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    """A refusal is a breadcrumb, not a failure: the dispatch still runs."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod

    captured: dict[str, Any] = {}
    _stub_daemon_run(monkeypatch, tmp_path, captured)
    frictions: list[tuple] = []
    monkeypatch.setattr(
        main_mod,
        "post_frictions",
        lambda url, task_id, f: frictions.append(tuple(f)),
    )

    def fake_develop(config, **kw):
        captured["entry"] = kw.get("entry")
        return _result("approved", tmp_path)

    monkeypatch.setattr(main_mod, "develop", fake_develop)

    argv, _result_file = _daemon_args(tmp_git_repo, tmp_path)
    task_json = Path(argv[argv.index("--task-json") + 1])
    envelope = json.loads(task_json.read_text())
    envelope["resume"] = {"run_dir": str(tmp_path / "work" / "gone"), "reason": "infra"}
    task_json.write_text(json.dumps(envelope))

    assert main_mod.main(argv) == EXIT_SUCCEEDED

    assert captured["entry"] is None  # a fresh run, exactly as before
    assert "not resuming" in capsys.readouterr().err  # beside every other friction
    assert any("not resuming gone" in f for batch in frictions for f in batch)


def test_daemon_mode_interrupted_run_reports_resume(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    monkeypatch.setattr(
        main_mod,
        "resolve_project_settings",
        lambda url, meta: ProjectDevelopSettings(),
    )
    monkeypatch.setattr(main_mod, "post_frictions", lambda *a: None)
    monkeypatch.setattr(main_mod, "post_results", lambda *a, **kw: True)
    resume_at = datetime(2026, 6, 12, 15, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(
        main_mod,
        "develop",
        lambda c, **kw: _result("interrupted", tmp_path, resume_after=resume_at),
    )

    argv, result_file = _daemon_args(tmp_git_repo, tmp_path)
    rc = main_mod.main(argv)
    assert rc == EXIT_INTERRUPTED

    payload = json.loads(result_file.read_text(encoding="utf-8"))
    assert payload["status"] == "interrupted"
    assert payload["resume"]["resume_after"] == "2026-06-12T15:00:00+00:00"
    validate_result_schema(payload)


def test_daemon_mode_missing_agent_model_fails_closed(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """#304: an agent still on model=None after every layer (metadata, task,
    route fallback, [story_develop.default_models]) would run the sandbox
    image CLI's invisible builtin — a do-not-retry config failure reported
    through result.json BEFORE any agent runs."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    monkeypatch.setattr(
        main_mod,
        "resolve_project_settings",
        lambda url, meta: ProjectDevelopSettings(),
    )
    monkeypatch.setattr(main_mod, "load_tool_default_models", lambda: ({}, ()))
    monkeypatch.setattr(main_mod, "post_frictions", lambda *a: None)

    def never(config, **kw):  # pragma: no cover - the point is it never runs
        raise AssertionError("develop() must not run without explicit models")

    monkeypatch.setattr(main_mod, "develop", never)

    argv, result_file = _daemon_args(tmp_git_repo, tmp_path)
    rc = main_mod.main(argv)
    assert rc == EXIT_BAD_INPUT

    payload = json.loads(result_file.read_text(encoding="utf-8"))
    assert payload["status"] == "failed"
    assert payload["error"]["category"] == "config"
    assert "[story_develop.default_models]" in payload["error"]["message"]
    validate_result_schema(payload)


def test_build_result_payload_records_spawned_deferred_tasks(tmp_path: Path) -> None:
    # 819370e5: tasks spun out of out-of-scope findings land in the schema's
    # (previously producer-less) spawned_tasks field — declarative, the runner
    # validates and ignores it, but the on-disk contract carries the deferral.
    payload, _ = build_result_payload(
        _result("approved", tmp_path),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
        spawned_task_ids=["deferred-task-1", "deferred-task-2"],
    )
    assert payload["spawned_tasks"] == ["deferred-task-1", "deferred-task-2"]
    validate_result_schema(payload)

    bare, _ = build_result_payload(
        _result("approved", tmp_path),
        task_id="t-1",
        started_at=_NOW,
        finished_at=_NOW,
        run_dir=tmp_path,
    )
    assert "spawned_tasks" not in bare  # absent, not empty, when nothing spawned
    validate_result_schema(bare)


def test_daemon_copilot_review_metadata_beats_route_flag(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """Gate 15690a0e / task 0e8d96ba: develop_copilot_review (project-then-task)
    wins over the route-level --copilot-review flag, mirroring
    develop_test_gate / --no-test-gate — so one project can opt out (or in)
    without touching the route every project shares."""
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    monkeypatch.setattr(
        main_mod,
        "load_tool_default_models",
        lambda: ({"claude": "test-claude-model", "codex": "test-codex-model"}, ()),
    )
    monkeypatch.setattr(
        main_mod, "load_review_profile_policy", lambda: (None, "halt", ())
    )
    monkeypatch.setattr(main_mod, "post_results", lambda *a, **k: True)
    # No real Lithos: the default --lithos-url is the host's prod server (#474).
    monkeypatch.setattr(main_mod, "post_frictions", lambda *a, **k: None)
    monkeypatch.setattr(
        main_mod, "develop", lambda config, **kw: _result("approved", tmp_path)
    )
    seen: dict[str, Any] = {}

    def fake_guarded(config, result, **kw):
        seen["copilot_review"] = kw["copilot_review"]
        return None, None

    monkeypatch.setattr(main_mod, "deliver_guarded", fake_guarded)

    for i, (metadata_value, read_failed, flag, expected) in enumerate(
        (
            (True, False, (), True),  # metadata opts a story in, no flag
            # metadata opt-out beats the flag
            (False, False, ("--copilot-review",), False),
            (None, False, ("--copilot-review",), True),  # unset metadata → route flag
            (None, False, (), False),  # default: no request (deliberate spend)
            # PR #348 review F3: an UNREADABLE context doc may hold an explicit
            # opt-out — the spend dial fails closed, flag or no flag.
            (None, True, ("--copilot-review",), False),
        )
    ):
        monkeypatch.setattr(
            main_mod,
            "resolve_project_settings",
            lambda url, meta, v=metadata_value, rf=read_failed: ProjectDevelopSettings(
                copilot_review=v, context_read_failed=rf
            ),
        )
        # a fresh work dir per arm — the idempotency record would otherwise
        # replay arm 1's result and never reach deliver_guarded again
        arm_dir = tmp_path / f"arm{i}"
        arm_dir.mkdir()
        monkeypatch.setenv("LITHOS_LOOM_IDEMPOTENCY_DIR", str(arm_dir / "idem"))
        argv, _ = _daemon_args(tmp_git_repo, arm_dir, "--open-pr", *flag)
        assert main_mod.main(argv) == EXIT_SUCCEEDED
        assert seen["copilot_review"] is expected, (metadata_value, read_failed, flag)


def test_fetch_task_metadata_round_trips_title_and_metadata(monkeypatch: Any) -> None:
    """The on-demand ``--story`` path (converge / merge-gate) fetches the story
    through this helper at RUNTIME — the live daemon crashed every merge-gate
    run with ``name 'Mapping' is not defined`` because the name was imported
    for type-checking only. Exercise the real function body, not a stub."""
    from lithos_loom.plugins.story_develop import daemon_io
    from tests.support import make_task

    task = make_task("t1", title="Story", metadata={"project": "lithos-lens"})
    monkeypatch.setattr(
        daemon_io, "LithosClient", lambda *a, **k: FakeLithosClient(tasks=(task,))
    )
    assert daemon_io.fetch_task_metadata("http://lithos.test", "t1") == (
        "Story",
        {"project": "lithos-lens"},
    )
    with pytest.raises(LookupError):
        daemon_io.fetch_task_metadata("http://lithos.test", "missing")


def test_daemon_review_scope_metadata_threads_into_config(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """R1 (34bb82c4): develop_review_scope from project metadata reaches
    DevelopConfig.review_scope on the daemon path."""
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {
        "settings": ProjectDevelopSettings(review_scope="Single operator.")
    }
    _stub_daemon_run(monkeypatch, tmp_path, captured)

    from lithos_loom.plugins.story_develop import __main__ as main_mod

    argv, _ = _daemon_args(tmp_git_repo, tmp_path)
    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert captured["config"].review_scope == "Single operator."


def test_a_task_review_scope_survives_a_degraded_project_read(fake_client) -> None:
    """R1 review: the operational model set on the TASK must survive the
    degraded paths (no doc, no slug, failed read) like every task scalar."""
    scope = {"develop_review_scope": "Single operator."}
    assert (
        resolve_project_settings("http://x", {"project": "loom", **scope}).review_scope
        == "Single operator."
    )
    assert (
        resolve_project_settings("http://x", scope).review_scope == "Single operator."
    )
    fake_client.fail_connect = ConnectionError("lithos down")
    settings = resolve_project_settings("http://x", {"project": "loom", **scope})
    assert settings.context_read_failed is True
    assert settings.review_scope == "Single operator."


# ── brief review at dispatch (604fb936) ────────────────────────────────────────


def _brief_args(
    tmp_git_repo: Path, tmp_path: Path, **metadata: Any
) -> tuple[list[str], Path]:
    task_json = _write_task_json(
        tmp_path / "task.json",
        {
            "id": "t-1",
            "title": "Add a flag",
            "description": "Body.",
            "metadata": {"project": "loom", "prd": "docs/prd/x.md", **metadata},
        },
    )
    result_file = tmp_path / "result.json"
    return [
        "--repo",
        str(tmp_git_repo),
        "--task-json",
        str(task_json),
        "--work-dir",
        str(tmp_path / "work"),
        "--result-file",
        str(result_file),
    ], result_file


def _stub_phase(monkeypatch, captured: dict, outcome: Any) -> None:
    from lithos_loom.plugins.story_develop import __main__ as main_mod

    def fake_phase(url, config, ctx, **kwargs):
        captured["phase"] = {"ctx": ctx, "run_id": config.run_id, **kwargs}
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(main_mod, "run_brief_review_phase", fake_phase)


def test_daemon_brief_review_held_ends_the_run_with_its_escalation(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.brief_review_phase import PhaseOutcome
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {"settings": ProjectDevelopSettings(brief_review=True)}
    _stub_daemon_run(monkeypatch, tmp_path, captured)
    escalation = {
        "reason": "brief_review",
        "summary": "brief review at aaaaaaaaaaaa: 2 facts, 1 decision — approve",
        "brief": {"base_sha": "a" * 40, "mode": "full", "addendum": "**Brief…"},
    }
    _stub_phase(
        monkeypatch, captured, PhaseOutcome(proceed=False, escalation=escalation)
    )
    argv, result_file = _brief_args(tmp_git_repo, tmp_path)

    assert main_mod.main(argv) == EXIT_FAILED

    payload = json.loads(result_file.read_text())
    validate_result_schema(payload)
    assert payload["status"] == "failed"
    assert payload["escalation"] == escalation
    assert payload["run_id"] == captured["phase"]["run_id"]  # the gate's run
    assert payload["error"]["category"] == "input"
    assert "config" not in captured  # no coder ran


def test_daemon_brief_review_proceed_cuts_at_the_reviewed_commit(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.brief_review_phase import PhaseOutcome
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {"settings": ProjectDevelopSettings(brief_review=True)}
    _stub_daemon_run(monkeypatch, tmp_path, captured)
    appended = "Body.\n\n**Recheck against `bbbbbbbbbbbb` (2026-10-05)** — facts."
    _stub_phase(
        monkeypatch,
        captured,
        PhaseOutcome(proceed=True, start_sha="b" * 40, description=appended),
    )
    argv, _ = _brief_args(tmp_git_repo, tmp_path)

    assert main_mod.main(argv) == EXIT_SUCCEEDED

    config = captured["config"]
    assert config.start_sha == "b" * 40
    assert config.description == f"Add a flag\n\n{appended}"


@pytest.mark.parametrize(("dial", "expected"), [(True, True), (None, False)])
def test_daemon_brief_review_auto_facts_dial_reaches_the_phase(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch, dial, expected
) -> None:
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.brief_review_phase import PhaseOutcome
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {
        "settings": ProjectDevelopSettings(
            brief_review=True, brief_review_auto_facts=dial
        )
    }
    _stub_daemon_run(monkeypatch, tmp_path, captured)
    _stub_phase(monkeypatch, captured, PhaseOutcome(proceed=True))
    argv, _ = _brief_args(tmp_git_repo, tmp_path)

    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert captured["phase"]["auto_facts"] is expected
    assert captured["config"].brief_records == ()


_APPROVED_AT_A = {
    "run_id": "r0",
    "mode": "full",
    "base_sha": "a" * 40,
    "outcome": "approved",
}


def test_daemon_brief_review_records_the_phase_wrote_reach_the_config(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    # The PR body lists every appended addendum from the story's records: the
    # phase's own (it may have just appended one) win over the payload's.
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.brief_review_phase import PhaseOutcome
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {
        "settings": ProjectDevelopSettings(
            brief_review=True, brief_review_auto_facts=True
        )
    }
    _stub_daemon_run(monkeypatch, tmp_path, captured)
    written = (
        _APPROVED_AT_A,
        {"run_id": "r1", "mode": "delta", "base_sha": "b" * 40, "outcome": "x"},
    )
    _stub_phase(
        monkeypatch,
        captured,
        PhaseOutcome(
            proceed=True, start_sha="b" * 40, description="Body.", records=written
        ),
    )
    argv, _ = _brief_args(tmp_git_repo, tmp_path, brief_review=[_APPROVED_AT_A])

    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert captured["config"].brief_records == written


def test_daemon_brief_review_records_come_from_the_payload_without_a_phase(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    # A phase that read no story (a mirrored issue) returns no records: the
    # dispatch payload's — the story as re-read after its approval — stand.
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.brief_review_phase import PhaseOutcome
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {"settings": ProjectDevelopSettings(brief_review=True)}
    _stub_daemon_run(monkeypatch, tmp_path, captured)
    _stub_phase(monkeypatch, captured, PhaseOutcome(proceed=True))
    argv, _ = _brief_args(tmp_git_repo, tmp_path, brief_review=[_APPROVED_AT_A])

    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert captured["config"].brief_records == (_APPROVED_AT_A,)


@pytest.mark.parametrize(
    ("enabled", "metadata"),
    [(False, {}), (None, {}), (True, {"prd": ""})],
)
def test_daemon_brief_review_off_or_without_a_prd_never_runs(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch, enabled, metadata
) -> None:
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {
        "settings": ProjectDevelopSettings(brief_review=enabled)
    }
    _stub_daemon_run(monkeypatch, tmp_path, captured)
    _stub_phase(monkeypatch, captured, AssertionError("the phase must not run"))
    argv, _ = _brief_args(tmp_git_repo, tmp_path, **metadata)

    assert main_mod.main(argv) == EXIT_SUCCEEDED
    assert "phase" not in captured
    assert captured["config"].start_sha is None


def test_daemon_brief_review_failure_is_the_run_s_failure_not_a_dispatch(
    tmp_git_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    from lithos_loom.plugins.story_develop import __main__ as main_mod
    from lithos_loom.plugins.story_develop.daemon_io import ProjectDevelopSettings

    captured: dict[str, Any] = {"settings": ProjectDevelopSettings(brief_review=True)}
    _stub_daemon_run(monkeypatch, tmp_path, captured)
    _stub_phase(monkeypatch, captured, RuntimeError("Lithos unreachable"))
    argv, result_file = _brief_args(tmp_git_repo, tmp_path)

    assert main_mod.main(argv) == EXIT_FAILED

    payload = json.loads(result_file.read_text())
    validate_result_schema(payload)
    assert payload["status"] == "failed"
    assert "brief review" in payload["error"]["message"]
    assert "Lithos unreachable" in payload["error"]["message"]
    assert "config" not in captured
