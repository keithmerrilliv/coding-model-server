"""The implementer stage: choosing the agent, generating, normalising, the build check and the code-review gate.

Moved out of orchestrator_daemon.py (DEV-1007).
"""
from __future__ import annotations

import dataclasses
import logging
import os
from pathlib import Path
import requests
from coding_model_autonomous import (
    Database,
    EventKind,
    GateStatus,
    GateType,
    TaskStatus,
)
from coding_model_autonomous.models import Spec
from coding_model_autonomous import (
    apply_edits, checkout, citations, languages, repository_checks, settings, test_strength,
)
from coding_model_autonomous.retry_policy import (
    _clean_spec_dir_for_retry,
    choose_agent,
    inject_difference,
    plan_attempt,
    previous_plans,
    record_attempt_plan,)
from coding_model_autonomous.parsers import (
    _strip_thinking,
    ManifestEntry,
    ParseError,
)
from coding_model_autonomous.messages import (
    implementer_max_tokens_for,
)
from coding_model_autonomous._http import (
    agent_event_fields,
)
from coding_model_server.daemon import common
from coding_model_server.daemon import core
from coding_model_server.daemon import budgeting
from coding_model_server.daemon import build_feedback
from coding_model_server.daemon import planning
from coding_model_server.daemon import reviewer_stage
from coding_model_server.daemon import code_generation
from coding_model_server.daemon import build_check
from coding_model_autonomous.workspace import (
    ArtifactLedger,
)
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous import diagnostics as _diagnostics
from coding_model_autonomous.context import RunnerOutage
from coding_model_autonomous.outcome import (
    Failure, FailureClass, classify_exception, classify_model_output,
    classify_test_run,
)

logger = logging.getLogger("orchestrator")






