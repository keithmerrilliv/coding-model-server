# Roster decision rule (DEV-978, v0.8.0)

Committed before any challenger runs. A roster change in v0.8.0 cites a
golden-set report (`scripts/eval_report.py`) under this rule (DEV-976
release-gate item 4). "No change" is always an acceptable outcome.

## The instrument

* **Cases:** `eval/golden_set_v2.json` since 2026-12-29 (DEV-1048; what
  changed from v1 is at the end). The file is frozen; its sha256 is
  `ac96d68f8aa39714c1fbd48634ae791317a2f1c1008a737968c1484514f7bf9e`. A new set
  is a new version, never an edit. Pass rates on two versions are not
  comparable.
* **One run:** `scripts/replay_implementer.py` rebuilds an archived
  implementer attempt and runs the pipeline's own `_run_implementer` with one
  pinned agent. It passes when the pipeline's pre-gate build check passes.
* **A comparison:** `scripts/eval_repeat.py` runs every case 3 times for a
  look, and 5 times for a final decision. Both agents run on the same case
  list, in the same batch, with nothing else in flight. A case with `runs` in
  the file runs that often and no more.

## The rule

A challenger takes an incumbent's slot only if one of these holds:

1. **Better.** Its pass-rate 95 % interval (Wilson) lies entirely above the
   incumbent's.
2. **Not worse, and cheaper.** Compared case by case with 5 runs of each case
   (`scripts/eval_paired.py --margin 10`), the 95 % interval of the difference
   does not reach below **10 points** worse, and its median model minutes per
   case are at least 25 % lower. *Decided by Keith 2027-01-02* (DEV-1059); why
   10 is below.

Otherwise the challenger is retired and its GGUF deleted.

* A case that is `unreproducible` for either agent is dropped from both, so
  each pass rate is taken over the same cases.
* If a pass rate is computed over fewer than 20 scored runs, the comparison is
  reported but not decided.

## Controls (both must pass, or no decision is taken)

* **Negative:** agent `__empty__` (every model call returns nothing) scores
  0 on every case.
* **Positive:** on the done-spec cases, an incumbent's replays agree with the
  archived first-attempt outcome (approved = pass) on at least **60 %** of
  runs. *Confirmed by Keith 2026-12-07.* A done-spec case whose archived first
  attempt reached no gate is left out of this control: there is no verdict
  for the replay to agree with. *Decided by Keith 2026-12-10*, after the
  second batch read 57 % with those cases counted and 71 % without, every
  disagreement being a replay that passed. A first
  attempt is a noisy event, so agreement well below 100 % is expected. The
  control's job is to catch a replay that systematically differs from the
  run it rebuilds, for example the wrong commit, missing context or a broken
  overlay.

## Why this rule

The v0.7.0 repoints were decided on 4-2 and 5-2-1 splits over 8 tasks. At
that size the intervals span most of [0, 1], so those splits could not tell
two agents apart. This rule makes "could not tell" an explicit outcome, not
a coin flip read as a win.

### Why a margin of 10 points, and 5 runs (2027-01-02, DEV-1059)

Until then the second way in asked only that the two intervals overlap, which
lets a clearly worse challenger in. The margin is a compromise with what 40
cases can show. The incumbent against itself, in two batches of 3 runs, came
out at -0.8 points with an interval from -9.2 to +8.3.

Simulated from the incumbent's real pass rates on set v2, 5 runs a case, how
often a challenger would be let in:

| The challenger is really | Margin 5 | Margin 10 | Margin 15 |
| --- | --- | --- | --- |
| as good | 30 % | 82 % | 99 % |
| 5 points worse | 3 % | 28 % | 76 % |
| 10 points worse | 0 % | 3 % | 26 % |
| 15 points worse | 0 % | 0 % | 2 % |

With 3 runs a margin of 10 lets in only 59 % of the challengers that are as
good, so a look with 3 runs can rule one out and not decide for it.

## Version 2 (2026-12-29, DEV-1048)

v1 could no longer tell two good agents apart: 13 of its 29 cases passed almost
every time and 12 almost never. v2 has 40 cases from 34 specs. Each case says
in `note` why it is there:

* **10 from v1** that passed some of the time, or rarely.
* **Retries of delivered specs**, whatever sent the attempt back. Cases the
  implementer failed in a screening run were kept only if the spec's own
  delivered answer passes today's check.
* **Retries of specs that were given up on**, kept only once a replay had
  passed them.
* **Recent first attempts** as controls that should pass.

Left out: v1's four cases that cannot be passed for reasons outside the
implementer (`spec_87747f8c` retries 1 to 3, `spec_d1dbb976` retry 1),
`spec_ffe89fdd` (its test runs reach the 20-minute limit, DEV-1207), and
`spec_fdde0836` retry 1 (it failed on a test that has nothing to do with it).

The Mac cases build with Xcode 27.3 since 2026-12-29 (DEV-1206). Results from
before that used another toolchain, so a comparison needs both agents run after
it.
