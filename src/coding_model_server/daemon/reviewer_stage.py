"""The reviewer stage: the test run (with the device leg), the review call, its gate, and harness retries.

Moved out of orchestrator_daemon.py (DEV-1007).
"""
from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path
from coding_model_autonomous import (
    ArtifactKind,
    Database,
    EventKind,
    GateType,
    TaskStatus,
)
from coding_model_autonomous.models import Spec
from coding_model_autonomous import (
    checkout, gate_output, settings, test_runner,
)
from coding_model_autonomous.parsers import (
    _strip_thinking,
    parse_reviewer_response,
    ParseError,
)
from coding_model_autonomous.messages import (
    TEST_PATH_RE,
    build_reviewer_message,
    reviewer_change_summary,
)
from coding_model_autonomous._http import (
    agent_event_fields,
)
from coding_model_server.daemon import common
from coding_model_server.daemon import core
from coding_model_server.daemon import budgeting
from coding_model_server.daemon import build_feedback
from coding_model_server.daemon import planning
from coding_model_server.daemon import policy_gate
from coding_model_server.daemon import reviewer_tests
from coding_model_autonomous.workspace import (
    ArtifactLedger,
)
from coding_model_autonomous import can_fail, ctest_run, languages
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous import diagnostics as _diagnostics
from coding_model_autonomous import context as _context
from coding_model_autonomous import _http
from coding_model_autonomous.outcome import (
    Failure, FailureClass, classify_model_output,
    classify_test_run,
)

logger = logging.getLogger("orchestrator")


# Worker roles in pipeline order. Used to reset downstream tasks when an earlier
# role is retried — e.g. an implementer retry must also re-run the reviewer,
# else the reviewer judges code that has since been replaced.
_ROLE_ORDER = {"architect": 0, "implementer": 1, "reviewer": 2}










def _test_split_suffix(build_output: str) -> str:
    """" — N new + M existing tests (…)" for a self-target run (DEV-675), so
    the gate says how many of each set the check actually ran; "" otherwise."""
    split = checkout.parse_results(build_output or "")
    if split is None:
        return ""
    return (f" — {split.new_total} new + {split.existing_total} existing "
            f"test(s) (the whole repository suite)")


# DEV-700: an explicit new-test count in the spec's acceptance criteria.
# "at least 5 new tests covering criteria 1-5" is the shape run 39 used.
_REQUIRED_TESTS_RE = re.compile(
    r"\b(?:at\s+least\s+|minimum\s+of\s+|>=\s*)?(\d{1,3})\s+new\s+tests?\b",
    re.IGNORECASE)


def required_new_test_count(spec_md: str) -> int | None:
    """The new-test count the spec demands, or None when it names none."""
    counts = [int(m) for m in _REQUIRED_TESTS_RE.findall(spec_md or "")]
    return max(counts) if counts else None


def attempt_test_delta(spec_dir: Path, produced: list[tuple[str, str]],
                           framework: str) -> dict[str, int] | None:
    """Per-file change in test declarations against base_ref, or None.

    None means "could not tell" — no context.json, so no base_ref snapshot to
    compare against. DEV-630's rule: that is not the same as "nothing was
    added", and the caller must not report a zero it did not measure.
    """
    ctx = _context.SpecContext.load(spec_dir)
    if ctx is None:
        return None
    before = {**ctx.protected, **ctx.editable}
    after = dict(before)
    after.update({path: content for path, content in produced})
    return test_runner.declaration_delta(before, after, framework)


def _test_delta_line(spec_dir: Path, produced: list[tuple[str, str]],
                     framework: str | None, spec_md: str) -> str:
    """One line on the gate saying how many tests the attempt actually added.

    DEV-700: run 39's implementer produced all three planned files, correctly
    implemented the feature, and wrote ZERO new tests — 26 test functions
    before, 26 after. The gate said "compiled and the suite passed", which was
    true of the 26 pre-existing tests and told a reviewer nothing about the
    slice. DEV-645's planned-output check is satisfied (every declared file
    exists); the missing deliverable is INSIDE a file that does exist.
    """
    if not framework:
        return ""
    pack = languages.pack_for_framework(framework)
    if pack is None or not pack.counts_tests:
        return ""                      # cannot count; never report an unmeasured zero
    delta = attempt_test_delta(spec_dir, produced, framework)
    if delta is None:
        return ""                      # could not tell; say nothing
    added = sum(v for v in delta.values() if v > 0)
    removed = -sum(v for v in delta.values() if v < 0)
    required = required_new_test_count(spec_md)

    if added == 0:
        line = ("\n⚠ **Tests added: 0.** No test function was added anywhere "
                "in this attempt. A green suite here is the pre-existing tests "
                "passing — nothing verified the behaviour this spec asks for")
        if required:
            line += f", and the spec requires at least {required}"
        return line + " (DEV-700).\n"

    line = f"\nTests added: **{added}**"
    if removed:
        line += f" (and {removed} removed)"
    if required and added < required:
        line += (f" — the spec requires at least {required}, so this attempt "
                 f"is {required - added} short (DEV-700)")
        return "⚠ " + line + ".\n"
    return line + ".\n"


def _unresolved_for(view: "_context.RoleContext") -> list[str]:
    """DEV-698: what the architect's own files call and nothing served defines.

    Uses the role's whole served set — editable plus read-only references — so
    a symbol defined in a protected file resolves correctly and is not
    reported. Logged when non-empty: the operator wants to know their spec's
    modification set was short before a model does.
    """
    editable = dict(view.existing_files)
    served = {**dict(view.reference_files), **editable}
    names = _context.unresolved_symbols(editable, served)
    if names:
        # States what was observed, not a cause (DEV-698): a name can also come
        # from a framework this scan does not know. If one of them is a
        # repository symbol, THAT is when the modification set is short a file.
        logger.warning(
            "context: %d symbol(s) the editable files call are declared nowhere "
            "in the served set — %s. Any that are repository symbols mean the "
            "spec's modification set is short their file (DEV-698)",
            len(names), ", ".join(names[:10]))
    return names