def _run_implementer(db: Database, spec: Spec, task, spec_dir) -> None:  # noqa: C901
    # Wipe artifacts from earlier retries so the new implementer starts
    # from a clean slate. No-op on retry-0.
    _clean_spec_dir_for_retry(spec_dir, task.retry_count)

    spec_md = (spec_dir / spec.source_md_path).read_text()
    design_path = spec_dir / "design.md"
    design_md = design_path.read_text() if design_path.exists() else ""

    # Pull operator clarifications from plan.yaml so we can prepend them to
    # the implementer's user message. Belt-and-braces with the planner-side
    # `clarifications:` YAML embedding: even if the planner is sloppy or the
    # implementer skips that section of the plan, the orchestrator-supplied
    # list still lands at the top of the prompt with hard-requirement framing.
    plan_dict = core._load_plan(spec)
    raw_clar = plan_dict.get("clarifications")
    clarifications: list[str] = (
        [str(c) for c in raw_clar if c] if isinstance(raw_clar, list) else []
    )

    # On retry, include rejection notes from the most recent code_review gate.
    rejection_notes = None
    if task.retry_count > 0:
        prev_gates = db.list_gates_for_spec(spec.id, GateType.CODE_REVIEW)
        for g in reversed(prev_gates):
            if g.status == GateStatus.REJECTED and g.reviewer_notes:
                rejection_notes = g.reviewer_notes
                break

    # Pick the implementer (retry_policy.choose_agent has the order and the
    # two later steps that may still move the dispatch).
    choice = choose_agent(
        db, spec.id, task, spec_dir,
        default_agent=settings.role_to_agent("implementer"),
        completion_tokens=implementer_max_tokens_for(design_md),
        window_of=budgeting._agent_ctx_limit)
    chosen_agent, assignment = choice.agent, choice.assignment

    # DEV-631: what will differ from the failed attempt? Recorded before the
    # call, with the rationale; a plan identical to an earlier attempt's on
    # every lever gets the one difference this loop owns — the next agent.
    try:
        plan = plan_attempt(
            db, spec.id, task, role="implementer", agent=chosen_agent,
            feedback=rejection_notes,
            prompt_inputs=(design_md, "\n".join(clarifications)),
            strategy=plan_dict.get("test_strategy"), assignment=assignment)
        prior_plans = previous_plans(db, spec.id, task.id)
        injected = inject_difference(plan, prior_plans)
        if injected is not None:
            logger.warning(
                "spec %s: attempt %d would repeat an earlier attempt on every "
                "lever (agent %r, same prompt, feedback, temperature and "
                "environment) — injecting a difference: agent %r → %r "
                "(DEV-631)", spec.id, task.retry_count, chosen_agent,
                chosen_agent, injected.agent)
            plan, chosen_agent = injected, injected.agent
        planned = record_attempt_plan(db, spec.id, task, plan, prior_plans)
        if planned["identical_to"] is not None or (
                task.retry_count > 0 and not planned["changed"]):
            logger.warning("spec %s: attempt %d — %s (DEV-631)", spec.id,
                           task.retry_count, planned["rationale"])
        else:
            logger.info("spec %s: attempt %d planned — %s", spec.id,
                        task.retry_count, planned["rationale"])
    except Exception as exc:
        # Instrumentation: decides nothing but the injection above, which
        # is then simply not offered. Say so by name (DEV-630).
        logger.warning("spec %s: attempt plan not recorded (%s: %s) — the "
                       "DEV-631 identical-dispatch check is NOT armed for "
                       "attempt %d", spec.id, type(exc).__name__, exc,
                       task.retry_count)
    if chosen_agent and chosen_agent != task.agent:
        if task.retry_count == 0:
            logger.info("spec %s: architect recommendation overrides implementer agent: %r → %r",
                        spec.id, task.agent, chosen_agent)
        else:
            logger.info("spec %s: rotation pick (retry=%d): %r → %r",
                        spec.id, task.retry_count, task.agent, chosen_agent)
        db.update_task_agent(task.id, chosen_agent)

    # Generate the implementation — either as one call (small designs) or
    # file-by-file via a manifest (large designs). Both return an
    # ImplementerResult (list of files) or a ParseError handled identically below.
    # One attempt spans 1 call (single-call mode) or 1 + N (manifest mode);
    # the tally sums them so this event answers "what did this attempt cost"
    # with a single number per axis (DEV-528).
    tally: dict = {}
    try:
        result = code_generation._generate_implementation(
            db, spec, task, spec_dir, spec_md, design_md,
            chosen_agent, clarifications, rejection_notes, tally=tally,
        )
    except RunnerOutage as e:
        # DEV-620: fetch failed transport-level before any model call —
        # park at zero cost instead of implementing blind.
        build_check._requeue_implement_for_runner_outage(db, spec, task, str(e))
        return
    except requests.HTTPError as e:
        # DEV-624 / DEV-629: the server refusing the request is transport
        # shaping, never a verdict on code that was never generated. A 413
        # rotates to a larger window; a 5xx re-dispatches. No charge.
        core._dispose(db, spec, task, classify_exception(e, role="implementer"))
        return

    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                    payload={"role": "implementer",
                             "result_kind": type(result).__name__,
                             "retry": task.retry_count,
                             # The tally reports the agent the calls actually
                             # went to; fall back to the rotation pick when no
                             # call reported one (every call raised).
                             "agent": chosen_agent or task.agent,
                             **agent_event_fields(tally),
                             # DEV-638: per-tier counts + the non-exact applies.
                             **_edit_apply_event_fields(result)})

    # DEV-637: keep the raw response and its apply outcome for EVERY attempt,
    # before any routing decision below can discard it. Name the agent the
    # call actually went to (run 23's header said fast_implementer after the
    # DEV-624 fit check had escalated the dispatch to deep_implementer).
    _persist_implementer_response(
        spec_dir, task,
        agent_event_fields(tally).get("agent") or chosen_agent or task.agent,
        result, tally)

    # One follow-up round per attempt, shared by the two paths that can ask
    # for one, so an attempt's cost stays bounded.
    followed_up = False

    if isinstance(result, ParseError):
        logger.error("spec %s: implementer response unparseable: %s",
                     spec.id, result.reason)
        # DEV-629 / DEV-623 / DEV-507: a truncated or empty completion was
        # never an answer — requeue on a different agent without charging.
        # Real output that does not parse is a verdict against the budget,
        # and at exhaustion it reaches synthesis like every other verdict.
        failure = classify_model_output(
            result.raw, tally, role="implementer", parse_reason=result.reason,
            strip_thinking=_strip_thinking)
        assert failure is not None
        failure.feedback = (
            f"Previous implementer response was unparseable: {result.reason}. "
            f"Re-emit ALL files. Each one must be wrapped in a complete "
            f"<<<FILE: path>>> ... <<<END_FILE>>> block — exactly three "
            f"angle brackets on every opening and closing marker. Do not "
            f"use markdown code fences, headings, or any other format for "
            f"file contents; the daemon parses ONLY the marker-delimited "
            f"blocks."
        )
        core._dispose(db, spec, task, failure)
        return

    # Surface duplicate-path collisions as a diagnostic event so the
    # dashboard timeline (and any "why does this file have unexpected
    # content" investigation) can see that the model emitted the same
    # path twice. The parser already deduped via last-write-wins.
    if result.duplicate_paths:
        common._anomaly(db, spec, task, "implementer", anomaly="duplicate_file_paths",
                 paths=result.duplicate_paths, retry=task.retry_count)
    # DEV-946: the same for marker lines the parser could not pair up, so a
    # file that comes out short or missing can be traced to the marker.
    if result.marker_anomalies:
        common._anomaly(db, spec, task, "implementer", anomaly="file_marker_anomalies",
                 notes=result.marker_anomalies, retry=task.retry_count)

    # DEV-581: a diff-based-edit response whose SEARCH anchor could not be
    # applied (not found / ambiguous / no base file). NOTHING was written yet —
    # route the whole attempt back to the implementer with a precise diagnostic,
    # exactly like a build failure, rather than silently overwriting, dropping or
    # partially applying a file. Empty on every whole-file (flag-off) attempt.
    if getattr(result, "apply_errors", None):
        if tally.get("truncated"):
            # DEV-623: a length-cut edit response degenerates into garbage
            # anchors; that is a harness budget failure, not a verdict.
            core._dispose(db, spec, task, Failure(
                FailureClass.TRUNCATED, "implementer", "model_call",
                f"finish_reason=length at max_tokens={tally.get('max_tokens', '?')} "
                f"(agent={tally.get('agent', '?')}); {len(result.apply_errors)} "
                f"edit block(s) then failed to apply", rotate=True,
                extra={"agent": tally.get("agent"),
                       "max_tokens": tally.get("max_tokens")}))
            return
        # One file's anchors missing is no reason to throw away the rest of
        # the attempt: ask for that file whole, once, and judge the union.
        recovered = _recover_unappliable_files(
            db, spec, task, spec_dir, spec_md, design_md, result,
            agent_event_fields(tally).get("agent") or chosen_agent,
            clarifications, rejection_notes, tally)
        if recovered is None:
            _route_unappliable_edits(db, spec, task, result.apply_errors,
                                     failures=getattr(result, "apply_failures", None))
            return
        result = recovered
        followed_up = True

    # Deterministically fix boilerplate the reviewer checks — unpinned deps,
    # and a Swift file missing `import Foundation` — so the most mechanical
    # FAILs never depend on the model getting them right. See
    # normalize_boilerplate (#3, DEV-540).
    # Fetched once and reused: the boilerplate/collision normalization below
    # and the DEV-512 Swift pre-check both need the protected scaffold, and it
    # costs a runner-side git read.
    protected_files = planning._protected_files_soft(db, spec, spec_md, role="implementer")
    result.files = build_check._normalize_generated_files(
        db, spec, task, result.files, "implementer",
        protected_files=protected_files)

    # Write all files through the ledger (DEV-642): what comes back is what
    # landed, at its final path — the set the build check will certify.
    result.files, write_outcomes = core._write_role_files(
        db, spec, task, spec_dir, result.files, role="implementer")

    # Every manifest-declared file must actually be in the workspace now — a
    # dropped one dooms the test loop to ERR_MODULE_NOT_FOUND forever
    # (DEV-106). Restore what the snapshots have; flag the rest loudly.
    restored, still_missing = code_generation._verify_manifest_workspace(db, spec, task, spec_dir)
    if still_missing:
        # DEV-897: a declared file that no call produced and no snapshot has
        # is the same verdict in manifest mode as in single-call mode. It used
        # to be a warning on the code-review gate: spec_0c2093f3's per-file
        # call for one file was truncated, the log said "MISSING ...
        # unrecoverable", and the attempt went to a human with the file
        # absent. A truncation is ours, so it is a no-verdict; anything else
        # is the model's answer, charged and rotated.
        if tally.get("truncated"):
            logger.warning(
                "spec %s: %d manifest file(s) missing after a per-file call "
                "was TRUNCATED (agent=%s): %s; no-verdict, not charged",
                spec.id, len(still_missing), tally.get("agent", "?"),
                ", ".join(still_missing))
            core._dispose(db, spec, task, Failure(
                FailureClass.TRUNCATED, "implementer", "model_call",
                f"finish_reason=length in a per-file call "
                f"(agent={tally.get('agent', '?')}); "
                f"{len(still_missing)} manifest file(s) were not produced: "
                + ", ".join(still_missing), rotate=True,
                extra={"agent": tally.get("agent"),
                       "max_tokens": tally.get("max_tokens"),
                       "missing": still_missing}))
            return
        _route_missing_planned_outputs(db, spec, task, spec_md, still_missing,
                                       result.marker_anomalies, spec_dir=spec_dir)
        return

    # DEV-645: single-call mode's equivalent of the check above. Placed with
    # it, after the write so the ledger still records what this attempt did
    # produce (an incomplete attempt's good half is worth having in the
    # synthesis corpus — run 26's merge recovered from six of them), and
    # before the build check, which cannot say anything useful about a
    # workspace that is missing a file the plan promised.
    #
    # DEV-677: but first, what a targeted retry was TOLD to leave alone. The
    # retry prompt says "leave every file you are not changing untouched"
    # while the workspace was wiped for the retry, so on run 32 a test file
    # the feedback never cited — correct and untouched since attempt 0 — was
    # charged as a missing output. Uncited planned files come forward from
    # the previous attempt's snapshot before anything is judged missing.
    carried = _carry_forward_planned_outputs(db, spec, task, spec_dir,
                                             rejection_notes)
    if carried:
        result.files = list(result.files) + carried
    missing_planned = _missing_planned_outputs(spec, spec_dir)
    follow_up: "dict | None" = None
    if (missing_planned and not tally.get("truncated") and not followed_up
            and settings.FOLLOW_UP_FILES > 0):
        # The response was complete and readable; it left a planned file out.
        # Asking for that file costs one short call, where charging the
        # attempt costs a regeneration of every file it did produce.
        got = _follow_up_files(
            db, spec, task, spec_md, design_md, missing_planned,
            list(result.files),
            agent_event_fields(tally).get("agent") or chosen_agent,
            clarifications, rejection_notes, tally)
        follow_up = {"asked": missing_planned[:settings.FOLLOW_UP_FILES],
                     "supplied": [p for p, _ in got]}
        if got:
            got = build_check._normalize_generated_files(
                db, spec, task, got, "implementer",
                protected_files=protected_files)
            landed, more_outcomes = core._write_role_files(
                db, spec, task, spec_dir, got, role="implementer")
            result.files = list(result.files) + list(landed)
            write_outcomes = list(write_outcomes) + list(more_outcomes)
        common._anomaly(db, spec, task, "implementer",
                        anomaly="missing_output_follow_up",
                        retry=task.retry_count, **follow_up)
        missing_planned = _missing_planned_outputs(spec, spec_dir)
    if missing_planned and tally.get("truncated"):
        # DEV-691: the outputs are missing because OUR budget cut the response
        # off, not because the model chose not to emit them. DEV-623 closed
        # this on the unappliable-edits path above; DEV-645's check was added
        # later, runs before the build check, and never consulted the flag —
        # so a newer guard reopened the hole on a different path. Run 38's
        # retry 2 was charged parse_failure in the same second the daemon
        # logged "output truncated at max_tokens=32000".
        #
        # TRUNCATED is a no-verdict: requeue, rotate, charge nothing. The
        # missing paths ride along as context, never as the verdict.
        # AUTONOMOUS_NO_VERDICT_CAP still bounds a model that truncates
        # forever, so this cannot loop.
        logger.warning(
            "spec %s: attempt produced %d of %d planned implement output(s), "
            "but the response was TRUNCATED at max_tokens=%s (agent=%s) — "
            "no-verdict, not charged (DEV-691); missing %s",
            spec.id, len(core._planned_implement_outputs(spec)) - len(missing_planned),
            len(core._planned_implement_outputs(spec)), tally.get("max_tokens", "?"),
            tally.get("agent", "?"), ", ".join(missing_planned))
        core._dispose(db, spec, task, Failure(
            FailureClass.TRUNCATED, "implementer", "model_call",
            f"finish_reason=length at max_tokens={tally.get('max_tokens', '?')} "
            f"(agent={tally.get('agent', '?')}); "
            f"{len(missing_planned)} planned output(s) were cut off: "
            + ", ".join(missing_planned), rotate=True,
            extra={"agent": tally.get("agent"),
                   "max_tokens": tally.get("max_tokens"),
                   "missing": missing_planned}))
        return
    if missing_planned:
        # Not truncated: the model finished and chose not to emit them. That
        # is a verdict on real output, which is exactly what DEV-645 is for.
        _route_missing_planned_outputs(db, spec, task, spec_md, missing_planned,
                                       result.marker_anomalies,
                                       spec_dir=spec_dir, follow_up=follow_up)
        return

    check = build_check._pre_gate_build_check(db, spec, task, spec_dir, result.files,
                                  protected_files)
    if check.requeued:
        return
    if check.reason is not None:
        fixed = _compile_fix_turn(
            db, spec, task, spec_dir, spec_md, design_md, list(result.files),
            check, agent_event_fields(tally).get("agent") or chosen_agent,
            clarifications, tally, protected_files)
        if fixed is not None:
            result.files, more_outcomes = fixed
            write_outcomes = list(write_outcomes) + list(more_outcomes)
            check = build_check._pre_gate_build_check(
                db, spec, task, spec_dir, result.files, protected_files,
                after_compile_fix=True)
            if check.requeued:
                return
    build_reason, build_output, build_passed = (check.reason, check.output,
                                                check.passed)
    build_framework, blocking_warnings = check.framework, check.blocking_warnings
    test_split, ts_for_build = check.split, check.strategy

    cut_off_block = ""
    if result.cut_off_dropped is not None:
        # DEV-1200: the answer was cut off, and every planned file is there all
        # the same. The build check is the only thing that can say it was done, so anything but green is our limit's failure, not the
        # model's: no verdict, next agent.
        n_dropped = len(result.cut_off_dropped)
        accepted = build_passed is True and not blocking_warnings
        common._anomaly(db, spec, task, "implementer", anomaly="cut_off_answer",
                        accepted=accepted, dropped=result.cut_off_dropped[:20],
                        n_dropped=n_dropped, retry=task.retry_count)
        if not accepted:
            core._dispose(db, spec, task, Failure(
                FailureClass.TRUNCATED, "implementer", "model_call",
                f"finish_reason=length at max_tokens={tally.get('max_tokens', '?')} "
                f"(agent={tally.get('agent', '?')}); the edits that applied did "
                f"not pass the build check"
                + (f": {build_reason}" if build_reason else ""), rotate=True,
                extra={"agent": tally.get("agent"),
                       "max_tokens": tally.get("max_tokens")}))
            return
        cut_off_block = (
            "\n\n⚠ **THE ANSWER WAS CUT OFF** at the output limit. The "
            "suite passes with the edits that applied, but nothing says the "
            f"model had finished: check the diff against the spec. {n_dropped} edit block(s) "
            "were left out"
            + (":\n\n" + "\n".join(f"- {d}" for d in result.cut_off_dropped[:12])
               if n_dropped else ".") + "\n")

    # DEV-675: a repository test that passes at base_ref and fails on this
    # attempt is a verdict on the attempt — it broke behaviour that was
    # working — not a question for a reviewer. Run 32 reverted DEV-672 and
    # reached the gate "compiled and the suite passed" on eight new tests.
    if (build_passed is False and build_reason is None
            and test_split is not None and test_split.existing_failed_ids):
        _route_existing_test_regression(db, spec, task, spec_dir, build_output,
                                        build_framework, test_split)
        return

    # A test that never ends cannot pass, so there is nothing to review.
    if (build_passed is False and build_reason is None
            and (stuck := _diagnostics.detect_hung_test(build_output))):
        _route_hung_test(db, spec, task, spec_dir, build_output, stuck)
        return

    if build_reason is not None or blocking_warnings:
        # DEV-629 / DEV-626: a sandbox that cannot import the repository's
        # own package judged nothing — requeue without charging.
        if build_reason is not None:
            provisioning = classify_test_run(
                build_output, role="implementer", passed=False,
                build_reason=build_reason, unreachable=False,
                packages=core._repo_packages_for_spec(spec))
            if provisioning is not None and \
                    provisioning.cls is FailureClass.SANDBOX_PROVISIONING:
                core._dispose(db, spec, task, provisioning)
                return
        # Straight back to the implementer with the compiler's own words. No
        # human gate: there is nothing here for a reviewer to decide.
        if build_reason is not None:
            ArtifactLedger.open(db, spec, spec_dir).note(
                "build_failure.txt", build_output)
            feedback = _build_failure_feedback(
                build_output, build_reason, ts_for_build["framework"],
                [p for p, _ in result.files])
        else:
            # DEV-547: compiled, but on proof the code contradicts itself.
            ArtifactLedger.open(db, spec, spec_dir).note(
                "build_warnings.txt", build_output)
            feedback = build_feedback._build_warning_feedback(blocking_warnings)
            logger.warning(
                "spec %s: build compiled but %d blocking warning(s) on "
                "generated files — rotating implementer: %s", spec.id,
                len(blocking_warnings),
                "; ".join(f"{w.located()} {w.message}"
                          for w in blocking_warnings[:3]))
        # DEV-468: when the same diagnostics survive repeated implementer
        # attempts, the implementer is not the author of the defect — the
        # design is, and it is re-read unchanged on every retry, so no number
        # of implementer attempts can converge. Send it upstream instead.
        #
        # On spec_cc7dd609 three of five attempts were spent reproducing three
        # Swift errors that were in the approved design: `mutating` on a
        # `final class`, a `static` split with no receiver, and a reference to
        # an undeclared nested type. Each retry read the design, wrote them
        # again, and failed identically.
        #
        # Not reached on the DEV-547 warning path: _persistent_diagnostics
        # reads `error:` lines, and a warning-only rejection has none, so the
        # call would always return False. Skipping it says so out loud rather
        # than relying on that coincidence. A warning that survives repeated
        # attempts is just as much a design defect, but teaching the persistence
        # detector about warnings is DEV-529's shape of work, not this ticket's.
        if build_reason is not None and _route_build_failure_to_architect(
                db, spec, task, spec_dir, feedback, build_reason):
            return

        # The budget applies here exactly as it does on the parse-failure and
        # test-failure paths. Without this check the short-circuit loops past
        # MAX_RETRIES forever — each pass costs a full generation plus a runner
        # dispatch, and the spec can never reach the synthesis escape hatch
        # that exists precisely for "every attempt failed differently".
        # DEV-819: the failure carries its first located diagnostic, so its
        # invariant key is that diagnostic's file and message. Without it the
        # key falls back to the detail's first line, which on swift_test is
        # the bare "SwiftCompile ... failed": two unrelated errors in one file
        # then look like the same failure and end the rotation early.
        first = next(iter(_diagnostics.located_diagnostics(build_output or "")),
                     None) if build_reason is not None else None
        core._dispose(db, spec, task, Failure(
            FailureClass.BUILD_FAILURE, "implementer", "build_check",
            build_reason if build_reason is not None else
            f"{len(blocking_warnings)} blocking warning(s)",
            feedback=feedback,
            located=(first.path, first.message) if first else None,
            extra={"warnings": len(blocking_warnings)}))
        return

    # DEV-427: the dispatch drops off-limits files so the worktree keeps the
    # base_ref version, but the reviewer still needs telling — the implementer
    # believed it was writing them, and a silent discard is its own surprise.
    protected_touched = []
    if isinstance(ts_for_build, dict):
        protected = {str(p).strip().lstrip("./")
                     for p in (ts_for_build.get("protected_paths") or []) if p}
        protected_touched = sorted(p for p, _ in result.files if p in protected)
    protected_block = ""
    if protected_touched:
        protected_block = (
            "\n\n⚠ **OFF-LIMITS FILES MODIFIED** — the spec puts these out of "
            "bounds. Each was restored to the base revision and the "
            "implementer's version was discarded, so the suite ran against the "
            "original:\n\n"
            + "\n".join(f"- `{p}`" for p in protected_touched) + "\n"
        )
        logger.warning("spec %s: implementer modified %d protected path(s): %s",
                       spec.id, len(protected_touched),
                       ", ".join(protected_touched))

    # Create code_review gate
    # DEV-700: the spec's own wording is where a required new-test count lives.
    try:
        spec_md = (spec_dir / spec.source_md_path).read_text()
    except OSError:
        spec_md = ""
    file_list = "\n".join(f"- `{p}`" for p, _ in result.files)
    if restored:
        file_list += "\n" + "\n".join(
            f"- `{p}` (restored from a prior attempt's snapshot — not "
            f"regenerated this round)" for p in restored)
    # DEV-478: give the reviewer the runner's own words, not just a verdict.
    # Without this the gate says "the suite has failing tests" and names none
    # of them, and the only other copy is the artifact written above.
    build_excerpt = ""
    if build_passed is False and build_output:
        build_excerpt = (
            "\n<details><summary>Build check output</summary>\n\n"
            f"```\n{reviewer_stage._extract_actionable_test_output(build_output, build_framework)}\n```\n"
            "\n</details>\n"
        )
    # DEV-638: a fuzzy or indent-relative apply landed an edit the model did
    # not transcribe exactly — right far more often than wrong, but the human
    # should look at exactly those spots.
    tolerant_block = core._tolerant_apply_block(getattr(result, "edit_applies", None))
    # DEV-642: a write the ledger refused or redirected is exactly what the
    # human must look at — the file list above only shows what landed.
    ledger_block = ArtifactLedger.outcomes_block(
        write_outcomes, "ARTIFACT WRITES REFUSED OR REDIRECTED")
    # DEV-678: the spec may have ended while this pass was in flight (an
    # operator cancel). The gate would be born cancelled (DEV-583) but the
    # task row — closed as SKIPPED by the cancel — would be flipped back to
    # BLOCKED_ON_REVIEW here. Leave the store as the cancel left it.
    ended = _outcome.spec_is_terminal(db, spec)
    if ended is not None:
        logger.info("spec %s: in-flight implementer pass discarded after %s — "
                    "no code_review gate opened (DEV-678)", spec.id, ended.value)
        return
    db.block_task_on_gate(
        spec_id=spec.id,
        task_id=task.id,
        gate_type=GateType.CODE_REVIEW,
        prompt_md=(
            f"## Code review: {spec.title}\n\n"
            f"Spec ID: `{spec.id}`\n"
            f"Retry: {task.retry_count}\n"
            f"{reviewer_stage._build_check_line(build_passed, build_output, build_framework)}"
            f"{reviewer_stage._test_delta_line(spec_dir, result.files, build_framework, spec_md)}"
            f"{test_strength.gate_lines(build_output)}\n"
            f"The implementer produced the following files:\n\n{file_list}\n"
            f"{cut_off_block}{protected_block}{tolerant_block}{ledger_block}{build_excerpt}\n"
            f"Approve to proceed to testing, or reject with notes.\n"
        ),
    )
    logger.info("spec %s: implementer done (%d files, retry=%d), "
                "code_review gate created",
                spec.id, len(result.files), task.retry_count)


