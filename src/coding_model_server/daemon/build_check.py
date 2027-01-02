"""The pre-gate build check: run the build and tests before a gate, and requeue on a runner outage.

Moved out of orchestrator_daemon.py (DEV-1007).
"""
from __future__ import annotations

import logging
import dataclasses
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any
from coding_model_autonomous import (
    ArtifactKind,
    Database,
    EventKind,
)
from coding_model_autonomous.models import Spec
from coding_model_autonomous import (
    checkout, delivery, languages, settings, test_runner, test_strength,
)
from coding_model_autonomous.normalize import (
    normalize_boilerplate,
    protected_type_collisions,
)
from coding_model_server.daemon import common
from coding_model_server.daemon import core
from coding_model_server.daemon import planning
from coding_model_autonomous.workspace import (
    ArtifactLedger,
    read_bytes_nofollow, symlink_in_path,
)
from coding_model_autonomous import context as _context
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous import diagnostics as _diagnostics
from coding_model_autonomous.outcome import (
    FailureClass, classify_test_run,
)
from coding_model_server.daemon import reviewer_stage

logger = logging.getLogger("orchestrator")


# Kept switchable: this is the first check in the pipeline that can reject an
# attempt whose build *succeeded*, so it needs a way off without a deploy.
BLOCK_ON_BUILD_WARNINGS = os.getenv(
    "AUTONOMOUS_BLOCK_ON_BUILD_WARNINGS", "1").lower() not in ("0", "false", "no")


# How many consecutive requeues to allow before admitting the runner is not
# coming back on its own. Each requeue costs one implementer generation, so
# this is not free: three covers a sleeping Mac or a link re-enumeration
# (DEV-518, which clears in seconds to minutes) without regenerating all night
# against a Mac that is simply switched off.
def _requeue_for_unreachable_runner(db: Database, spec: Spec, task) -> bool:
    """Put the task back in the queue after a transport-only build check.

    Returns True when the caller should return without opening a gate — which
    is always: past the cap ``dispose`` parks behind an infrastructure gate
    itself, which is the gate this path wanted anyway.

    DEV-652: this used to count its own requeues by re-scanning TEST_RAN
    events and cap them against a local _MAX_UNREACHABLE_REQUEUES = 3. That
    is precisely dispose's no-verdict branch — consecutive_no_verdicts and
    Failure.cap — written a second time, and _CAPS already carries
    (RUNNER_OUTAGE, "build_check") = 3 for it. A requeue re-runs the
    implementer and that is a whole generation, so the bound stays; it is
    now the same bound everything else uses, and the requeue finally appears
    in the failure_classified stream instead of only in TEST_RAN.
    """
    core._dispose(db, spec, task, _outcome.Failure(
        _outcome.FailureClass.RUNNER_OUTAGE, task.role, "runner",
        "mac-runner unreachable during the pre-gate build check",
        phase="build_check"))
    return True


def _requeue_implement_for_runner_outage(
    db: Database, spec: Spec, task, detail: str,
    phase: str = "existing_fetch",
) -> None:
    """Park a task whose existing-file fetch hit a dead runner (DEV-620).

    PATIENT by design: _CAPS gives (RUNNER_OUTAGE, "existing_fetch") no cap,
    because nothing has been spent here and this outage class lasts hours (a
    powered-off Mac). The build-check sibling above is capped because it ages
    an already-generated attempt. The stale-phase watchdog keeps a parked
    spec visible.

    DEV-652: collapsed onto dispose. The role on the Failure is what
    distinguishes a design-time fetch from an implement-time one — the two
    callers pass their own task — so the descriptive phase strings this used
    to invent ("design_existing_fetch", "implement_existing_fetch") are gone;
    they missed the _CAPS key and would have been charged the default cap of
    five, turning an uncapped park into a premature gate.

    Note the anti-spam this replaces never worked: it counted only the events
    it had itself written, so ``prior`` went 0 -> 1 and stuck, and the
    "first park and every 20th thereafter" its docstring promised wrote
    exactly one event ever. Every requeue is now recorded. That is the
    behaviour the ticket's acceptance asks for -- every advanced attempt has
    a classified event -- but it does mean a multi-hour outage writes one row
    per re-probe where it used to write one in total; if that volume bites,
    throttle it in one place in dispose rather than here.
    """
    core._dispose(db, spec, task, _outcome.runner_fetch_failure(
        task.role, detail, phase=phase))


