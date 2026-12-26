---
title: Lithos Loom — Review miss diagnosis (deferred experiment design)
milestone: M-RMD
status: deferred
references:
  - docs/SPECIFICATION.md §5.5 (story-develop — the reviewer handoff, the `## Criteria` map and the panel round this PRD extends; the contract this document must not contradict) and §4.15–§4.17 (`develop review`, `eval review`, `eval rescore`)
  - docs/adr/0005-review-correctness-eval-harness.md (the seeded-defect harness D1 extends)
  - docs/adr/0006-review-variance-measure-before-reducing.md (measure before buying a mechanism; the minimum-detectable-effect precondition D3 is held to)
  - docs/prd/delivery-confidence.md (the active PRD — its outcome reading D0 supplies the trigger for this design, and its V1 is the evidence on the PR that comes first)
  - docs/prd/review-convergence.md (sibling — its non-goal "raising the panel's catch rate" and its rule that no coverage candidate is dispatched on a hunch; this PRD is the measurement that would justify one)
  - evals/review/README.md (case tiers, the escape-review process, the in-session-control and power rules)
  - Sashiko, https://github.com/sashiko-dev/sashiko — `designs/DESIGN_PARALLEL_POST_VERIFICATION.md`, `docs/benchmarking.md` (read at commit 4058863, v0.9.5)
  - ReviewBench, https://github.com/review-bench/ReviewBench — `docs/METHODOLOGY.md`, `docs/JUDGING_INPUT.md`, `docs/OFFLINE_EVAL.md`, `AGENT_CONTRACT.md` (read 2026-11-24)
  - CRBugBench — Yang et al., "(When) Should a Software Factory be Lights-off? Benchmarking Code Review Agents on Bug Detection", arXiv:2610.13668v1, and https://github.com/malusamayo/CRBugBench (read 2026-11-29)
labels: [lithos-loom, story-develop, review, eval, planning]
---

# Review miss diagnosis (deferred experiment design)

> **Status (2026-12-01).** Deferred. This is an experiment design, not a
> set of stories to file. The work that serves the goal directly, an
> outcome reading on delivered PRs and evidence on the PR itself, is in
> `delivery-confidence.md`. This document keeps the design of three things
> for when there is a reason to build them: D1, a record of what reviewers
> ruled out; D3, an audit of that record; and the ReviewBench bench D3 is
> measured on. D1 is built on the trigger under *Sequencing* and D3 only on
> D1's reading. The design was revised after three reviews on PR #466
> (2026-11-25, 2026-11-29 and 2026-11-30) and deferred after a fourth on
> 2026-12-01; what each changed is under *Provenance*. Nothing here has
> been built or run. The thresholds marked *proposed* are mine and are
> listed again under *Open questions*.

## Summary

When the panel misses a defect, loom cannot say why. A reviewer writes
findings or `LGTM`; whatever it looked at and decided was fine leaves no
trace. So a miss where the reviewer never looked at the defective path and a
miss where it looked, suspected the defect and argued itself out of it are the
same row in the eval table, and they call for opposite remedies: the first is
coverage, the second is verification.

This document designs one instrument and one mechanism behind it:

- **D1** makes the reviewer write down what it ruled out, and makes
  `eval review` give each miss a cause: a recorded dismissal the audit could
  reach, a recorded dismissal it could not, no matching dismissal, or
  unknown.
- **D3** audits the dismissals that rest on code the reviewer did not read,
  in a fresh session. It is built only if D1's reading says the share of
  misses the audit could reach is worth recovering. It brings its own test
  bench, an adapter for the external benchmark ReviewBench, and it ships
  only against a decision rule of its own, fixed before its run.

Why it is deferred: the outside priors put the audit's gain at one to three
points of recall, and most of this document is the apparatus for measuring a
gain that small. Evidence from running the code and a count of what actually
escaped come first (`delivery-confidence.md`). This design comes back when
that count shows defects a different review would have prevented.

It is not a proposal to adopt another review tool, and it does not claim the
panel's catch rate will rise. ADR 0006's stance holds: measure first.

## Evidence

### Sashiko: a measured miss class loom cannot currently see

Sashiko is an open-source agentic reviewer for the Linux kernel (Google,
donated to the Linux Foundation; about 1,200 reviews a day on public kernel
lists). Its pipeline is a planner, up to eight parallel single-concern
analysis stages, a verification stage and per-finding post-verification.
Every analysis stage must emit two lists: `concerns[]` and
`dismissed_concerns[]`, the candidates it ruled out, each with the code that
rules it out.

Its design note for the verification redesign reports, on a 99-entry
benchmark of real kernel bugs that had passed human review:

- In **6 of 37 misses** a stage identified the exact ground-truth bug and
  talked itself out of it on an unverified assumption (an unseen caller frees
  the pointer; an inner spinlock stands in for the socket lock). The bug was
  recorded only as a dismissal and nothing audited it.
- A single verifier handling 5–15 candidates in one session silently dropped
  valid secondary findings.

The fix classifies every concern and every dismissal by its evidence. A
dismissal that rests on unread code goes to its own fresh session with one
question and a symmetric rule: neither the bug claim nor the dismissal is
accepted without code that proves it across all call sites. Their before and
after:

| Suite | Exact detection before | After | Findings |
|---|---|---|---|
| 99 entries (97 reviewed) | 55.7% | 62.9% | 333 → 326 |
| 999 entries (986 reviewed) | 46.0% | 47.4% | 4,164 → 3,889 (−6.6%) |

Two things follow. The mechanism is real but modest: a point and a half on
the full suite, with less noise. And the small suite overstated the gain
about fivefold, which is loom's own K=5 lesson from RH-5 arriving from an
independent project. The 75.8% detection rate Sashiko publishes is a later
model and version and says nothing about this mechanism.

### Loom today (verified 2026-11-24)

- `prompts/FORMAT.md` defines `## Status`, `## Summary`, `## Findings` and
  `## Criteria`. Nothing records a concern considered and rejected. The
  reviewer prompts say an issue mentioned only in summary prose is invisible
  to the pipeline; a dismissal is not mentioned anywhere.
- The structured review report (`review_report.py`, the contract `eval
  review` consumes) carries findings per reviewer and nothing else a miss
  could be diagnosed from.
- `eval review` reports catch, severity, false positive and noise per case.
  It has 23 cases: 6 floor, 17 frontier. A miss has no cause column.
- The prior on the cause is single-pass variance plus anchoring on the
  coder's summary (the influx #239 dogfood), and RH-2 and RH-8 found that
  neither a stronger profile nor a different model is the operational fix. A
  reviewer that saw the defect and rationalised it away is one concrete form
  that variance could take. Loom has no measurement of it either way.

### The harness cannot power a mechanism comparison

RH-5 established that K=5 has about 11% power at a mid-band catch rate, so
only near-total moves on near-zero or near-saturated cases are readable.
Sashiko's own gain on its full suite was 1.4 points. A lever of that size is
invisible on 17 frontier cases at any K loom would pay for.

### ReviewBench

ReviewBench (GitHub, MIT) is 219 public pull requests from 187 repositories
with 2,565 golden findings; a 25-PR test set carries 342. TypeScript is 31%
of the full set and Python 19%. It runs offline with no registration, and it
has a judge-only path: findings produced by any runner, written as
`{file, start_line, end_line, message}` per PR, are scored by `npm run
judge`. Loom findings already carry `files: ["path:line"]`.

Published leaderboard readings (high-severity slice, 2026-10) give reference
points on the engines loom already drives: Codex GPT-5.6 Sol at 70.2 F1
(96.3 precision, 55.3 recall), a single claude-opus-5-5 agent at 69.3, the
top entry at 83.0. Precision is 90–97% for almost every entry; recall is what
separates them.

What it does not measure, stated up front because it bounds every reading:

- **No acceptance criteria.** The brief is the PR title and body. Loom's
  criteria map and its tracing of the original failure mode are not
  exercised.
- **The golden set is about 98% machine-produced**: 54% from LLM review
  agents, 44% from Copilot code review, 1.5% from human review comments.
  Grounded recall means "found what other LLM reviewers found".
- **The judge and matcher are LLMs** (Claude Sonnet 5 on the leaderboard).
- **Answers are public.** The upstream PR discussions and fix commits are on
  GitHub; ReviewBench's own testing found a network-restricted Codex reviewer
  still read upstream review comments through its GitHub connector on about
  half the PRs, and another reviewer fetched them from the unauthenticated
  GitHub API, so withholding a token does not help.

### CRBugBench: priors on effect size and on where a miss happens

"(When) Should a Software Factory be Lights-off?" (Yang et al., Microsoft,
arXiv:2610.13668, October 2026) scores review agents on 1,000 open-source
review tasks whose ground truth is one human-verified bug each, either
caught in review or fixed after merge. It measures recall only, on models a
generation behind loom's, and its multi-agent arms ran on one model. Three
of its results bear on this PRD:

- **Most misses are diagnosis, not coverage.** 95.6% of runs opened the file
  holding the defect, 80.2% wrote a finding on that file, and 56.2%
  identified the bug.
- **More agents buy little.** Ensembles of three or five reviews, a second
  agent refining the first's review, and an orchestrator with sub-agents
  moved top-five detection by between −3.7 and +6.0 points, at two to five
  and a half times the cost. A mixed-model ensemble did no better than a
  same-model one.