def _build_check_line(build_passed: bool | None, build_output: str = "",
                      framework: str = "") -> str:
    """One-line build status for the code_review gate prompt (DEV-429).

    Tells the reviewer what the compiler already established, so a gate is
    never mistaken for "nobody has run this yet".

    DEV-477: a failed check is *not* evidence of a successful compile. It means
    only that the run did not pass and _diagnostics.detect_build_failure recognised no
    diagnostic — which is equally true of a runner dispatch error, a worktree
    that failed to materialise, a timeout, or a sandbox refusal. None of those
    built anything. Claiming "compiled" there is worse than saying nothing: it
    tells the reviewer not to look for build errors. On spec_8dac1142 that put
    five Swift errors in front of a human under an assurance they could not be
    there. So the "tests failed on behaviour" wording is only used when the
    output actually parses as a test run; otherwise say it is unverified.
    """
    if build_passed is None:
        return "Build check: not run (no test framework in the plan).\n"
    if build_passed:
        return ("Build check: **compiled and the suite passed"
                f"{_test_split_suffix(build_output)}.**\n")
    if _diagnostics.observed_a_test_run(build_output, framework):
        return ("Build check: **compiled**, but the suite has failing tests — "
                "the failures are behaviour, not a build error"
                f"{_test_split_suffix(build_output)}.\n")
    # DEV-538: a gate reached this way has already been requeued to the cap, so
    # say what is actually wrong. Naming it a code review invites someone to
    # review the code, when the code is not the thing that failed and no
    # reading of it can settle the question.
    if test_runner.is_runner_unreachable(build_output):
        return ("Build check: **could not run — the Mac runner was "
                "unreachable.** This is an infrastructure fault, not a verdict "
                "on the code, and it was retried to the requeue cap before "
                "reaching you. Nothing here has been compiled. Bring the "
                "runner back and reject this gate to retry; do not approve it "
                "on a reading of the diff.\n")
    # DEV-548: "no summary" is not automatically "we learned nothing". A build
    # that completed and then took a signal tells us a great deal — the code
    # compiles and traps at runtime — and calling that inconclusive would send
    # a reviewer looking for a build problem that does not exist.
    crash = _diagnostics.detect_test_process_crash(build_output)
    if crash:
        return (f"Build check: **compiled, then crashed** — {crash}. The build "
                f"succeeded, so this is a runtime defect, not a build error. "
                f"No test reported a result, so the suite proves nothing "
                f"either way: under a parallel runner a single trap "
                f"(out-of-range index, force-unwrapped nil, failed "
                f"precondition) takes every test down with it.\n")
    return ("Build check: **inconclusive** — the runner returned neither a test "
            "summary nor a recognised compiler diagnostic, so nothing here "
            "confirms the code builds. Treat the build as unverified.\n")


def _extract_actionable_test_output(output: str, framework: str, max_chars: int = 8000) -> str:
    """Trim test output to the actionable parts for implementer retry feedback.

    Verbose pytest output is mostly noise (collection, plugin versions, progress
    markers) and the actionable bits (assertion tracebacks + the short summary)
    are at the bottom. The previous 3000-char truncation often cut OFF the
    failures and left the implementer with only the preamble — leading to
    repeated retries that converged on the same wrong implementation. Drop the
    preamble; keep the failures and the final summary.

    For unrecognized frameworks, fall back to a tail-biased truncation.
    """
    if not output:
        return output
    if stuck := _diagnostics.detect_hung_test(output):
        return build_feedback._hung_test_feedback(stuck)
    fw = framework.lower()
    if fw in ("pytest", "python"):
        # Pytest's failure section starts with `=========== FAILURES ===========`.
        # Anything before that is collection/progress noise.
        marker = output.find("FAILURES")
        if marker != -1:
            # Step back to the start of the line to keep the banner intact.
            line_start = output.rfind("\n", 0, marker) + 1
            extracted = output[line_start:]
            if len(extracted) <= max_chars:
                return extracted
            # Keep the head (first failures) + the tail (summary) — the middle
            # is just more failures of the same kind in most cases.
            head = extracted[: max_chars - 1200]
            tail = extracted[-1200:]
            return head + "\n\n[... output truncated ...]\n\n" + tail
    elif fw in ("jest", "vitest"):
        # Both label a failing suite with a line starting `FAIL <path>`, and
        # both put the per-assertion diagnostics after it. The preamble before
        # the first FAIL is transform/config chatter the implementer cannot act
        # on, and on a large suite it is big enough to push the real failures
        # past a tail-only truncation (DEV-104) — the same trap the pytest
        # branch above exists to avoid.
        marker = output.find("\nFAIL ")
        if marker != -1:
            extracted = output[marker + 1:]
            if len(extracted) <= max_chars:
                return extracted
            head = extracted[: max_chars - 1200]
            tail = extracted[-1200:]
            return head + "\n\n[... output truncated ...]\n\n" + tail
    elif fw in ("swift_test", "xcodebuild_test"):
        # DEV-792: the failing expectations and the verdict lines, in order,
        # ahead of anything else — a near-miss repair needs the named test and
        # its line, not 8,000 chars of passed-case noise.
        clean = _diagnostics.ANSI_SGR_RE.sub("", output)
        # DEV-1239: the Mac runner ends a red Xcode run with the reason of each
        # failed test. That block says all there is to say, and whole.
        reasons = clean.rfind("\n[failed tests] ")
        if reasons != -1:
            return clean[reasons + 1:].strip()[:max_chars]
        lines = clean.splitlines()
        failures = [ln for ln in lines
                    if ("recorded an issue" in ln or "Expectation failed" in ln
                        or "' failed on " in ln or ": error: " in ln
                        or ": note: " in ln or "XCTAssert" in ln)]
        verdicts = [ln for ln in lines
                    if ("Test run with" in ln or "TEST FAILED" in ln
                        or "TEST SUCCEEDED" in ln or "Executed " in ln)]
        keep = failures + verdicts
        if keep:
            extracted = "\n".join(keep)
            if len(extracted) <= max_chars:
                return extracted
            return extracted[:max_chars]
    elif fw == "ctest":
        # The run ends with what stopped the build, or with each failed test
        # and what it printed (ctest_run.explain): all there is to say, and
        # short. Above it is the build's progress.
        said = ctest_run.explain(output)
        if said:
            return said[:max_chars]
    elif fw == "node_test":
        # node:test emits TAP: failures are `not ok N - name` lines followed by
        # a YAML diagnostic block; passes (`ok N`) before them are just noise
        # for retry feedback. Anchor on the first failure, keep the summary tail.
        marker = output.find("\nnot ok ")
        if marker != -1:
            extracted = output[marker + 1:]
            if len(extracted) <= max_chars:
                return extracted
            head = extracted[: max_chars - 1200]
            tail = extracted[-1200:]
            return head + "\n\n[... output truncated ...]\n\n" + tail
    # Default: tail-biased — the summary is at the end and matters most.
    if len(output) <= max_chars:
        return output
    return "[... output truncated ...]\n\n" + output[-max_chars:]


