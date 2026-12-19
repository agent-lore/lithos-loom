---
title: Lithos Loom — Delivery confidence
milestone: M-DC
status: draft
references:
  - docs/SPECIFICATION.md §5.5 (story-develop — the acceptance-criteria map, the coder's test-first discipline and the test gate this PRD builds on; the contract this document must not contradict), §2.2 (the shadow auto-merge record and the external-review ingestion D0 reads), §4.4a (`lithos-loom gates --shadow`, the read side D0 extends) and §4.15b (`develop merge-gate`, the zero-token check on the merge result)
  - docs/adr/0003-code-quality-review-strength.md §11 (calibration against outcome signals; reserved there as a later phase, and D0 is its first cut)
  - docs/adr/0006-review-variance-measure-before-reducing.md (measure before buying a mechanism; V1's pilot is held to it)
  - docs/prd/review-convergence.md (sibling — R5 made approval mean the story's criteria are met, and M1 is the shadow record D0 reads)
  - docs/prd/review-miss-diagnosis.md (deferred experiment design — the dismissal record D1, its audit D3 and the ReviewBench bench; built only on a trigger this PRD's D0 supplies)
  - evals/review/README.md (the escape-review process and its four buckets, which D0 reuses)
  - CRBugBench — Yang et al., "(When) Should a Software Factory be Lights-off? Benchmarking Code Review Agents on Bug Detection", arXiv:2610.13668v1 (read 2026-11-29)
  - Shirey, Fitch et al., "Designing Better Loops: How to Build Reliable Guardrails for Multi-Agent Coding", Google Cloud Blog, 2026-12-12, https://cloud.google.com/blog/topics/developers-practitioners/designing-better-loops-how-to-build-reliable-guardrails-for-multi-agent-coding (the post read 2026-12-19; its linked technical report not read)
labels: [lithos-loom, story-develop, review, verification, planning]
---

# Delivery confidence

> **Status (2026-12-01).** Draft for Dave's review. Split out of
> `review-miss-diagnosis.md` on PR #466 after the review of 2026-12-01,
> which asked for evidence on the PR in front of the operator ahead of any
> change to the review panel, and revised after a second review the same
> day on what V1's report may claim. Two stories, none with a Lithos task
> yet:
> tasks are filed after this document merges, tagged
> `prd:delivery-confidence`. Nothing here has been built. The one reading in
> it, under *Evidence*, was taken from records loom already keeps. The
> thresholds marked *proposed* are mine and are listed again under *Open
> questions*.
>
> **Added 2026-12-19**, after reading Google Cloud's guardrail study
> (*Evidence*): one column in D0's ledger, whether a confirmed defect had
> been flagged, and a second candidate in V2's outline, mutation of the
> lines a change adds. No story is added. Revised the same day after a
> review of that commit: the column allows for records loom did not keep
> and tells a fact in the brief from a direction to the coder, and V1
> says what a test that did not run counts as.

## Summary

The goal is confidence in the code loom delivers. An operator deciding
whether to merge a loom PR has two questions, and loom answers neither.

*How often has loom been wrong before?* Loom records the head it would have
merged and what the operator then did, and `gates --shadow` reports how
often the two agree. It does not say why they disagreed, whether anyone
examined the PRs where they agreed, or what happened after the merge.

*What was actually shown to work on this PR?* Every passing review names,
for each acceptance criterion, the test that proves it. Nobody runs that
claim. A test that would pass with the fix removed is counted the same as
one that fails without it.

This PRD has two stories:

- **D0** is a zero-token outcome reading on delivered PRs: for each, whether
  its merged revision was independently reviewed, whether a defect was
  found before or after the merge, and what would have prevented it.
- **V1** shows, beside loom's approval, which criteria were exercised on the
  approved head and what the checks observed. It starts with the one proof
  that is mechanical: a bug fix's regression test fails without the fix and
  passes with it.

It does not change the review panel. A record of what reviewers ruled out,
and an audit of it, are specified in `review-miss-diagnosis.md` and are
built only if D0 shows that kind of miss among real escapes.

## Evidence

### Loom's own outcomes (read 2026-12-01)

`lithos-loom gates --shadow --since 2026-10-03` covers the PRs delivered
since approval came to mean that the story's criteria are met (R5):

| | PRs |
|---|---|
| Delivered | 34 (31 lithos-lens, 3 lithos-loom) |
| Measured: resolved, with an approval record | 28 |
| Agree: merged at the head loom would have merged | 16 (57%, 95% interval 39%–73%) |
| Disagree: merged after a further push | 4 (one with a human push) |
| Disagree: merged although loom never reached would-merge | 8 |
| Unmeasured: no approval record | 6 |

This is the rate at which loom's merge judgement agrees with the operator's.
It is not yet a confidence number:

- **It does not say why.** In each of the four merged after a push, an
  outside review was open against the head loom would have merged. Whether
  the push fixed a defect or answered a preference is not recorded. Nor is
  the reason loom never reached would-merge on the other eight.
- **It does not say who looked.** An outside review invalidated 7 of the 20
  heads loom would have merged. For the other 13 the record does not show
  whether anyone examined them. ADR 0003 §11 calls "merged as-is" a weak
  signal for this reason: the human may have missed it.
- **It stops at the merge.** Reverts, red CI on the base branch and
  follow-up fixes are in ADR 0003 §11's basket of outcome signals, and the
  spec records that roll-up as a later phase.
- **28 PRs give an interval of about 17 points either side.**

The escape-review process (`evals/review/README.md`) does classify a
validated outside finding on a merged PR, by hand, into four buckets. Its
log holds two entries.

### What loom shows about verification today (checked 2026-12-01)

- **The criteria map names a test and nothing runs the claim.** A passing
  reviewer handoff carries a `## Criteria` entry for every acceptance
  criterion with `evidence:` (the code path) and `test:` (the test that
  proves it, or `none: <why>`). The parser rejects a bare `none` and
  otherwise checks only that the field has text. Nothing checks that the
  named test exists, runs, or would fail without the change.
- **The coder is asked for a test that fails without the change.** Both
  coder prompts ask for one per criterion or bug fix, and for the coder to
  run it red then green. That is prompt discipline. I found no step in the
  gate that checks it.
- **The gate runs the suite on the candidate.** A green gate says the tests
  pass with the change. It cannot say they test the change.
- **The merge gate re-runs the project's checks at no token cost** on the
  merge of the PR head and the current base. It is the existing place for a
  check on the actual merge candidate.

### CRBugBench: review reads, it rarely runs

"(When) Should a Software Factory be Lights-off?" (Yang et al., Microsoft,
arXiv:2610.13668, October 2026) scores review agents on 1,000 review tasks
with one human-verified bug each. Two of its results bear on this PRD:

- Review agents executed code in about 8% of their turns.
- A bug visible in the diff was far more likely to be found than one that
  was not (odds ratio 2.6). What a reviewer cannot see by reading, it
  mostly does not find.

Evidence from running the code is a different kind of evidence from another
reader, and loom produces little of it beyond a green suite.

### Google Cloud's guardrail study: a green suite and a fixed list both mislead

"Designing Better Loops" (Shirey, Fitch et al., Google Cloud Blog, December
2026) reports on more than 1,300 graded runs of coding agents. I read the
post and not its linked technical report. Three of its results bear on this
PRD:

- **A passing suite the agent wrote says little.** In its first trial, 27
  of the 37 runs that passed the agent's own tests failed an answer key the
  agent had not seen. About 86% of 170 graded runs had a surviving mutant,
  a small deliberate edit to the code that no test noticed.
- **A check in the loop repaired what a prompt did not.** Agents told to
  double-check claimed 304 corner cases and tested 37. Feeding surviving
  mutants back to the agent as a repair list, for at most two cycles, cut
  the gaps on held-out mutants by 14%. The authors say that figure is not
  yet replicated across their benchmark.
- **Fixing what was flagged left the rest worse.** An enforced design check
  got all 149 flagged requirements repaired, and the requirements it had
  not flagged then failed more often than in runs with no check at all
  (6.8% against 5.1%).

The first two are the case for V1 from someone else's runs. The third is
about loom's own loop: a brief review that makes a scope cut or a decision,
and a panel that raises a blocking finding, each hand the coder a list to
act on, and nothing loom records says where its escaped defects sit
relative to that list.

The limits are the authors' own. The coding runs were on self-contained
Python repositories, and their keyless judges, which are what a review
panel is, caught about 5% of bugs with half their findings false alarms.
That last number is from their setup and is not a reading of loom's panel.

## Problem statement

1. Loom has **no number for how often a delivered PR was wrong**, and no
   record of what would have prevented each defect that got through.
2. An approval **does not show what was verified**. The test named for a
   criterion is an unchecked claim, and a criterion with no test looks the
   same in the PR as one with a good test.
3. Without the first, every proposed improvement to review or testing is
   argued from anecdote. Without the second, the operator's own review is
   the only check that a fix is covered.

## What you can and cannot do when this lands

With D0:

- Read how loom's delivered PRs fared, first from a hand-kept ledger and
  then with `uv run lithos-loom gates --outcomes --since 2026-10-03` (flag
  name proposed): one row per delivered PR, the rates per project with
  their intervals, and the PRs still waiting for a classification.
- See, for each confirmed defect, what would have prevented it.

With V1:

- Open a loom PR for a bug fix and read, beside the approval, which
  criteria were verified on that head, by which test, with what result, and
  which are unverified.
- See a regression test that does not detect its defect flagged as such
  before you merge.

Not in scope, and not possible after this PRD:

- An automatic verdict on whether a push or a later fix was a defect. D0's
  classification is by hand.
- Blocking a merge on missing evidence. In the pilot V1 reports and decides
  nothing.
- Verified acceptance scenarios for features. V2 is outlined here and built
  only on V1's reading.
- Any change to the review panel, its prompts or its thresholds. See
  `review-miss-diagnosis.md`.

## Stories

1. **D0 — An outcome reading on delivered PRs.** As the operator, I want a
   record of every PR loom has delivered that says whether the revision
   that was merged got an independent review, whether a defect was found in
   it before or after the merge, and what would have prevented each defect,
   with rates per project, so that confidence in delivered code is a number
   read from loom's own PRs and the next investment is chosen on what
   actually escaped.
   - **The manual reading comes first.** The first reading is made by hand
     over the 34 PRs delivered since 2026-10-03 (*Evidence*), from the
     `gates --shadow` rows and the PR threads, into a checked-in ledger
     (*proposed*: `evals/review/outcomes.toml`). The report below is built
     only after the definitions have survived that reading.
   - **Zero tokens, from records loom already keeps.** The shadow auto-merge
     record on each `pr` gate (the first head loom would have merged, the
     pushes after it by pusher, the outcome); the `[ExternalReview]`
     findings on the story; the per-run review metadata (profile, panel,
     findings by severity, rounds, cost); and the PR and its base branch on
     GitHub. ADR 0003 §11 named the outcome signals and left their roll-up
     as a later phase; this story is its first cut.
   - **Review is tied to a revision.** For each PR the ledger records one
     of three states:
     - *reviewed at the merged head*: someone outside the panel reviewed
       the revision that was merged.
     - *activity only*: there were outside comments, but none amounts to a
       review of the merged revision. A comment is activity. It does not
       show that a revision was independently reviewed.
     - *unexamined*: no outside activity at all.

     The report can list each outside comment with the revision it was made
     against. Whether it amounts to a review is a ledger entry made by
     hand, because the operator's own verdicts arrive as conversation
     comments and look like any other.
   - **A defect is recorded with when it was found.**
     - *caught before the merge*: found by someone outside the panel after
       loom approved. The entry records the revision the finding was raised
       against and the revision loom approved.
     - *near miss*: a defect caught before the merge that loom would have
       shipped under auto-merge. It is counted only when the defect is
       confirmed present on the head loom would have merged. If loom would
       have merged head A and a later push B introduced the defect, the
       timing alone does not make it a near miss at A. Where that cannot be
       settled the entry says *uncertain*, and it is shown and not counted.
     - *shipped*: found after the merge. The signals are a revert of the
       merge, red CI on the base branch at the merge commit, and candidate
       follow-up fixes, which are later commits on the base branch that
       change lines the PR added and are typed `fix`. A candidate counts
       for nothing until it is confirmed by hand. A confirmed follow-up fix
       is a discovered defect. It does not make the PR a reviewed one.
   - **The window is stated.** Shipped defects are looked for over a window
     after the merge (*proposed*: 30 days). A PR whose window is still open
     is reported as *in window* and left out of the shipped-defect rate.
   - **Each item gets a reason, by hand.** The escape-review process sorts
     a validated outside finding into four buckets: an escape the panel
     could have caught, an escape that needs knowledge the sandbox lacks, a
     valid finding out of scope for the diff, and an invalid claim. D0 uses
     them and adds two for what they do not cover (*proposed*):
     *preference*, where the operator wanted it done differently and there
     was no defect, and *process*, where loom never reached would-merge for
     a reason that is not about the code. An escape the panel could have
     caught still mints an eval case under the existing rules.
   - **Each confirmed defect gets a prevention.** One of: a clearer
     criterion in the brief, a better executable check, a different review,
     or knowledge the environment lacked. This is the column that chooses
     the next investment. *A better executable check* is the case for V1
     and V2, *a clearer criterion* for the brief review at dispatch, and *a
     different review* is the trigger for `review-miss-diagnosis.md`.
   - **Each confirmed defect records whether it had been flagged, from
     two sources read separately.** The entries are made by hand.
     - *At the brief.* A brief-review addendum holds three kinds of item.
       A fact describes the code as it stands and asks for nothing. A
       scope cut or a decision changes what the coder is to build. The
       entry is *directed* when a scope cut or decision covered the
       behaviour the defect is in, *mentioned* when only a fact named
       it, and *neither* when no item did. A fact that names a code path
       is not a request to change it, so *mentioned* is never counted as
       flagged.
     - *In review.* *Raised* when a panel finding in the run named the
       behaviour, whatever status the finding ended with. *Not raised*
       when the findings of every round are on record and none did.
     - *Unknown*, for either source, when its record is incomplete. The
       two negative entries, *neither* and *not raised*, are made only
       from a complete record.
   - **The review record is incomplete for most delivered runs.** A run
     that delivers deletes its work directory, and each round's reviews
     go with it. What stays on the story is the number of rounds, the
     final panel's findings counted by severity, and the findings still
     open at exit. A blocker raised in round one and marked fixed in
     round two is in none of them.
     - The record is complete where the story's only run delivered in
       one round: its only reviews are the final ones.
     - Otherwise *raised* can still be entered where the finding
       survives: open at exit, filed as its own task because it was out
       of scope, or quoted in the PR thread. *Not raised* cannot.
     - The brief is better kept. The Lithos story holds every addendum
       whole. The PR body may cut one short, so the story is the source.

     The ledger shows, for each source, how many PRs have a complete
     record, and the manual reading goes ahead with the gaps shown.
     Keeping each round's findings from here on is a change to what a
     delivering run writes. It is not part of this story, and whether to
     make it is open question 10.
   - **Every PR records whether the coder was given a list to act on.**
     At the brief, that is a scope cut or a decision. An addendum of
     facts alone is not a list. In review, it is a blocking finding in
     any round. Each is yes, no or unknown on the rule above. A run of
     more than one round had a fix round, and the round count does not
     say whether a reviewer or a failing check caused it.

     Every merged PR whose window has closed is placed in a group,
     including those with no defect, so that defects are read per
     delivery in each group. This is the reading the Google Cloud result
     asks for (*Evidence*), in a coarser unit: they counted failures
     among requirements and this counts PRs. It shows where defects sit.
     It cannot show that the list caused them: loom has no arm without
     review, and the PRs delivered before the brief review was switched
     on differ from the later ones in more than that.
   - **The numbers**, per project and overall, each with its count and 95%
     Wilson interval:
     - the share of merged PRs reviewed at the merged head, and the share
       unexamined;
     - the rate of PRs with a defect caught before the merge, and of
       those the near misses, with the uncertain ones beside them;
     - the rate of PRs with a shipped defect, over merged PRs whose window
       has closed, with the count still in window beside it;
     - confirmed defects by prevention;
     - for each source, the merged PRs whose window has closed by
       whether the coder had a list to act on (yes, no, unknown), and in
       each group how many have a confirmed defect that was neither
       directed nor raised;
     - confirmed defects by their entry for each source, unknowns
       included, with the count of PRs whose record is complete;
     - the shadow agreement rate, unchanged, beside them.
   - **Which PRs needed outside help.** The same rows broken down by review
     profile, panel, rounds and diff size, from the run metadata. At these
     counts it is a table to read and not a test.
   - **What it cannot do.** It is bounded by how hard anyone looked: a
     defect nobody found is not in it, and a low shipped-defect rate over
     unexamined PRs says little. Tying a later fix to an earlier PR is a
     hand judgement. About 30 PRs give an interval of 17 points either
     side, so the reading is a level and a trend and cannot judge a change
     worth a few points.
   - **Then the report.** A read-only flag beside `gates --shadow`
     (*proposed*: `gates --outcomes`), sharing its row collection and its
     `--since` and `--project`. It joins the ledger to the records and
     prints what is still unclassified. The reading is repeated on a fixed
     cadence (*proposed*: monthly) so the trend is read on one definition.
     Gates with no approval record stay unmeasured. Paired updates: SPEC
     §4.4a, the escape-review section of `evals/review/README.md`, and a
     note under ADR 0003 §11.

2. **V1 — Verify the changed behaviour before merge.** As the operator, I
   want loom to show, beside its approval, which acceptance criteria were
   exercised on the head it approved and what the checks observed,
   starting with proof that a bug fix's regression test fails without the
   fix, so that I can decide whether the change is ready to merge without
   re-deriving what was tested.
   - **Built on the criteria map.** The `test:` a passing review names for
     a criterion is today a claim (*Evidence*). V1 runs it.
   - **The proof for a bug fix is two runs of one test.** The named test,
     with the same test files and setup in both, is run on the candidate
     and on the revision that had the defect. No agent is involved and no
     tokens are spent.
     - *The green run* is on the candidate: the approved head, or the merge
       result when the merge gate runs it.
     - *The red run* is on the *defective revision*: that revision's
       production code, with the candidate's tests and test setup laid over
       it.
   - **The defective revision is pinned, not assumed to be the branch
     base.** It is the revision that actually showed the defect.
     - For a story that fixes a bug already on the base branch, it is the
       branch base.
     - For a fix to an outside finding on an open PR, it is the head the
       finding was raised against. At the branch base the feature does not
       exist, so a test of it fails there for that reason alone, whether or
       not it would have caught the defect. Loom's own review fixtures hold
       this history: `289-symlink-artifacts` is a feature as first pushed,
       with its defect, and the same feature repaired on the same branch
       base.
     - Where the revision cannot be pinned, or the candidate's tests cannot
       be laid over it, the result is *inconclusive*.
   - **The red run has to reproduce the defect the criterion names.** A
     criterion that is to be verified records the *symptom*: the assertion
     or error the test shows on the defective revision (*proposed*: a
     `symptom:` field on the criteria-map entry, written by the coder, who
     is already asked to run the test red then green). The red run counts
     only if the named test runs and fails with that symptom. A failure for
     any other reason is *inconclusive*, and so is a criterion with no
     symptom recorded. The report prints the observed failure beside the
     recorded one.
   - **Results.** Each run records what happened to the named test:
     passed, failed on an assertion, errored before the test ran, timed
     out, skipped, marked as an expected failure, or not collected. That
     is read from the runner's outcome for the test and never from the
     exit code. `pytest` exits 0 when the test it was asked for is
     skipped: `tests/test_graph_live.py`, run with no live service on
     2026-12-19, gave two skipped, none passed and exit 0. So the report
     says which side had a problem. Each criterion then gets one result:
     - *failing on the candidate*: the green run failed, errored or timed
       out. This is decided first, whatever the red run did, and it leads
       the report.
     - *not run on the candidate*: on the candidate the named test was
       skipped, marked as an expected failure (whether it then failed or
       passed), or not collected. This is decided second, whatever the
       red run did, and the report gives the runner's reason. A red run
       that reproduces the symptom beside a skipped green run has shown
       nothing about the fix.
     - *verified*: the named test ran and passed on the candidate, and
       the red run failed with the recorded symptom.
     - *not detecting*: the green run passed and the red run passed too.
       The test does not test the change. A test that passes on the
       defective revision and fails on the candidate is *failing on the
       candidate*, never this.
     - *inconclusive*: the green run passed and the red run could not make
       the comparison, for one of the reasons above, or because it errored
       before the test ran, timed out, was skipped, was marked as an
       expected failure or was not collected, or the criterion names no
       test.
     - *owed*: the criterion says `none: <why>` because the behaviour needs
       a live service or a human judgement. The entry records the specific
       check still owed.
   - **Python first.** Telling a failed assertion from a test that could
     not be collected or imported depends on the test runner, and so does
     telling test files from production files. V1 does both for Python and
     `pytest` first. For any other ecosystem the result is *inconclusive*,
     never a guess.
   - **Which stories, in the pilot.** Bug fixes in one project (*proposed*:
     lithos-lens, which has 31 of the 34 deliveries), chosen by a per-task
     key the operator sets (*proposed*: `develop_verify_behaviour`). The
     fixes loom makes for validated outside findings are bug fixes by
     construction and are in the pilot as well (*proposed*); their
     defective revision is the head the finding was raised against.
     Choosing stories automatically is decided on the pilot's reading.
   - **Beside the approval.** The delivered PR's body gets a section
     (*proposed*: `## Verified behaviour`) that leads with anything
     a test *failing on the candidate*, then anything unverified, and then
     lists, per criterion, the behaviour, the test, the result, the status
     of each run, the recorded and observed symptom, the defective revision,
     the head and base it was run against, and where the output is. *Not run
     on the candidate*, *not detecting*, *inconclusive* and *owed* are all
     shown as **unverified**, each with its reason.
   - **Evidence follows the head and the base.** A result is recorded
     against the pair of head and base it was collected on, the same pair
     the merge gate keys its re-runs on. When either moves, the result is
     shown as stale until it is run again. A base that advances with no
     push to the PR can change behaviour, so it makes the evidence stale
     too. The merge gate already runs the project's checks on the merge of
     the head and the current base at no token cost, and it re-runs the
     proof there (*proposed*), so the evidence the operator reads is for
     the actual merge candidate. Without that re-run the evidence simply
     stays stale after a move.
   - **It reports and decides nothing, in the pilot.** A *not detecting*
     result does not block, raise a finding or start a coder round. Whether
     it should is decided on the reading below.
   - **The workflow is verified on known pairs first.** The eval harness's
     cases carry a defective head and a known-good head on the same base.
     Where a known-good head brings the fix's tests, those tests must come
     out *verified* against the defective code. The fixtures also cover
     each way the report could claim too much:
     - a planted test that asserts nothing comes out *not detecting*;
     - a test whose red run fails on an assertion for an unrelated reason
       comes out *inconclusive*;
     - a repaired feature whose red run is taken at the branch base,
       where the feature is absent, does not come out *verified*;
     - a test that passes on the defective revision and fails on the
       candidate comes out *failing on the candidate*;
     - a test that fails with its symptom on the defective revision and
       is skipped on the candidate comes out *not run on the candidate*,
       never *verified*, and so does one marked as an expected failure;
     - a base that moves with no push makes the recorded evidence stale.

     The classification is unit-tested hermetically. The real path runs on
     the host in the sandbox image, like `make gate-exec`, and is not part
     of `make check`.
   - **The pilot reading** (*proposed*: the next ten piloted PRs). For each
     PR: the result per criterion; whether the evidence caught anything,
     meaning a test that did not detect its defect or a criterion nothing
     verified; whether it changed a merge decision, recorded by the
     operator in D0's ledger; and the wall time it added. The decision to
     make it a required check, and for which stories, is taken on that
     reading.
   - Paired updates: SPEC §5.5 and §4.15b, `prompts/FORMAT.md` and the
     coder and reviewer prompts for the symptom, `docs/cli/merge-gate.md` if the
     merge gate runs it, `examples/lithos-loom.toml` and
     `tests/test_config.py` for the key, and `docs/result-schema.json` only
     if the results reach `result.json`. A change to the gate's own modules
     runs `make gate-exec`.

**V2 — An acceptance scenario for a feature. Outlined, not built here.** For
a feature, a new test fails without the change because there is nothing to
import, so V1's proof says little. What a feature needs is a scenario with
its expected result written down before implementation, by someone other
than the coder. *Proposed*: the brief review at dispatch writes it into the
brief, since it already checks the brief against the commit the coder starts
from; the coder makes it executable; and the criteria map cites it. V2
becomes a story only if V1's pilot shows the evidence is read and used.

*A second candidate for V2: mutation of the lines the change adds.* A
written scenario shows the feature does what was asked. It does not show
that the feature's tests would notice if it stopped. The mechanical check
for that is V1's red run turned around: make one small edit at a time to
the lines the change added, such as `<` to `<=`, and run the tests the
criteria map names. An edit that none of those tests fails on is an edit
they did not detect. It is not a line nothing checks: the tests may run
both sides of `x < limit` and miss only the case where the two are equal,
and a test the criteria map does not name may catch the edit.
Like V1 it needs no agent and spends no tokens, and unlike V1 it says
something about new code. *Proposed*, if V2 is built:

- **Scoped to the change.** Only lines the change added are edited, and
  only the tests named in the criteria map are run. This is not a mutation
  score for the suite (*Non-goals*).
- **Bounded.** Each edit costs one run of the named tests, so the number
  of edits per PR is capped and the report says how many were tried.
- **It reports first.** A surviving edit is listed in the PR body with
  its line and the edit made. Some survivors are edits that change no
  behaviour, so a survivor is one undetected edit to look at and not a
  verdict on the line.
  Google Cloud's loop gave the survivors to the coder to repair, for at
  most two cycles (*Evidence*). That is a change to the loop and waits on
  a reading, as open question 6 does for V1.
- **Python first, tool not chosen.** The gate's trees carry no git
  metadata, and whether an existing Python mutation tool can be limited
  to given lines and run in such a tree has not been checked.

Whether V2 is the scenario, this, or both is open question 8.

## Proposed decisions

1. **Evidence on the PR comes before any change to the review panel.** A
   proof from running the code is something no added reviewer supplies, and
   the outside priors for a second review pass are one to three points of
   recall (`review-miss-diagnosis.md`, *Evidence*).
2. **The outcome reading is the number this work answers to.** D0's
   shipped-defect rate, read with the share of PRs that were independently
   reviewed, is the measure of the goal. It is too coarse to judge one
   mechanism, so V1 is judged on its own pilot.
3. **The first outcome reading is by hand.** The definitions are settled
   on real PRs before any report code is written.
4. **V1 starts with bug fixes and with reporting.** That half is mechanical
   and cannot cost a coder round. Features and blocking wait for the pilot.
5. **Dismissal auditing and the ReviewBench bench are deferred**, with the
   record of dismissals they depend on. All three stay specified in
   `review-miss-diagnosis.md`, and D0's prevention column is the trigger.

## Sequencing

| Order | Story | Why here |
|---|---|---|
| 1 | D0, the manual reading | zero tokens and no code; it settles the definitions |
| 2 | V1 | independent of D0; the pilot's merge-decision column lands in D0's ledger |
| 3 | D0, the report | once the definitions have survived the manual reading |
| later | V2 | only on V1's pilot reading |
| on a trigger | `review-miss-diagnosis.md` | only when D0 shows defects a different review would have prevented |

Done for the milestone: an operator can see what was verified on each pilot
PR, and each confirmed escape has a recorded prevention.

## Non-goals

- Raising the panel's catch rate. That is the deferred document's question.
- Replacing the test gate or the test-quality persona. V1 checks one claim
  the gate cannot: that a test would fail without the change.
- Coverage targets or mutation testing across the suite. V1 runs the tests
  a review names for its criteria and nothing wider. The mutation candidate
  in V2's outline is limited to the lines a change adds and is not built
  here.

## Open questions

1. D0's definitions: a 30-day window after the merge; the two added buckets,
   preference and process; the four preventions; a checked-in ledger for
   the classifications, or metadata on the gate; a monthly cadence.
2. Who makes the manual reading? It needs a judgement on each of 34 PR
   threads. The proposal is that I draft the ledger from the records and
   the operator corrects it.
3. How a story enters V1's pilot: a per-task key the operator sets, as
   proposed, or a label carried from the GitHub issue.
4. Should the merge gate re-run the proof, as proposed? Either way the
   evidence goes stale when the head or the base moves. Re-running costs a
   test run per move and keeps the evidence on the merge candidate.
5. What would make V1 a required check after the pilot? No rule is proposed
   here. Candidates for one: it flagged at least one test that did not
   detect its defect, it changed a merge decision, and it added little
   wall time.
6. When a result is *not detecting*, should the coder be told in the same
   run? That is the cheapest moment to fix the test, and it is a change to
   the loop that the pilot deliberately leaves out.
7. Who records a criterion's symptom? The proposal is the coder, in the
   criteria map. For a fix to an outside finding it could be taken from the
   finding, which would make it independent of the coder.
8. If V2 is built, is it the written scenario, mutation of the lines the
   change adds, or both? The scenario needs someone other than the coder
   to write it. The mutation run needs only test runs, and its cost and
   its false survivors are unmeasured here.
9. Is the flagged column worth its hand work? It adds two judgements per
   confirmed defect to D0's manual reading, and for most delivered runs
   the review half will read *unknown*.
10. Should a delivering run keep its findings from every round, with
    their final status, on the story? Without that the review half of
    the flagged column stays mostly unknown for new PRs too. It is a
    small change to what a run writes and is worth making only if the
    first reading shows the split is worth keeping.

## Provenance

| Story | From | Date |
|---|---|---|
| D0 | Dave's goal for this work, confidence in the code loom generates; first written as a story in `review-miss-diagnosis.md` | 2026-12-01 |
| D0's revision-tied review states, defect timing, stated window and prevention column | the review of 2026-12-01 on PR #466 | 2026-12-01 |
| V1, V2 in outline, and the split into two documents | the review of 2026-12-01 on PR #466, narrowed with Dave to the bug-fix proof first | 2026-12-01 |
| V1's pinned defective revision, recorded symptom, candidate-failure result and freshness on head and base; D0's near miss tied to the would-merge head | the second review of 2026-12-01 on PR #466 | 2026-12-01 |
| D0's flagged column; the mutation candidate in V2's outline | Google Cloud's "Designing Better Loops" post, read at Dave's request | 2026-12-19 |
| The flagged column's unknown entries, its split of facts from directions and its per-delivery groups; V1's *not run on the candidate*; what a surviving edit shows | the review of 2026-12-19 on PR #466 | 2026-12-19 |
