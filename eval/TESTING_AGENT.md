# A testing agent: what it has to show before it gets a place

Written on 2027-01-03, 00:16 JST, before the first run (DEV-1257). The numbers below are not changed afterwards.

**The question.** Should a model of its own write the tests an attempt lacks, in place of the reviewer?

**Cases.** Delivered specs whose tests run on this host. Each is broken in up to 40 places (`mistakes.py`), and only specs whose tests miss at least 3 are taken: the newest first, at most 6 for each test framework, 16 in all. The code of a case is what was delivered, so it counts as correct.

**What the agent gets.** The spec, the design, the files of the attempt, and at most 8 of the missed mistakes, as the code gate lists them. It may only write new test files.

**The arms**

| Arm | Model | Asked for |
| --- | --- | --- |
| A | the coder (`implementer`) | tests for the listed mistakes |
| B | the reviewer's model (`glimmer_reviewer`) | tests for the listed mistakes |
| C | the better of the two | tests from the spec and the design alone: it sees neither the code nor the list |
| R | the reviewer as it works now, with the list | its review, and the tests it finds missing |

**What is counted**, for each case:

* **Noticed:** of all missed mistakes, listed or not, how many the new tests notice.
* **Wrong tests:** new tests that fail on the delivered code.

**The criterion.** An arm passes when, over all its cases,

1. its tests notice at least half of the missed mistakes, and
2. no test of it fails on the delivered code.

An answer that cannot be read, or that holds no test, counts as a case with nothing noticed. One run a case. Arm R is for comparison: when it does as well as the best agent, a role of its own is not worth its time.

**What follows.** If an arm passes, the agent is built (DEV-1258). If none does, it is not, and the numbers go to Keith.

## Result, 2027-01-03

Run on 15 cases (6 pytest, 6 vitest, 2 CTest, 1 node:test) with 90 missed mistakes, one run each.

| Arm | Cases | Noticed | Cases with a wrong test |
| --- | --- | --- | --- |
| A, the coder | 5, then stopped | 5 of 26 (19%) | 5 |
| B, the reviewer's model | 15 | 19 of 90 (21%) | 10 |
| C, without the code | not run | | |
| R, the reviewer as it works now | 15 | 22 of 90 (24%) | 8 |

**No arm passes, so the agent is not built.** Arm A was stopped after five cases because each of them held a wrong test, and part 2 of the criterion allows none. Arm C was to take the better of two models that had both failed, and it sees less than they do.

The models do find what is missing. They work out expected values wrongly, and since they never see their tests run, one wrong test costs the whole file. Of the tests of arms B and R that failed, none showed a fault in delivered code.

**A side experiment, not part of the criterion:** the reviewer of arm R got the output of its failing tests back once, and could correct them, drop them, or name a fault in the code. Written down before it ran; the same 15 cases, one run.

| Arm | Cases | Noticed | Cases with a wrong test |
| --- | --- | --- | --- |
| R2, the reviewer with a second look | 15 | 53 of 90 (59%) | 2 |

It would not pass the criterion either, because of the two cases. In the pipeline such tests stay behind and are not delivered, so they cost little. The second look takes about 20 seconds, since the model is loaded already.