def _workspace_has_test_files(
    code_files: "list[tuple[str, str]]",
    reviewer_test_files: "list[tuple[str, str]]",
) -> bool:
    """Whether any test file exists to run — from EITHER role (DEV-513).

    The invariant this protects is "never report PASS on a suite that does not
    exist". The original form asked whether the *reviewer* emitted tests, which
    is a different question: when the implementer has already written them and
    the reviewer correctly judges coverage complete, that reads a correct
    judgement as an unrun suite. It fired twice in production and discarded a
    verified-green run both times — the second time on a reviewer that declined
    to add tests by explicit reference to the spec's own artifact-hygiene
    criterion.

    `_run_reviewer_tests` runs whatever is in the spec dir, and the
    implementer's tests are in the spec dir, so the reviewer adding nothing is
    no obstacle to running them.
    """
    if reviewer_test_files:
        return True
    return any(TEST_PATH_RE.search(path) for path, _ in code_files)


def _collect_reviewer_code_files(db: Database, spec_id: str,
                                 spec_dir) -> list[tuple[str, str]]:
    """The reviewer's section of the context stage (DEV-632): the code
    artifacts on disk, latest row per path."""
    return _context.prior_artifacts(db, spec_id, spec_dir)


_HARNESS_ERROR_RE = re.compile(
    r"is not a function|is not defined|Cannot find module"
    r"|ERR_MODULE_NOT_FOUND|ModuleNotFoundError|ImportError while importing"
    r"|error(?:s)? during collection")


def _detect_harness_defect(test_output: str, framework: str) -> "str | None":
    """A zero-pass run whose every failure is a harness-class error.

    spec_96d7e07f's reviewer tests did `import { assert } from 'node:test'`
    (no such export), so all 19 tests died on TypeError before exercising a
    line of implementation — and the retry loop burned implementer attempts
    on it. Such a run proves nothing about the code under test, so it must
    not be treated as a logic failure.

    Deliberately conservative: only fires when NOTHING passed and every
    captured error matches the harness pattern (bad import, missing module,
    undefined function). Genuine assertion failures never match. Returns a
    one-line reason, or None.
    """
    if framework in ("node_test", "jest", "vitest"):
        # A test FILE that fails to PARSE proves nothing about the code under
        # test, even when sibling files passed — so it fires regardless of the
        # all-failures rule below (DEV-563: run 13's reviewer wrote `await` in
        # a sync context and the final implementer attempt was charged for
        # it). Node attributes a parse failure to the TEST file's own path; an
        # implementation syntax error surfaces at the imported module's path
        # instead, so this cannot misroute a genuine core.js defect.
        parse_fail = re.search(
            r"^# file://\S*?/([^/\s]+\.test\.[cm]?js):\d+\n(?:#[^\n]*\n)*?"
            r"# (SyntaxError: [^\n]+)", test_output, re.MULTILINE)
        if parse_fail:
            return (f"test file {parse_fail.group(1)} failed to parse "
                    f"({parse_fail.group(2)}) — it exercised no "
                    f"implementation at all")
        summary = re.search(r"^# pass (\d+)$", test_output, re.MULTILINE)
        fails = re.search(r"^# fail (\d+)$", test_output, re.MULTILINE)
        if not summary or not fails:
            return None
        if int(summary.group(1)) != 0 or int(fails.group(1)) == 0:
            return None
        errors = re.findall(r"error: '([^']+)'", test_output)
        # Suite-level wrappers report their children's count, not a defect.
        errors = [e for e in errors if "subtests failed" not in e]
        if not errors or not all(_HARNESS_ERROR_RE.search(e) for e in errors):
            return None
        distinct = sorted(set(errors))[:3]
        return ("every test failed with a harness-class error, none of the "
                "implementation was exercised: " + "; ".join(distinct))
    if framework in ("pytest", "python"):
        if re.search(r"\b[1-9]\d* passed", test_output):
            return None
        collect = re.search(
            r"(ModuleNotFoundError|ImportError while importing|"
            r"error(?:s)? during collection)", test_output)
        if collect:
            return f"test collection failed before any test ran: {collect.group(1)}"
    return None


def _run_tests_with_guard(spec_id, spec_dir, framework, test_strategy, *,
                          output_label, fail_log):
    """Run the suite and apply the Layer-1 anti-hallucination structural guard.

    A runner that exits 0 with no parseable summary line short-circuited
    (sandbox error, no tests collected, output truncation); trusting the
    subprocess returncode alone let a hallucinated PASS propagate while the
    tests never executed (the bwrap/AppArmor case). An output that doesn't match
    the framework's summary shape is forced to FAIL.

    Returns (passed, output). No DB/artifact side effects — callers persist with
    phase-specific payloads. ``output_label`` / ``fail_log`` keep the persisted
    text and log line identical to each call site's original wording.
    """
    # Pass through framework-specific options from the planner's test_strategy
    # (repo, scheme, destination, etc. for Swift/Xcode via the mac-runner).
    framework_opts = {
        k: v for k, v in test_strategy.items()
        if k not in ("framework", "required")
    }
    passed, output = test_runner.run_tests(spec_dir, framework=framework, **framework_opts)
    if passed:
        ok, reason = _diagnostics.validate_test_output_structure(output, framework)
        if not ok:
            logger.warning(fail_log, spec_id, reason)
            passed = False
            output = (
                f"[orchestrator guard] {reason}\n\n"
                f"{output_label}\n{output}"
            )
    return passed, output