- **A second pass over a review is worth low single digits**: +1.4 and +3.0
  points on its two tracks at about twice the cost, in line with Sashiko's
  1.4.

## Problem statement

1. A miss has **no recorded cause**, so every coverage candidate is argued
   from anecdote.
2. A reviewer's **dismissal is never checked**. A finding at least meets the
   coder, who may dispute it; a dismissal meets nobody.
3. The eval harness has **no power for small effects**, so a mechanism the
   size of D3 cannot be judged on it, and the external benchmark that has
   the power is not wired up.

## What you could and could not do if this were built

With D1:

- Read why a frontier case was missed: `uv run lithos-loom eval review
  --case lens34-truncation --report-dir DIR` prints, beside the catch count,
  a cause for each expected defect a sample missed: dismissed and
  audit-eligible, dismissed and not eligible, no matching dismissal
  recorded, or unknown.
- Re-derive that split offline from a retained report directory with
  `eval rescore`, at judge cost only.
- See a reviewer's ruled-out concerns in the `develop review` report and in a
  run's review handoff.
- Check a real escape against the dismissals its run recorded.

With D3, only if built:

- Turn the audit on per project (`develop_review_dismissal_audit`, name
  proposed) and see each audited dismissal's outcome, `upheld` with the
  quoted code or `promoted` to a finding.
- Run loom's review over ReviewBench PRs with
  `evals/reviewbench/run --set test --out RUN_DIR` (script name proposed),
  then score the result with ReviewBench's own judge.

Not in scope:

- Evidence that a change's tests detect its defect, and the outcome reading
  on delivered PRs. Both are in `delivery-confidence.md`.
- Auditing *findings* before they cost a coder round (see *Measurement
  alongside*).
- A standing ReviewBench baseline for loom's review, a comparison of panels
  on it, or a leaderboard entry. The adapter is D3's bench (*Proposed
  decisions*).
- Per-path reviewer notes in the manner of Sashiko's maintainer notes. A
  candidate, not carried.

## Stories

1. **D1 — Reviewers record what they ruled out, and a miss gets a cause.**
   As the operator, I want every reviewer handoff to carry a `## Dismissed`
   section listing each concern the reviewer considered and rejected, with
   the candidate defect, the code that rules it out (`path:line`), whether
   the reviewer read that code or assumed it (`basis: read | assumed`), and
   the severity it would have had; and I want `eval review` to ask its judge,
   for every expected defect a sample did not catch, whether a dismissed
   entry describes that defect, and to give each such miss a cause, per case
   and pooled over the frontier, so that the next coverage candidate is
   chosen on a count.
   - **Built on a trigger from real escapes.** The outcome reading in
     `delivery-confidence.md` records, for each confirmed defect in a
     delivered PR, what would have prevented it. D1 is built when that
     record holds enough defects that a different review would have
     prevented (*Sequencing*). The trigger is keyed on that column and not
     on observed dismissals, because until D1 exists nothing records a
     dismissal to observe.
   - **The unit is one uncaught expected defect, not one run.** Nine of the
     17 frontier cases declare two expected defects and the other eight
     declare one (26 in all), and the harness
     scores a run caught only when every one of them matches. A sample of
     `lens34-truncation` that reports the false truncation warning and
     misses the overlap ordering has one miss, the overlap ordering, and a
     dismissal of the truncation warning in that sample says nothing about
     it. So each uncaught expected defect is diagnosed on its own: the judge
     is asked about that defect's mechanism, and the judge-free facts below
     use that defect's declared file. From here on a *miss* is one uncaught
     expected defect in one sample. No run-level cause is reported; the
     harness's run-level catch count is unchanged and printed beside it.
   - **Four causes, and D3's build rule reads only the first.**
     - *dismissed, audit-eligible*: an entry describes the defect, its basis
       is `assumed`, its would-be severity is at or above the reviewer's
       blocking threshold, and it is among the entries D3's cap would take
       from that reviewer's round (five, highest severity first, ties in the
       order written). This is exactly the selection D3 would make, and D1
       computes it with the code D3 would use.
     - *dismissed, not eligible*: an entry describes the defect but is
       labelled `read`, sits below the threshold, or falls outside the cap.
       Reported by reason. A `read` label on the dismissal of a real defect
       is the evidence that the label cannot be trusted.
     - *no matching dismissal recorded*: the section parsed and the judge
       matched nothing in it. The label says only that. It does not show
       that the reviewer never looked at the defective path.
     - *unknown*: the section was missing or malformed, or the judge call
       failed. Counted and listed, never folded into another cause.
   - **Two facts that need no judge**, recorded beside the cause for every
     miss. Every expected defect already declares the file it sits in.
     - *A finding on the defect's file?* Read from the review report: did
       any finding of the sample name that file. A finding on the right file
       with the wrong diagnosis is a different miss from no finding there at
       all. This is derivable from every retained report today with `eval
       rescore --no-judge`, before anything else in D1 is built.
     - *Read beyond the diff?* Read from the reviewer's transcript: did the
       reviewer open that file, not only see its hunks in the diff. Recorded
       into the report at run time, because eval reports do not retain
       transcripts.

     Two expected defects in one file, as in `lens34-truncation`, share
     both facts. For them the facts say where the reviewers looked and not
     which defect they saw.

     CRBugBench's split is the model (*Evidence*). It is what makes *no
     matching dismissal recorded* readable: never opened, opened with no
     finding, or a finding with the wrong diagnosis.
   - Observability only. An empty section is valid ("none"); a missing or
     malformed one is recorded and never fails or re-prompts a run. This is
     deliberately weaker than the `## Criteria` contract.
   - The section reaches the structured review report, the `develop review`
     markdown, and the retained eval reports, so `eval rescore` can derive
     the split without re-running agents.
   - **Kept by head SHA for a delivered PR.** A run directory is cleaned up
     on success, so the review report for the approved head is kept in a
     durable place keyed by that head (*proposed*; where is an open
     question). A real escape can then be checked against the dismissals
     its run recorded, which is D1's cause read on a real defect instead
     of a seeded one. The dismissals do not go in the PR body. The body
     is for verified behaviour and unresolved gaps
     (`delivery-confidence.md`, V1).
   - Behind a switch that defaults off outside the eval, because a prompt
     change is a lever: the six floor cases must stay `ok` with it on before
     any project enables it.
   - **The reading**, fixed before the run: one arm over the 17 frontier
     cases at K=5 with the section on, which is 130 chances to miss an
     expected defect. Report the pooled count of misses,
     the count under each cause, the two judge-free facts for each miss, the
     audit-eligible share with its Wilson interval, and the cases the
     eligible misses fall in. Unknowns stay in
     the denominator, so they count against the build rule; the share is
     also shown with them counted as eligible, as its upper bound. Every
     recorded dismissal is reported too, matched or not, with its basis and
     severity and the number per review D3 would select, because that number
     is what an audit would cost. The frontier headline of this run is not
     compared with stored baselines; they were not run in its session.
   - Paired updates: `prompts/FORMAT.md`, the reviewer prompts, SPEC
     §5.5, `docs/cli/review.md`, `evals/review/README.md`, and
     `docs/result-schema.json` only if the section reaches `result.json`.

