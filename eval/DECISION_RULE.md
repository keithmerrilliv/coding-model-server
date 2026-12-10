# Roster decision rule (DEV-978, v0.8.0)

Committed before any challenger runs. A roster change in v0.8.0 cites a
golden-set report (`scripts/eval_report.py`) under this rule (DEV-976
release-gate item 4). "No change" is always an acceptable outcome.

## The instrument

* **Cases:** `eval/golden_set_v1.json`. The file is frozen; its sha256 is
  recorded on DEV-978. A new set is a new version, never an edit.
* **One run:** `scripts/replay_implementer.py` rebuilds an archived
  implementer attempt and runs the pipeline's own `_run_implementer` with one
  pinned agent. It passes when the pipeline's pre-gate build check passes.
* **A comparison:** `scripts/eval_repeat.py` runs every case 3 times for a
  look, and 5 times for a final decision. Both agents run on the same case
  list, in the same batch, with nothing else in flight.

## The rule

A challenger takes an incumbent's slot only if one of these holds:

1. **Better.** Its pass-rate 95 % interval (Wilson) lies entirely above the
   incumbent's.
2. **As good and cheaper.** Its pass rate is within noise of the incumbent's
   (the two intervals overlap), and its median model minutes per case are at
   least 25 % lower.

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
