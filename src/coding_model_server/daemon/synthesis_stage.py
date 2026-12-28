"""Synthesis: merging failed implementer attempts into one candidate when retries run out.

Moved out of orchestrator_daemon.py (DEV-1007).
"""
from __future__ import annotations

import logging
import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from coding_model_autonomous import (
    Database,
    EventKind,
    GateStatus,
    GateType,
    TaskStatus,
)
from coding_model_autonomous.models import Spec
from coding_model_autonomous import (
    citations, gate_output, languages, settings,
)
from coding_model_autonomous.retry_policy import (
    _PRESERVE_ON_RETRY,
    _read_retry_attempts,
    _snapshot_retry,
    snapshot_phase,)
from coding_model_autonomous.parsers import (
    _strip_thinking,
    parse_implementer_response,
    ParseError,
)
from coding_model_autonomous.messages import (
    build_synthesis_message,
    build_synthesis_repair_message,
    implementer_max_tokens_for,
    whole_file_emission_tokens,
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
from coding_model_server.daemon import build_check
from coding_model_autonomous.thinking import unwritable_tags
from coding_model_autonomous.workspace import (
    ATTEMPT_ROLES, REFUSALS, ArtifactLedger,
    artifact_path, write_text_nofollow,
)
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous import diagnostics as _diagnostics
from coding_model_autonomous import context as _context
from coding_model_autonomous import declaration_diff
from coding_model_autonomous import _http
from coding_model_autonomous.outcome import (
    Failure, FailureClass, classify_exception, classify_model_output,
)

logger = logging.getLogger("orchestrator")




# Synthesis has its own roster entry (DEV-900), today on the same model as
# deep_reviewer, so a reviewer repoint cannot change it by accident.
_SYNTHESIS_AGENT = os.getenv("AUTONOMOUS_SYNTHESIS_AGENT", "synthesizer")


# A synthesized artifact failing only a small minority of tests gets ONE
# targeted repair round before the spec fails (DEV-406 — spec_96d7e07f's
# synthesis scored 15/17 and hard-failed a 2h47m run). >1.0 disables.
_SYNTHESIS_REPAIR_MIN_RATE = float(
    os.getenv("AUTONOMOUS_SYNTHESIS_REPAIR_MIN_RATE", "0.8"))


def _collect_rejection_notes(db: Database, spec_id: str) -> list[str]:
    """Human reviewer notes from rejected CODE_REVIEW gates, oldest first.

    Skips the synthetic gates the daemon answers itself (parse-failure and
    build-failure retries): their content is compiler or parser output that
    already travels with each attempt's test summary, and repeating it here
    would crowd out the human judgement this is for.
    """
    notes = []
    for gate in db.list_gates_for_spec(spec_id, GateType.CODE_REVIEW):
        if gate.status is not GateStatus.REJECTED or not gate.reviewer_notes:
            continue
        if (gate.prompt_md or "").startswith("## Automated"):
            continue
        notes.append(gate.reviewer_notes)
    return notes


def _repair_verdict(repair_passed: bool, pre_diags: list, post_diags: list,
                    new_classes: list, protected_files) -> "tuple[bool, list]":
    """Keep the synthesis repair, or roll it back? (DEV-541)

    Returns ``(improved, protected symbols the repair collided with)``.

    The count of diagnostic OCCURRENCES is the criterion, not the set of
    distinct messages: a dropped import emits many diagnostics repeating one
    message, so a deduplicated set barely moves while the build collapses.

    New diagnostic classes are reported rather than vetoed, because vetoing
    them over-rejects — a repair going 12 → 1 is obviously good even though its
    single survivor is new.

    The exception, added after run 10: a new class naming a symbol declared in
    a PROTECTED file vetoes the repair whatever the count did. Run 10's repair
    went 8 → 7 and was kept, when what it had actually done was invent a file
    redeclaring `Field` from the protected scaffold. Every one of those 7
    diagnostics was its own doing and none was reachable — the file it collided
    with is one the pipeline may not edit, so no later attempt could resolve
    it. A lower count does not make an unrecoverable build progress.
    """
    symbols: set = set()
    for path, content in (protected_files or []):
        symbols |= languages.declared_types(path, content)
    poisoned = sorted(
        {sym for sym in symbols for cls in new_classes
         if re.search(rf"\b{re.escape(sym)}\b", cls)})
    improved = repair_passed or (len(post_diags) < len(pre_diags)
                                 and not poisoned)
    return improved, poisoned


def _run_synthesis(db: Database, spec: Spec, impl_task, spec_dir: Path,  # noqa: C901
                   framework: str, framework_opts: dict) -> tuple[bool, str]:
    """settings.MAX_RETRIES escape hatch: synthesize the union of correct behaviors
    across all rotation attempts, then re-run the test phase against the
    synthesized output.

    Returns (passed, test_output): passed is True only if synthesis produced
    output and its tests passed the structural guard. Caller decides what to
    do with the verdict.
    """
    attempts = _read_retry_attempts(spec_dir)
    if not attempts:
        logger.warning("spec %s: synthesis skipped — no retry history", spec.id)
        return False, ""

    spec_md_path = spec_dir / spec.source_md_path
    design_md_path = spec_dir / "design.md"
    spec_md = spec_md_path.read_text() if spec_md_path.exists() else ""
    design_md = design_md_path.read_text() if design_md_path.exists() else ""

    # DEV-433: when the attempts were rejected at the gate rather than by a
    # failing test run, the reviewer's notes are the single most useful input
    # synthesis can have — they say which attempt got which part right, which
    # is exactly the judgement the merge needs and cannot recover from the
    # code alone.
    review_notes = _collect_rejection_notes(db, spec.id)

    logger.info("spec %s: synthesis from %d attempts (%d reviewer notes) "
                "via agent=%s", spec.id, len(attempts), len(review_notes),
                _SYNTHESIS_AGENT)

    # DEV-552: fetched once for the whole synthesis phase — the merge prompt,
    # the repair prompt, and both collision checks all use the same list.
    protected_files = planning._protected_files_soft(db, spec, spec_md, role="synthesizer")

    # DEV-553: attempts written against a design the architect has since
    # revised carry an API a reviewer already struck. Mark them rather than
    # drop them — run 10 had only ONE attempt against the final design, so
    # filtering would have left nothing to merge.
    # Digest the FILE, matching how _read_retry_attempts digests each
    # snapshot's copy — hashing the decoded-then-re-encoded string instead
    # would make every attempt look superseded the moment the file held a
    # byte that did not round-trip.
    current_design_digest = ""
    if design_md_path.is_file():
        try:
            current_design_digest = hashlib.sha1(
                design_md_path.read_bytes()).hexdigest()[:12]
        except OSError:
            pass
    stale_n = sum(1 for a in attempts
                  if a.get("design_digest")
                  and a["design_digest"] != current_design_digest)
    if stale_n:
        logger.info("spec %s: %d of %d synthesis attempts were written "
                    "against a superseded design — marked in the prompt "
                    "(DEV-553)", spec.id, stale_n, len(attempts))

    # Synthesis merges every attempt's files into one final response — the same
    # single-call emit-everything constraint as the implementer, so it gets the
    # same design-scaled budget instead of the old hardcoded 16000 (which made
    # the merge step the most truncation-prone call in the pipeline).
    synth_max_tokens = implementer_max_tokens_for(design_md)
    # DEV-572: the merge prompt grows linearly with the attempt count and the
    # server (correctly) refuses an oversized body with a 413 — which used to
    # fail the spec on a transport error 31 seconds after the last attempt.
    # A size rejection is a retry-with-less condition: shed attempts (stale-
    # design ones first per DEV-553, then oldest) until the call fits or a
    # single attempt is also refused.
    def _synthesis_prompt(corpus, reference, omitted=None):
        return build_synthesis_message(
            spec_md, design_md, corpus,
            review_notes=review_notes,
            reference_files=reference,
            current_design_digest=current_design_digest,
            omitted_reference=omitted)

    # DEV-633: shed by the sum rather than by discovering a 413. The corpus is
    # the lowest-priority section — an attempt is recoverable from the ledger,
    # the protected scaffold is not (DEV-552: synthesis is the LAST generation
    # of the run, and run 10 died here inventing a file that redeclared a type
    # it had never been shown). Within the corpus the shed order is DEV-553's:
    # superseded designs first, then oldest, so what survives is the newest
    # work against the current design.
    indexed = list(enumerate(attempts))

    def _shed_last(pair) -> tuple:
        i, att = pair
        stale = bool(current_design_digest and att.get("design_digest")
                     and att["design_digest"] != current_design_digest)
        return (stale, -i)

    # The section is allocated in KEEP order (newest against the current
    # design first) and rebuilt in prompt order below, so what the allocator
    # sheds is what DEV-553 would have shed.
    corpus = [(str(i), budgeting._attempt_chars(att))
              for i, att in sorted(indexed, key=_shed_last)]
    synth_alloc = budgeting._prompt_budget(
        spec.id, "synthesizer",
        fixed_chars=budgeting._message_chars(_synthesis_prompt([], [])),
        completion_tokens=synth_max_tokens, agent=_SYNTHESIS_AGENT,
        sections=[
            _context.Section(_context.SECTION_PROTECTED, list(protected_files or []),
                             settings.PROTECTED_FILES_MAX_CHARS),
            _context.Section("attempts", corpus,
                             settings.PRIOR_ARTIFACTS_MAX_CHARS),
        ])
    keep_idx = {int(k) for k, _ in synth_alloc.files("attempts")}
    kept = [att for i, att in indexed if i in keep_idx]
    if len(kept) < len(attempts):
        logger.warning(
            "spec %s: the synthesis corpus does not fit %r — merging %d of %d "
            "attempt(s), superseded designs shed first (DEV-633/DEV-553)",
            spec.id, synth_alloc.agent, len(kept), len(attempts))
    if not kept:
        # Every attempt shed: the merge has nothing to merge. Keep the newest
        # one so synthesis is still a repair pass rather than a blind rewrite.
        kept = attempts[-1:]
    protected_files = synth_alloc.files(_context.SECTION_PROTECTED)
    omitted_protected = synth_alloc.not_shown(_context.SECTION_PROTECTED)

    meta: dict = {}
    raw = None
    while True:
        messages = _synthesis_prompt(kept, protected_files, omitted_protected)
        meta = {}
        try:
            raw = _http.call_agent("implementer", messages, agent=_SYNTHESIS_AGENT,
                             max_tokens=synth_max_tokens, meta=meta)
            break
        except Exception as exc:
            # Backstop: the allocator's chars/token estimate is a guess and
            # the admission layer is the authority. A 413 that survives the
            # budget still sheds rather than failing the merge (DEV-572).
            if "413" in str(exc) and len(kept) > 1:
                stale = [a for a in kept
                         if a.get("design_digest")
                         and a["design_digest"] != current_design_digest]
                kept.remove(stale[0] if stale else kept[0])
                logger.warning(
                    "spec %s: synthesis prompt too large (413) — retrying "
                    "with %d of %d attempt(s)", spec.id, len(kept),
                    len(attempts))
                continue
            logger.error("spec %s: synthesis call failed: %s", spec.id, exc)
            # DEV-629: the merge was never judged — not a synthesis failure.
            raise core.SynthesisNoVerdict(
                classify_exception(exc, role="synthesizer", phase="synthesis"))
    common._note_truncation(db, spec, impl_task, "synthesizer", meta, synth_max_tokens)

    result = parse_implementer_response(raw)
    if isinstance(result, ParseError):
        logger.error("spec %s: synthesis response unparseable: %s",
                     spec.id, result.reason)
        no_verdict = classify_model_output(
            raw, meta, role="synthesizer", parse_reason=result.reason,
            strip_thinking=_strip_thinking, phase="synthesis")
        if no_verdict is not None and \
                no_verdict.outcome is _outcome.Outcome.NO_VERDICT:
            raise core.SynthesisNoVerdict(no_verdict)
        return False, ""

    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=impl_task.id,
                    payload={"role": "synthesizer",
                             "attempts": len(kept),
                             "attempts_total": len(attempts),
                             "files": len(result.files),
                             **agent_event_fields(meta)})

    # Wipe the live attempt so synthesis doesn't collide with it. Snapshot
    # first so we keep the corpus.
    _snapshot_retry(spec_dir, retry_index=len(attempts) - 1
                    if attempts and attempts[-1]["agent"] == "current"
                    else len(attempts))
    for path in spec_dir.iterdir():
        if path.name in _PRESERVE_ON_RETRY or path.name == "retry_history":
            continue
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError:
            pass

    result.files = build_check._normalize_generated_files(
        db, spec, impl_task, result.files, "synthesizer",
        protected_files=protected_files)
    # DEV-636 / DEV-642: judged against the repository baselines the ledger
    # kept through every wiped attempt — a 61-line daemon in place of 6,130
    # lines is refused here, before any test can call it green.
    result.files, _synth_outcomes = core._write_role_files(
        db, spec, impl_task, spec_dir, result.files, role="synthesizer",
        retry=impl_task.retry_count)
    logger.info("spec %s: synthesis wrote %d files", spec.id, len(result.files))

    tests_passed, test_output = reviewer_stage._run_tests_with_guard(
        spec.id, spec_dir, framework, framework_opts,
        output_label="Original test runner output:",
        fail_log=("spec %s: synthesis test_output failed structural "
                  "validation (%s); forcing tests_passed=False to block "
                  "hallucinated PASS"),
    )
    try:
        write_text_nofollow(spec_dir / "test_output.txt", test_output)
    except OSError:
        pass
    # DEV-755: the repair below overwrites test_output.txt in place and, on a
    # rollback, restores the files underneath it. Capture synthesis as it
    # stands NOW or nothing of it survives the repair either way.
    snapshot_phase(spec_dir, "synthesis")
    logger.info("spec %s: synthesis test result: %s (%d chars)",
                spec.id, "PASS" if tests_passed else "FAIL", len(test_output))
    if tests_passed:
        return True, test_output

    # A near-miss gets ONE targeted repair round before the spec fails
    # (DEV-406). Bounded strictly: one extra agent call, only above the
    # pass-rate threshold, and a converted pass still flows through the
    # caller's release_approval gate exactly like a first-try synthesis
    # pass — never straight to DONE.
    #
    # DEV-469: a build failure produces no runner summary, so the pass rate is
    # unmeasurable and this used to skip the repair entirely — inverting the
    # intent, because a synthesis that fails to compile is usually *nearer* to
    # right than one that compiles and fails a third of its assertions. It is a
    # type or syntax slip, not a behavioural misunderstanding. That mattered
    # more once DEV-433 made synthesis reachable from build-driven exhaustion,
    # since every failure arriving that way is a build failure by construction.
    # Observed on spec_cc7dd609: synthesis died on two one-line type errors
    # with no repair attempted.
    report = _diagnostics.read(
        test_output, framework, passed=tests_passed,
        protected_paths=(framework_opts or {}).get("protected_paths"))
    rate = report.pass_rate
    build_failed = report.build_failure
    # DEV-547: the unmeasurable case is not always unexplained. Run 9 of
    # spec_9ff962b9 compiled, started all 19 tests and trapped — no summary, so
    # no pass rate, and no compiler error either — while the compiler had named
    # the defect as a warning on the exact line. Consulted only when nothing
    # failed to compile, since a real diagnostic is better feedback.
    warning_blocking: list = []
    if not build_failed and build_check.BLOCK_ON_BUILD_WARNINGS:
        warning_blocking = [w for w in report.warnings if w.blocking]
    if rate is None and build_failed:
        logger.info("spec %s: synthesis failed to build (%s) — one targeted "
                    "repair round", spec.id, build_failed)
    elif rate is None and warning_blocking:
        logger.info("spec %s: synthesis produced no test summary and no "
                    "compiler diagnostic, but %d blocking warning(s) on "
                    "generated code — one targeted repair round: %s",
                    spec.id, len(warning_blocking),
                    "; ".join(f"{w.located()} {w.message}"
                              for w in warning_blocking[:3]))
    elif rate is None:
        # No summary, no compiler diagnostic and nothing the compiler objected
        # to: the runner itself is suspect, which is the hallucinated-PASS case
        # the structural guard handles. Repairing generated code cannot fix
        # that, so do not spend the call.
        logger.info("spec %s: synthesis failure not measurable and shows no "
                    "compiler diagnostic — no repair round", spec.id)
        return tests_passed, test_output
    elif rate < _SYNTHESIS_REPAIR_MIN_RATE:
        logger.info("spec %s: synthesis %.0f%% pass, below the %.0f%% repair "
                    "threshold — no repair round", spec.id, rate * 100,
                    _SYNTHESIS_REPAIR_MIN_RATE * 100)
        return tests_passed, test_output
    else:
        logger.info("spec %s: synthesis near-miss (%.0f%% pass) — one targeted "
                    "repair round", spec.id, rate * 100)
    # DEV-522: tell the repair which kind of failure it is looking at. With
    # `rate is None` there are now two ways to be here — failed to build, or
    # DEV-547's compiled-but-contradicted — and `build_failed` separates them,
    # since the warning branch is only reachable when it is falsy. The two
    # early returns above have already discarded the unexplained and
    # far-from-passing cases. Both existing prompts stay byte-identical.
    # DEV-767: the located diagnostics, mapped onto the synthesized files.
    # Only a BUILD failure cites lines; a near-miss test failure does not, and
    # the filter below is a no-op without citations.
    cited = (_diagnostics.located_diagnostics(
                 test_output, [p for p, _ in result.files])
             if rate is None and build_failed else [])
    repair_messages = build_synthesis_repair_message(
        spec_md, design_md, result.files,
        reviewer_stage._extract_actionable_test_output(test_output, framework),
        build_diagnostic=build_failed if rate is None else None,
        warning_diagnostic=(build_feedback._format_build_warnings(warning_blocking)
                            if rate is None and not build_failed
                            and warning_blocking else None),
        reference_files=protected_files,
        cited_diagnostics=cited,
    )
    repair_meta: dict = {}
    try:
        repair_raw = _http.call_agent("implementer", repair_messages,
                                agent=_SYNTHESIS_AGENT,
                                max_tokens=synth_max_tokens, meta=repair_meta)
    except Exception as exc:
        # DEV-651: `return False, test_output` used to fall through here, and
        # that is the signature of "the tests failed" — so a dead server on
        # the LAST model call of the run was charged to the implementer as a
        # verdict and ended the spec. The merge call above has asked the
        # DEV-629 question since it landed; the repair was never brought
        # along. A no-verdict requeues and the escape hatch tries again.
        logger.error("spec %s: synthesis repair call failed: %s", spec.id, exc)
        raise core.SynthesisNoVerdict(
            classify_exception(exc, role="synthesis_repair", phase="repair"))
    common._note_truncation(db, spec, impl_task, "synthesis_repair", repair_meta,
                     synth_max_tokens)
    repair = parse_implementer_response(repair_raw)
    if isinstance(repair, ParseError):
        logger.warning("spec %s: synthesis repair unparseable (%s) — keeping "
                       "the original failure", spec.id, repair.reason)
        return False, test_output

    # DEV-767: cite-or-refuse. Run 48's repair rewrote the renderer while all
    # 14 diagnostics sat in the test file; run 47's left the one cited line
    # alone and changed four others. Blocks for uncited files are dropped,
    # and a repair that changes no cited line is not worth the Mac round trip
    # — the verdict would be "not improved" by construction.
    cited_before: dict = {}
    for rel_path, _ in repair.files:
        try:
            target = artifact_path(spec_dir, rel_path)
        except ValueError:
            continue
        cited_before[rel_path] = (
            target.read_text() if target.is_file() else None)
    cite = citations.filter_repair_to_cited(repair.files, cited_before, cited)
    if cite.dropped:
        logger.warning("spec %s: synthesis repair emitted %d file(s) no "
                       "diagnostic cites — dropped: %s", spec.id,
                       len(cite.dropped), ", ".join(cite.dropped))
    if cite.refuse():
        logger.warning("spec %s: synthesis repair changed no cited line "
                       "(cited: %s; untouched: %s) — not built, keeping the "
                       "original failure", spec.id,
                       ", ".join(sorted({d.located() for d in cited}))[:400],
                       ", ".join(cite.untouched))
        db.record_event(EventKind.AGENT_RAN, spec_id=spec.id,
                        task_id=impl_task.id,
                        payload={"role": "synthesis_repair",
                                 **agent_event_fields(repair_meta),
                                 "trigger": "build_failure",
                                 "files_offered": len(result.files),
                                 "files_changed": 0,
                                 "refused": "no_cited_line_touched",
                                 "cited": [d.located() for d in cited][:40],
                                 "dropped_paths": cite.dropped,
                                 "untouched_paths": cite.untouched,
                                 "emitted_paths": [p for p, _ in repair.files]})
        # Keep the refused proposal inspectable (DEV-755's retention), then
        # leave the synthesis state exactly as it was.
        try:
            snap = spec_dir / "retry_history" / "synthesis_repair"
            snap.mkdir(parents=True, exist_ok=True)
            for rel_path, content in repair.files:
                if rel_path not in cited_before:
                    continue  # failed the traversal check above
                dest = snap / "refused" / rel_path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content)
            (snap / "repair_verdict.json").write_text(json.dumps({
                "repair_passed": False, "improved": False, "poisoned": [],
                "rolled_back": True, "refused": "no_cited_line_touched",
                "cited": [d.located() for d in cited][:40],
                "dropped_paths": cite.dropped,
                "untouched_paths": cite.untouched,
                "pre_repair_diagnostics": len(_diagnostics.attributed_diagnostics(test_output)),
                "post_repair_diagnostics": None}, indent=2))
        except OSError as exc:
            logger.warning("spec %s: could not snapshot the refused repair (%s)",
                           spec.id, exc)
        return False, test_output
    repair.files = cite.kept

    # DEV-541: the repair is a proposal, not a commit. Snapshot every path it
    # is about to touch, so a repair that comes back worse can be undone. This
    # is the last operation before the spec dies — whatever sits on disk when
    # this returns is what the run is judged on and what any later replay
    # reads — which makes it the least defensible place to keep unverified
    # output. Run 8 went 3 diagnostics → 14 here, and the 14 were what
    # survived. Note the parse-failure branch just above already declines to
    # overwrite on a bad repair; this extends the same care to a repair that
    # parses cleanly and is simply worse.
    pre_repair_state: dict[str, str | None] = {}
    for rel_path, _ in repair.files:
        try:
            target = artifact_path(spec_dir, rel_path)
        except ValueError:
            continue  # traversal — the write below will reject it too
        pre_repair_state[rel_path] = (
            target.read_text() if target.is_file() else None)
    pre_repair_diags = _diagnostics.attributed_diagnostics(test_output)

    # Overlay only the files the repair emitted; everything else stays.
    repair.files = build_check._normalize_generated_files(
        db, spec, impl_task, repair.files, "synthesis_repair",
        protected_files=protected_files)
    repair.files, _repair_outcomes = core._write_role_files(
        db, spec, impl_task, spec_dir, repair.files, role="synthesis_repair",
        retry=impl_task.retry_count)
    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id,
                    task_id=impl_task.id,
                    payload={"role": "synthesis_repair",
                             **agent_event_fields(repair_meta),
                             # None when the repair was triggered by a build
                             # failure, which has no pass rate to report
                             # (DEV-469) — the reason is recorded instead.
                             "pre_repair_pass_rate": (
                                 round(rate, 3) if rate is not None else None),
                             # DEV-547 adds a third value; keeping the two
                             # existing spellings byte-identical so queries
                             # written against them still work.
                             "trigger": ("build_failure"
                                         if rate is None and build_failed
                                         else "build_warning" if rate is None
                                         else "near_miss"),
                             # DEV-522: this used to be a bare `files` count of
                             # what the repair EMITTED, which reads as what the
                             # repair was GIVEN — the repair is handed every
                             # synthesized file. That ambiguity sent a diagnosis
                             # of run 6 straight into a visibility bug that does
                             # not exist, so record both sides explicitly.
                             "files_offered": len(result.files),
                             "files_changed": len(repair.files),
                             "changed_paths": [p for p, _ in repair.files]})
    # `test_output` still holds the PRE-repair failure; the repair's own result
    # goes to a separate name so the rollback below has something to return.
    repair_passed, repair_output = reviewer_stage._run_tests_with_guard(
        spec.id, spec_dir, framework, framework_opts,
        output_label="Post-repair test runner output:",
        fail_log=("spec %s: post-repair test_output failed structural "
                  "validation (%s); forcing tests_passed=False"),
    )
    post_repair_diags = _diagnostics.attributed_diagnostics(repair_output)
    new_classes = sorted(set(post_repair_diags) - set(pre_repair_diags))

    # Keep the repair if it passed, or if it strictly reduced the number of
    # diagnostics. Anything else — more of them, or the same count rearranged —
    # is not evidence of progress, and the spec fails either way, so the state
    # with fewer known defects is the one worth keeping.
    #
    # Count occurrences, NOT distinct messages. A dropped import produces many
    # diagnostics repeating one message, so the deduplicated set barely moves
    # while the build collapses — run 8's repair output is 27 diagnostics from
    # 6 distinct messages. Comparing sets would have rolled that particular
    # case back too (6 > 3), but only by luck: a regression whose errors all
    # share a single message reads as an improvement, and there is a test
    # pinning exactly that shape.
    #
    # DEV-541 originally specified "more diagnostics OR any new class". That
    # over-rejects: a repair going 12 → 1 would be discarded merely because the
    # single survivor is new, which is plainly the wrong call. The count is the
    # criterion; new classes are reported, not vetoed.
    #
    # …with one exception, added after run 10 produced the mirror case. That
    # repair went 8 → 7, so count-only KEPT it — while what it had actually
    # done was invent a file redeclaring `Field`, a type owned by a protected
    # scaffold. Every one of those 7 diagnostics was the repair's own doing,
    # and none of them was reachable: the file it collided with is one the
    # pipeline may not edit, so no later attempt could have resolved it either.
    #
    # So a new diagnostic class that names a symbol declared in a protected
    # file vetoes the repair regardless of the count. That is narrow on
    # purpose — it does not touch the 12 → 1 case, whose new class is about
    # ordinary generated code — and it keys on the one property that makes a
    # regression permanent rather than merely bad.
    improved, poisoned = _repair_verdict(
        repair_passed, pre_repair_diags, post_repair_diags, new_classes,
        protected_files)

    # DEV-755: snapshot the repair AS IT STANDS, before the rollback below
    # restores the pre-repair files over it. A rolled-back repair is exactly
    # the one nobody can inspect afterwards, and exactly the one whose verdict
    # is most likely to be wrong — run 45's was rolled back by a comparison
    # that could not see its own diagnostics.
    snapshot_phase(spec_dir, "synthesis_repair")
    # test_output.txt still holds SYNTHESIS's run at this point — the repair's
    # is only written further down, after the rollback. Put the repair's own
    # output into its snapshot explicitly, or the directory would carry the
    # previous phase's build and read as if the repair produced it.
    try:
        snap = spec_dir / "retry_history" / "synthesis_repair"
        write_text_nofollow(snap / "test_output.txt", repair_output)
        # And the verdict itself. The files say what the repair did; only this
        # says what the gate decided about it, and on a rollback the decision
        # is the thing under suspicion.
        (snap / "repair_verdict.json").write_text(json.dumps({
            "repair_passed": repair_passed,
            "improved": improved,
            "poisoned": poisoned,
            "rolled_back": not improved,
            "pre_repair_diagnostics": len(pre_repair_diags),
            "post_repair_diagnostics": len(post_repair_diags),
            "new_diagnostic_classes": sorted(new_classes),
            # names only: these are (path, content) pairs, and the
            # contents would be the whole protected scaffold.
            "protected_files": sorted(f[0] for f in protected_files),
        }, indent=2))
    except (OSError, TypeError, ValueError):
        pass

    if not improved:
        for rel_path, previous in pre_repair_state.items():
            try:
                target = artifact_path(spec_dir, rel_path)
            except ValueError:
                continue
            if previous is None:
                target.unlink(missing_ok=True)  # the repair invented this file
            else:
                ArtifactLedger.open(db, spec, spec_dir).restore(
                    rel_path, previous, role="synthesis_repair",
                    task_id=impl_task.id, retry=impl_task.retry_count)
        repair_passed, repair_output = False, test_output

    db.record_event(EventKind.TEST_RAN, spec_id=spec.id, task_id=impl_task.id,
                    payload={"phase": "synthesis_repair",
                             "passed": repair_passed,
                             "errors_before": len(pre_repair_diags),
                             "errors_after": len(post_repair_diags),
                             "new_diagnostic_classes": new_classes,
                             # DEV-541: which protected symbols the repair
                             # collided with, empty when none. A rollback with
                             # a non-empty list is a different animal from one
                             # that merely failed to reduce the count.
                             "protected_symbols_hit": poisoned,
                             "rolled_back": not improved})

    try:
        write_text_nofollow(spec_dir / "test_output.txt", repair_output)
    except OSError:
        pass

    if repair_passed:
        outcome = "PASS"
    elif improved:
        outcome = (f"FAIL — repair improved the build "
                   f"({len(pre_repair_diags)} → {len(post_repair_diags)} "
                   f"diagnostics) but the suite still fails")
    elif poisoned:
        outcome = (f"FAIL — repair reduced the count "
                   f"({len(pre_repair_diags)} → {len(post_repair_diags)} "
                   f"diagnostics) but collided with protected symbol(s) "
                   f"{', '.join(poisoned)}; rolled back to the pre-repair "
                   f"state. A collision with a file the pipeline may not edit "
                   f"is unrecoverable, so a lower count does not make it "
                   f"progress")
    elif not pre_repair_diags and not post_repair_diags:
        # DEV-755: zero on BOTH sides of a failing build is not a verdict about
        # the repair — it means nothing parsed. Saying "did not improve" there
        # reports the instrument's blindness as a finding about the code, which
        # is what sent run 45's post-mortem down the wrong path. The rollback
        # still happens (an unmeasured repair is not evidence of progress), but
        # it says which of the two it is.
        outcome = ("FAIL — repair NOT MEASURABLE: the build failed but no "
                   "attributed diagnostics parsed on either side, so nothing "
                   "here compares the repair against the original. Rolled back "
                   "for lack of evidence, not for lack of improvement — treat "
                   "this as an instrument failure and check the build output "
                   "format before reading anything into it")
    else:
        outcome = (f"FAIL — repair did not improve the build "
                   f"({len(pre_repair_diags)} → {len(post_repair_diags)} "
                   f"diagnostics); rolled back to the pre-repair state")
    logger.info("spec %s: synthesis repair result: %s", spec.id, outcome)
    if new_classes:
        logger.info("spec %s: repair introduced %d diagnostic class(es) not "
                    "seen before it ran: %s", spec.id, len(new_classes),
                    "; ".join(new_classes[:3]))
    return repair_passed, repair_output