def _drop_protected_type_collisions(db: Database, spec: Spec, task, files,
                                    role: str, protected_files):
    """Discard generated files that redeclare a type a protected file owns.

    DEV-552. Prompting is not enough on its own: run 10's repair invented
    `Field.swift` declaring a type the protected `GameState.swift` already
    declared, and every diagnostic in that final build came from that one file.
    Worse, no later attempt could have recovered — the file it collides with is
    one the pipeline is forbidden to edit, so the error is unreachable from
    anything the model is allowed to change.

    Conservative on purpose. A file is dropped only when EVERY top-level type
    it declares collides, which is the pure-duplicate case and loses nothing.
    A file that also declares wanted types is left alone and merely logged:
    the build will fail either way, and deleting real work to avoid a
    diagnostic would be the worse trade.
    """
    if not protected_files:
        return files
    try:
        collisions = protected_type_collisions(files, protected_files)
    except Exception as e:  # never let a lint step break a generation
        logger.warning("spec %s: protected-type check errored (%s) — skipping",
                       spec.id, e)
        return files
    if not collisions:
        return files

    dropped = {path for path, _, total in collisions if total}
    for path, names, total in collisions:
        logger.warning(
            "spec %s: generated %s redeclares protected type(s) %s — %s",
            spec.id, path, ", ".join(names),
            "dropping the file" if total else
            "KEEPING it (it declares other types too); the build will fail")
    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                    payload={"role": role, "model_call": False,
                             "anomaly": "protected_type_collision",
                             "dropped": sorted(dropped),
                             "collisions": [
                                 {"path": p, "types": n, "dropped": t}
                                 for p, n, t in collisions]})
    return [(p, c) for p, c in files if p not in dropped]


def _repository_versions(db: Database, spec: Spec) -> "dict[str, str]":
    return _context.repository_versions(db.spec_dir(spec.id))


def _normalize_generated_files(db: Database, spec: Spec, task, files, role: str,
                               protected_files=None):
    """Apply deterministic boilerplate fixes and record what changed.

    Every path that writes model-generated files must go through this. DEV-540
    was reachable precisely because only the implementer did: the synthesis and
    repair outputs were written raw, and the repair is where run 8 actually
    died — it emitted eight Swift files with no `import Foundation` and nothing
    stood between that and the compiler.

    DEV-552 hangs the protected-type check here for the same reason: this is
    the one choke point every generated file already passes through.
    """
    files = _drop_protected_type_collisions(
        db, spec, task, files, role, protected_files)
    normalized, notes = normalize_boilerplate(
        files, _repository_versions(db, spec))
    if not notes:
        return files
    for note in notes:
        logger.info("spec %s: boilerplate normalized — %s", spec.id, note)
    common._anomaly(db, spec, task, role, normalized=notes)
    return normalized


def _operator_test_strategy(spec: Spec) -> dict:
    """The plan's test_strategy, or {} when it is absent or unreadable.

    The operator's keys in it describe the target in ways no served file
    does (DEV-784: Electric Sheep's app target is default-isolated to the
    main actor), and the language packs read the ones they own.
    """
    try:
        ts = core._load_plan(spec).get("test_strategy")
    except Exception:
        return {}
    if not isinstance(ts, dict):
        return {}
    if DERIVE_ACTOR_ISOLATION and not ts.get("default_actor_isolation"):
        derived = _derived_actor_isolation(ts)
        if derived:
            ts = {**ts, "default_actor_isolation": derived}
    return ts


# DEV-1047: the target's default isolation, read from the project when the
# spec does not declare it. DEV-784's rule ("the TEST target is NOT
# default-isolated: a test that calls an app-target type is `@MainActor func
# test…() async throws`") renders only for a spec whose test_strategy carries
# `default_actor_isolation`, and that key is typed by hand. In the 2026-12-09
# golden-set re-baseline the four Electric Sheep cases without it passed 0 of
# 72 replays, most often on a main-actor isolation error in a test file; the
# cases with it passed 53 of 54 on their first attempts. 35 of the archive's
# 53 Electric Sheep xcodebuild plans lack the key. The project file states the
# fact, so it is read from there: `<scheme>.xcodeproj/project.pbxproj` at the
# spec's base_ref, through `planning._project_fact_file`.
DERIVE_ACTOR_ISOLATION = os.getenv(
    "AUTONOMOUS_DERIVE_ACTOR_ISOLATION", "1").lower() not in ("0", "false", "no")