def _build_failure_feedback(build_output: str, build_reason: str,
                            framework: str, artifact_paths: "list[str]") -> str:
    """The rejection note an implementer retry gets after a failed build.

    DEV-778: the located diagnostics are listed with the ONE fix each asks
    for (the same `_FIX_HINTS` table the repair round uses), so the retry is
    told what the compiler meant, not only what it said. DEV-768: the whole
    note is built from ANSI-stripped output — run 48's note headlined
    "INCOMPLETE DIAGNOSTICS — no located error" while a coloured
    `path:line:col: error:` sat in the pasted tail, because the scans ran on
    the raw text. The headline prefers the first LOCATED diagnostic over a
    bare `error: SwiftCompile … failed` line for the same reason.
    """
    clean = _diagnostics.ANSI_SGR_RE.sub("", build_output or "")
    weak_tests = test_strength.feedback(clean)
    if weak_tests is not None:
        return weak_tests
    check_note = repository_checks.feedback(clean)
    if check_note is not None:
        # A check of the repository is not a compiler saying anything, so the
        # compile wording below would send the retry after an error that was
        # never reported.
        return check_note
    cited = _diagnostics.located_diagnostics(clean, artifact_paths)
    headline = (f"{cited[0].located()}: error: {cited[0].message}"
                if cited else build_reason)
    actionable = reviewer_stage._extract_actionable_test_output(clean, framework)
    return (
        f"## The code does not compile\n\n"
        f"No review was performed — the build failed, so there is nothing "
        f"to review yet. First compiler diagnostic:\n\n"
        f"    {headline}\n\n"
        f"{_diagnostic_completeness_note(clean)}"
        f"{_uncompiled_tests_note(clean, framework, artifact_paths, cited)}"
        f"{citations.render_cited_diagnostics(cited, repair=False)}"
        f"{build_feedback._reemit_instruction('Fix every diagnostic below and re-emit ALL files.')}\n\n"
        f"```\n{actionable}\n```\n"
    )


