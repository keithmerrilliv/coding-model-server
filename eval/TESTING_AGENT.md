# A testing agent: what it has to show before it gets a place

Written on 2027-01-03, 00:25 JST, before the first run (DEV-1257). The numbers below are not changed afterwards.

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
