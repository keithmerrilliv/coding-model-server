# How the autonomous pipeline works

A spec goes in as markdown; code comes out, or the run fails with a reason. This
document is the map.

**Is it a state machine?** Partly. The lifecycle below is a genuine state
machine and diagram 1 is the whole of it. But two things drive behaviour that a
state machine cannot express, and they are where the complexity actually lives:

- **The transition is chosen by a classifier, not by the state.** One test
  dispatch produces output that is sorted into seven outcomes, and the outcome
  decides where control goes. Same state, same event, seven destinations
  (diagram 5).
- **Budgets are orthogonal counters that gate transitions.** The same state and
  the same event lead to different places depending on a counter that is
  nowhere in the state (the budget table, and diagram 6).

So: a state machine for the spine, a decision tree for the diagnosis, and a
table for the accounting. Any one of the three alone is misleading.

One more thing the diagrams cannot show, so read it before them: **specs are
not isolated from each other.** Section 2 explains why.

---

## 1. Spec lifecycle

The outer state machine. One spec, one row in `specs`, these statuses.

```mermaid
stateDiagram-v2
    [*] --> pending_plan: spec submitted
    pending_plan --> needs_clarification: planner has questions
    pending_plan --> needs_clarification: planner gave no verdict N times (infrastructure park)
    needs_clarification --> pending_plan: human answers
    needs_clarification --> cancelled: human rejects the questions
    needs_clarification --> failed: no clarification gate exists (defensive)
    pending_plan --> pending_plan: plan fails validation (automatic)
    pending_plan --> plan_review: plan.yaml produced and valid
    pending_plan --> failed: validation rounds exhausted, or the planner pass raised
    plan_review --> pending_plan: rejected (replan)
    plan_review --> executing: approved
    plan_review --> failed: gate vanished (defensive)
    executing --> done: release gate approved
    executing --> failed: budget exhausted / unrecoverable
    pending_plan --> cancelled: operator cancel
    plan_review --> cancelled: operator cancel
    executing --> cancelled: operator cancel
    done --> [*]
    failed --> [*]
    cancelled --> [*]
```

Plan validation runs *before* `plan_review` is ever entered: an invalid plan is
rejected straight back to `pending_plan`, automatically — up to
`PLAN_VALIDATION_MAX_ROUNDS` (2) replans with no human involved. A third
failure fails the spec before anyone sees it.

`cancelled` has two writers: a human rejecting a clarification gate, and the
operator's `coding-model-autonomous cancel <spec_id>` (section 10). Both are
terminal against any pass still in flight — the status write is a
compare-and-swap (DEV-567), so a generation that finishes after the cancel
cannot resurrect the spec, and a gate it opens is born cancelled.

---

## 2. Topology: three processes, one GPU

Every diagram after this one draws a single spec as if it had the machine to
itself. It does not, and the contention is the constraint most likely to
surprise you.

```mermaid
flowchart LR
    subgraph L["Linux box (GPU)"]
        ORCH["orchestrator daemon<br/>4 spec workers, 5s poll"]
        DB[("SQLite<br/>specs · tasks · gates · events")]
        SRV["inference server :5000"]
        LS["ONE llama-server child<br/>ONE model resident"]
        SBX["bwrap + seccomp<br/>sandbox"]
    end
    subgraph M["Mac runner (separate machine)"]
        RUN["runner :5050<br/>worktree per dispatch"]
    end

    ORCH <-->|"poll · record"| DB
    ORCH -->|"agent call"| SRV
    SRV --> LS
    ORCH -->|"python/node tests"| SBX
    ORCH -->|"HTTP: swift/xcode tests"| RUN
    LS -.->|"agent change<br/>= model swap"| LS
```

Three consequences that shape everything else:

- **One model is resident at a time.** Each agent maps to a model; switching
  agents SIGTERMs the llama-server child, waits for the GPU to actually release
  VRAM, and launches the next. A swap requested while another request is in
  flight is refused with a 503 rather than killing the live request.
- **Four spec workers share that one GPU.** They are concurrent in the
  orchestrator and serialised at the model. The practical rule remains: **run
  one spec at a time.** A swap refused because another request holds the model
  comes back as a 503 with `Retry-After`, and the client waits it out without
  consuming a retry attempt — only *transport* errors burn attempts, on a
  10/30/60s backoff. The wait is bounded by the per-role call timeout (45 min
  architect, 30 min implementer), so contention behind another spec's
  generation no longer fails the second spec outright (DEV-491); it spends
  wall-clock, and only a generation that outlasts the role timeout fails.
- **The build is not local.** Swift and Xcode work is dispatched over HTTP to a
  runner on another machine, which materialises a git worktree per dispatch,
  applies the generated files, runs the suite once, and returns the output. That
  boundary is why "runner unreachable" is a distinct outcome in diagram 5, and
  why a sleeping laptop is an infrastructure fault rather than a verdict on the
  code. Python and Node suites run locally instead, confined by bubblewrap with
  a seccomp filter, because they are LLM-written code executing on the host.

See also [SERVING.md](SERVING.md): how the server admits, refuses and carries
out a model swap.

---

## 3. Inside `executing`: tasks and gates

`executing` bootstraps one task per phase in `plan.yaml` — in practice three:
architect, implementer, reviewer — run in order, each with its own
`retry_count`. Three human gate types live inside `executing`
(`design_approval`, `code_review`, `release_approval`); clarification and plan
approval have already happened by now. The diamonds marked HUMAN are human;
the testability check and the classifier are automated.

```mermaid
flowchart TD
    START([plan approved]) --> ARCH[architect<br/>produces design.md]
    ARCH --> TEST{testability check<br/>max 2 rounds}
    TEST -->|findings, rounds left| ARCH
    TEST -->|clean or rounds spent| DREV[automated design review<br/>max 1 revision]
    DREV --> DGATE{design_approval<br/>HUMAN}
    DGATE -->|rejected + notes| ARCH
    DGATE -->|approved| IMPL[implementer<br/>writes the files]

    IMPL --> BUILD[/pre-gate build check<br/>dispatch to runner/]
    BUILD --> CLASS{classify the output<br/>see diagram 5}
    CLASS -->|clean| CGATE{code_review<br/>HUMAN}
    CLASS -->|build failed / blocking warning| IMPL
    CLASS -->|same diagnostic twice| ARCH
    CLASS -->|"runner unreachable:<br/>requeue, NOT charged"| IMPL

    CGATE -->|rejected + notes| IMPL
    CGATE -->|approved| REV[reviewer<br/>runs the real suite]
    REV --> RGATE{release_approval<br/>HUMAN}
    RGATE -->|approved| DONE([done])
    RGATE -->|rejected| IMPL

    IMPL -.->|retry_count reaches 5| SYNTH[synthesis<br/>merge all attempts]
    SYNTH --> REPAIR{one repair round<br/>see diagram 6}
    REPAIR -->|passes| RGATE
    REPAIR -->|still failing| FAIL([failed])
```

Two edges are worth naming because they are the ones people miss:

- **`CLASS --> ARCH`** is the upstream route. When the same *located* diagnostic
  survives repeated implementer attempts, the implementer is not the author of
  the defect — the design is, and the design is re-read unchanged on every
  retry, so no number of implementer attempts can converge. The implementer is
  not charged for that attempt.
- **`IMPL -.-> SYNTH`** is the escape hatch. Exhausting the retry budget does
  not fail the spec; the accumulated attempts are merged, because the union of
  six near-misses is often closer to correct than any single one of them.
- **`CLASS --> IMPL` on runner-unreachable** re-runs the whole implementer
  generation: the task is set back to PENDING, uncharged — a `runner_outage`
  no-verdict (section 6). There is no way to re-run just the build check, so a
  free requeue still costs a full generation of wall-clock, which is why the
  build-check outage is capped at three consecutive before a human is asked.

---

## 4. How the implementer writes files

"Implementer runs" hides a fork with real consequences for what can go wrong.