def _arbitrate_reviewer_only_failures(spec, spec_dir, framework,
                                      test_strategy, result, full_output):
    """The design-derived suite is canonical (DEV-563, Keith's call).

    The reviewer COMPOSES tests from its own reading of the design, and a
    failure in them is a contract disagreement with the design, not proof the
    implementation is wrong — run 13's reviewer failed a workspace whose own
    suite was 16/16 green and the rotation destroyed a verified
    implementation over it. So when the aggregate run fails, re-run with the
    reviewer's files set aside: if the suite the implementer shipped passes in
    isolation, report the reviewer-only failures as ADVISORY on the gate and
    treat the run as green for routing. Every downstream path then ends at a
    human gate (release approval on a PASS verdict, DEV-560 adjudication on a
    FAIL verdict) instead of a silent retry.

    Degrades to today's behavior whenever the base suite is not cleanly
    separable: no reviewer files on disk, no implementer test files left once
    they are set aside (reviewer-only suites stay canonical), or a base run
    that also fails.

    Returns (tests_passed, test_output).
    """
    reviewer_files = []
    for rel_path, _ in result.test_files:
        normalized = rel_path
        if "/" not in rel_path and re.match(r"^test_.*\.py$", rel_path):
            normalized = f"tests/{rel_path}"
        p = spec_dir / normalized
        if p.exists():
            reviewer_files.append((p, normalized))
    if not reviewer_files:
        return False, full_output

    reviewer_paths = {p for p, _ in reviewer_files}
    base_suite_exists = any(
        f.is_file() and f not in reviewer_paths
        and TEST_PATH_RE.search(str(f.relative_to(spec_dir)))
        for f in spec_dir.rglob("*")
    )
    if not base_suite_exists:
        return False, full_output

    import tempfile
    with tempfile.TemporaryDirectory(prefix="dev563-") as holding:
        held = []
        try:
            for p, rel in reviewer_files:
                target = Path(holding) / rel.replace("/", "__")
                shutil.move(str(p), str(target))
                held.append((p, target))
            base_passed, base_output = _run_tests_with_guard(
                spec.id, spec_dir, framework, test_strategy,
                output_label="Design-suite (base) output:",
                fail_log="spec %s: base-suite structural guard: %s",
            )
        finally:
            for p, target in held:
                if target.exists():
                    p.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(target), str(p))

    if not base_passed:
        return False, full_output

    names = ", ".join(rel for _, rel in reviewer_files)
    logger.warning(
        "spec %s: aggregate suite failed but the implementer's own suite "
        "passes without the reviewer-composed files (%s) — reviewer-only "
        "failures are ADVISORY, not grounds for rotation (DEV-563)",
        spec.id, names)
    annotated = (
        "[DEV-563 arbitration] The implementer's design-derived suite PASSED "
        "in isolation; every failure below comes only from reviewer-composed "
        f"test files ({names}) and is ADVISORY — a contract disagreement "
        "with the design, not an implementation failure. Judge the findings "
        "on their merits.\n\n"
        f"{base_output}\n\n"
        "Full-suite output (reviewer files included):\n"
        f"{full_output}"
    )
    return True, annotated


def _run_reviewer_tests(db: Database, spec: Spec, task, spec_dir,
                        framework, test_strategy):
    """Run the reviewer's tests, apply the structural guard, and persist.

    Returns (tests_passed, test_output); writes test_output.txt and a TEST_RAN
    event as side effects.
    """
    tests_passed, test_output = _run_tests_with_guard(
        spec.id, spec_dir, framework, test_strategy,
        output_label="Original test runner output:",
        fail_log=("spec %s: test_output failed structural validation (%s); "
                  "forcing tests_passed=False to block hallucinated PASS"),
    )
    ledger = ArtifactLedger.open(db, spec, spec_dir)
    ledger.note("test_output.txt", test_output)
    payload = {"passed": tests_passed, "output_chars": len(test_output)}
    # DEV-1225: which commit the checkout on this host was made from.
    payload.update(checkout.parse_header(test_output) or {})
    # DEV-1084: which commit the Mac runner built.
    if (runner_ref := test_runner.parse_runner_ref(test_output)) is not None:
        payload.update(runner_ref.payload())
    db.record_event(EventKind.TEST_RAN, spec_id=spec.id, task_id=task.id,
                    payload=payload)
    device_destination = test_strategy.get("device_destination")
    if tests_passed and device_destination:
        tests_passed, test_output = _run_device_leg(
            db, spec, task, spec_dir, framework, test_strategy,
            str(device_destination), test_output)
        ledger.note("test_output.txt", test_output)
    return tests_passed, test_output


# Heads a reviewer test output whose red came from the device leg (DEV-850).
_DEVICE_LEG_FAILED = "Device leg ({destination}) failed — Metal API validation on:"


def _is_device_leg_failure(test_output: str) -> bool:
    return test_output.startswith("Device leg (")