def _uncompiled_tests_note(output: str, framework: str,
                           artifact_paths: "list[str]", cited: list) -> str:
    """Say which of the attempt's test files the failed build never compiled.

    The errors listed are then only the first layer: fixing them and nothing
    else spends the next attempt discovering what the test files hold.
    """
    pack = languages.pack_for_framework(framework)
    if pack is None:
        return ""
    unchecked = pack.uncompiled_test_files(
        output, framework, list(artifact_paths),
        [d.artifact for d in cited if d.artifact])
    if not unchecked:
        return ""
    listed = "".join(f"  - `{p}`\n" for p in unchecked)
    return (
        "⚠ **TEST FILES NOT COMPILED** — the build stopped before the test "
        "target, so the compiler has not looked at:\n\n"
        f"{listed}\n"
        "The diagnostics below are therefore not the whole list. Before "
        "re-emitting, re-read each of these files against the same rules the "
        "diagnostics name (throwing calls need `try`, actor isolation, only "
        "assertion functions the test framework really provides), and fix "
        "what you find there too.\n\n"
    )


def _diagnostic_completeness_note(output: str) -> str:
    """Warn, in the failure report, that the diagnostics are incomplete.

    Without this the cascade errors read as the whole story, and both the model
    and the human draw confident conclusions from a build log whose actual
    cause was never printed.
    """
    bare = _diagnostics.unattributed_errors(output)
    if not bare:
        return ""
    has_located = bool(_diagnostics.located_diagnostics(output))
    lines = "".join(f"  - {m}\n" for m in bare)
    note = (
        "⚠ **INCOMPLETE DIAGNOSTICS** — the build reported "
        f"{len(bare)} error(s) with no file or line:\n\n{lines}\n"
    )
    if has_located:
        note += (
            "The located errors below may be *consequences* of these rather "
            "than the cause. In particular, a failed `emit-module` means the "
            "module was never produced, so every 'cannot find X in scope' in "
            "the test target follows from it and fixing the tests will not "
            "help. Look for the defect in the module's own sources.\n"
        )
    else:
        note += (
            "No located error was reported at all, so the failing file is "
            "unknown. Re-examine the sources named in the design.\n"
        )
    return note + "\n"


# DEV-468: how many consecutive implementer attempts may produce the same
# diagnostics before the failure is treated as upstream. 1 means the second
# identical build failure goes to the architect.
BUILD_FAILURE_ARCHITECT_THRESHOLD = int(
    os.getenv("AUTONOMOUS_BUILD_FAILURE_ARCHITECT_THRESHOLD", "1"))


def _edit_apply_feedback(errors: "list[str]") -> str:
    """Implementer-facing note for edit blocks that would not apply (DEV-581)."""
    listed = "\n".join(f"- {e}" for e in errors)
    return (
        "## Your edits could not be applied\n\n"
        "Nothing was written. Each anchored edit is applied only when its SEARCH "
        "block matches the CURRENT file content EXACTLY ONCE — byte-for-byte, "
        "including indentation and blank lines. These did not:\n\n"
        f"{listed}\n\n"
        "Re-copy the exact lines from the file shown under \"Current contents of "
        "files you must modify\" into each SEARCH block, or widen the block with "
        "more surrounding lines until it is unique. Re-emit the corrected "
        "SEARCH/REPLACE edit blocks for these files; leave every other file "
        "exactly as it is. A path marked NEW above (see \"## File modes — "
        "MANDATORY\" in your task) must be emitted as ONE complete "
        "<<<FILE: path>>> ... <<<END_FILE>>> block — never as edit blocks."
    )