```mermaid
flowchart TD
    D[/approved design/] --> N{"too big for one call?<br/>files ≥ 8 OR units ≥ 8"}
    N -->|"no"| ONE["SINGLE CALL<br/>every file in one response<br/>budget scales with the design"]
    N -->|"yes"| MAN["MANIFEST CALL<br/>file list, dependency order"]
    MAN --> PF["one bounded call PER FILE<br/>each sees the manifest, the design,<br/>and a summary of files already written"]
    ONE --> OUT[/files written/]
    PF --> OUT
    OUT -.->|"retry citing specific files<br/>(manifest mode ONLY)"| TGT["TARGETED RETRY<br/>regenerate only cited files,<br/>reuse the rest from the snapshot"]
    TGT --> OUT
```

The fork exists because one capped response cannot hold a large project. The
cost is that per-file calls each see a *summary* of their siblings rather than
their source, so inter-file contracts can drift — a method renamed in file 3
that file 9 still calls. Targeted retry — which only exists in manifest mode,
since it needs the prior run's manifest to know what to reuse — has the mirror
problem: reusing uncited files is what makes a retry affordable, and also what
lets a defect in an uncited file survive the attempt. When a diagnostic cites
only test files but the real fault is in the module, a targeted retry
regenerates the wrong files. Two guards bound that: after
`AUTONOMOUS_TARGETED_RETRY_MAX_REPEATS` (1) targeted attempts fail on the
identical diagnostic, the next retry widens to a full regeneration — and notes
carrying any *unattributed* error widen it immediately. The upstream route in
diagram 6 exists for the same problem one level up, where widening the retry
cannot help because the defect is in the design.

A per-file prompt is laid out for the model server's prompt cache, which reuses
only the longest common prefix of the previous prompt. Everything that is the
same for every file of an attempt comes first — clarifications, approval
conditions, spec, design, manifest, protected reference files — and everything
that changes per call comes after it: the summary of files already written
(append-only, so it too is shared up to its newest entry), the target, its
current content, the edit rules, feedback. The system prompt is the same for
every file. A per-call detail placed ahead of the reference block makes every
file re-evaluate the whole prompt, which on a large protected tree is minutes
per file.

`AUTONOMOUS_IMPLEMENTER_MODE` forces `single` or `manifest` if you need to pin
it; the default (`auto`) takes manifest mode when the design enumerates
`AUTONOMOUS_MANIFEST_FILE_THRESHOLD` (8) or more files — or 8 or more declared
units, the guard for designs whose file list understates their size.

See also [EDITS.md](EDITS.md): how an existing file is edited with anchored
SEARCH/REPLACE blocks instead of re-emitted, and what an edit that does not
apply costs.

### The artifact ledger

Whatever mode produced them, every role's files reach the workspace through
one door: `workspace.ArtifactLedger.write` (DEV-642). Each write records the
role, kind, retry, sha256, size and the design digest it was written against —
in the `artifacts` table and in `ledger.json` beside the code, which survives
retry cleanup and is copied into every `retry_history` snapshot. Four guards
run before the bytes land. The first two judge the PATH and apply to every
artifact kind:

| Guard | Trigger | Outcome |
|---|---|---|
| collision | a role writes at a path whose current bytes another role produced (synthesis and its repair may replace implementer output) | `AUTONOMOUS_COLLISION_POLICY=rename` (default) lands the write at a sibling path — `tests/test_x.py` → `tests/test_reviewer_x.py`, `Foo.swift` → `reviewer_Foo.swift` — so both suites run; `refuse` drops it |
| placeholder | the path is one of the prompt's own format examples — `path`, `...`, `another/file.py`, `relative/path/to/file.ext` | refused, every role and kind — run 25's synthesis landed four of them as artifacts (DEV-646) |

The other two read the CONTENT, and they read it as code — both count
declarations — so they run for `code` artifacts only (DEV-647):