def _run_device_leg(db: Database, spec: Spec, task, spec_dir, framework,
                    test_strategy: dict, destination: str,
                    macos_output: str) -> "tuple[bool, str]":
    """Re-run the passing suite on the attached device (DEV-850).

    The runner executes this unsandboxed, which is acceptable only for code a
    human approved at the code-review gate. The reviewer's own files are
    written after that gate, so they are not sent: the device runs what was
    approved, and the reviewer's tests run only on the sandboxed macOS leg.
    Metal API validation is on for the run, so misuse the macOS leg tolerates
    (the simulator and the Mac's driver are lenient) fails here.

    A leg that did not run (refused, device locked, runner too old) leaves the
    macOS verdict standing and charges nobody; the human at the release gate
    sees a note saying so. A leg that ran and failed is a test failure like
    any other.
    """
    device_strategy = {k: v for k, v in test_strategy.items()
                       if k != "device_destination"}
    ledger = ArtifactLedger.open(db, spec, spec_dir)
    unapproved = sorted(
        p for p in ledger.landed_paths(roles=("reviewer",))
        if (e := ledger.producer(p)) is not None and e.role == "reviewer")
    device_strategy.update(destination=destination, on_device=True,
                           unapproved_paths=unapproved)
    passed, output = _run_tests_with_guard(
        spec.id, spec_dir, framework, device_strategy,
        output_label="Device leg test runner output:",
        fail_log=("spec %s: device-leg output failed structural validation "
                  "(%s); forcing it to FAIL"),
    )
    if test_runner.is_device_unavailable(output):
        reason = output[len(test_runner.DEVICE_UNAVAILABLE_MARKER):]
        reason = (reason.splitlines() or [""])[0].strip()
        logger.warning("spec %s: device leg (%s) did not run: %s — the macOS "
                       "verdict stands", spec.id, destination, reason)
        common._anomaly(db, spec, task, "reviewer", anomaly="device_leg_unavailable",
                 reason=reason, destination=destination)
        return True, (f"{macos_output}\n\n[device leg] {destination} did NOT "
                      f"run: {reason}. Only the macOS result above was tested.")

    ArtifactLedger.open(db, spec, spec_dir).note("device_test_output.txt", output)
    db.record_event(EventKind.TEST_RAN, spec_id=spec.id, task_id=task.id,
                    payload={"phase": "device", "passed": passed,
                             "destination": destination,
                             "output_chars": len(output)})
    if not passed:
        logger.warning("spec %s: device leg (%s) failed after a macOS pass",
                       spec.id, destination)
        return False, (_DEVICE_LEG_FAILED.format(destination=destination)
                       + "\n\n" + output)
    return True, (f"{macos_output}\n\n[device leg] {destination} PASSED with "
                  f"Metal API validation on.")


def _reviewer_run_had_no_verdict(db: Database, spec: Spec, task,
                                 test_output: str) -> bool:
    """Dispose a red reviewer run that never ran the code; True if it did.

    DEV-816: DEV-705's classifier guarded only the implementer's build check.
    Run 60's reviewer dispatch died at VM setup ("[vm] worktree sync failed:
    ... Permission denied") and the red run was charged to the implementer as
    TESTS_FAILED — a byte-perfect retry 0 discarded, two attempts spent. An
    unreachable runner took the same road. Both are no-verdicts here: the
    reviewer task is requeued uncharged and dispose parks it past the cap.
    """
    failure = classify_test_run(
        test_output, role="reviewer", passed=False, build_reason=None,
        unreachable=test_runner.is_runner_unreachable(test_output),
        phase="review")
    if failure is None or failure.outcome is not _outcome.Outcome.NO_VERDICT:
        return False
    logger.warning("spec %s: reviewer test run produced no verdict (%s: %s) — "
                   "requeued, nobody charged (DEV-816)", spec.id,
                   failure.cls.value, failure.detail)
    core._dispose(db, spec, task, failure)
    return True


_WRITING_ROLES = ("implementer", "synthesizer", "synthesis_repair")


def _reviewer_agent(db: Database, spec_id: str) -> str:
    """Who reviews this attempt: the reviewer, or the second one when the
    model behind the reviewer wrote the attempt itself (DEV-1208).

    Compared by model file, not by name: `glimmer_implementer` and
    `glimmer_reviewer` are one model under two prompts. An attempt whose
    author is not on record goes to the reviewer."""
    reviewer = settings.role_to_agent("reviewer")
    author = None
    for event in db.list_events_by_kind(spec_id=spec_id, kind=EventKind.AGENT_RAN, limit=200):
        payload = event.payload or {}          # newest first
        if payload.get("role") in _WRITING_ROLES and payload.get("agent"):
            author = str(payload["agent"])
            break
    if author is None or budgeting._model_path(author) != budgeting._model_path(reviewer):
        return reviewer
    logger.info("spec %s: %s wrote this attempt, the model behind %s; %s reviews it",
                spec_id, author, reviewer, settings.SECOND_REVIEWER_AGENT)
    return settings.SECOND_REVIEWER_AGENT