_ISOLATION_SETTING_RE = re.compile(r'SWIFT_DEFAULT_ACTOR_ISOLATION\s*=\s*"?(\w+)"?\s*;')
# (repo, scheme, base_ref) -> (value or None, monotonic time read). An answer
# is kept for the process's life; a failed read is retried after this long, so
# a runner outage costs one short wait, not one per stage.
_ISOLATION_RETRY_S = 300.0
_derived_isolation: "dict[tuple, tuple]" = {}


def _derived_actor_isolation(ts: dict) -> "str | None":
    """`MainActor` when the spec's Xcode project default-isolates a target to
    the main actor, else None. None too when it cannot be read: the prompt is
    then what it was before, never a guess."""
    if ts.get("framework") != "xcodebuild_test":
        return None
    repo, scheme = ts.get("repo"), ts.get("scheme")
    if not repo or not scheme:
        return None
    key = (str(repo), str(scheme), str(ts.get("base_ref") or "HEAD"))
    cached = _derived_isolation.get(key)
    if cached is not None and (cached[2] or time.monotonic() - cached[1] < _ISOLATION_RETRY_S):
        return cached[0]
    project = planning._project_fact_file(
        key[0], f"{key[1]}.xcodeproj/project.pbxproj", key[2])
    if project is None:
        _derived_isolation[key] = (None, time.monotonic(), False)
        return None
    values = set(_ISOLATION_SETTING_RE.findall(project))
    value = "MainActor" if "MainActor" in values else None
    _derived_isolation[key] = (value, time.monotonic(), True)
    if value:
        logger.info("%s: %s.xcodeproj sets SWIFT_DEFAULT_ACTOR_ISOLATION = MainActor and "
                    "the spec does not declare it; the default-isolation rules apply "
                    "(DEV-1047)", key[0], key[1])
    return value


def _local_precheck(db: Database, spec: Spec, task, files,
                    protected_files, framework: str) -> "tuple[str | None, str]":
    """Statically-decidable build errors, caught before the build dispatch.

    DEV-512. Two of the pipeline's largest Swift error signatures — `invalid
    redeclaration of 'X'` and `'mutating' is not valid on instance methods in
    classes` — need no toolchain to see, and a Mac dispatch costs ~300s. The
    language pack that owns *framework* checks the generated files (plus the
    protected scaffold as read-only collision context) and, on a hit, this
    returns `(reason, report)` shaped exactly like a compiler failure, so the
    caller routes it back to the implementer on the same `build_reason` path a
    real build failure takes, skipping the dispatch entirely. `(None, "")`
    means clean, or that the pack has no prechecks: dispatch as usual.

    Runs AFTER `_drop_protected_type_collisions`, which has already removed the
    pure-duplicate-of-protected files; what remains for the duplicate check is
    generated-vs-generated clashes and the partial protected collisions that
    would otherwise only surface after the build.

    Never raises: a static lint must not be able to stall a spec.
    """
    pack = languages.pack_for_framework(framework)
    if pack is None:
        return None, ""
    try:
        result = pack.run_prechecks(files, protected_files or [],
                                    _operator_test_strategy(spec))
    except Exception as e:  # never let the check itself break a generation
        logger.warning("spec %s: local %s pre-check errored (%s) — "
                       "falling through to the build check", spec.id,
                       pack.name, e)
        return None, ""
    if result is None or not result.failed():
        return None, ""

    for v in result.violations:
        logger.warning("spec %s: local %s pre-check — %s:%d: %s",
                       spec.id, pack.name, v.path, v.line, v.message)
    db.record_event(EventKind.TEST_RAN, spec_id=spec.id, task_id=task.id,
                    payload={"phase": "pre_gate_build_check",
                             "passed": False,
                             "build_failed": True,
                             "local_precheck": True,
                             "precheck_violations": result.event_payload(),
                             "retry": task.retry_count})
    return result.summary(), result.report()