def _synthesis_cannot_emit(db: Database, spec: Spec,
                           spec_dir: Path) -> "Failure | None":
    """Terminal Failure when synthesis provably cannot produce its answer.

    Synthesis and its repair emit whole `<<<FILE:>>>` blocks — they never got
    the implementer's edit mode (DEV-581) — so an existing file costs its full
    size in OUTPUT tokens. When the files the merge must reproduce need more
    of the budget than it has, every possible response is a stub: run 28 asked
    for a 145,825-char executor.py inside 32,000 tokens, and DEV-636's shrink
    guard duly refused the 484-line and then the 156-line answer, 77 minutes
    after the dispatch. Manifest mode settles the same arithmetic up front
    with MANIFEST_WHOLE_FILE_MAX_CHARS (DEV-604); this is its counterpart for
    the escape hatch. Says the numbers so the operator sees the arithmetic
    rather than a stub refusal an hour later (DEV-649).
    """
    if settings.SYNTHESIS_EMIT_HEADROOM <= 0:
        return None
    spec_md_path = spec_dir / spec.source_md_path
    spec_md = spec_md_path.read_text() if spec_md_path.exists() else ""
    design_path = spec_dir / "design.md"
    design_md = design_path.read_text() if design_path.exists() else ""
    budget = implementer_max_tokens_for(design_md)
    allowed = int(budget * settings.SYNTHESIS_EMIT_HEADROOM)
    try:
        view = planning._spec_context(db, spec, spec_md, role="synthesizer").select(
            "synthesizer", planned=core._planned_implement_outputs(spec))
    except Exception as exc:   # a context problem must not mask the merge
        logger.warning("spec %s: could not size the synthesis emission (%s) — "
                       "dispatching anyway", spec.id, exc)
        return None
    planned = set(core._planned_implement_outputs(spec))
    must_emit = [(p, c) for p, c in view.existing_files if p in planned]
    if not must_emit:
        return None
    tagged = [p for p, c in must_emit if unwritable_tags(c)]
    if tagged:
        detail = (
            f"synthesis cannot emit its own answer: {', '.join(tagged)} hold(s) "
            f"think or tool-call tags that no model can write, and synthesis "
            f"re-emits a file whole, so they would come back corrupted "
            f"(DEV-1069)")
        logger.error("spec %s: %s", spec.id, detail)
        common._anomaly(db, spec, None, "synthesizer",
                        anomaly="unwritable_tags_refused", paths=tagged)
        return Failure(FailureClass.SYNTHESIS_FAILED, "synthesizer", "daemon",
                       detail, extra={"paths": tagged})
    needed = whole_file_emission_tokens(must_emit)
    if needed <= allowed:
        return None
    biggest = max(must_emit, key=lambda pc: len(pc[1]))
    detail = (
        f"synthesis cannot emit its own answer: re-emitting "
        f"{len(must_emit)} existing planned output(s) whole needs ~{needed} "
        f"output tokens and the budget is {budget} "
        f"({allowed} after the {settings.SYNTHESIS_EMIT_HEADROOM:g} emission "
        f"headroom). Largest is `{biggest[0]}` at {len(biggest[1])} chars. "
        f"Synthesis has no edit mode, so every response it could give would "
        f"be a fragment the shrink guard refuses (DEV-649)")
    logger.error("spec %s: %s", spec.id, detail)
    common._anomaly(db, spec, None, "synthesizer", anomaly="synthesis_emission_over_budget",
             needed_tokens=needed, allowed_tokens=allowed, max_tokens=budget,
             paths=[p for p, _ in must_emit])
    return Failure(FailureClass.SYNTHESIS_FAILED, "synthesizer", "daemon",
                   detail, extra={"needed_tokens": needed,
                                  "allowed_tokens": allowed})