2. **D3 — Audit the dismissals that rest on unread code.** *Built only if
   D1's reading meets the rule below.* As the operator, I want each
   dismissed entry whose basis is `assumed`, and whose severity would have
   blocked, to be handed to a fresh read-only session with no persona and no
   coder summary, on a different engine from the reviewer where the panel has
   one, carrying that entry, the story's effective acceptance criteria and
   review scope, and one question: quote the code that makes
   this failure impossible across every caller, or state the path on which it
   happens; with `upheld` requiring the quoted code and `promoted` becoming
   a finding from an `audit` reviewer under the blocking threshold of the
   reviewer whose dismissal it was, so that a defect the panel saw and
   rationalised away costs one short session instead of an escape.
   - One entry per session, capped per reviewer round (default proposed: 5,
     highest severity first, ties in the order written). Sashiko's evidence
     against a shared verifier is the reason for one-per-session.
   - **A promotion is judged in the story's operational model.** The audit
     prompt carries the two blocks every reviewer prompt carries: the
     effective acceptance criteria and `develop_review_scope`. The auditor
     sets the promoted finding's severity under the reviewers' rules and is
     not bound by the severity the dismissal recorded. A real defect that is
     not this change's to fix is promoted as `out-of-scope` with its reason,
     as a reviewer would file it. Without the two blocks the auditor can
     narrow a suspected race to a second invocation by the operator and
     promote it as blocking with no way to know the project excludes that.
     This is the class that stalled five runs in 2026-09 at $495 between
     them (`review_scope.py`).
   - **Which promotions block.** Blocking thresholds in loom are per
     reviewer, and the `audit` reviewer has none of its own.
     - *An ordinary promotion takes the threshold of the reviewer whose
       dismissal it came from.* It blocks exactly when the same finding
       from that reviewer would have. D1 counts eligibility against the
       same threshold, so what the build rule counts is what can block.
     - *An out-of-model promotion never blocks, at any threshold.* A
       promotion is out-of-model when its failure path needs an actor or a
       condition that neither the acceptance criteria nor the review scope
       puts in scope: a second host, say, or a second invocation of a
       command the operator runs by hand. The auditor marks it in a
       structured field and names the actor. The orchestrator records it at
       `minor` and keeps it out of the blocking set. The cap at `minor`
       would not do this alone: `security`, `test-quality` and
       `dependency-hygiene` block at `minor`, and there is no severity
       below it. With no review scope set, no promotion is out-of-model.
     - *This is stricter than the rule for reviewers, on purpose*
       (*proposed*). An out-of-model finding from a reviewer that blocks at
       `minor` still blocks today, and leaves through the coder's
       `needs-decision` or dispute route. The audit is an addition whose
       ship rule limits false blocking promotions, so it does not get to
       start that route.
     - Hermetic tests cover: both blocks render in the audit prompt; a
       `minor` promotion from a reviewer that blocks at `minor` blocks; the
       same promotion marked out-of-model does not; a `minor` promotion
       from a reviewer that blocks at `major` does not.
     - ReviewBench PRs carry no scope, so its false-promotion count does
       not exercise the out-of-model rule; the first project to turn the
       audit on is where it is observed.
   - Inside the shared panel-round primitive, so story-develop, `converge`,
     `develop review` and `eval review` all exercise the same code.
   - Per-project switch, default off.
   - **Build rule** (*proposed*, fixed before D1's run): *audit-eligible*
     dismissed misses are at least 15% of pooled frontier misses, in at
     least 3 samples across at least 2 cases. A miss is one uncaught
     expected defect (D1), so two eligible misses in one sample count twice
     in the share and once towards the three samples. Sashiko's 16% is the
     only prior. A matching dismissal the selection would not reach,
     including one beyond the cap, does not
     count: an audit handed none of them recovers nothing. Below the bar the
     candidate is closed with the reading. If the dismissed misses are there
     but labelled `read`, the audit as specified here is not built, and the
     classifier variant in the last bullet comes back as a revision of this
     PRD.
   - **The bench: a ReviewBench adapter, built only once the build rule is
     met.** Loom's 17 frontier cases cannot resolve a gain of a few points
     or count false promotions (*Evidence*), so D3 is measured on
     ReviewBench. An on-demand adapter under `evals/reviewbench/` builds,
     for each PR, a repository frozen at the review point and runs
     `lithos-loom develop review base..head` on it with the shipped
     `standard` panel and the audit on, the PR title and body as the
     acceptance text, and every gate check off (`--check-state NAME=off`
     for lint, typecheck, sast and test; `format` is not a standalone check
     and takes no override; the repositories are third-party and in over a
     dozen languages). It writes loom's findings in ReviewBench's judging
     input format. The first run is over the 25-PR test set, which carries
     342 golden findings; the sizing below says when that is not enough.
     - Host-only, not part of `make check` or CI, like the other evals. The
       mapper (loom finding → ReviewBench finding) is unit-tested
       hermetically. ReviewBench is cloned beside loom, never vendored; the
       reading records its commit, the judge provider and model, loom's
       resolved panel, and the cost per PR.
     - `out-of-scope` findings are written to a separate directory and left
       out of the score, matching the eval harness's rule that a deferral
       is an escape.
     - Scoring is ReviewBench's own judge, with both arms judged in one
       session; loom#307 found the judge stable within a session and
       drifting between them. Grounded precision leaves out every finding
       that matches nothing in the golden set, so it cannot see a novel
       false positive. That is why the rule below counts false promotions
       directly.
     - Priced before it is paid for: the three-PR smoke gives the cost of a
       panel round and of the audit, and the README states both before the
       full run.
   - **Answer leakage is an acceptance condition of the bench.** A reading
     from a run without every control below is not recorded. Two leaks
     are prevented and one is detected.
     - *A per-PR git snapshot (prevented).* Loom mounts the repository's
       whole git directory read-only into each reviewer's container, so
       every ref and object in it is readable with no network request, and
       a `git log --all` looks like ordinary review work in a transcript. A
       full mirror would hand the reviewer the later fix commits. The
       adapter builds each PR's repository from nothing: `git init`, a
       fetch of exactly the recorded base and head commits with no tags and
       no other refs, and the remote removed, so nothing in the checkout
       names the upstream PR. A fix commit is a descendant of the head and
       is not in it.
     - *Hosted tools off (prevented).* Web search and connectors run on the
       model host, where no network control on the container reaches them.
       They are turned off in the agents' own configuration.
     - *Network fetches (detected, not blocked).* Loom's agent containers
       take docker's default bridge, so a reviewer can still reach GitHub
       with one command. Every tool call is in the transcript: the adapter
       checks each one for a request to a GitHub host, a web fetch, a
       search call or a connector call, drops a PR with any,
       and the reading states the count. The check is unit-tested against
       fixture transcripts containing each kind of call, in both engines'
       transcript formats.
     - *A usable transcript for every turn (required).* With egress open,
       the transcript is the only evidence that no fetch happened, so a turn
       without one is an unchecked turn. A valid verdict does not show the
       transcript is whole: loom accepts a reviewer's handoff from a turn
       that then failed (SPEC §5.5, reviewer artifact salvage), and a usage
       limit can move a reviewer to the other engine part-way through. The
       adapter keeps each run's agent directories instead of letting the run
       clean them up, lists every agent turn the run made (each attempt,
       including failed and salvaged ones, those after an engine switch, and
       the audit's own turns),
       and requires for each a transcript that exists, parses in full and
       belongs to that turn's session. A PR with any gap is excluded,
       with the reason. If the run directory does not already
       name every attempt's session, recording it is part of this story.
       The coverage check is unit-tested against fixture run directories: a
       salvaged failed turn, an engine switch, a missing transcript and one
       cut short.
     - *Why not block egress.* That needs an option to put agent containers
       on a restricted docker network, with an egress proxy behind it, for
       this one benchmark. Loom's reviewers are given a local diff and a
       brief and are not built to read PR discussions, which is where
       ReviewBench saw the leak. Detection also measures whether blocking
       is needed. A leak drop is an exclusion under the completeness rule
       below, so a run with more than two is not read, and in that case
       blocking egress is the repair. What detection cannot do is catch a
       fetch the check does not recognise; the reading says so.
     - *Exercised in the smoke.* Before the 25-PR run, the three-PR smoke
       shows that each snapshot holds no ref beyond the two fetched and no
       commit that is not an ancestor of them, that the reviewers' sessions
       had no search or connector tool available, and that every agent turn
       of the smoke has a usable transcript the fetch check ran over. The
       full run does not start until all three hold. A live smoke cannot
       force a salvage or an engine switch, so those paths rest on the
       fixtures above.
   - **Complete reports before any score.**
     - The adapter reads the `--json` report, not the exit code. `develop
       review` exits non-zero for a completed review with blocking findings,
       for an incomplete panel and for an intake failure alike; skipping on
       exit code would drop the reviews that caught something.
     - A PR's review is complete when the report's base and head match
       ReviewBench's manifest, every reviewer in the resolved panel is
       `LGTM` or `FINDINGS`, and every agent turn has a usable transcript
       (above). `invalid`, `not-run` and `infra_failed` are
       incomplete. A partial report is never scored: its control arm would
       be short a reviewer.
     - An incomplete review is re-run whole under a fixed policy
       (*proposed*: two retries per PR).
     - A completed review with no findings writes a findings file with an
       empty array. ReviewBench drops a PR that has no file instead of
       counting its misses.
     - A PR still incomplete is excluded, as is a PR dropped for a network
       fetch or a transcript gap. The reading lists each exclusion with
       its reason and states the coverage before any score; the judge
       summary's PR count must equal it; every run writes to a fresh
       directory. *Proposed*: with more than two of 25 excluded, or the
       same share of a larger run, the run is repaired and repeated, not
       read.
   - **The A/B is nested, so it needs no second panel run.** The audit runs
     after the reviewers and only adds findings. One audited run per PR
     gives both arms from the same reviewer sessions: the panel's own
     findings are the control, and those plus the `audit` reviewer's are the
     treatment. The between-run variance of a panel run twice, which would
     swamp a same-panel on/off contrast, drops out. Two counts over the
     promoted findings are measured, each with a 90% bootstrap interval over
     PRs:
     - *recovered*: promoted findings matching a golden true positive that
       no panel finding matched, as a share of the golden true positives.
       This is the gain in grounded recall.
     - *false blocking promotions*: promoted findings that block under the
       rule above and
       match a golden false positive, or match nothing and are
       classified false positive, per PR. *True* blocking promotions are
       counted the same way.

     The nesting cannot show the `## Dismissed` section's own effect on the
     reviewers (D1's floor check covers regression only), or anything past
     the first round of a live run. The audit's turns come under the bench's
     leak and transcript rules: a PR with an audit turn that fetched, or that
     has no usable transcript, is excluded.
   - **Minimum worthwhile gain**, fixed before the audited run from measured
     cost. *Proposed*: the audit must buy
     recall at no worse than twice the panel's own price, that is, recovered
     ≥ panel recall × (audit cost ÷ panel cost) ÷ 2. A panel at 50% recall
     with an audit costing a tenth of a panel round sets the bar at 2.5
     points, about 9 of the 342 findings. For scale, Sashiko's redesign, a
     broader change than this audit, measured 1.4 points on its large suite.
   - **Sized for the decision, before paying.** Separating zero from the
     minimum worthwhile gain is not enough. Against a 2.5-point bar, an
     interval of +0.2 to +4.8 excludes zero and still ends *inconclusive*.
     The run is sized so that both ends of the rule below can be reached.
     *Proposed*: 80% power on the recall criterion at each end. That is an
     80% chance that the lower bound of *recovered* clears the bar if the
     true gain is twice the bar, and an 80% chance that its upper bound
     falls below the bar if the true gain is zero. It is not an 80% chance
     of *ship*: shipping also needs the false-promotion limit and the floor
     check to pass. Under a normal
     approximation both need the projected 90% interval to reach no further
     than about two-thirds of the bar on each side of the estimate. A true
     gain between the two references most often ends inconclusive, and
     Sashiko's 1.4 points against a 2.5-point bar would sit there; resolving
     that region takes a tighter interval and so more PRs.
     The projection takes D1's eligible dismissals per review and, from an
     audited pilot, the audit's cost and the rate of *adjudicated net-new
     recoveries* per audited dismissal: promotions judged to match a golden
     true positive that no panel finding matched. A raw promotion rate
     overstates it, because a promotion can be false, repeat a panel
     finding, or match nothing in the golden set. The pilot starts as the
     three-PR smoke and is extended until that rate has an interval narrow
     enough to project from; the number of audited dismissals behind it is
     stated with the projection. If the 25 PRs cannot meet the sizing, the
     run is sized from the 219-PR set to the count that can, with that count
     and its cost stated first, or the candidate is closed as unaffordable
     to resolve.
   - **Decision rule** (*proposed*, fixed before the audited run).
     - *Ship*, default-on for a project, only if all hold: the lower bound
       of *recovered* is at or above the minimum worthwhile gain; false
       blocking promotions are at most one per ten PRs and fewer than the
       true blocking promotions; the floor cases stay `ok` with the audit
       on.
     - *Closed* if the upper bound of *recovered* is below the minimum
       worthwhile gain, or the false-promotion limit is broken.
     - *Inconclusive* otherwise: the switch stays off by default and no
       default changes.

     Promoted findings are few enough to read. The reading lists each with
     the classifier's label, and a hand label overrides it. Grounded
     precision is reported and is not the guardrail, for the reason given
     under the bench. Recovered samples on the frontier cases are
     reported and not part of the rule. The added cost per review is
     reported with the result.
   - The audit trusts the reviewer's own `basis:` label. If D1 shows
     reviewers label assumed dismissals as `read`, the selection moves to a
     classifier pass, as Sashiko's does; that is a design change to raise in
     the story's brief, not a silent extension.

**Measurement alongside, not a story.** The mirror question is how often a
*finding* is wrong and what it costs. Zero tokens: over retained run
directories, count findings that closed `accepted` after a coder dispute, and
the rounds each run spent on them. If false positives turn out to buy whole
rounds, a fresh-session check of blocking findings before the coder sees them
becomes a candidate with a number behind it. Today it has none.

## Proposed decisions

1. **Sashiko is not adopted, as a replacement or an addition.** Its projects
   are a compile-time Rust enum (linux, sashiko, gcc, qemu, zephyr,
   e2fsprogs) and its stage instructions are Rust constants per project; the
   prompt-directory override does not reach them. There is no Python or
   TypeScript profile and no published result outside C (75.8% on the
   kernel, 58.5% on GCC). It has no acceptance-criteria concept, finding
   lifecycle or gate. Its false-positive rate, under 20% by its maintainers'
   sampling at about four findings a patch, suits a mailing list with a
   human reader and not a loop where a blocking finding buys a coder round.
   If it is ever wanted as a second opinion, the slot is the trusted-bot
   external-review path, since its GitHub mode posts PR comments.
2. **Two mechanisms are ported as ideas, in order**: the dismissal record
   (D1), then its audit (D3). Per-path notes and a stage planner are not
   carried.
3. **ReviewBench is D3's bench, not a standing instrument and not a
   target.** It measures generic bug-finding on third-party code with no
   acceptance criteria, which is a weak proxy for confidence in what loom
   delivers. The adapter is built only if D3 is. `eval review` stays the
   instrument for acceptance-criteria audit and for loom's own blind-spot
   classes, and its floor stays the regression gate. **The comparison of
   the panel with one generalist is not carried.** An earlier draft ran
   the `standard` panel against one cold generalist on the test set. That
   asks whether the panel earns its cost, not whether delivered code can
   be trusted. CRBugBench's multi-agent arms moved detection by −3.7 to
   +6.0 points and the 25-PR test set resolves about 11, so the expected
   result was an interval that includes zero. If the bench is built, the
   comparison costs one more arm and can be decided then. **CRBugBench
   was considered and is not carried.** Its
   ground truth is human-verified and it has a track of bugs that escaped
   human review, both of which ReviewBench lacks. But the public repository
   is a rebuild from the paper's description with no licence; its tasks are
   Harbor-format with the judge inside the container; one repository's
   history is up to 19 GB; and with one known bug per task it cannot count
   the false positives D3's rule needs. It is the candidate bench for recall
   if ReviewBench's machine-produced golden set proves to be the limit.
4. **No default changes on this PRD's authority.** D1's section and D3's
   audit are switches that default off; turning either on for a project is a
   decision taken on the readings.
5. **This design is deferred behind evidence on the PR and an outcome
   reading** (`delivery-confidence.md`). D1 is built on the trigger under
   *Sequencing*, and D3 and its bench only on D1's reading. Until then
   nothing here is filed as a task.

## Sequencing

| Order | Story | Why here |
|---|---|---|
| on the trigger | D1 | the cheapest paid reading, and D3's build rule needs it |
| on D1's reading | D3 | its bench is built first and the audit is measured on it |
| any time | the false-positive count | zero tokens |

**The trigger** (*proposed*): the outcome ledger in `delivery-confidence.md`
holds at least three confirmed defects, on at least two delivered PRs, whose
recorded prevention is *a different review*. Below that, the misses that
reach production are not the kind this design addresses, and it stays
deferred.

If the trigger is met, the outcome is: the frontier table has a cause
column; and D3 is closed on D1's reading with the number that closed it, or
built and then shipped against its rule, closed, or recorded as inconclusive
with the switch left off.

## Non-goals

- Raising the catch rate by prompt or persona changes. Any such change still
  goes through the escape-review process.
- Changing which findings block, or the coder's dispute path.
- Replacing the judge. Both instruments keep their own.

## Open questions

1. Are these the right bars? The trigger (three confirmed defects on two
   PRs that a different review would have prevented); the build rule (15%
   audit-eligible, 3 samples, 2 cases); the minimum worthwhile gain (recall
   at no worse than twice the panel's price); the ship bound (the 90% lower
   bound at or above that gain); the noise limit (one false blocking
   promotion per ten PRs, and fewer false than true); the sizing references
   (80% power on the recall criterion at twice the bar and at zero). The
   last one decides whether a gain of Sashiko's size can be resolved at
   all, and what that costs.
2. Should D1's switch be a project-context key like `develop_brief_review`,
   or eval-only until D3 is decided? The section costs every reviewer turn
   some output whether or not anything reads it.
3. Where is a delivered PR's review report kept by head SHA: on the `pr`
   gate, as a finding on the story, or in a directory the daemon retains?
4. Should an out-of-model promotion never block, as proposed, or behave as
   it would from the source reviewer, where at a `minor` threshold it
   blocks and leaves through the coder's `needs-decision` route?
5. The bench: a loom finding can name several files, and ReviewBench matches
   within a file. One entry per file named, or one for the first? The
   proposal is one per file, with the choice recorded in the reading.
6. The bench: which judge key and model. The judge calls a provider API
   directly, so it is metered spend and not a CLI subscription.
7. The bench's completeness policy: two retries per PR, and a repeat
   instead of a reading past two exclusions in 25.
8. The bench detects network fetches and does not block them. Is that
   enough, with egress blocking added only if a run drops more than two
   PRs for it?

## Provenance

| Story | From | Date |
|---|---|---|
| D1, D3 | Sashiko's `dismissed_concerns[]` and symmetric proof bar; Dave's question on what loom can learn from it | 2026-11-24 |
| D2, a ReviewBench baseline (removed as a story 2026-12-01; its adapter is D3's bench) | Dave's follow-up on ReviewBench | 2026-11-24 |
| false-positive count | the review of Sashiko's per-finding verification | 2026-11-24 |
| D1's four causes; D2's leak controls, completeness and claim limits; D3's nested A/B and decision rule | the review on PR #466 | 2026-11-25 |
| D2 detects network fetches instead of blocking egress | Dave, on the cost of a container-network option for one benchmark | 2026-11-25 |
| D1's two judge-free facts; D2's expected effect against its resolution; CRBugBench considered | Dave's question on the CRBugBench paper (arXiv:2610.13668) | 2026-11-29 |
| D1's unit of diagnosis and the cap in audit eligibility; D2's transcript coverage and the reading of a non-detection; D3's scope blocks and decision sizing | the second review on PR #466 | 2026-11-29 |
| D3's blocking rule for promotions; the frontier count corrected to 26; the sizing labelled as power on the recall criterion | the third review on PR #466 | 2026-11-30 |
| D0; D2 removed and its adapter moved under D3; the panel comparison dropped | Dave's goal for this work: confidence in the code loom generates | 2026-12-01 |
| Deferred as an experiment design; D0 moved to `delivery-confidence.md`; D1 keyed on a trigger from real escapes and its report kept by head SHA | the review of 2026-12-01 on PR #466, and Dave's decision to defer D3 and the ReviewBench adapter | 2026-12-01 |