def _edit_apply_event_fields(result) -> dict:
    """Event-payload fields for how an attempt's edit blocks landed (DEV-638):
    ``edit_tiers`` counts per tier, ``edit_applies_nonexact`` lists the rest.
    Empty on whole-file attempts, so their payloads are unchanged."""
    applies = getattr(result, "edit_applies", None) or []
    if not applies:
        return {}
    tiers: dict[str, int] = {}
    for a in applies:
        tier = str(a.get("tier") or "?")
        tiers[tier] = tiers.get(tier, 0) + 1
    return {"edit_tiers": tiers,
            "edit_applies_nonexact": [a for a in applies
                                      if a.get("tier") != apply_edits.TIER_EXACT]}


_IMPLEMENTER_RESPONSE_FILE = "implementer_response.md"


_RAW_RESPONSE_DELIMITER = "----- BEGIN RAW RESPONSE (verbatim) -----"


def _persist_implementer_response(spec_dir: Path, task, agent: str, result,
                                  tally: "dict | None" = None) -> None:
    """Keep the implementer's raw response and its apply outcome on disk (DEV-637).

    Written to ``implementer_response.md`` in the spec workspace for EVERY
    attempt — parsed, unparseable, applied or refused — before any routing
    decision. The next attempt's ``_clean_spec_dir_for_retry`` snapshots it
    into ``retry_history/retry_<N>/`` alongside that attempt's artifacts and
    wipes the live copy, so each attempt's response lands next to its own
    output; the final attempt's stays at the workspace root. Synthesis skips
    the file by name (retry_policy._read_retry_attempts) — it is evidence,
    not merge input — and delivery ships only CODE artifacts, so it can
    never reach a branch.

    Why: run 21 spent six rotations on SEARCH anchors that did not match, and
    nothing retained the text — the event kept one line per error and the
    snapshot kept no code — so the misses could not be classified after the
    fact. Never raises out of the daemon loop.
    """
    try:
        lines = [f"# Implementer response — attempt {task.retry_count}", "",
                 f"- agent: {agent}",
                 f"- result: {type(result).__name__}"]
        for key in ("prompt_tokens", "completion_tokens", "truncated"):
            if tally and key in tally:
                lines.append(f"- {key}: {tally[key]}")
        if isinstance(result, ParseError):
            lines.append(f"- parse_error: {result.reason}")
        else:
            paths = [p for p, _ in (getattr(result, "files", None) or [])]
            lines.append(f"- files: {len(paths)}"
                         + (" — " + ", ".join(paths) if paths else ""))
            errors = list(getattr(result, "apply_errors", None) or [])
            failures = list(getattr(result, "apply_failures", None) or [])
            lines.append(f"- apply_errors: {len(errors)}")
            applies = list(getattr(result, "edit_applies", None) or [])
            if applies:
                lines += ["", "## Applied edits", ""]
                for a in applies:
                    row = (f"- `{a.get('path')}` block #{a.get('block')}: "
                           f"{a.get('tier')}")
                    if a.get("tier") == apply_edits.TIER_FUZZY:
                        row += f" (similarity {float(a.get('ratio') or 0):.2f})"
                    if a.get("line"):
                        row += f" at line {a['line']}"
                    lines.append(row)
            if errors:
                lines += ["", "## Apply failures", ""]
                for i, err in enumerate(errors):
                    f = failures[i] if i < len(failures) else {}
                    lines += [f"### {i + 1}. `{f.get('path') or '?'}` "
                              f"block #{f.get('block', 0)} — "
                              f"{f.get('reason') or 'unknown'}", "", err, ""]
                    search = f.get("search") or ""
                    if search:
                        lines += [f"SEARCH (complete, "
                                  f"{len(search.splitlines())} line(s)):",
                                  "", search.rstrip("\n"), ""]
        raw = getattr(result, "raw", None) or ""
        lines += ["", f"## Raw response ({len(raw)} chars)", "",
                  _RAW_RESPONSE_DELIMITER, raw]
        (spec_dir / _IMPLEMENTER_RESPONSE_FILE).write_text("\n".join(lines))
    except Exception:
        logger.warning("spec dir %s: could not persist the implementer "
                       "response", spec_dir, exc_info=True)


def _route_unappliable_edits(db: Database, spec: Spec, task,
                             errors: "list[str]",
                             failures: "list[dict] | None" = None) -> None:
    """Unappliable diff-based edits are a verdict (DEV-581): the anchors the
    model transcribed do not match. Record the DEV-637 evidence — every
    failed block with its COMPLETE SEARCH text — then hand the verdict to
    dispose, which charges the budget, rotates, and at exhaustion reaches
    synthesis like every other verdict.
    """
    feedback = _edit_apply_feedback(errors)
    logger.warning("spec %s: %d edit block(s) did not apply — rotating "
                   "implementer without a human gate: %s", spec.id, len(errors),
                   "; ".join(e.splitlines()[0] for e in errors[:3]))
    payload = {"role": "implementer", "model_call": False,
               "anomaly": "unappliable_edits",
               "errors": [e.splitlines()[0] for e in errors[:8]],
               "retry": task.retry_count}
    if failures:
        payload["errors_full"] = [
            {"path": f.get("path", ""), "block": f.get("block", 0),
             "reason": f.get("reason", ""), "search": f.get("search", "")}
            for f in failures[:8]]
    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                    payload=payload)
    core._dispose(db, spec, task, Failure(
        FailureClass.UNAPPLIABLE_EDITS, "implementer", "apply",
        "; ".join(e.splitlines()[0] for e in errors[:3]), feedback=feedback,
        extra={"blocks": len(errors)}))


def _carry_forward_planned_outputs(db: Database, spec: Spec, task, spec_dir,
                                   rejection_notes: "str | None"
                                   ) -> "list[tuple[str, str]]":
    """Planned implement outputs a retry did not re-emit, restored from the
    previous attempt (DEV-677). Returns the ``(path, content)`` pairs that
    came forward.

    The workspace is wiped for every retry (`_clean_spec_dir_for_retry`)
    while the retry prompt says "fix what the feedback cites, leave every
    other file untouched", so a file the model rightly left alone would be
    gone, and DEV-645's planned-output check would charge the model for it.

    That holds for a file the feedback CITED as well. A citation says where
    an error surfaced, not where its fix belongs: `ImportError: cannot import
    name X` names the test file while the fix is to add `X` to the source
    file. A retry that fixes the source and leaves the cited test alone is
    correct, and only the build check can tell it from one that ignored the
    feedback: if the cited file did need changing, the build fails again
    with the compiler's own words, which is better feedback than "you did
    not emit it". So with ``CARRY_CITED_OUTPUTS`` on, a planned output is
    missing only when it exists NOWHERE.

    The cited set is the same positional/fenced/prose ladder manifest mode
    uses (`_cite_paths`) and is kept on the event; the source is the newest
    snapshot that has the file (the previous attempt's workspace, which
    already includes anything IT carried forward). The write goes through
    the ledger's `restore` so the row says where the bytes came from.
    Manifest mode keeps its own DEV-106 restore; attempt 0 has nothing to
    carry.
    """
    if task.retry_count == 0 or (spec_dir / "manifest.json").is_file():
        return []
    planned = core._planned_implement_outputs(spec)
    absent = [p for p in planned if not (spec_dir / p).is_file()]
    if not absent:
        return []
    cited = build_feedback._parse_cited_paths(rejection_notes or "", planned)
    carried: "list[tuple[str, str]]" = []
    carried_cited: "list[str]" = []
    unrecoverable: "list[str]" = []
    for rel in absent:
        if rel in cited and not settings.CARRY_CITED_OUTPUTS:
            continue   # asked for, not produced: DEV-645's verdict stands
        content = core._newest_snapshot_content(spec_dir, rel)
        if content is None:
            unrecoverable.append(rel)
            continue
        ArtifactLedger.open(db, spec, spec_dir).restore(
            rel, content, role="implementer", task_id=task.id,
            retry=task.retry_count)
        carried.append((rel, content))
        if rel in cited:
            carried_cited.append(rel)
    if carried:
        logger.info("spec %s: retry %d: %d planned output(s) not re-emitted "
                    "carried forward from the previous attempt: %s (%d of "
                    "them cited by the feedback; the build check decides) "
                    "(DEV-677)",
                    spec.id, task.retry_count, len(carried),
                    ", ".join(p for p, _ in carried), len(carried_cited))
        common._anomaly(db, spec, task, "implementer", anomaly="outputs_carried_forward",
                 carried=[p for p, _ in carried], cited=sorted(cited),
                 carried_cited=carried_cited,
                 unrecoverable=unrecoverable, retry=task.retry_count)
    return carried