def _rewritten_declarations(db: Database, spec: Spec, impl_task) -> list:
    """Top-level declarations the synthesized files changed against the
    repository version that the spec did not ask to change, recorded as an
    anomaly when there are any.

    Compared against the content the context stage already holds, so it costs
    no runner call. A failure here must not cost the run its synthesis: the
    check reports, it does not judge.
    """
    try:
        spec_dir = db.spec_dir(spec.id)
        spec_md_path = spec_dir / spec.source_md_path
        spec_md = spec_md_path.read_text() if spec_md_path.exists() else ""
        view = planning._spec_context(db, spec, spec_md, role="synthesizer").select(
            "synthesizer", planned=core._planned_implement_outputs(spec))
        ledger = ArtifactLedger.open(db, spec)
        written = ledger.contents(ledger.landed_paths(
            roles=("synthesizer", "synthesis_repair")))
        found = declaration_diff.rewrites(dict(view.existing_files), written, spec_md)
    except Exception as exc:
        logger.warning("spec %s: could not compare the synthesized files' "
                       "declarations with the repository version (%s)",
                       spec.id, exc)
        return []
    if found:
        common._anomaly(db, spec, impl_task, "synthesizer",
                        anomaly="synthesis_rewrote_declarations",
                        files=declaration_diff.event_payload(found),
                        retry=impl_task.retry_count)
        logger.warning(
            "spec %s: synthesis rewrote %d declaration(s) the spec did not "
            "ask to change, in %s", spec.id,
            sum(len(f.outside) for f in found),
            ", ".join(f.path for f in found))
    return found