def _run_reviewer(db: Database, spec: Spec, task, spec_dir) -> None:
    spec_md = (spec_dir / spec.source_md_path).read_text()
    design_path = spec_dir / "design.md"
    design_md = design_path.read_text() if design_path.exists() else ""

    code_files = _collect_reviewer_code_files(db, spec.id, spec_dir)

    # Detect test framework from the plan. A plan that is not a mapping, or a
    # test_strategy that came back as a scalar, used to raise here and fail the
    # reviewer task outright; degrade to the pytest default instead.
    test_strategy = core._load_plan(spec).get("test_strategy")
    if not isinstance(test_strategy, dict):
        test_strategy = {}
    framework = test_strategy.get("framework", "pytest")
    tests_required = test_strategy.get("required", True)

    # Computed once from every file of the attempt, so it is part of the
    # prompt's fixed cost and still covers a file the budget does not show.
    ctx = _context.SpecContext.load(spec_dir)
    ref_state = (ctx.ref_state if ctx else None) or {}
    change_summary = reviewer_change_summary(
        code_files, _context.repository_versions(spec_dir), framework,
        stale_note=(ref_state.get("note") or "the clone was not its remote")
        if ref_state.get("in_sync") is False else "")

    # Of the build check that let this attempt through, the last one written.
    check_output = spec_dir / "build_check_output.txt"
    missed_mistakes = (can_fail.not_noticed(check_output.read_text(errors="replace"))
                       if check_output.is_file() else [])

    def _reviewer_prompt(files, omitted=None):
        return build_reviewer_message(spec_md, design_md, files,
                                      test_framework=framework,
                                      omitted_code=omitted,
                                      change_summary=change_summary,
                                      missed_mistakes=missed_mistakes)

    # DEV-633: the reviewer's implementation section had no budget of any kind,
    # and it is the section that GROWS — artifacts accumulate across retries.
    # No candidates: another reviewer is a different model with its own eval
    # history, so an oversized review prompt sheds the lowest-priority files
    # rather than silently changing which reviewer judged the code.
    reviewer = _reviewer_agent(db, spec.id)
    alloc = budgeting._prompt_budget(
        spec.id, "reviewer",
        fixed_chars=budgeting._message_chars(_reviewer_prompt([])),
        completion_tokens=settings.REVIEWER_MAX_TOKENS,
        agent=reviewer,
        sections=[_context.Section("code", code_files,
                                   settings.PRIOR_ARTIFACTS_MAX_CHARS)])
    messages = _reviewer_prompt(alloc.files("code"), alloc.dropped("code"))
    meta: dict = {}
    raw = _http.call_agent("reviewer", messages, agent=reviewer, meta=meta)
    common._note_truncation(db, spec, task, "reviewer", meta, settings.REVIEWER_MAX_TOKENS)
    result = parse_reviewer_response(raw)

    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                    payload={"role": "reviewer",
                             "result_kind": type(result).__name__,
                             **agent_event_fields(meta)})

    if isinstance(result, ParseError):
        logger.error("spec %s: reviewer response unparseable%s: %s", spec.id,
                     " (truncated)" if meta.get("truncated") else "", result.reason)
        # Persist the raw response so the operator can post-mortem the
        # parse failure. Without this, ~10 minutes of reviewer compute
        # is opaque after the fact.
        try:
            (spec_dir / "reviewer_failed_response.txt").write_text(
                f"# parse error: {result.reason}\n\n{result.raw}"
            )
        except OSError as e:
            logger.warning("spec %s: could not persist failed reviewer "
                           "response: %s", spec.id, e)
        # DEV-629: a truncated or empty review judged nothing — re-run without
        # charging anyone. Real output that does not parse is charged to the
        # reviewer's own small budget of re-runs, then to the implementer as
        # a soft FAIL (the implementation was NOT actually reviewed).
        failure = classify_model_output(
            raw, meta, role="reviewer", parse_reason=result.reason,
            strip_thinking=_strip_thinking)
        assert failure is not None
        # DEV-807: this used to assert "likely truncation" whatever the
        # reason, which is a guess presented as a finding and is simply false
        # for a reviewer that answered in full but skipped a required heading.
        # Name the cause we actually observed.
        cause = ("the response was cut off at the token limit"
                 if meta.get("truncated")
                 else "the response did not follow the output contract")
        failure.feedback = (
            f"The reviewer could not produce a parseable review after "
            f"{task.retry_count + 1} attempt(s): {cause}. {result.reason} "
            f"The implementation was NOT actually reviewed, so nothing here "
            f"says it is wrong — re-examine the code against the acceptance "
            f"criteria, or revise the design if the spec is hard to satisfy.")
        core._dispose(db, spec, task, failure)
        return

    if result.duplicate_paths:
        common._anomaly(db, spec, task, "reviewer", anomaly="duplicate_test_paths",
                 paths=result.duplicate_paths, retry=task.retry_count)

    # Write test files. Defensive normalization: a bare `test_*.py` at
    # spec_dir root gets rewritten to `tests/test_*.py` so reviewer
    # output doesn't clutter the deliverable. Pytest discovers tests
    # recursively from spec_dir so this is purely a hygiene step. The
    # REVIEWER_SYSTEM_PROMPT also asks for `tests/` directly; this is
    # the belt-and-braces against the same training-prior bypass that
    # has been observed dropping explicit prompt rules across today's
    # autonomous runs.
    normalized_tests = []
    for rel_path, content in result.test_files:
        normalized = rel_path
        if "/" not in rel_path and re.match(r"^test_.*\.py$", rel_path):
            normalized = f"tests/{rel_path}"
            logger.info(
                "spec %s: normalizing reviewer test path %r -> %r",
                spec.id, rel_path, normalized,
            )
        normalized_tests.append((normalized, content))
    # DEV-602 / DEV-642: the ledger is what stops a reviewer file at an
    # implementer path from replacing the artifact the build check certified
    # (run 17's 6-line stub over a 419-line suite). result.test_files becomes
    # the FINAL paths so the arbitration and the vacuous-suite check see what
    # is actually on disk.
    result.test_files, review_outcomes = core._write_role_files(
        db, spec, task, spec_dir, normalized_tests, role="reviewer",
        kind=ArtifactKind.TEST_REPORT)

    # Anti-hallucination cite-check: verify each `path:line` reference in
    # the review body against the actual spec dir. Bogus cites are
    # annotated inline; the verdict is left intact (some hallucinations
    # are typos on real bugs, so silent veto is too aggressive). Logs
    # the rate so we can track reviewer reliability over time.
    annotated_md, n_checked, n_unverified = core._verify_review_citations(
        result.review_md, spec_dir
    )
    if n_checked > 0:
        logger.info(
            "spec %s: reviewer cite-check %d/%d unverified (%.0f%%)",
            spec.id, n_unverified, n_checked,
            100.0 * n_unverified / n_checked,
        )
    if n_unverified > 0:
        result.review_md = annotated_md

    # Write review report
    ArtifactLedger.open(db, spec, spec_dir).write(
        "review_report.md", result.review_md, role="reviewer",
        kind=ArtifactKind.REVIEW_REPORT, task_id=task.id,
        retry=task.retry_count)
    ledger_block = ArtifactLedger.outcomes_block(
        review_outcomes, "REVIEWER WRITES REDIRECTED OR REFUSED")

    # Run tests if required.
    #
    # tests_passed starts FALSE (DEV-513). It used to start True and survive
    # untouched whenever the suite was skipped, so a reviewer that returned a
    # well-formed PASS verdict with ZERO <<<FILE:>>> blocks reported
    # "Tests **PASSED**" at the release gate having executed nothing. That made
    # `tests_required` unenforceable: it gated whether the suite RAN, never
    # whether the verdict was allowed to be PASS.
    #
    # The invariant is now: PASS requires positive evidence that tests ran.
    # Absence of evidence is a failure, not a pass. This is the same defect
    # class as DEV-502 (a test file outside its build target compiled as
    # nothing and the suite went green) — a success signal that means nothing.
    tests_passed = False
    test_output = ""
    tests_skipped_reason = ""
    added = reviewer_tests.Added()
    if not tests_required:
        # The plan explicitly waived tests. Trusting the verdict alone is a
        # deliberate operator choice here, not an accident of control flow.
        tests_passed = True
        tests_skipped_reason = "the plan set test_strategy.required = false"
    elif not _workspace_has_test_files(code_files, result.test_files):
        tests_skipped_reason = (
            "no test file exists anywhere in the workspace, so the suite "
            "would be vacuous"
        )
        logger.error(
            "spec %s: tests are required but no test file exists in the "
            "workspace — refusing to report PASS on a vacuous suite (DEV-513)",
            spec.id,
        )
    else:
        written = reviewer_tests.hashes(spec_dir, review_outcomes)
        tests_passed, test_output = _run_reviewer_tests(
            db, spec, task, spec_dir, framework, test_strategy,
        )
        # Before the arbitration below, which passes an attempt whose own tests
        # pass without the reviewer's: one that failed is advice, not a file.
        added = reviewer_tests.judge(spec_dir, written, passed=tests_passed)
        reviewer_tests.record(db, spec, task, added)
        if not tests_passed and _reviewer_run_had_no_verdict(
                db, spec, task, test_output):
            return
        # Not for a device-leg failure: arbitration re-runs the base suite on
        # macOS, which already passed, and would call a device failure
        # reviewer-only advice (DEV-850).
        if (not tests_passed and result.test_files
                and not _is_device_leg_failure(test_output)):
            tests_passed, test_output = _arbitrate_reviewer_only_failures(
                spec, spec_dir, framework, test_strategy, result, test_output,
            )

    # Tests are canonical: a reviewer PASS over a red test run must be
    # unrepresentable (DEV-405 — spec_96d7e07f's attempt-5 failure_report
    # opened "Reviewer verdict: PASS" above failing output). Overridden, not
    # re-asked: the reviewer never sees execution output by design, so
    # re-asking can't change what it knows.
    if not tests_passed and result.verdict == "PASS":
        logger.warning(
            "spec %s: reviewer said PASS but the test run failed — "
            "overriding verdict to FAIL", spec.id)
        result.verdict = "FAIL"
        result.review_md = (
            "**Verdict overridden to FAIL: the reviewer's static review said "
            "PASS, but the test run failed — test results are canonical "
            "(DEV-405).**\n\n" + result.review_md)

    # DEV-638: the implementer's non-exact edit applies, if any, belong on the
    # gate that ships the result as much as on the one that reviewed it.
    tolerant_block = core._tolerant_apply_summary_from_events(db, spec.id)
    if tests_passed and result.verdict == "PASS":
        # Everything looks good — create release_approval gate
        db.block_task_on_gate(
            spec_id=spec.id,
            task_id=task.id,
            gate_type=GateType.RELEASE_APPROVAL,
            prompt_md=(
                f"## Release approval: {spec.title}\n\n"
                f"Spec ID: `{spec.id}`\n\n"
                f"Tests **PASSED**. Reviewer verdict: **PASS**.{tolerant_block}"
                f"{ledger_block}{added.markdown()}\n\n"
                f"### Review Report\n\n{result.review_md}\n\n"
                f"{gate_output.render_for_gate(test_output, log_path=planning._test_log_path(db, spec))}\n\n"
                f"Approve to mark this spec as DONE, or reject to send "
                f"back to the implementer.\n"
            ),
            # DEV-980: what a policy rule may rely on. Anything the prompt
            # above flags for a reader is a caveat, and a caveat keeps the
            # gate with a person. One flag is not: a reviewer that re-emitted
            # a file byte for byte had the write refused and changed nothing,
            # so what was tested is what the implementer wrote. A reviewer
            # version that differs is a caveat, because the reviewer wanted
            # other tests than the ones that ran.
            basis=policy_gate.release_basis(caveats=[
                f"tests were not run: {tests_skipped_reason}" if tests_skipped_reason else "",
                "non-exact edit applies" if tolerant_block else "",
                "" if ArtifactLedger.changed_nothing(review_outcomes)
                else "reviewer writes redirected or refused",
                "device leg did not run" if _device_leg_did_not_run(test_output) else "",
            ]),
        )
        logger.info("spec %s: reviewer done, tests passed, "
                    "release_approval gate created", spec.id)
    else:
        # A FAIL verdict over a suite that was required, ran, and passed is a
        # judgment call, not a test failure — and it can be hallucinated
        # (DEV-560: run 12's reviewer cited a line past the end of the file
        # and the rotation discarded a 20/20-green implementation for it).
        # DEV-405 made red tests override a PASS verdict; this is the other
        # direction: green tests stop a FAIL verdict from silently burning an
        # implementer attempt. The verdict is not overridden — the suite can
        # miss what the reviewer saw — the human on the release gate decides.
        if tests_passed and tests_required and not tests_skipped_reason:
            db.block_task_on_gate(
                spec_id=spec.id,
                task_id=task.id,
                gate_type=GateType.RELEASE_APPROVAL,
                prompt_md=(
                    f"## Release approval (adjudication): {spec.title}\n\n"
                    f"Spec ID: `{spec.id}`\n\n"
                    f"Tests **PASSED**, but the reviewer's static verdict is "
                    f"**FAIL**. The findings below are UNCONFIRMED by the "
                    f"test run (DEV-560) — judge them on their merits before "
                    f"trusting them.{tolerant_block}{ledger_block}{added.markdown()}\n\n"
                    f"### Review Report\n\n{result.review_md}\n\n"
                    f"{gate_output.render_for_gate(test_output, log_path=planning._test_log_path(db, spec))}\n\n"
                    f"Approve to mark this spec as DONE, or reject to send "
                    f"back to the implementer with your notes.\n"
                ),
            )
            logger.warning(
                "spec %s: tests passed but reviewer verdict is FAIL — "
                "opening release_approval for human adjudication instead of "
                "burning an implementer retry (DEV-560)", spec.id)
            return
        # A run where the test harness itself is broken proves nothing about
        # the implementation — route it to a free, pointed harness-fix retry
        # instead of burning a logic attempt (DEV-404).
        harness_reason = _detect_harness_defect(test_output, framework)
        if harness_reason and _harness_retry(
                db, spec, task, spec_dir, harness_reason,
                test_output, framework):
            return
        # Tests failed or reviewer said FAIL — attempt retry. Send the
        # actionable slice of test output (failures + summary) rather than
        # the verbose head, so the implementer's retry sees the real
        # AssertionError lines instead of pytest's collection preamble.
        actionable = _extract_actionable_test_output(test_output, framework)
        # Say WHY when the suite never ran (DEV-513). Without this the report
        # carries an empty output fence, which reads as "the tests ran and
        # printed nothing" — the implementer then hunts a phantom failure
        # instead of the reviewer's missing test files.
        if tests_skipped_reason:
            failure_detail = (
                f"Reviewer verdict: {result.verdict}\n\n"
                f"**No tests were executed** — {tests_skipped_reason}.\n\n"
                f"The plan requires tests, so this cannot be approved on the "
                f"reviewer's verdict alone. Emit the test files the spec's "
                f"acceptance criteria call for, using the framework named in "
                f"the plan.\n\n"
                f"Review:\n{result.review_md}\n"
            )
        else:
            failure_detail = (
                f"Reviewer verdict: {result.verdict}\n\n"
                f"Test output (failures + summary, full output in test_output.txt):\n"
                f"```\n{actionable}\n```\n\n"
                f"Review:\n{result.review_md}\n"
            )
        ArtifactLedger.open(db, spec, spec_dir).note(
            "failure_report.md", failure_detail)
        _attempt_retry(db, spec, task, failure_detail)