| Guard | Trigger | Outcome |
|---|---|---|
| emptying | the file on disk has declarations and the new content has none | refused, every role |
| shrink | the repository version (recorded from the context stage's fetch, section 8) has ≥ `AUTONOMOUS_SHRINK_MIN_BASELINE_LINES` (40) lines and the new content has under `AUTONOMOUS_SHRINK_REFUSE_RATIO` (0.25) of its lines **and** declarations | refused, every role — the DEV-636 stub never reaches a test |

A document's declaration count is an accident of how many signatures its
author happened to quote, so judging one as code refuses at random: run 26's
81-line design *revision* scored 0 against the 61-line original's 1 and was
discarded, the design-review loop spent a dispatch and changed nothing, and
the gate opened over the document the reviewer had just failed. A refused
`design.md` write now stops the architect instead of being one WARNING
followed by "architect done" (DEV-647).

Every refusal and rename is one `AGENT_RAN` anomaly event (`artifact_ledger`)
and a block on the next gate; the synthesis release gate also lists each
synthesized file's line count against the repository version. Every landed
write ends with a newline — the whole-file parser strips the final one and
the ledger restores it (DEV-641). Diagnostics
(test output, failure reports, build logs) bypass the guards through
### Checks around a test dispatch

Eight guards sit around the Mac dispatch and delivery. None has a diagram,
because each is a single yes/no with one consequence.

| Guard | When | What it checks | On failure |
| --- | --- | --- | --- |
| **Language prechecks** (the language pack's; Swift's are `languages/swift/prechecks.py`, DEV-512, DEV-777; Python's is `languages/python_prechecks.py`, DEV-1071) | Before an attempt is dispatched, when the framework's pack has checks (today, Swift and Python) | Pure text checks for errors decidable without a compiler: a type declared twice in one module, `mutating` inside a class, an unqualified static member, a `@Test` missing `throws`, `#require` without `try`, a dictionary key missing `Hashable`, `nil` for a non-optional argument, MainActor types called from nonisolated tests or closures. For Python, two: an import of the repository's own code wrapped in `try`, with a `def`, `class` or other object defined under the same name in the `except`; and the ruff findings that are errors in any Python (a file that does not parse, an undefined name, a format call whose arguments do not match), DEV-1073 | Reported as a build failure in the `path:line:col: error:` shape, so the retry behaves exactly as for a real build, minus the round-trip |
| **Compile leg** (`daemon/build_check._compile_leg`, DEV-846) | Pre-gate build check, after the attempt built and passed on its test destination, when the test strategy declares `compile_destination` | The same files dispatched again for each named destination, reading only the compiler's diagnostics: the visionOS simulator cannot launch the app in the VM, so a clean compile still ends red | A compiler error is the attempt's build failure (`[destination] path:line:col: error: …`) and goes back to the implementer before any code review. A run that shows neither an error nor a finished build leaves the pass standing and says so in the build output. Each leg records a `test_ran` event with `phase: compile_leg` |
| **Runner version** (`test_runner._log_runner_version`, DEV-805) | Every Mac dispatch | Reads the runner's `/v1/version`: the commit it serves and its timeout table | Logs the commit; warns when the two hosts' timeouts disagree, since the effective budget is the smaller. It does not refuse. See [MAC_RUNNER.md](MAC_RUNNER.md) |
| **Device leg** (`daemon/reviewer_stage._run_device_leg`, DEV-850) | Reviewer phase, after the macOS run passed, when the test strategy declares `device_destination` | The same `xcodebuild_test` suite minus the reviewer's own files (written after the code-review gate, so never approved), run on the attached device with Metal API validation on. The runner must be opted in with `CODING_MODEL_RUNNER_DEVICE_TESTS=1` | A failure fails the reviewer's tests and takes the usual retry routing, without DEV-563 arbitration. A leg that did not run (`[device-unavailable]`) leaves the macOS pass standing, records a `device_leg_unavailable` anomaly, charges nobody, and says so on the release gate. See [MAC_RUNNER.md](MAC_RUNNER.md#device-leg) |
| **Tested manifest** (`delivery.verify_tested_manifest`, DEV-602, DEV-1050) | Before delivery | The build check hashes every artifact before it dispatches the tests and again after a pass, and records the sha256 of the files whose bytes did not change, in `tested_manifest.json` and in its `pre_gate_build_check` event; a file that changed, appeared or vanished during the run is left out and named under `changed_during_check`. A passing synthesis, which replaces the workspace, records its files on a `synthesis` event, hashed after its run. Delivery re-hashes what it is about to push and compares against the event's copy, which the code under test cannot write. A workspace manifest that is missing after a check recorded one, or is a symlink, is itself a refusal, and so is a plan with a test framework for which no passing check or synthesis recorded anything | Refuses the push, naming the divergent files. What ships is what a passing check ran on, or (after a synthesis) what its passing run left; the check cannot see a test that rewrites a file and restores it before the run ends, and a plan with no test framework is delivered without a comparison |
| **The reviewer's tests** (`daemon/reviewer_tests.py`, DEV-1233) | At the run before the release gate, and again at delivery | Files the reviewer wrote are hashed before that run. They are delivered with the code when they are test files, the whole run passed, their bytes did not change, and the repository has no file there. The gate and `delivery_report.md` name those that go along and those that stay, with the reason. One that stays never stops the code. |
| **Artifact paths** (`delivery.unsafe_artifact_reason`, `workspace.artifact_path`) | At every artifact write, and again before delivery | That the path is relative, has no `..` and no `.git` component, and that neither the file nor a directory above it in the workspace is a symlink; after the clone, that the destination does not resolve outside it or into its `.git` | The write is refused and recorded (`refused_git_control`); delivery refuses the whole set before any git command, naming the path |
| **Base assessment** (`delivery.assess_base`, DEV-756, DEV-810) | Before delivery, against a fresh clone of the default branch | Whether the delivered snapshot would delete tests the default branch has | A deletion is refused on any base. A rename on a current base is delivered with both names recorded. A rename on a stale or unrecorded base is refused, since decay and intent cannot be told apart there |

## Two things called "corpus"

The word was used for both of these and the ambiguity cost real time, so each
now has its own name.

| name | what it is | where it lives |
|---|---|---|
| **the spec archive** | every completed pipeline run kept on disk — plan, spec, design, assembled context, test output. What a new guard is measured against before it ships, so "it fires on 22 of 96 real specs" is a number rather than a hope (DEV-712). | `var/tasks_db/specs/` — **gitignored**, so a worktree has none of it and its tests collect nothing there |
| **the synthesis corpus** | the prior attempts' files that synthesis builds a repair from. Always written with the qualifier. | `retry_history/` in a spec's workspace |


`ledger.note` and are never artifacts. The synthesis corpus is built from the
ledger — the files each attempt actually wrote — with a filtered directory
walk only for workspaces that predate it (DEV-639).

---

## 5. Classifying one test dispatch

This is the part a state machine cannot draw. A single runner call returns
`(passed, output)`, and *seven* different conclusions can follow. Order
matters — each check exists because a real run was misdiagnosed without it.

```mermaid
flowchart TD
    IN[/runner returns passed + output/] --> P{passed?}
    P -->|yes| WARN
    P -->|no| DIAG{"a recognised error line?<br/>attributed file:line:col, a compile-stage<br/>driver line, or a bare 'error:'<br/>BEFORE 'Build complete!'"}

    DIAG -->|"yes — first match<br/>in output order"| BF([BUILD FAILURE<br/>→ implementer, charged])
    DIAG -->|"nothing recognised, or only a bare<br/>'error:' after a completed build"| CRASH{"test process died<br/>on a signal?"}

    CRASH -->|yes| TRAP[COMPILED, THEN CRASHED<br/>runtime defect, not a build one]
    TRAP --> WARN
    CRASH -->|no| SUMM{"a test summary<br/>in the output?"}

    SUMM -->|yes| WARN
    SUMM -->|no| UNREACH{"runner unreachable?"}

    UNREACH -->|yes| RQ([INCONCLUSIVE<br/>→ requeue the implementer task,<br/>NOT charged])
    UNREACH -->|no| INC[build unverified]
    INC --> WARN

    WARN{"blocking warning on a<br/>generated file?<br/>(narrow allowlist)"} -->|yes| WB([WARNING BLOCK<br/>→ implementer, charged])
    WARN -->|no| GATE([human code_review gate<br/>worded: suite green ·<br/>test failures · compiled-then-crashed ·<br/>build unverified])
```

The warning check is a final intercept, not a branch of its own: it is
consulted on every path where nothing failed to compile — including a green
suite — because a blocking warning is the compiler proving the code contradicts
itself regardless of what the tests said. The requeue is the one exit that
bypasses it: no code reached the compiler, so there is nothing to intercept.

Why each branch exists, since every one of them is a scar:

| Branch | The failure it prevents |
|---|---|
| `passed?` first | Some suites legitimately print the word "error"; a green suite proves the build was fine. |
| one scan for attributed *and* driver lines | Both are recognised in a single pass over the output — whichever appears first wins, and both mean BUILD FAILURE. The driver patterns (`emit-module` / `compile` / `link command failed`, `fatalError`) exist because a module-level cause has no `file:line` to attribute, and must not be demoted for it. |
| the `Build complete!` ordering test | The harness prints `error:` long after the build finished. Without this, a run that compiled and then trapped was reported to the model as "your code does not compile". |
| crash as its own outcome | Under a parallel runner one trap takes every test down, so "no summary" is not "we learned nothing". |
| warnings, narrow allowlist | The compiler frequently names the defect on the exact line and nothing was reading it. Only the allowlist blocks — unused value/binding, unreachable code, always-true/false comparison; style warnings are recorded but never block. `AUTONOMOUS_BLOCK_ON_BUILD_WARNINGS=0` turns the whole intercept off. |
| unreachable → requeue | A sleeping laptop is not the implementer's mistake, and must not spend its budget. |

---

## 6. Where a failure goes, and who pays

### First question: was there a verdict?

Before any routing below, every failed attempt goes through one classifier
(`outcome.classify_*`) and one disposition (`outcome.dispose`, DEV-629). The
question it asks is whether the model's output was ever evaluated:

| Outcome | Classes | What happens |
|---|---|---|
| **no-verdict** | `transport`, `http_refusal`, `server_malformed`, `empty_completion`, `truncated`, `runner_outage`, `prompt_too_large`, `sandbox_provisioning`, `shutdown`, `unknown_exception` | The task goes back to PENDING with `retry_count` untouched. A 4xx, a truncation or an empty completion also advances the rotation (the next dispatch reaches a different agent) without spending the budget. After `AUTONOMOUS_NO_VERDICT_CAP` (5) consecutive no-verdicts on one attempt the task is parked behind a task-bound clarification gate that names the infrastructure; approve to re-run, reject to abort. Fetch-time runner outages are uncapped (DEV-620); the build-check outage keeps DEV-538's cap of three; `prompt_too_large` is capped at one, because nothing about the prompt changes between attempts (DEV-633). |
| **verdict** | `parse_failure`, `missing_output`, `unappliable_edits`, `build_failure`, `tests_failed`, `review_rejected` | Charged against `MAX_RETRIES` with a synthetic rejected `code_review` gate carrying the feedback (the diagram below); at exhaustion every verdict class reaches synthesis. A reviewer parse failure is charged to the reviewer's own re-run budget first, then to the implementer. An attempt missing a file the plan's implement phase declares is a `parse_failure` too, decided before the build check (DEV-645) — but only if the response finished: when it was cut off at `max_tokens` the missing files are our budget's doing, so it is a `truncated` no-verdict instead and the paths ride on the event as context (DEV-691). On a self-target spec the build check also runs the repository's own tests that import an edited module (`AUTONOMOUS_SELF_TARGET_EXISTING_TESTS`); one of them going red is a `tests_failed` verdict naming the test ids, decided before the gate (DEV-675). |
| **terminal** | `synthesis_failed`, `design_exhausted`, `aborted` | The only branch that fails a spec. It closes every task row with it, so a terminal spec never leaves a task claiming to be RUNNING (DEV-532). |

Each disposition is one `failure_classified` event — the queryable taxonomy;
its fields are fixed and listed in section 11.

### Inside `dispose`

The whole of `outcome.dispose`, from a classified `Failure` to the action it
takes. The rounded boxes are the `Disposition.action` values it returns.

```mermaid
flowchart TD
    F[/"classified Failure"/] --> ENDED{"spec already done,<br/>failed or cancelled?"}
    ENDED -->|yes| DISC(["discarded<br/>nothing recorded, DEV-678"])
    ENDED -->|no| OUT{"failure.outcome"}
    OUT -->|terminal| TERM

    OUT -->|no-verdict| CAP{"consecutive no-verdicts on this<br/>attempt, this one included,<br/>more than Failure.cap?"}
    CAP -->|yes| PARK(["park<br/>task-bound clarification gate"])
    CAP -->|no| ROT{"failure.rotate?"}
    ROT -->|yes| ROTATE(["rotate<br/>PENDING, retry_count unchanged,<br/>next pick moves one agent on"])
    ROT -->|no| REQ(["requeue<br/>PENDING, retry_count unchanged"])

    OUT -->|verdict| WHO{"who pays?<br/>charge_role, else role"}
    WHO -->|architect| ACAP{"architect retry_count<br/>at MAX_RETRIES?"}
    ACAP -->|"yes: design_exhausted"| TERM
    ACAP -->|no| ACH(["charge the architect"])
    WHO -->|reviewer| RCAP{"reviewer retry_count below<br/>REVIEWER_PARSE_RETRIES?"}
    RCAP -->|yes| RCH(["charge the reviewer<br/>re-run it"])
    RCAP -->|"no: becomes tests_failed"| IMPL
    WHO -->|implementer| IMPL{"implementer task exists?"}
    IMPL -->|"no: aborted"| TERM
    IMPL -->|yes| INV{"synthesis hook present, and<br/>2+ agents produced this coarse key,<br/>or the sole-fit agent did twice?"}
    INV -->|yes| SYN
    INV -->|no| BUD{"implementer retry_count<br/>at MAX_RETRIES?"}
    BUD -->|yes| SYN{"hooks.synthesize"}
    BUD -->|no| ICH(["charge the implementer<br/>rejected code_review gate<br/>carries the feedback"])
    SYN -->|"release gate opened, or the<br/>synthesis call was a no-verdict"| SYND(["synthesize"])
    SYN -->|"no hook, no reviewer task,<br/>or synthesis failed: synthesis_failed"| TERM

    TERM(["terminal<br/>task FAILED, every other task closed,<br/>spec FAILED"])
```

Every box but `discarded` writes a `failure_classified` row whose
`disposition` is the box's name. A synthesis that ends the spec writes two rows, `synthesize` and then
`terminal`. `rotate` does not pick the next agent itself; the row it writes
is what `outcome.rotation_offset` counts at the next dispatch (section 7).
The caps come from `Failure.cap`: `AUTONOMOUS_NO_VERDICT_CAP` (5) unless
`_CAPS` names the class and phase, and none at all for `shutdown`. An
architect charge also writes the feedback to `design_review_feedback.md`; an
implementer charge also sets the reviewer task back to PENDING.

**Loops that bound themselves outside `dispose`.** Four budgets are enforced
in the daemon's stage modules (`coding_model_server/daemon/`), each by counting its own records through
`outcome.count_own_records` (DEV-838). That function reads every row of the
loop's events, and when the count cannot be read it logs by the cap's name
and returns 0 (DEV-630). None of the four uses `retry_count`, which human
rejections and upstream routing share (DEV-558, DEV-545).

| Loop | Counts | Cap | Past the cap |
|---|---|---|---|
| `_planner_no_verdict` | planner-phase no-verdict `failure_classified` rows | `Failure.cap` (the planner has no task row, so `dispose` cannot) | the spec parks in `needs_clarification` |
| `_crash_recoveries_used` | the task's `crash_recovery` records | `MAX_RETRIES` | `outcome.terminate`, `aborted`. Each recovery still increments `retry_count` |
| `_testability_rounds_used` | `testability_check` records with `revised` | `AUTONOMOUS_TESTABILITY_CHECK_MAX_ROUNDS` (2) | the findings go onto the design gate; each round charged the architect through `record_local_charge` |
| `_harness_retry` | `harness_guard` records | `_HARNESS_FREE_RETRIES` (2) | the normal, charged retry path |

Two of these used to leak. The testability count read only the 20 newest
`agent_ran` rows, so a late architect pass could lose its early rounds. The
harness count lived in a workspace file that the retry wipe deletes, so from
`retry_count` 1 on it restarted on every pass. Both now count events.

The upstream route to the architect (`_route_build_failure_to_architect`) and
the design review also route themselves and record through
`record_local_charge`.

### A build failure, end to end

Same failure, three destinations, decided by evidence rather than by state.

```mermaid
%%{init: {'themeVariables': {'fontSize': '30px'}}}%%
flowchart TD
    F[/build failed/] --> Q1{"same diagnostic as the<br/>previous attempt — by text,<br/>class or named symbol —<br/>AND the architect has<br/>retries left?"}
    Q1 -->|yes| A[route to ARCHITECT<br/>implementer NOT charged<br/>architect IS charged]
    Q1 -->|no| INV{"same coarse key from<br/>2+ distinct agents, or twice<br/>from the sole-fit agent?<br/>key: class · phase · file ·<br/>compiler message"}
    INV -->|yes| S
    INV -->|no| Q2{implementer<br/>retry_count &lt; 5?}
    Q2 -->|yes| I[retry IMPLEMENTER<br/>charged, notes attached]
    Q2 -->|no| S[SYNTHESIS<br/>merge every attempt]
    S --> Q3{"what does the merge's<br/>own build say?"}
    Q3 -->|suite passed| RG([release_approval gate])
    Q3 -->|"build failed<br/>(recognised diagnostic)"| R1[repair round<br/>aimed at the diagnostic]
    Q3 -->|"compiled, no summary,<br/>blocking warning"| R1B[repair round<br/>aimed at the warning]
    Q3 -->|"suite ran, ≥80% pass"| R2[repair round<br/>aimed at the failures]
    Q3 -->|"suite ran, &lt;80%:<br/>too far to be worth a call"| X([spec fails<br/>synthesis_failed])
    Q3 -->|"no summary, no diagnostic,<br/>no warning"| X2([no repair — the runner is<br/>suspect, not the code;<br/>the failure stands])
    R1 --> V{"did the repair pass, or leave<br/>strictly fewer diagnostics and<br/>none on a protected symbol?"}
    R1B --> V
    R2 --> V
    V -->|yes| K[keep it]
    V -->|no| RB[ROLL BACK<br/>restore pre-repair files]
    K -->|suite passed| RG
    K -->|still failing| X
    RB --> X
```

Three preconditions the boxes cannot hold: the upstream route needs an
architect task to exist *with retries left* — otherwise the failure falls
through to an ordinary, charged implementer retry; a WARNING BLOCK never takes
the upstream route at all, only build failures do; and the invariance edge
needs synthesis to be available (`AUTONOMOUS_INVARIANT_AGENTS`, default 2, `0`
disables). "Not charged" refers to the implementer: the architect's own
`retry_count` is incremented for every routed failure, which is what stops the
loop from being free.

The invariance edge is the rotation admitting its one lever did not move
anything: the identity is the *coarse key* (`outcome.coarse_key`) — class,
phase and the repository-relative file the failure is about, never the
volatile particulars (which edit block, what similarity score) — and the
trigger is two different agents producing it, not two attempts in a row (run
29 produced six distinct signatures while failing the same way twice, with an
unrelated failure between). A build failure's key also carries the first
compiler message, normalised: every attempt on a modify-spec touches the same
files, so class and file alone made two unrelated defects in one file look
like one (run 50, DEV-783). When the fit check leaves only one agent that can
hold the prompt (`sole_fit`, section 8), there is no second model to pull, so
the same key twice from that agent is invariant too (DEV-676). Synthesis is where it
goes because merging six near-misses has delivered where the rotation could
not (run 26); parking would ask a human to solve something the pipeline can.

The rollback exists because a repair round once fixed the defect it was given
and simultaneously stripped `import Foundation` from every file, taking the
build from 3 errors to 14. Getting the target right is not sufficient.

---

## 7. Budgets

The counters that decide whether a transition is available at all. This is the
table to read first when a run ends somewhere surprising.

| Budget | Default | Env var | What it bounds |
|---|---|---|---|
| `MAX_RETRIES` | 5 | `AUTONOMOUS_MAX_RETRIES` | Per-task *charged* attempts — verdicts only (section 6). Shared by human rejections and automated rotations; no-verdicts and crash recovery have their own counters. |
| Testability rounds | 2 | `AUTONOMOUS_TESTABILITY_CHECK_MAX_ROUNDS` | Whole new designs the testability check may force. When only the form of the Criterion Seams section is wrong it forces none: one call asks for that section again, uncharged, and what is left goes onto the gate. |
| Design review revisions | 1 | `AUTONOMOUS_DESIGN_REVIEW_MAX_REVISIONS` | Automated design-review rejections. |
| Plan validation rounds | 2 | `AUTONOMOUS_PLAN_VALIDATION_MAX_ROUNDS` | Automatic replans before the spec fails. |
| Upstream-routing threshold | 1 | `AUTONOMOUS_BUILD_FAILURE_ARCHITECT_THRESHOLD` | Consecutive identical diagnostics before the design is blamed. |
| No-verdict caps | 5 / 3 / 1 / ∞ | `AUTONOMOUS_NO_VERDICT_CAP` | Consecutive no-verdicts on one attempt before a task is parked behind an infrastructure gate: the default, the build-check runner outage, `prompt_too_large` (the sum is the same next time), and the fetch-time outage (never — the fetch is retried each tick). |
| Invariant agents | 2 | `AUTONOMOUS_INVARIANT_AGENTS` | Distinct agents producing the same coarse failure key before the rotation is cut short into synthesis (diagram 6). |
| Random rotation | 0 | `AUTONOMOUS_ROTATION_RANDOM_FRACTION` | Fraction of dispatches whose agent is drawn at random rather than from failure history — off unless you are collecting per-agent data (DEV-530). |
| Crash recoveries | 5 | `AUTONOMOUS_MAX_RETRIES` | Recoveries of one task from RUNNING after a daemon restart, counted from recovery's own records rather than `retry_count` (DEV-558). |
| Synthesis repair rounds | 1 | — | Hard-coded. One repair, then the run ends. |
| Repair pass-rate floor | 0.8 | `AUTONOMOUS_SYNTHESIS_REPAIR_MIN_RATE` | Below this, a repair call is not worth making. |
| Parse retries | 2 / 2 / 2 / 1 / 1 | `AUTONOMOUS_ARCHITECT_PARSE_RETRIES`, `AUTONOMOUS_PER_FILE_PARSE_RETRIES`, `AUTONOMOUS_MANIFEST_PARSE_RETRIES`, `AUTONOMOUS_PLANNER_PARSE_RETRIES`, `AUTONOMOUS_REVIEWER_PARSE_RETRIES` | Malformed agent output before giving up. Each buys a re-call of that one step, never one of `MAX_RETRIES`: a corrupted delimiter says nothing about whether the agent can do the work (DEV-507, DEV-431). |
| Warning blocking | on | `AUTONOMOUS_BLOCK_ON_BUILD_WARNINGS` | The whole WARNING BLOCK intercept in diagram 5. `0` disables it. |
| Targeted-retry repeats | 1 | `AUTONOMOUS_TARGETED_RETRY_MAX_REPEATS` | Identical targeted failures before the retry widens to a full regeneration. |
| Manifest threshold | 8 | `AUTONOMOUS_MANIFEST_FILE_THRESHOLD` | Files (or declared units) a design enumerates before the implementer forks to manifest mode (diagram 4). |
| Context refresh window | 600 s | `AUTONOMOUS_CONTEXT_REFRESH_SECONDS` | How old a context fetched at a *symbolic* `base_ref` may be before the next role re-verifies it against the runner (section 8). `0` re-verifies at every role boundary; a pinned commit is never re-verified. |
| Collision policy | rename | `AUTONOMOUS_COLLISION_POLICY` | What the artifact ledger does with a cross-role write at a produced path (section 4): `rename` or `refuse`. |
| Shrink refusal | 0.25 / 40 | `AUTONOMOUS_SHRINK_REFUSE_RATIO`, `AUTONOMOUS_SHRINK_MIN_BASELINE_LINES` | A write under this fraction of the repository file's lines and declarations is refused; baselines smaller than the line floor are never checked. |

**Three traps in the accounting**, each of which has cost a real run:

1. **`retry_count` is shared.** Human design rejections, the testability check
   and upstream routing all draw on the same counter. Spend three rejections
   arguing about a design and the automatic recovery has nothing left.
2. **Crash recovery is counted, but not on `retry_count`.** A daemon restart
   mid-generation re-runs the pass and records the recovery; five recoveries
   of one task end the spec, because a call that reliably crashes the daemon
   must not loop forever. It used to count on `retry_count` and run 12 — five
   substantive design reviews, one SIGKILL — died of it (DEV-558). A task
   found parked with no gate to answer is recovered the same way and draws on
   the same five (DEV-919).
3. **A no-verdict is free, and that is the point.** A transport error, a
   refusal, a truncation or a dead runner charges nothing and rotates where
   rotating can help; what bounds them is the consecutive cap above, which
   parks the task behind a gate that names the infrastructure. Every one is a
   `failure_classified` row (section 11), so "how much did infrastructure cost
   this run" is a query.

### Which agent makes attempt N

`MAX_RETRIES` bounds how many implementer attempts there are; the rotation
decides who makes each one. Attempt 0 goes to the architect's pick. Every
later attempt walks a fixed chain, `retry_policy._IMPLEMENTER_ROTATION`:
`implementer`, `glimmer_implementer` (Muse Glimmer 1.5), `ornith`. The walk is
failure-triggered, so every slot ahead of the one that delivers is paid in full,
and the chain is ordered by how likely each is to pass where `implementer`
failed: on golden set v2, 0.55 for `glimmer_implementer`, 0.24 for `implementer`
again and 0.18 for `ornith` (DEV-1211).

`glimmer_implementer` holds 128K, the other two 64K. A larger prompt goes to the same models
at a larger window, listed in `settings.IMPLEMENTER_WINDOW_TIERS`:
`implementer_128k` and `_192k` (Qwen4), `ornith_128k` and `_192k`. Past 128K only
those two models are left. Each agent
takes the smallest of its windows that holds the prompt, so a large prompt's
retries still change model (DEV-1043).

```mermaid
sequenceDiagram
    participant D as daemon<br/>_run_implementer
    participant RP as retry_policy
    participant OC as outcome
    participant EV as events
    participant CX as context.plan_dispatch
    participant S as model server

    D->>RP: choose_agent
    Note over RP: anchor: complexity.json's recommendation or tier,<br/>else the role default (AUTONOMOUS_IMPLEMENTER_AGENT)
    opt retry_count above 0
        RP->>EV: newest implementer agent_ran
        Note over RP: eligible: agents whose window holds its budget_needed_tokens,<br/>by the allocator's own rule, context.fits
    end
    RP->>OC: rotation_offset
    OC->>EV: no-verdicts on this attempt that asked to rotate
    OC-->>RP: k
    Note over RP: _rotation_pick at retry_count plus k,<br/>then the random arm on ROTATION_RANDOM_FRACTION of calls
    RP-->>D: AgentChoice: agent, assignment, eligible, needed tokens
    D->>RP: plan_attempt, inject_difference
    RP-->>D: the next untried agent, only if every lever repeats an earlier attempt
    D->>EV: attempt_planned, with the assignment
    D->>CX: the chosen agent, then its window tiers and the other models
    CX-->>D: the first agent whose window holds the whole prompt
    opt the dispatch moved
        D->>EV: a second attempt_planned, assignment rerouted
    end
    D->>S: call_agent
    alt 4xx such as 413, truncated, or empty
        S-->>D: no verdict
        D->>OC: dispose, disposition rotate, so k grows by one
    end
```

The chain always starts from the attempt-0 agent and continues in chain
order, so the tier decides the whole sequence. A retry's index is its
`retry_count` plus `k`; attempt 3 wraps to the attempt-0 agent again.

| Attempt-0 agent | How it is chosen | Attempts 1 to 5 |
|---|---|---|
| `implementer` | every tier, or no `complexity.json` | glimmer, ornith, implementer, glimmer, ornith |

`glimmer_implementer` and `ornith` are retry-only: they are in the chain but not in
`TIER_TO_IMPLEMENTER` or `ALLOWED_IMPLEMENTER_AGENTS`, so they never make
attempt 0. `fast_implementer` left the chain and the `low` tier in DEV-1211 and
is no longer served. The two 64K agents (`implementer`, `ornith`) hold a prompt of about
30K tokens once the completion reserve is counted, so a larger prompt's
retries use the window tiers instead. When the eligible set drops the attempt-0 agent, the offset counts
from the first eligible agent instead (DEV-823). With one eligible agent the
assignment is `sole_fit`, and diagram 6's invariance edge treats a repeat on
it as final.

`retry_policy.choose_agent()` makes the pick (DEV-838). Two later steps can
still move a dispatch, and each records that it did:

- `inject_difference` (DEV-631) swaps in the next untried agent when the plan
  repeats an earlier attempt on every lever.
- `context.plan_dispatch` (DEV-633) escalates to a larger window when the
  prompt outgrows the chosen one. It is called through the daemon's
  `_prompt_budget` in `_generate_implementation` (single call) and
  `_generate_one_file` (per file), and through `_ctx_capable_agent` in
  `_generate_via_manifest`. All three record a move as a reroute.

The architect and reviewer have fixed picks with no rotation
(`settings.role_to_agent`), except that an attempt written by the reviewer's own
model goes to `AUTONOMOUS_SECOND_REVIEWER_AGENT`. Synthesis has a fixed pick too (`_SYNTHESIS_AGENT`,
`AUTONOMOUS_SYNTHESIS_AGENT`, default `synthesizer`, on the same model as `deep_reviewer`).

What the model server does when the chosen agent is not the one loaded is in
[SERVING.md](SERVING.md).

---

## 8. What reaches which agent

Feedback is not symmetric, and the asymmetries are deliberate.

| Channel | Reaches | Notes |
|---|---|---|
| Gate **rejection** notes | The agent being retried | Design rejections → architect; code rejections → implementer. |
| Gate **approval** notes | The *next* role | Design approval → implementer, plan approval → architect, as conditions on an approved artefact — not as a rejection, so it is not invited to redesign. |
| Clarification answers | Planner, then implementer | Rendered at spec authority. |
| Plan `acceptance_criteria` | Architect | Supersede the spec where they differ; a criterion struck from the plan was struck on purpose. |
| Editable existing files | Architect, implementer (single-call, manifest and per-file), read-write | The declared modification set as it exists at `base_ref`: change-surface rows, the plan's implement outputs, the manifest's own paths. A candidate that reads is a modification whatever the spec called it. With diff-based edits on, these are the files that draw SEARCH/REPLACE blocks. |
| Protected files | Architect, implementer, synthesis, read-only | They are compiled in but must not be edited. Without them, agents redeclare types that already exist. |
| Prior artifacts | Reviewer (latest row per path), synthesis (every attempt, from the ledger) | Workspace state, not repository state. |
| Compiler diagnostics | Implementer, or architect when recurring | See diagram 6. |

**The context stage.** The first three rows come from one place
(`context.assemble`, DEV-632). Every role used to run its own fetch against
the Mac runner — the implementer's, the architect's, manifest mode's, and a
protected-file read at five more sites — so a run cost at least seven read
round-trips, each with its own outage handling, and a transient outage could
strip one role's protected section while another's was intact (DEV-544).
Now the runner is read once per spec, at plan acceptance (the DEV-492 probe
is the first run), and the result is persisted as `context.json` beside the
ledger, where it survives every retry wipe. Each role *selects* from it;
the journal line `supplied N existing file(s) to the architect` is written
at selection. The runner is asked again only when the candidate set grows
(a manifest names a path the plan did not), the plan's `base_ref` or
`protected_paths` change, or a symbolic ref (`main`, `HEAD`) is older than
`AUTONOMOUS_CONTEXT_REFRESH_SECONDS` — a pinned commit is never re-read.
A first fetch that finds the runner down parks the role at zero cost (the
`runner_outage` row in section 6); a *refresh* that finds it down keeps the
last good fetch and says so in the prompt's journal line. Every fetch is one
`context_assembled` event (section 11) listing what was read, what was
omitted and — separately — what is *unknown*, so a design or attempt
generated without a file is identifiable from the event stream, not only from
a WARNING.

**Which tree it was read from.** The event also carries `ref_state`: the
commit `base_ref` actually resolved to, and whether the clone that served it
matches its remote (DEV-701). `base_ref: main` names a *local* ref, and run
39 built a whole Centipede slice on a clone two slices behind origin — every
stage internally consistent, externally wrong, and only visible when the
delivered branch was diffed against origin after the compute was spent. The
runner compares the two with `ls-remote` (one round trip, no fetch) rather
than with `refs/remotes/...`, which is only as fresh as the last fetch and so
agrees with a stale local ref. `in_sync: null` means the comparison could not
be made — which is not the same as in sync, and is what an older runner
reports by omitting the key entirely.

A jest or vitest spec whose repository has a delivery remote on this host is
the exception: its tests run here, in a tree archived from that remote, so its
files are read from that remote too and the Mac runner is not asked
(`test_runner.tested_repository`, DEV-1066). `ref_state.source` is then
`delivery`. Read from the runner's clone, an anchored edit landed on whatever
commit the clone was last pulled to and reverted everything merged since.

**Absent is not unknown.** A path that did not read is one of two things: the
runner said it is not at `base_ref` (a creation — the prompt marks it "new,
emit whole"), or the runner could not say (a read error, a transport problem
on that chunk, a daemon-side failure before any answer). The second is
`unknown`, and nothing is inferred from it: it is neither EXISTING nor NEW to
the implementer, the DEV-645 feedback says "could not be read" rather than
"is a new file", and the journal names the guard that is not armed for it
(DEV-630). Before that distinction, one read failure presented every existing
file as a creation and aimed the retry at re-inventing a 147K-line daemon.
The same rule holds at every parse boundary the guards key on: a
change-surface table with rows no tier can read is *unrecognised*, not
absent, and the plan-validation guard says so by name instead of standing
down.

**The prompt budget.** Every section above has a char knob, and until DEV-633
each clamped itself independently — nothing added them up and nothing compared
the sum to the window of the agent the prompt was going to. The worst case was
N knobs' worth of prompt: run 20's `AUTONOMOUS_EXISTING_FILES_MAX_CHARS`
override raised the protected ceiling 7.5x because the two shared a constant,
and run 21's implementer prompt went past 1 MB into a 413 (DEV-627). The fit
check meant to catch that (DEV-624) ran *after* the prompt was rendered, so it
could only move the prompt to a bigger agent, never make it smaller.

`context.plan_dispatch` now picks the agent and the sections together, once,
before any render:

1. The prompt is built with every file section empty. That cost — spec,
   design, notes, instructions — is the fixed part, and it is charged first.
2. The destination window, less the completion budget (which covers the model's
   thinking as well as its answer), less `AUTONOMOUS_PROMPT_HEADROOM`, is what the sections share. The same share
   decides whether a prompt fits at all (`context.fits`), and the rotation's
   eligibility check uses it too, so an agent the retry plan names is one
   this step accepts (DEV-843).
3. Sections are filled in priority order — editable, then protected, then prior
   artifacts — each taking the smaller of its knob and what is left. A knob is
   still a ceiling; it is no longer independent. Lockfiles and build output in
   the protected section (`package-lock.json`, `Package.resolved`, `Cargo.lock`,
   `*.min.js`; each language pack lists its own in `generated_files`) are taken
   out before the sum. They declare nothing a role can use and are often the
   largest file in the repository, so counting them would trigger step 4 and
   route the prompt to the largest, slowest window for the sake of text nobody
   reads. They stay protected, and the prompt still names them as off-limits.
   A lockfile in the editable section is shown: the spec asked to change it.
4. If any section would be cut, the rotation and its window tiers are tried first: a bigger window is
   always better than less context, so nothing is dropped while any candidate
   agent can hold the whole prompt. Only the architect and the reviewer are
   exempt — which model judges is an eval decision (DEV-99), not a window
   decision, so their prompts trim in place rather than rerouting.
5. What is dropped is *named* in the prompt ("Not shown", and for the reviewer
   "do not judge them"). A model that believes it saw everything emits an
   invention; one that is told what it missed can say so.
6. A prompt no window can hold even with every droppable section dropped is
   refused before the call — a `prompt_too_large` no-verdict (section 6),
   capped at one attempt because the next computes the same sum. Nothing is
   spent and nobody is charged, where DEV-624 would have dispatched into a
   certain 413.

**The retry must differ from the attempt it retries.** Every dispatch is
planned before the call (`retry_policy.plan_attempt`): the agent, a digest of
everything prompt-shaping, a digest of the feedback alone, the temperature and
a digest of the environment the attempt is judged in. That plan is written as
an `attempt_planned` event (section 11) with what changed since the previous
attempt and the rationale in words — "retry 2 after unappliable_edits
(unappliable_edits|apply|executor.py) by fast_implementer: changed agent". A
plan identical to an *earlier* attempt's on every lever is a dispatch that
has already been tried; the loop injects the one difference it owns — the
first agent along the rotation whose dispatch nobody has tried — and when
every agent has had that exact dispatch, the record says so and the loop
proceeds (the invariance edge in diagram 6 is what actually cuts it short).
The rotation itself anchors on the role's configured default, never on the
previous pick, so six retries walk six different models (DEV-640).

The same record carries the difficulty proxy DEV-530 needs: which failure
caused this attempt, produced by which agent, with how many diagnostics, and
how the agent was assigned (`recommended`, `rotation`, `random`, `injected`, `sole_fit`, `rerouted`). From retry 1 the rotation is restricted to the agents whose context window holds the previous attempt's prompt plus the completion budget (DEV-676); with one eligible agent the plan says `sole_fit` and the second identical failure on it is invariant — synthesis, not the cap. When the fit check still moves a dispatch, a second `attempt_planned` for the same retry records `rerouted` with `planned_agent`, so the agent on the record is the one that ran.
Per-agent rates read without it rank agents backwards, because an agent gets
attempt N only because attempt N−1 failed.

**The failure stream is the identity.** DEV-434's widening ("the cited files
are not where the fix is") and DEV-541's routing to the architect ("this
diagnostic survives every attempt") used to re-parse gate notes to ask "the
same failure again?". They read the `failure_classified` stream now, where
every verdict carries its diagnostics, their closed-set class, the files and
the symbols they name (DEV-529). Persistence matches by exact text, by class,
or by symbol — `cannot find 'SeededRNG'` one attempt and `'SeededRNG' has no
member 'next'` the next are one missing type, which exact-text intersection
could never see (DEV-509). A transport requeue between two identical verdicts
no longer breaks the streak, because it is not a verdict.

**Synthesis must be able to emit its answer.** Synthesis and its repair round
emit whole `<<<FILE:>>>` blocks — they never got the implementer's edit mode —
so an existing planned output costs its full size in *output* tokens. Since
DEV-649 that sum is checked before the dispatch: when the files the merge must
reproduce need more than `AUTONOMOUS_SYNTHESIS_EMIT_HEADROOM` of its budget,
the spec ends terminal with the arithmetic named (file, size, budget) instead
of spending the pipeline's most expensive call on a response that can only be
a fragment. Run 28 asked for a 145,825-char file inside 32,000 tokens —
re-emitting it needs ~48,600 — and the shrink guard duly refused the 484-line
answer and then the 156-line repair, 77 minutes later. Per-file mode settles
the same arithmetic with `AUTONOMOUS_MANIFEST_WHOLE_FILE_MAX_CHARS` (DEV-604).

**The planned-output check.** The plan's implement phase declares the files
the attempt will produce, and since DEV-645 the workspace is checked against
that list once the writes have landed and before the build check. A missing
file is a `missing_output` verdict whose feedback names it and says which form
it needs — edit blocks under a `### path` header for a file that exists at
`base_ref`, a whole `<<<FILE:>>>` block for a new one. Existence on disk is
the test, not the response's path list, so a path the ledger refused or
renamed counts as missing. `parse_failure` is kept for output no parser could
read; the event's `sub_causes` says, per missing path, whether an earlier
attempt had the file (`not_re_emitted`) or none ever did (`never_emitted`).

Two things happen before a file is judged missing, because a complete attempt
short of one file is cheaper to finish than to regenerate:

* **On a retry, a planned file the response did not re-emit comes forward**
  from the newest snapshot that has it, whether or not the feedback cited it
  (`AUTONOMOUS_CARRY_CITED_OUTPUTS`). A citation says where an error surfaced,
  not where its fix belongs, so the build check decides whether the carried
  file needed changing.
* **A planned file that exists in no attempt is asked for once**, in a short
  per-file call that sees the spec, the design and the interfaces of what the
  attempt did write. The same call asks for an existing file whole when its
  SEARCH/REPLACE blocks did not apply, so the rest of the attempt is not
  thrown away. One attempt asks for at most `AUTONOMOUS_FOLLOW_UP_FILES`
  files, in one round; a truncated response, a file too large to re-emit
  (`AUTONOMOUS_MANIFEST_WHOLE_FILE_MAX_CHARS`) and a placeholder or
  mislabelled path are charged as before.

A third assist comes after the build check. **An attempt whose build fails on
errors the compiler located in files it wrote gets one compile-fix turn**
before it is charged. Each cited file (at most `AUTONOMOUS_COMPILE_FIX_FILES`)
is shown back to the agent that wrote it, as it wrote it, with the same
feedback a retry would get, and asked for again whole; the attempt is then
built a second time and that build is the verdict. A retry regenerates every
file with a rotated model that never saw the failing code, which is a poor
answer to a missing `try`. The turn is not taken when the errors name no file
of the attempt, name more files than the limit, or are the sandbox's; a cited
file that comes back unchanged or not at all ends it. The first build's
`test_ran` event stays in the store and the second carries
`after_compile_fix`; the `compile_fix_turn` anomaly records what was asked
for and supplied.

When an `xcodebuild_test` build stops in the app target, no test source is
compiled, so the diagnostics are the first layer only. The feedback then
names the attempt's test files as **not compiled** and asks for them to be
re-read against the same rules.

Manifest mode keeps DEV-106's own verification, which checks the *architect's*
file list and can restore a dropped file from a retry snapshot; it detects
itself by `manifest.json` and the DEV-645 check stands aside on the same
signal. Single-call mode had nothing, and an attempt that dropped a planned
file was scored downstream as whatever that file happened to break: run 25's
missing module surfaced as behaviour failures against unmodified code, and run
26's missing *test* file surfaced as nothing at all — with no tests to
collect, the build check reported "inconclusive" and a module that did not
parse reached a human gate labelled "implementer done".

---

## 9. Invariants worth knowing before you change anything

Six rules that are not visible in any diagram and that the code depends on.

**Feedback channels are consumed exactly once.** A design rejection is written
to `design_review_feedback.md`, read by the next architect run, and **deleted on
read**. A clarification gate is cancelled the moment its answer is taken. Both
are deliberate: feedback that survives its cycle re-argues a settled point on
the next one, and a gate that is not consumed is re-processed on every 5-second
tick — which once meant a duplicate agent call and a fresh Jira issue per tick
until the transition budget aborted the spec.

**`protected_paths` is enforcement, not advice.** Those files are dropped from
the dispatch, so the runner's worktree keeps `base_ref`'s copy. Write to one and
your version is **discarded, not merged** — silently, from the agent's point of
view. They are still shown to the architect and implementer read-only, because
an agent that cannot see an existing type will redeclare it and collide. It also
follows that a compiler warning on a protected path must never block an attempt:
the pipeline cannot fix that file, so blocking would loop to exhaustion.

**Jira is a mirror, not an input.** Gates are mirrored out for the audit trail
and for notifications, and nothing is read back. Closing a mirrored issue, or
commenting on it, answers no gate and reaches no prompt: annotate freely. A
gate is answered with `coding-model-autonomous review` or the HTTP API, where
the answer records who gave it (DEV-1049). An issue closed by hand is moved
again when its gate is answered.

**`cancel` is the only sanctioned way to stop a run.** It sets CANCELLED
through a compare-and-swap no in-flight pass can overwrite, cancels the open
gates, closes the task rows, records the reason on the events and the Jira
epic, and a gate a late pass opens afterwards is born cancelled. A model call
already issued is ended (`coding_model_server/spec_requests.py`, DEV-1227): each
request names its spec in `X-Spec-Id`, and the server that takes the cancel cuts
that request's connection to llama-server, which stops writing at once. What the
spec still asks for is refused with 409 and not tried again. Test runs are not
cut; a manifest build stops between files. Killing the daemon does none of this: crash recovery re-runs
whatever was RUNNING.

**A parser that cannot tell says so.** Every guard keys on some parse or
fetch — the change-surface table, the manifest, the test-strategy block, the
repository read — and each of those distinguishes "nothing there" from "could
not tell". A guard fed the second arms (refuses, bounces, or at minimum warns
by its own name); it never stands down silently. The daemon still has broad
catch sites, each classified as fail-open (a skipped diagnostic write decides
nothing) or arming (a cap that cannot be read warns that it is not enforced),
and the classification is in the code beside each one (DEV-630).

**The event log is the measurement substrate, not just a log.** Every
transition, agent call and test dispatch is recorded with its payload —
duration, token counts and the agent that ran. Records where *no model ran* (a
widened manifest, a routing decision, an anomaly) carry `model_call: false`, so
a cost or latency query filters on that rather than attributing work to a model
that did none. If you add a branch, record why it was taken; a decision that
leaves no event is a decision nobody can audit later.

---

## 10. Reading a run

```bash
coding-model-autonomous status <spec_id>   # where it is now
coding-model-autonomous events <spec_id>   # every transition, with payloads
coding-model-autonomous gates              # what is waiting on you
coding-model-autonomous cancel <spec_id> --reason "…"   # stop it (DEV-583)
coding-model-autonomous redeliver <spec_id>   # deliver a DONE spec again
coding-model-autonomous swap-reset         # clear a wedged model swap, no restart
```

`redeliver` asks the daemon to deliver a DONE spec's artifacts again: after a
delivery that failed or was skipped for a reason since fixed (a remote not
configured, a rejected push). It records the request; the daemon delivers on
its next tick and writes the outcome as the spec's `delivery` event and
`delivery_report.md`. A delivery cut off by a restart needs no command: the
daemon finds the attempt with no outcome when it starts and delivers again, up
to `AUTONOMOUS_DELIVERY_MAX_ATTEMPTS` times. A delivery that *failed* is never
retried on its own.

`cancel` is the only sanctioned way to stop a run: it sets CANCELLED (which
a pass still in flight cannot overwrite, DEV-567), cancels the open gates,
closes the task rows and records the reason on the events and the Jira
epic. A model call already issued runs to completion and is discarded; a
manifest build stops between files.

The `events` table is the audit trail: every agent call, every test dispatch,
every gate, with the payload that drove the decision. When a run ends somewhere
surprising, the answer is almost always a budget in section 7 or a branch in
diagram 5 — in that order.

---

## 11. Events with a fixed schema

Most event kinds carry whatever their writer put in the payload. Three are
different: they are the kinds queries and scripts are written against, so
their payloads are a contract — `models.EVENT_PAYLOAD_SCHEMAS` lists every
key with its meaning, and `tests/test_event_schemas.py` fails the build when
a writer emits a key that is not listed or omits one that is required. Add
the key to the schema before emitting it.

| Kind | Written by | One row per | The keys that matter first |
|---|---|---|---|
| `failure_classified` | `outcome.dispose` / `record_local_charge` (DEV-629) | failed attempt | `cls`, `outcome`, `disposition`, `retry`, `agent`, `coarse_key` (DEV-631), `diagnostics`, `diagnostic_classes`, `cited_files`, `symbols` (DEV-529) |
| `attempt_planned` | `retry_policy.record_attempt_plan` (DEV-631) | dispatch, before the call | `retry`, `agent`, `assignment`, `changed`, `identical_to`, `rationale`, `prior_cls`, `prior_agent` (the DEV-530 difficulty proxy) |
| `context_assembled` | `_spec_context` (DEV-632, DEV-669) | runner fetch | `trigger`, `base_ref`, `editable`, `protected`, `omitted`, `unknown` (DEV-630), `ref_state` (DEV-701 — the commit served and whether that clone is current; optional, absent from an older runner) |

Two things the shapes let you ask without reading a log. *Did changing the
model change anything?* — join `attempt_planned` to the `failure_classified`
row at the same `retry`; two agents on one `coarse_key` is the invariance
DEV-631 hands to synthesis on. *What kind of failure preceded this attempt,
and does it recur by agent?* — `scripts/failure_taxonomy.py --by agent`,
which reads `diagnostic_classes` and says on its face that the per-agent
table is confounded by rotation position until `assignment` is read beside
it (DEV-530).

`context_assembled` replaced an `agent_ran` row with `role: context` on
2026-09-13; per-agent queries over older runs still have to filter that
role out.

## 12. Consequence tiers, the gate policy and the spend ceiling

Three mechanisms, all decided from the store and never from a prompt or from
anything a model wrote about its own work. Each fails closed: what cannot be
read leaves the gate with a person.

### The tier

Every accepted plan gets a tier, computed by `gate_policy.tier_for_plan` from
the paths its implement phase declares, recorded as a `tier_assigned` event and
shown on the plan gate.

| Tier | When |
| --- | --- |
| **high** | The target is this repository; or a planned path is a build, dependency, CI, signing, test-configuration or credential file (`tiers.high_paths` in the policy file); or the plan has more than `tiers.max_files` files (6, the archive's 90th percentile); or the plan or a path cannot be read |
| **low** | Every planned file is a test file, or every one is documentation, or the target is listed under `tiers.game_repos` and every planned file is known to be new at `base_ref` |
| **medium** | Everything else |

A spec's tier is the highest `tier_assigned` event it has. A person may raise
it (`coding-model-autonomous tier <spec> high --reason ...`); nothing lowers
one. "Known to be new" needs the runner to have said so for every planned
file: an unanswered read is not a new file.

### The gate policy

`src/coding_model_autonomous/gate_policy.yaml` is versioned and names the only
two gates a rule may answer: `plan_approval` on the low tier and
`release_approval` on low and medium. Clarification, design approval, code
review and the spend ceiling gate are always a person's, and the high tier has
no rule. A file naming any other gate, or the high tier, is refused whole.

With `AUTONOMOUS_GATE_POLICY=1` the daemon approves a pending gate a rule
covers, at the two places it would otherwise wait, and records the responder
as `policy:<rule>@<version>`. A gate is covered only when every one of these
holds (`daemon/policy_gate.decide`):

| Check | Plan gate | Release gate |
| --- | --- | --- |
| The gate recorded what it was opened on (`basis` on its `gate_created` event), with no caveat | a validated plan | a green suite and a reviewer PASS. Adjudication and synthesis gates carry no basis. Caveats: tests not run, non-exact edit applies, a reviewer write that was renamed or refused (except one refused as a byte-identical copy, which changed nothing), device leg did not run |
| The spec has a tier and a rule covers it | yes | yes, on the tier recomputed from the files about to be delivered |
| The plan requires tests and asks for no device run | yes | |
| The repository is listed under `release_repos` | | yes. A repository is added only after its remote has been checked: a push to `pipeline/<spec>` must start no CI, deployment or mirroring. `centipede` is the one listed |
| The design and the code were approved by `human` or `session` | | yes. A script, an unnamed responder or a Jira close does not count |
| The delivered files are the plan's implement outputs, plus test files | | yes |
| The audit has not suspended the tier | yes | yes |

The store enforces the fence under every caller: a `policy` responder can only
approve a `plan_approval` or `release_approval` gate, and the HTTP API refuses
`policy` from any caller.

### The sampled audit

`coding-model-autonomous audit` lists every policy answer. All of the first
`audit.review_first` (10) and then one in `audit.then_one_in` (4) are marked
due a review. `audit <gate> --agree` or `--disagree --notes ...` records a
`policy_audited` event. One disagreement sends that tier back to human answers
until the policy file's `version` changes; the approval it reviewed stands.

### The spend ceiling

A spec may have a ceiling on what its model calls total, in tokens, model
minutes or both (`spend.py`). Time waiting at a gate is not spend. The ceiling
in force is the latest one set on the spec (`coding-model-autonomous ceiling
<spec> --tokens N --minutes M`), else `AUTONOMOUS_SPEND_CEILING_TOKENS` /
`AUTONOMOUS_SPEND_CEILING_MODEL_MINUTES`, else, while the gate policy is on,
the policy file's default for the spec's tier (twice the archive median).
With none of those a spec has no ceiling.

The check runs in one place, before a pending task starts
(`daemon/spend_gate.blocked`); a call in flight is never interrupted. Reaching
the ceiling opens a `spend_ceiling` gate bound to no task and records a
`spend_ceiling_reached` event. Nothing is classified as a failure and no agent
is charged. Approving goes on under a higher ceiling: limits named in the notes
(`tokens=400000 minutes=90`), or the previous size again on top of what is
spent. Rejecting cancels the spec.