def _hash_artifacts(spec_dir: Path,
                    files: "list[tuple[str, str]]") -> "dict[str, str]":
    """sha256 of each listed artifact on disk, never through a symlink;
    a missing or linked file is left out (DEV-1050)."""
    hashes: dict = {}
    for rel_path, _ in files:
        if symlink_in_path(spec_dir, rel_path) is not None:
            continue
        file_path = spec_dir / rel_path
        try:
            if file_path.is_file():
                hashes[rel_path] = hashlib.sha256(
                    read_bytes_nofollow(file_path)).hexdigest()
        except OSError:
            continue
    return hashes


def _record_tested_manifest(spec_dir: Path, files: "list[tuple[str, str]]",
                            payload: dict,
                            before: "dict[str, str] | None" = None) -> None:
    """Record SHA-256 hashes of the artifacts a passing build check verified.

    DEV-602 split B: run 17 delivered files that were not the files the build
    check had tested, and nothing recorded what WAS tested. On a passing
    pre-gate check this writes `tested_manifest.json` (flat map of
    workspace-relative path → sha256 hex) into the spec workspace as the
    operative copy a delivery verifier reads, and mirrors the same map into
    the pre_gate_build_check event payload under ``artifact_hashes``.

    Hashes are computed from the bytes ON DISK — the manifest must describe
    what the check actually verified, not the strings the implementer
    intended to write. Files listed but absent on disk are skipped. Never
    raises out of the daemon loop; failures are logged loudly.

    Nothing here follows a symlink. The check that just passed ran with the
    workspace writable, so the code under test may have left a link where an
    artifact or the manifest itself was: hashing through one would vouch for
    a file outside the workspace, and writing through one would overwrite it.
    A linked artifact is left out of the record, which delivery then refuses
    as unverified.

    DEV-1050: the check runs with the workspace writable, so hashing only
    afterwards would vouch for whatever a test left behind. *before* is the
    map `_hash_artifacts` took before the dispatch. A file whose bytes now
    differ from it, that existed then and is gone now, or that appeared
    during the run, changed during the check: it is left out of the record,
    named in the payload under ``changed_during_check`` and logged, and
    delivery then refuses it as unverified. Without *before* (synthesis) the
    record is taken after the run, as it was.

    Authored by run 21 (spec_04658e97, synthesis from deep_implementer
    attempts); hand-landed after the run failed on unappliable edits.
    """
    try:
        artifact_hashes: dict = {}
        for rel_path, _ in files:
            link = symlink_in_path(spec_dir, rel_path)
            if link is not None:
                logger.error("spec dir %s: %s is a symbolic link after the "
                             "build check — %s is not recorded as tested",
                             spec_dir, link, rel_path)
                continue
            file_path = spec_dir / rel_path
            if file_path.is_file():
                artifact_hashes[rel_path] = hashlib.sha256(
                    read_bytes_nofollow(file_path)).hexdigest()
        if before is not None:
            changed = sorted(
                rel for rel in dict.fromkeys(r for r, _ in files)
                if (rel in before or rel in artifact_hashes)
                and before.get(rel) != artifact_hashes.get(rel))
            for rel in changed:
                artifact_hashes.pop(rel, None)
            if changed:
                payload["changed_during_check"] = changed
                logger.error("spec dir %s: %d artifact(s) changed while the "
                             "build check ran and are not recorded as "
                             "tested (DEV-1050): %s", spec_dir, len(changed),
                             ", ".join(changed))
        manifest_path = spec_dir / delivery.TESTED_MANIFEST
        if manifest_path.is_symlink():
            manifest_path.unlink()
        fd = os.open(manifest_path,
                     os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                     0o644)
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(artifact_hashes, indent=2))
        payload["artifact_hashes"] = artifact_hashes
    except Exception:
        logger.error("spec dir %s: tested-manifest recording failed",
                     spec_dir, exc_info=True)


# DEV-846: the destinations a spec's code must also COMPILE for. Electric
# Sheep's specs test on macOS, which never compiles `#if os(visionOS)` code, the
# app's primary platform; three times a visionOS-only defect went green there
# (DEV-724, DEV-812, spec_fdde0836's retry 0). The test action is dispatched
# again with this destination and only the compiler is believed: the app cannot
# launch in the VM's visionOS simulator, so a clean compile still ends red.
COMPILE_LEG_FAILED = "Compile leg ({destination}) failed: the code does not build there."
# Evidence that the build finished: the test action only starts testing, or
# tries to launch the app, after a successful build.
_COMPILE_LEG_BUILT_RE = re.compile(
    r"^\*\* (?:TEST )?BUILD SUCCEEDED \*\*|^Testing started|failed to launch"
    r"|^Test Suite .* started", re.MULTILINE)