# Free (non-budget) harness-fix retries per spec. Capped so a model that
# keeps emitting a broken harness still converges onto the normal retry
# budget instead of looping forever.
_HARNESS_FREE_RETRIES = 2


def _harness_retry(db: Database, spec: Spec, task, spec_dir: Path,
                   reason: str, test_output: str, framework: str) -> bool:
    """Re-run the implementer with a pointed harness-fix instruction WITHOUT
    burning a logic retry (DEV-404). Returns False when the free-retry
    budget for this spec is spent — the caller then falls through to the
    normal (budgeted) retry path.
    """
    # Counted from the guard's own events: a file in spec_dir was deleted by
    # every post-retry wipe, so the cap never bound after one charged retry.
    used = _outcome.count_own_records(
        db, spec.id, EventKind.AGENT_RAN,
        lambda p: p.get("role") == "harness_guard", what="free harness-retry cap")
    if used >= _HARNESS_FREE_RETRIES:
        logger.warning("spec %s: harness defect again but free harness "
                       "retries exhausted (%d) — counting against the "
                       "normal budget", spec.id, used)
        return False

    impl_tasks = db.list_tasks_for_spec_by_role(spec.id, "implementer")
    impl_task = impl_tasks[0] if impl_tasks else None
    if impl_task is None:
        return False

    failure_detail = (
        "TEST HARNESS DEFECT — the test files themselves are broken, so the "
        "implementation was never actually exercised:\n\n"
        f"{reason}\n\n"
        "Fix ONLY the test harness; do not rewrite implementation files. "
        "For node:test suites, assertions come from "
        "`import assert from 'node:assert/strict'` — the `node:test` module "
        "does not export `assert`.\n\n"
        f"Test output (failures + summary):\n"
        f"```\n{_extract_actionable_test_output(test_output, framework)}\n```\n"
    )
    ArtifactLedger.open(db, spec, spec_dir).note(
        "failure_report.md", failure_detail)

    # Same feedback channel a charged implementer retry uses — a rejected
    # CODE_REVIEW gate — minus the budget increment.
    gate = db.create_gate(
        spec_id=spec.id, task_id=impl_task.id,
        gate_type=GateType.CODE_REVIEW,
        prompt_md="## Harness-defect retry (does not count against the budget)",
    )
    db.respond_to_gate(gate.id, "rejected", notes=failure_detail,
                       responded_by=("pipeline", "harness_defect_retry"))
    db.update_task_status(impl_task.id, TaskStatus.PENDING)
    impl_rank = _ROLE_ORDER.get("implementer", 0)
    for t in db.list_tasks_for_spec(spec.id):
        if (t.id != impl_task.id
                and _ROLE_ORDER.get(t.role, 99) > impl_rank
                and t.status not in (TaskStatus.PENDING, TaskStatus.SKIPPED)):
            db.update_task_status(t.id, TaskStatus.PENDING)
    common._anomaly(db, spec, task, "harness_guard", free_retry=used + 1, reason=reason[:300])
    logger.info("spec %s: harness defect — free retry %d/%d issued (%s)",
                spec.id, used + 1, _HARNESS_FREE_RETRIES, reason[:120])
    return True


def _device_leg_did_not_run(test_output: str) -> bool:
    """True when the reviewer's test output carries the device leg's "did
    NOT run" note (`_run_device_leg` writes it when the device was
    unavailable and the macOS verdict was left standing)."""
    return "[device leg]" in (test_output or "") and "did NOT run" in test_output


def _attempt_retry(db: Database, spec: Spec, task, failure_detail: str) -> None:
    """A test-failure / reviewer-FAIL outcome at the reviewer stage: a
    verdict against the implementer's budget (DEV-629)."""
    core._dispose(db, spec, task, _test_failure(failure_detail))


def _test_failure(failure_detail: str) -> Failure:
    first = (failure_detail or "").strip().splitlines()
    return Failure(FailureClass.TESTS_FAILED, "reviewer", "tests",
                   first[0] if first else "tests failed",
                   feedback=failure_detail, charge_role="implementer")