def _follow_up_files(db: Database, spec: Spec, task, spec_md: str,
                     design_md: str, paths: "list[str]",
                     written: "list[tuple[str, str]]", agent: "str | None",
                     clarifications: list, rejection_notes: "str | None",
                     tally: "dict | None", *, whole_file: bool = False,
                     bases: "dict[str, str] | None" = None,
                     own_output: "dict[str, str] | None" = None,
                     limit: "int | None" = None,
                     ) -> "list[tuple[str, str]]":
    """Ask for files a single-call attempt still needs, one short call each.

    The per-file generator manifest mode uses does the asking: it shows the
    spec, the design, the interfaces of what this attempt already wrote and
    the target's current content, budgets the prompt, and refuses to
    re-emit a file too large to come back whole. Each file gets exactly one
    call, and at most ``FOLLOW_UP_FILES`` files are asked for; the calls'
    tokens and time land in the attempt's tally.

    ``whole_file`` asks for an existing file whole (its edit blocks have
    just failed to apply); ``bases`` adds content the edits were anchored
    on that the repository does not have (a previous attempt's new file).
    ``own_output`` is what this attempt itself wrote at a path: it is shown
    in place of the repository's version, because the compiler's line numbers
    are into it (the compile-fix turn). ``limit`` replaces ``FOLLOW_UP_FILES``.
    Returns the ``(path, content)`` pairs that came back. Stops at the
    first file that does not: the attempt is then charged as it would have
    been, so a second call for a later file would be wasted.
    """
    planned = core._planned_implement_outputs(spec)
    try:
        view = planning._spec_context(db, spec, spec_md, role="implementer").select(
            "implementer", planned=planned)
        existing = dict(view.existing_by_path)
        reference = list(view.reference_files)
        unknown = set(view.unknown_files)
    except Exception as exc:
        logger.warning("spec %s: no follow-up: the repository state could "
                       "not be read (%s: %s)", spec.id, type(exc).__name__, exc)
        return []
    for base_path, base in (bases or {}).items():
        # Only for a path the repository does not have: an existing file was
        # shown to the model as it stands at base_ref, and is asked for so.
        existing.setdefault(base_path, base)
    existing.update(own_output or {})
    limit = settings.FOLLOW_UP_FILES if limit is None else limit
    names = list(dict.fromkeys(list(planned) + [p for p, _ in written] + list(paths)))
    entries = [ManifestEntry(path=p, purpose="declared by the approved plan's "
                             "implement phase", exports="") for p in names]
    by_path = {e.path: e for e in entries}
    conditions = core._approved_gate_conditions(db, spec.id, GateType.DESIGN_APPROVAL)
    got: "list[tuple[str, str]]" = []
    for path in paths[:limit]:
        if path in unknown and path not in (own_output or {}):
            # Whether it exists is not known, so neither form can be asked for.
            break
        try:
            content = code_generation._generate_one_file(
                db, spec, task, spec_md, design_md, entries, by_path[path],
                list(written) + got, agent, clarifications, rejection_notes,
                existing_by_path=existing, tally=tally,
                reference_files=reference, approval_conditions=conditions,
                parse_retries=0, whole_file=whole_file)
        except (requests.RequestException, RunnerOutage, _outcome.PromptTooLarge) as exc:
            logger.warning("spec %s: follow-up for %s failed (%s: %s)",
                           spec.id, path, type(exc).__name__, exc)
            break
        if content is None:
            break
        got.append((path, content))
    logger.info("spec %s: follow-up asked for %d file(s), %d supplied: %s",
                spec.id, min(len(paths), limit), len(got),
                ", ".join(p for p, _ in got) or "none")
    return got


_COMPILE_FIX_PREAMBLE = (
    "## Compile-fix turn\n\n"
    "The file shown below as the existing content of `{path}` is the version "
    "YOU wrote a moment ago in this attempt. It was built, and the build "
    "failed. The compiler's diagnostics follow; the line numbers are into "
    "that version.\n\n"
    "Re-emit this ONE file, complete, with every diagnostic that names it "
    "fixed. Change nothing the diagnostics do not require: the rest of the "
    "file, and the other files of this attempt, stay as they are.\n\n"
)


def _compile_fix_turn(db: Database, spec: Spec, task, spec_dir, spec_md: str,
                      design_md: str, files: "list[tuple[str, str]]",
                      check, agent: "str | None", clarifications: list,
                      tally: "dict | None", protected_files,
                      ) -> "tuple[list, list] | None":
    """One more turn for an attempt whose build failed in its own files.

    Each file the compiler located an error in is shown back to the agent
    that wrote it, with the same feedback a retry would get, and asked for
    again whole. Returns ``(files, write_outcomes)`` for the attempt to carry
    on with (the caller builds it a second time), or None when the attempt
    is charged as before:

    * the build's errors name no file this attempt wrote, or more files than
      ``COMPILE_FIX_FILES`` (that is a regeneration, which is what a retry is);
    * the failure is the sandbox's, not the code's;
    * a cited file did not come back, or came back unchanged.

    Not in manifest mode, whose per-file calls already retry on their own
    output.
    """
    if settings.COMPILE_FIX_FILES <= 0 or (spec_dir / "manifest.json").is_file():
        return None
    framework = check.framework
    provisioning = classify_test_run(
        check.output, role="implementer", passed=False,
        build_reason=check.reason, unreachable=False,
        packages=core._repo_packages_for_spec(spec))
    if provisioning is not None and \
            provisioning.cls is FailureClass.SANDBOX_PROVISIONING:
        return None
    by_path = dict(files)
    clean = _diagnostics.ANSI_SGR_RE.sub("", check.output or "")
    cited = _diagnostics.located_diagnostics(clean, list(by_path))
    protected = {p for p, _ in (protected_files or [])}
    paths = list(dict.fromkeys(
        d.artifact for d in cited if d.artifact and d.artifact not in protected))
    if not paths or len(paths) > settings.COMPILE_FIX_FILES:
        common._anomaly(db, spec, task, "implementer", anomaly="compile_fix_turn",
                        asked=[], supplied=[], cited_files=len(paths),
                        diagnostics=len(cited), retry=task.retry_count,
                        skipped="no cited file" if not paths else "too many files")
        return None
    feedback = _build_failure_feedback(clean, check.reason, framework, list(by_path))
    got: "list[tuple[str, str]]" = []
    for path in paths:
        one = _follow_up_files(
            db, spec, task, spec_md, design_md, [path],
            [(p, c) for p, c in files if p != path], agent, clarifications,
            _COMPILE_FIX_PREAMBLE.format(path=path) + feedback, tally,
            whole_file=True, own_output={path: by_path[path]}, limit=1)
        if not one or one[0][1].strip() == by_path[path].strip():
            break
        got.extend(one)
    common._anomaly(db, spec, task, "implementer", anomaly="compile_fix_turn",
                    asked=paths, supplied=[p for p, _ in got],
                    cited_files=len(paths), diagnostics=len(cited),
                    retry=task.retry_count)
    if len(got) != len(paths):
        return None
    got = build_check._normalize_generated_files(
        db, spec, task, got, "implementer", protected_files=protected_files)
    landed, outcomes = core._write_role_files(
        db, spec, task, spec_dir, got, role="implementer")
    if {p for p, _ in landed} != set(paths):
        # The ledger refused or renamed one: the workspace no longer holds
        # the attempt the model was shown, so it is not built again.
        return None
    fixed = dict(landed)
    logger.info("spec %s: build failed on %d located diagnostic(s) in %s; "
                "compile-fix turn re-emitted %s and the build runs again",
                spec.id, len(cited), ", ".join(paths), ", ".join(fixed))
    return [(p, fixed.get(p, c)) for p, c in files], outcomes