def _try_to_break(spec: Spec, spec_dir: Path, framework: str, strategy: dict) -> str:
    """What the attempt's own tests notice when its code is broken on purpose
    (DEV-1256), as lines for the run's output."""
    try:
        given = _context.given_files((spec_dir / spec.source_md_path).read_text())
    except OSError:
        given = {}
    return test_runner.try_to_break(
        spec_dir, framework, settings.BREAK_CODE_SECONDS, repo=strategy.get("repo"),
        base_ref=strategy.get("base_ref"), protected_paths=strategy.get("protected_paths"), given=given)


def compile_destinations(strategy: "dict | None") -> "list[str]":
    """The spec's `compile_destination`, a string or a list, as a list."""
    value = (strategy or {}).get("compile_destination")
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value if v]


def _compile_leg(spec: Spec, spec_dir: Path, framework: str, strategy: dict,
                 destination: str) -> "tuple[str | None, str, bool]":
    """Build the attempt for one more destination (DEV-846).

    Returns (build_reason, output, built). A compiler diagnostic is a build
    failure like the main dispatch's, and goes back to the implementer. With no
    diagnostic, `built` says whether the output shows the build finished; when
    it does not (runner unreachable, VM fault, timeout), the leg told us
    nothing and the main dispatch's verdict stands, charging nobody.
    """
    leg = {k: v for k, v in strategy.items()
           if k not in ("compile_destination", "device_destination")}
    leg["destination"] = destination
    passed, output = reviewer_stage._run_tests_with_guard(
        spec.id, spec_dir, framework, leg,
        output_label=f"Compile leg ({destination}) output:",
        fail_log=("spec %s: compile-leg output failed structural validation "
                  "(%s)"))
    reason = _diagnostics.detect_build_failure(output, framework, passed)
    built = passed or bool(_COMPILE_LEG_BUILT_RE.search(output or ""))
    return reason, output, built


@dataclasses.dataclass
class BuildCheck:
    """What the pre-gate build check found (DEV-429). ``requeued`` means the
    check already put the task down because the runner is unreachable
    (DEV-538), and the caller has nothing left to do."""
    reason: "str | None" = None       # a compiler diagnostic, or None
    output: str = ""
    passed: "bool | None" = None      # None: no check ran
    framework: str = ""
    blocking_warnings: list = dataclasses.field(default_factory=list)
    split: Any = None                 # checkout.parse_results' reading
    strategy: Any = None              # the plan's test_strategy
    requeued: bool = False