def _synthesize_or_fail(db: Database, spec: Spec, impl_task, reviewer_task,
                        feedback: str) -> "Failure | None":
    """The exhaustion escape hatch (DEV-433). Runs synthesis and either
    opens the release gate (None) or returns the terminal Failure. A
    synthesis call that produced no verdict is disposed of on the reviewer
    task and returns None — the spec stays alive."""
    logger.info("spec %s: max retries (%d) exhausted — attempting synthesis",
                spec.id, settings.MAX_RETRIES)
    # DEV-649: before the most expensive dispatch in the pipeline, check that
    # it could answer at all.
    cannot = _synthesis_cannot_emit(db, spec, db.spec_dir(spec.id))
    if cannot is not None:
        return cannot
    framework, framework_opts = "pytest", {}
    ts = core._load_plan(spec).get("test_strategy")
    if isinstance(ts, dict):
        framework = ts.get("framework", "pytest")
        framework_opts = {
            k: v for k, v in ts.items()
            if k not in ("framework", "required")
        }
    elif ts is not None:
        logger.warning("spec %s: synthesis: test_strategy is %s, not a mapping; "
                       "defaulting to pytest with no opts",
                       spec.id, type(ts).__name__)

    try:
        synth_passed, synth_output = _run_synthesis(
            db, spec, impl_task, db.spec_dir(spec.id), framework, framework_opts)
    except core.SynthesisNoVerdict as e:
        core._dispose(db, spec, reviewer_task, e.failure)
        return None
    # Recorded whether or not the tests passed: a rewrite that also failed to
    # build never reaches a gate, and the event is then its only trace.
    rewritten = _rewritten_declarations(db, spec, impl_task)
    if synth_passed:
        # DEV-636: 61 lines vs 6,130 must read as a red flag here, and a
        # write the ledger refused must be named — the suite may be green
        # only because the repository's own file filled the gap.
        ledger = ArtifactLedger.open(db, spec)
        synth_paths = ledger.landed_paths(roles=ATTEMPT_ROLES)
        # Synthesis wiped the workspace an earlier build check recorded, so
        # without a record of its own, delivery compares the merged files
        # against that older attempt's hashes and refuses the release.
        tested_payload = {"phase": "synthesis", "passed": True,
                          "retry": impl_task.retry_count}
        build_check._record_tested_manifest(db.spec_dir(spec.id),
                                [(p, "") for p in synth_paths], tested_payload)
        db.record_event(EventKind.TEST_RAN, spec_id=spec.id,
                        task_id=impl_task.id, payload=tested_payload)
        size_block = ledger.size_block(
            synth_paths, "Synthesized files vs the repository version")
        refused = ledger.recent(roles=("synthesizer", "synthesis_repair"),
                                actions=REFUSALS)
        refused_block = ""
        if refused:
            refused_block = (
                "\n\n⚠ **SYNTHESIS WRITES REFUSED** (DEV-642 artifact "
                "ledger) — these files were NOT written; the tests ran "
                "against whatever the repository already holds:\n\n"
                + "\n".join(f"- `{e.requested or e.path}`: {e.action} — "
                             f"{e.detail}" for e in refused) + "\n")
        prompt_md = (
            f"## Release approval: {spec.title}\n\n"
            f"Spec ID: `{spec.id}`\n\n"
            f"**Synthesized after {settings.MAX_RETRIES} failed retries.** This "
            f"output merges the passing behaviors of every rotation "
            f"attempt; tests **PASSED** on it, but it has no reviewer "
            f"verdict.{size_block}"
            f"{declaration_diff.render_block(rewritten)}{refused_block}\n\n"
            f"{gate_output.render_for_gate(synth_output, log_path=planning._test_log_path(db, spec))}\n\n"
            f"Approve to mark this spec as DONE, or reject to fail "
            f"the spec (implementer retries are exhausted).\n"
        )
        # One commit (DEV-919): the implementer closed, the reviewer parked
        # and the gate it is parked on. Apart, a crash between the last two
        # left the reviewer parked on a gate that was never opened.
        with db.transaction():
            db.update_task_status(impl_task.id, TaskStatus.DONE)
            db.block_task_on_gate(
                spec_id=spec.id,
                task_id=reviewer_task.id,
                gate_type=GateType.RELEASE_APPROVAL,
                prompt_md=prompt_md,
            )
        logger.info("spec %s: synthesis PASSED — release_approval gate "
                    "created", spec.id)
        return None

    logger.error("spec %s: synthesis FAILED — marking spec failed", spec.id)
    tail = (synth_output or "").strip().splitlines()
    return Failure(FailureClass.SYNTHESIS_FAILED, "implementer", "tests",
                   f"synthesis failed after {settings.MAX_RETRIES} retries: "
                   f"{tail[-1] if tail else 'no output'}", feedback=feedback)