# Why an edit set did not apply, for the reasons a whole-file follow-up can
# answer: the path is a real file and the anchors missed. A placeholder or
# mislabelled path names no file, so there is nothing to ask for.
_RECOVERABLE_APPLY_REASONS = frozenset({
    "not_found", "consumed_by_earlier", "ambiguous", "empty_search",
    "malformed", "no_base"})


def _recover_unappliable_files(db: Database, spec: Spec, task, spec_dir,
                               spec_md: str, design_md: str, result,
                               agent: "str | None", clarifications: list,
                               rejection_notes: "str | None",
                               tally: "dict | None"):
    """An attempt whose edit blocks did not all apply, completed by asking
    for each affected file whole. Returns the result to carry on with, or
    None when the attempt must be charged as before.

    Nothing has been written at this point, and ``result.files`` holds only
    what did resolve, so the union of that and the follow-up's files is a
    complete attempt in which no file was partially applied.
    """
    if settings.FOLLOW_UP_FILES <= 0 or (spec_dir / "manifest.json").is_file():
        return None
    failures = list(getattr(result, "apply_failures", None) or [])
    if not failures or len(failures) != len(result.apply_errors):
        return None
    if any(f.get("reason") not in _RECOVERABLE_APPLY_REASONS or not f.get("path")
           for f in failures):
        return None
    paths = list(dict.fromkeys(f["path"] for f in failures))
    planned = set(core._planned_implement_outputs(spec))
    if len(paths) > settings.FOLLOW_UP_FILES or not set(paths) <= planned:
        return None
    resolved = [(p, c) for p, c in result.files if p not in paths]
    # A new file of an earlier attempt is served as editable on a retry
    # (DEV-790), so its content is the base the failed edits were aimed at.
    bases = {}
    for path in paths:
        prior = core._newest_snapshot_content(spec_dir, path)
        if prior is not None:
            bases[path] = prior
    got = _follow_up_files(
        db, spec, task, spec_md, design_md, paths, resolved, agent,
        clarifications, rejection_notes, tally, whole_file=True, bases=bases)
    reasons: "dict[str, int]" = {}
    for f in failures:
        reasons[f["reason"]] = reasons.get(f["reason"], 0) + 1
    common._anomaly(db, spec, task, "implementer", anomaly="edit_fallback",
                    asked=paths, supplied=[p for p, _ in got], reasons=reasons,
                    errors=[e.splitlines()[0] for e in result.apply_errors[:8]],
                    retry=task.retry_count)
    if len(got) != len(paths):
        return None
    logger.info("spec %s: %d edit block(s) did not apply; %s came back whole "
                "in a follow-up and the attempt goes on to the build check",
                spec.id, len(failures), ", ".join(paths))
    return dataclasses.replace(result, files=resolved + got, apply_errors=[],
                               apply_failures=[])


def _missing_planned_outputs(spec: Spec, spec_dir) -> "list[str]":
    """Planned implement outputs the workspace does not actually have (DEV-645).

    Manifest mode already verifies its own declared set and can restore a
    dropped file from a snapshot (`_verify_manifest_workspace`, DEV-106); it
    detects its applicability by the presence of manifest.json, and this check
    steps aside on the same signal so manifest runs keep exactly their current
    behaviour. Single-call mode had no equivalent: run 25's attempt 0 emitted
    the test file and no edit at all for the module, and run 26's attempts 2-5
    each produced one of the two planned files.

    Existence on disk is the test, not the response's path list: a path that
    the ledger refused, or that landed renamed after a collision, is missing
    from the workspace whatever the model said it produced — and the workspace
    is what the build check and the reviewer will see.
    """
    if (spec_dir / "manifest.json").is_file():
        return []
    return [p for p in core._planned_implement_outputs(spec)
            if not (spec_dir / p).is_file()]


def _route_missing_planned_outputs(db: Database, spec: Spec, task,
                                   spec_md: str, missing: "list[str]",
                                   marker_anomalies: "list[str] | None" = None,
                                   *, spec_dir=None,
                                   follow_up: "dict | None" = None,
                                   ) -> None:
    """An incomplete attempt is a verdict on real output, charged and rotated.

    Never a no-verdict: the model answered, the answer is just short. What it
    must NOT be is what it was — scored downstream as whatever the missing file
    happens to break. Run 25 surfaced it as behaviour failures against an
    unmodified module; run 26 surfaced it as nothing at all, because with no
    test file pytest collected zero tests, the build check reported
    "inconclusive" and a module that did not even parse reached a human gate
    labelled "implementer done". Deciding it here, before the build check, also
    saves that dispatch — on a Swift spec a ~300s Mac round-trip.
    """
    # The context stage already holds the repository state, so this costs no
    # runner call: a path that reads at base_ref needs edit blocks, one that
    # does not needs a whole-file block. Saying the wrong one is how run 21
    # spent five rotations aiming SEARCH/REPLACE at files that did not exist.
    planned = core._planned_implement_outputs(spec)
    try:
        view = planning._spec_context(db, spec, spec_md, role="implementer").select(
            "implementer", planned=planned)
        existing = set(view.existing_by_path)
        unknown = set(view.unknown_files)
    except Exception as exc:  # a fetch problem must not mask the verdict
        # DEV-630: ...and must not turn every existing file into a creation
        # either. Nothing is known about any planned path; say so, and
        # tell the model neither EXISTS nor NEW for any of them.
        logger.warning("spec %s: could not read the repository state for "
                       "the missing-output feedback (%s) — every planned "
                       "file is UNKNOWN; the DEV-638 file-mode guidance is "
                       "NOT armed for this retry (DEV-630)", spec.id, exc)
        existing, unknown = set(), set(planned)
    edit_mode = settings.DIFF_BASED_EDITS

    lines = [f"Your response is missing {len(missing)} of the {len(planned)} "
             f"file(s) the approved plan's implement phase declares. Nothing "
             f"else about the attempt is judged until every planned file is "
             f"present.\n"]
    for path in missing:
        if path in existing and edit_mode:
            # Not "was shown to you": the budget may have dropped it from
            # the prompt (DEV-648), and feedback that asserts what the model
            # saw has to be true or it teaches the wrong lesson.
            lines.append(
                f"- `{path}` — EXISTS in the repository at base_ref. Emit "
                f"anchored SEARCH/REPLACE edit blocks under a `### {path}` "
                f"header, anchored on its current content. An empty edit set "
                f"for a file the plan declares modified is not \"no changes "
                f"needed\".")
        elif path in existing:
            lines.append(
                f"- `{path}` — EXISTS in the repository at base_ref. "
                f"Re-emit it whole as a complete `<<<FILE: {path}>>> ... "
                f"<<<END_FILE>>>` block, preserving every declaration you were "
                f"not asked to change.")
        elif path in unknown:
            # DEV-630: the repository read for this path failed, so it is
            # not known whether it exists. "NEW — EMIT WHOLE" here aimed a
            # retry at re-inventing a file that may be 147K lines.
            lines.append(
                f"- `{path}` — could NOT be read from the repository at "
                f"base_ref, so it is not known whether it already exists. "
                f"Emit your complete attempt for it; never anchor "
                f"SEARCH/REPLACE blocks on content you have not been shown.")
        else:
            lines.append(
                f"- `{path}` — is a NEW file. Emit it whole as a complete "
                f"`<<<FILE: {path}>>> ... <<<END_FILE>>>` block; never "
                f"SEARCH/REPLACE blocks, there is no content to search.")
    # DEV-946: a file can be missing because a marker line cut or swallowed it,
    # and "you did not emit it" then points the retry at the wrong fix.
    if marker_anomalies:
        lines.append(
            "\nThe FILE/END_FILE marker lines in your response did not pair "
            "up, so a file above may have been emitted and then lost at a "
            "marker:")
        lines.extend(f"- {note}" for note in marker_anomalies)
        lines.append(
            "A FILE or END_FILE marker delimits a block only when it is alone "
            "on its line, and every FILE line needs its own END_FILE line. "
            "Where a file's content must show a marker line of its own, indent "
            "it or build the string from parts.")
    # The sentence and the check agree (DEV-677): what the retry is told
    # about untouched files is what `_carry_forward_planned_outputs` does.
    if settings.CARRY_CITED_OUTPUTS:
        lines.append("\nEmit every file listed above. A planned file you do "
                     "not re-emit is carried forward from your previous "
                     "attempt by the daemon, whether or not the feedback "
                     "cited it; a file listed here exists in no attempt.")
    else:
        lines.append("\nEmit every file listed above. A file the feedback did "
                     "not cite is carried forward from your previous attempt "
                     "by the daemon; a file listed here exists nowhere, or was "
                     "cited for regeneration and not re-emitted.")
    # Which of the two events this is, per path: the file was in an earlier
    # attempt and this one did not re-emit it, or it has never existed.
    sub_causes = {
        path: ("not_re_emitted" if spec_dir is not None and
               core._newest_snapshot_content(spec_dir, path) is not None
               else "never_emitted")
        for path in missing}

    logger.error("spec %s: attempt produced %d of %d planned implement "
                 "output(s) — missing %s; charging the implementer without a "
                 "build check (DEV-645)", spec.id, len(planned) - len(missing),
                 len(planned), ", ".join(missing))
    common._anomaly(db, spec, task, "implementer", anomaly="missing_planned_outputs",
             missing=missing, planned=planned, sub_causes=sub_causes,
             retry=task.retry_count)
    core._dispose(db, spec, task, Failure(
        FailureClass.MISSING_OUTPUT, "implementer", "parse",
        f"{len(missing)} planned implement output(s) not produced: "
        + ", ".join(missing),
        feedback="\n".join(lines),
        extra={"missing": missing, "sub_causes": sub_causes,
               "follow_up": follow_up}))