def _pre_gate_build_check(db: Database, spec: Spec, task, spec_dir: Path,
                          files: list, protected_files, *,
                          after_compile_fix: bool = False) -> BuildCheck:
    # DEV-429: build the code before asking a human to review it. A gate that
    # opens on code which cannot compile spends the expensive resource (the
    # reviewer) on something the free one (the compiler) already decided. The
    # reviewer/test task that would have caught it sits PENDING *behind* this
    # gate, so without this the ordering is inverted.
    #
    # A dispatch that errors out (Mac asleep, key missing, network) must not
    # burn a retry: detect_build_failure only fires on a recognised compiler
    # diagnostic, and everything else falls through to the normal gate.
    build_reason = None
    build_output = ""
    build_passed = None
    build_framework = ""
    build_warnings: list = []
    blocking_warnings: list = []
    test_split = None
    ts_for_build = core._load_plan(spec).get("test_strategy")
    if isinstance(ts_for_build, dict) and ts_for_build.get("framework"):
        fw = build_framework = ts_for_build["framework"]
        # DEV-512: statically-decidable build errors are caught here, before
        # the dispatch. A hit takes the SAME build_reason path a real compiler
        # diagnostic would (its report is compiler-shaped), so the whole
        # routing/retry machinery below is unchanged — we just skip the runner.
        # The framework's language pack decides whether it has checks.
        precheck_failed = False
        build_reason, build_output = _local_precheck(
            db, spec, task, files, protected_files, fw)
        if build_reason is not None:
            build_passed = False
            precheck_failed = True  # its own event is recorded in the helper
        # Only dispatch — and only record the dispatch's own TEST_RAN event —
        # when the local pre-check let the code through.
        if not precheck_failed:
            # DEV-1050: what the check is about to run on, taken before the
            # dispatch, so a file a test rewrites is reported, not recorded.
            hashes_before = _hash_artifacts(spec_dir, files)
            try:
                build_passed, build_output = reviewer_stage._run_tests_with_guard(
                    spec.id, spec_dir, fw, ts_for_build,
                    output_label="Pre-gate build check output:",
                    fail_log=("spec %s: pre-gate build check failed structural "
                              "validation (%s)"),
                )
                report = _diagnostics.read(
                    build_output, fw, passed=build_passed,
                    protected_paths=ts_for_build.get("protected_paths"))
                build_reason = report.build_failure
                # DEV-547: warnings are only consulted when nothing failed to
                # compile. A real diagnostic is strictly better feedback, and
                # stacking the two would bury it.
                build_warnings = list(report.warnings)
                if build_reason is None and BLOCK_ON_BUILD_WARNINGS:
                    blocking_warnings = [w for w in build_warnings if w.blocking]
                # DEV-846: only a main dispatch that built and passed earns
                # the extra compile; a red one already has its feedback.
                if build_passed and build_reason is None:
                    strength = _try_to_break(spec, spec_dir, fw, ts_for_build)
                    if strength:
                        build_output += f"\n\n{strength}"
                        weak = test_strength.failure(strength)
                        if weak is not None:
                            build_passed, build_reason = False, weak[:200]
                if build_passed and build_reason is None:
                    for destination in compile_destinations(ts_for_build):
                        leg_reason, leg_output, built = _compile_leg(
                            spec, spec_dir, fw, ts_for_build, destination)
                        db.record_event(EventKind.TEST_RAN, spec_id=spec.id,
                                        task_id=task.id, payload={
                                            "phase": "compile_leg",
                                            "destination": destination,
                                            "build_failed": leg_reason is not None,
                                            "built": built,
                                            "retry": task.retry_count})
                        if leg_reason is not None:
                            logger.warning(
                                "spec %s: the attempt passed on its test "
                                "destination and does not compile for %s: %s",
                                spec.id, destination, leg_reason)
                            build_passed = False
                            build_reason = f"[{destination}] {leg_reason}"
                            build_output = (
                                COMPILE_LEG_FAILED.format(destination=destination)
                                + "\n\n" + leg_output)
                            break
                        if built:
                            build_output += (f"\n\n[compile leg] {destination}: "
                                             "compiled with no errors.")
                        else:
                            logger.warning(
                                "spec %s: compile leg (%s) gave no verdict — the "
                                "test destination's result stands", spec.id,
                                destination)
                            build_output += (f"\n\n[compile leg] {destination}: "
                                             "did NOT run to a verdict; only the "
                                             "test destination was compiled.")
            except Exception as e:  # never let the check itself stall the spec
                logger.warning("spec %s: pre-gate build check errored (%s) — "
                               "falling through to the review gate", spec.id, e)
                build_reason = None
                blocking_warnings = []

            build_payload = {"phase": "pre_gate_build_check",
                             "passed": build_passed if not build_reason else False,
                             # DEV-536 (via DEV-630): the runner's overwrite
                             # detector was produced and never consumed. It now
                             # heads the output (see test_runner) and is
                             # queryable here, so a silent regression of the
                             # read path is detectable after the fact.
                             "suspected_reconstruction":
                                 test_runner.RECONSTRUCTION_MARKER
                                 in (build_output or "")[:2000],
                             "build_failed": build_reason is not None,
                             # DEV-547/DEV-529: warnings become queryable
                             # rather than living only in the raw log.
                             "warnings": len(build_warnings),
                             "blocking_warnings": [
                                 {"path": w.path, "line": w.line,
                                  "diag_id": w.diag_id,
                                  "message": w.message}
                                 for w in blocking_warnings],
                             # DEV-548: "compiled then crashed" is its own
                             # outcome and DEV-529's taxonomy will want it
                             # separated from a build failure.
                             "test_process_crashed":
                                 _diagnostics.detect_test_process_crash(build_output),
                             "retry": task.retry_count}
            if after_compile_fix:
                # The attempt's second build, on the files its compile-fix
                # turn re-emitted: a query can tell the two apart.
                build_payload["after_compile_fix"] = True
            # DEV-675: which results were the spec's own tests and which
            # were the repository's, so "the suite passed" is a count the
            # gate and the event both carry.
            test_split = checkout.parse_results(build_output)
            if test_split is not None:
                build_payload.update(test_split.payload())
            # DEV-1225: which commit the checkout on this host was made from.
            build_payload.update(checkout.parse_header(build_output) or {})
            # DEV-1084: which commit the Mac runner built.
            runner_ref = test_runner.parse_runner_ref(build_output)
            if runner_ref is not None:
                build_payload.update(runner_ref.payload())
            if (share := test_strength.share(build_output)) is not None:
                build_payload["mistakes_noticed"], build_payload["mistakes_tried"] = share
            # DEV-602 split B: a passing check records exactly what it
            # verified, into the same payload this event carries. A failing
            # check records nothing and leaves any prior manifest untouched.
            if build_passed and not build_reason:
                _record_tested_manifest(spec_dir, files, build_payload,
                                        before=hashes_before)
            db.record_event(EventKind.TEST_RAN, spec_id=spec.id, task_id=task.id,
                            payload=build_payload)

        # DEV-478: keep the runner's own words whatever the outcome. Previously
        # this was written only on the diagnostic path below, so the one case
        # where the reviewer most needs it — the check ran, something failed,
        # and it was not a recognised compiler diagnostic — kept nothing. The
        # reviewer's own test_output.txt is written by _run_reviewer_tests,
        # which sits *behind* this gate and has not run.
        if build_output:
            ArtifactLedger.open(db, spec, spec_dir).note(
                "build_check_output.txt", build_output)
            db.create_artifact(spec_id=spec.id, task_id=task.id,
                               kind=ArtifactKind.TEST_REPORT,
                               path="build_check_output.txt")

        # DEV-477: neither a summary nor a diagnostic means the check told us
        # nothing — an infrastructure fault, not a verdict on the code.
        #
        # DEV-548 carves out the case where it told us plenty: a build that
        # completed and then took a signal. That is a runtime defect with a
        # clean compile behind it, so it is neither inconclusive nor an
        # infrastructure fault, and it must not be requeued as one.
        if (build_passed is False and build_reason is None
                and _diagnostics.detect_test_process_crash(build_output)):
            logger.warning(
                "spec %s: pre-gate build check compiled and then crashed — %s; "
                "this is a runtime defect, not a build failure",
                spec.id, _diagnostics.detect_test_process_crash(build_output))
        elif (build_passed is False and build_reason is None
                and not _diagnostics.detect_hung_test(build_output)
                and not _diagnostics.observed_a_test_run(build_output, fw)):
            logger.warning(
                "spec %s: pre-gate build check is inconclusive — no test "
                "summary and no compiler diagnostic in %d chars of output; "
                "the build is unverified, not confirmed",
                spec.id, len(build_output))
            # DEV-538: and now act on it. Opening a code_review gate here asks
            # the most expensive, slowest resource in the system to adjudicate
            # a question no one has the evidence to answer, and then waits
            # forever — run 8 sat on exactly this for 3930 minutes across three
            # reboots. The runner comes back on its own, so the right move is
            # to put the work down and pick it up again.
            if test_runner.is_runner_unreachable(build_output):
                if _requeue_for_unreachable_runner(db, spec, task):
                    return BuildCheck(requeued=True)
            # DEV-921: the runner can answer while its VM layer never ran the
            # code — a guest that did not come up, a failed sync. That output
            # is a no-verdict here exactly as it is on the build-failure path
            # and the reviewer's (DEV-705, DEV-816): nothing was compiled, so
            # it must not reach a code_review gate.
            vm_failure = classify_test_run(
                build_output, role="implementer", passed=False,
                build_reason=None, unreachable=False)
            if (vm_failure is not None
                    and vm_failure.cls is FailureClass.SANDBOX_PROVISIONING):
                core._dispose(db, spec, task, vm_failure)
                return BuildCheck(requeued=True)
    return BuildCheck(build_reason, build_output, build_passed, build_framework,
                      blocking_warnings, test_split, ts_for_build)