def _route_existing_test_regression(db: Database, spec: Spec, task, spec_dir,
                                    build_output: str, framework: str,
                                    split: "checkout.Results") -> None:
    """An attempt that reds a repository test which passes at base_ref broke
    behaviour the repository already relies on (DEV-675). Charged as a
    TESTS_FAILED verdict with the failing test ids named, before any human
    gate — the reviewer has nothing to decide about a regression the
    repository's own suite has already decided.
    """
    named = split.existing_failed_ids
    ArtifactLedger.open(db, spec, spec_dir).note(
        "existing_test_failures.txt", build_output)
    listed = "\n".join(f"- `{i}`" for i in named[:20])
    if len(named) > 20:
        listed += f"\n- … and {len(named) - 20} more"
    feedback = (
        "## Your change broke existing tests\n\n"
        f"{len(named)} test(s) that already exist in the repository and pass at "
        f"base_ref fail on this attempt ({split.existing_passed} other existing "
        f"test(s) passed; {split.new_passed} of {split.new_total} of the spec's "
        f"own tests passed). These tests pin behaviour the repository relies "
        f"on, so the attempt reverted or altered something that was working. "
        f"Restore that behaviour while keeping the planned change. Do NOT edit "
        f"or delete the failing tests — they are not yours to change.\n\n"
        f"{listed}\n\n"
        f"```\n{reviewer_stage._extract_actionable_test_output(checkout.existing_output(build_output), framework)}\n```\n"
    )
    logger.error("spec %s: attempt broke %d existing repository test(s) — %s; "
                 "charging the implementer (DEV-675)", spec.id, len(named),
                 ", ".join(named[:5]) + (" …" if len(named) > 5 else ""))
    core._dispose(db, spec, task, Failure(
        FailureClass.TESTS_FAILED, "implementer", "tests",
        f"{len(named)} existing test(s) failed: "
        + ", ".join(named[:3]) + (" …" if len(named) > 3 else ""),
        feedback=feedback, phase="pre_gate_build_check",
        extra={"existing_failed": named[:20],
               "existing_passed": split.existing_passed,
               "new_passed": split.new_passed, "new_total": split.new_total}))


def _route_hung_test(db: Database, spec: Spec, task, spec_dir,
                     build_output: str, stuck: "list[str]") -> None:
    """Charge an attempt whose tests never end, and say which one (DEV-1207)."""
    ArtifactLedger.open(db, spec, spec_dir).note("hung_test.txt", build_output)
    logger.error("spec %s: a test never ended — %s; charging the implementer "
                 "(DEV-1207)", spec.id, stuck[0])
    core._dispose(db, spec, task, Failure(
        FailureClass.TESTS_FAILED, "implementer", "tests",
        f"a test never ended: {stuck[0]}",
        feedback=build_feedback._hung_test_feedback(stuck),
        phase="pre_gate_build_check", extra={"hung_in": stuck}))


def _route_build_failure_to_architect(db: Database, spec: Spec, task, spec_dir,
                                      feedback: str, build_reason: str) -> bool:
    """Send a recurring build failure to the architect. True if it was routed.

    "Retry the implementer" is the wrong response when the implementer is
    faithfully writing what the design told it to. The design is re-read
    unchanged on every attempt, so those errors cannot self-correct — they
    just consume the budget.

    Bounded on both sides: the architect must exist and still be within
    MAX_RETRIES, and the implementer's own budget is left untouched, since
    this attempt was not its fault.
    """
    persistent = build_feedback._persistent_diagnostics(
        db, spec.id, feedback, lookback=BUILD_FAILURE_ARCHITECT_THRESHOLD)
    if not persistent:
        return False

    architects = db.list_tasks_for_spec_by_role(spec.id, "architect")
    architect = architects[0] if architects else None
    if architect is None:
        return False
    if architect.retry_count >= settings.MAX_RETRIES:
        logger.warning("spec %s: %d diagnostic(s) persist but the architect is "
                       "out of revisions (%d/%d) — continuing with the "
                       "implementer", spec.id, len(persistent),
                       architect.retry_count, settings.MAX_RETRIES)
        return False

    survived = "\n".join(f"  - {m}" for m in sorted(persistent))
    note = (
        "## The design cannot be built as written\n\n"
        f"These diagnostics have survived {BUILD_FAILURE_ARCHITECT_THRESHOLD + 1} "
        f"consecutive implementer attempts, across more than one agent, through "
        f"full regeneration of every file:\n\n{survived}\n\n"
        "That is not an implementation slip. The implementer is writing what "
        "this design specifies, and the design is re-read unchanged on every "
        "attempt, so retrying it cannot help.\n\n"
        f"First diagnostic this round:\n\n    {build_reason}\n\n"
        "Revise the design so the code it describes can actually compile in "
        "the target language. Check every type signature, access level and "
        "member reference in the document against the language's rules. Change "
        "only what the diagnostics require — the behavioural invariants in this "
        "design have already been reviewed and approved.\n\n"
        f"{feedback}"
    )
    try:
        (spec_dir / "design_review_feedback.md").write_text(note)
    except OSError as e:
        logger.warning("spec %s: could not persist build-failure feedback for "
                       "the architect: %s", spec.id, e)
        return False

    common._anomaly(db, spec, task, "implementer", routed_to="architect",
             reason="persistent_build_diagnostics", persistent=sorted(persistent)[:8],
             diagnostic=build_reason[:200])
    db.increment_task_retry(architect.id)
    db.update_task_status(architect.id, TaskStatus.PENDING)
    # DEV-652: the AGENT_RAN row above says where the work was routed; this
    # says the architect was CHARGED for it. Only the second is in the stream
    # the rotation and the taxonomy read, and only the second makes "these
    # diagnostics are invariant across attempts" legible after the fact —
    # which is exactly the judgement DEV-631 has to make.
    _outcome.record_local_charge(
        db, spec, db.get_task(architect.id), _outcome.Failure(
            _outcome.FailureClass.BUILD_FAILURE, "architect", "build_check",
            f"{len(persistent)} diagnostic(s) survived "
            f"{BUILD_FAILURE_ARCHITECT_THRESHOLD + 1} attempts: "
            f"{sorted(persistent)[0][:200]}",
            phase="persistent_build_diagnostics"),
        f"routed from the implementer; {len(persistent)} persistent")
    # The implementer re-runs after the new design; its budget is untouched.
    db.update_task_status(task.id, TaskStatus.PENDING)
    logger.warning("spec %s: %d diagnostic(s) survived %d consecutive attempts "
                   "— returning to the architect (revision %d/%d) instead of "
                   "retrying the implementer: %s", spec.id, len(persistent),
                   BUILD_FAILURE_ARCHITECT_THRESHOLD + 1,
                   architect.retry_count + 1, settings.MAX_RETRIES,
                   sorted(persistent)[0][:90])
    return True
