"""The architect stage: the design call with its file tools, the design review, and the design gate.

Moved out of orchestrator_daemon.py (DEV-1007).
"""
from __future__ import annotations

import logging
import os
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
    architect_tools, design_testability,
    languages, settings,
)
from coding_model_autonomous.retry_policy import (
    plan_attempt,
    record_attempt_plan,)
from coding_model_autonomous.parsers import (
    _strip_thinking,
    parse_architect_response,
    parse_design_review,
    ParseError,
)
from coding_model_autonomous.messages import (
    build_architect_message,
    build_design_review_message,
)
from coding_model_autonomous._http import (
    agent_event_fields,
)
from coding_model_server.daemon import common
from coding_model_server.daemon import core
from coding_model_server.daemon import budgeting
from coding_model_server.daemon import planning
from coding_model_server.daemon import reviewer_stage
from coding_model_server.daemon import build_check
from coding_model_autonomous.workspace import (
    ArtifactLedger,
)
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous import context as _context
from coding_model_autonomous import _http
from coding_model_autonomous.context import RunnerOutage
from coding_model_autonomous.outcome import (
    Failure, FailureClass, classify_model_output,
)

logger = logging.getLogger("orchestrator")


# DEV-714: let the architect read files it was not served. On by default —
# DEV-702 measured the same marker protocol in eval and the tool-using arm won
# 5-1, and the failure it addresses (designing against an API nobody showed
# the model) has cancelled two specs. The switch is here so it can be turned
# off without a deploy if a live run shows it spending rounds on a tour.
ARCHITECT_TOOLS = os.getenv("AUTONOMOUS_ARCHITECT_TOOLS", "1").lower() not in (
    "0", "false", "no")


def _testability_rounds_used(db: Database, spec_id: str) -> int:
    """How many revisions the testability check has already forced (DEV-545).

    Counted from the check's own prior firings, NOT from `task.retry_count`.
    That counter is shared with human rejections, DEV-468's upstream routing
    and crash recovery, so keying off it made the check retire itself for
    reasons that had nothing to do with it — on run 9 both rounds were spent
    before a human saw any design at all.
    """
    return _outcome.count_own_records(
        db, spec_id, EventKind.AGENT_RAN,
        lambda p: p.get("role") == "testability_check" and bool(p.get("revised")),
        what="revision cap")


def _seams_section_turn(db: Database, spec: Spec, task, convo: "list[dict]",
                        reply: str, design_md: str, findings: list, check,
                        *, agent: "str | None", max_tokens: int,
                        ) -> "tuple[str, list]":
    """Ask for the Criterion Seams section again; the design with it and what is
    still found, or both as they came when the answer is no better (DEV-1118).

    One call in the conversation that wrote the design, so the model has the
    spec, the files and its own reasoning in front of it, and writes a tenth of
    the text. The rest of the design cannot change.
    """
    meta: dict = {}
    ask = design_testability.seams_section_request(findings)
    try:
        answer = _strip_thinking(_http.call_agent(
            "architect",
            [*convo, {"role": "assistant", "content": _strip_thinking(reply)},
             {"role": "user", "content": ask}],
            meta=meta, agent=agent, max_tokens=max_tokens))
        section = design_testability.seams_section(answer)
        fixed = (design_testability.with_seams_section(design_md, section)
                 if section else design_md)
        left = check(fixed) + design_testability.api_gaps(answer)
    except Exception as exc:
        # The design is usable without this call; the gate gets the findings.
        logger.warning("spec %s: asking for the seams section again failed: %s",
                       spec.id, exc)
        return design_md, findings
    gap = any(f.kind == design_testability.KIND_API_GAP for f in left)
    better = gap or len(left) < len(findings)
    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                    payload={"role": "seams_section",
                             "findings_before": len(findings),
                             "findings_after": len(left), "kept": better,
                             "kinds_after": sorted({f.kind for f in left}),
                             **agent_event_fields(meta)})
    logger.info("spec %s: seams section written again — %d finding(s) before, "
                "%d after%s", spec.id, len(findings), len(left),
                "" if better else "; keeping the first version")
    return (fixed, left) if better else (design_md, findings)


def _run_architect(db: Database, spec: Spec, task, spec_dir) -> None:  # noqa: C901
    spec_md = (spec_dir / spec.source_md_path).read_text()
    # On a re-run (a human design rejection, or a design-review rejection #3),
    # feed the failure back so the architect fixes the design instead of
    # regenerating the same document.
    rejection_notes = (_latest_architect_feedback(db, spec, spec_dir)
                       if task.retry_count > 0 else None)
    # DEV-760: a revision reasons over the old design and the feedback before
    # re-deriving the whole document, so it gets more room than a first pass.
    arch_max_tokens = settings.architect_max_tokens(bool(rejection_notes))
    # DEV-631/DEV-530: the architect has one agent, so its levers are the
    # feedback and the prompt; the record says whether a revision round
    # actually carries anything new.
    try:
        planned = record_attempt_plan(db, spec.id, task, plan_attempt(
            db, spec.id, task, role="architect",
            agent=settings.role_to_agent("architect"), feedback=rejection_notes,
            prompt_inputs=(spec_md,),
            strategy=core._load_plan(spec).get("test_strategy"), assignment="fixed"))
        if task.retry_count > 0 and not planned["changed"]:
            logger.warning("spec %s: architect retry %d — %s (DEV-631)",
                           spec.id, task.retry_count, planned["rationale"])
        else:
            logger.info("spec %s: architect attempt %d planned — %s", spec.id,
                        task.retry_count, planned["rationale"])
    except Exception as exc:
        logger.warning("spec %s: architect attempt plan not recorded (%s: %s)",
                       spec.id, type(exc).__name__, exc)
    # The approved plan carries decisions (language, framework, dependency
    # policy, operator clarifications) that override any ambiguity left in
    # spec.md — without it the architect re-derives them from the spec alone
    # (DEV-107). File first, DB copy as fallback; a spec can reach EXECUTING
    # only through plan approval, so absence is worth a warning.
    plan_yaml: "str | None" = None
    try:
        plan_yaml = (spec_dir / "plan.yaml").read_text()
    except OSError:
        plan_yaml = spec.normalized_yaml
    if not plan_yaml:
        logger.warning("spec %s: no plan.yaml on disk or in DB — architect "
                       "runs without plan constraints", spec.id)
    plan_conditions = core._approved_gate_conditions(
        db, spec.id, GateType.PLAN_APPROVAL)
    if plan_conditions:
        logger.info("spec %s: carrying %d chars of plan-approval conditions "
                    "into the architect prompt (DEV-546)",
                    spec.id, len(plan_conditions))
    # DEV-599 / DEV-632: the architect selects from the same context stage
    # as the implementer — a modify-spec designed blind invents APIs
    # (run 16) or refuses to design and asks to examine files (run 20). A
    # runner outage parks the task instead of stripping the protected
    # section and charging the attempt (DEV-544).
    try:
        ctx = planning._spec_context(db, spec, spec_md, role="architect")
        view = ctx.select("architect")
    except RunnerOutage as e:
        build_check._requeue_implement_for_runner_outage(db, spec, task, str(e))
        return
    # DEV-714: the architect may read files for itself. The selection above is
    # made from the plan before anyone reads the spec, and when it is short a
    # file the architect has had exactly two options — invent the API
    # (DEV-698, five attempts, spec cancelled) or refuse to design (run 20).
    # Needs a repository to read from; a greenfield spec has nothing to ask.
    architect_read = ctx.reader()
    use_tools = ARCHITECT_TOOLS and architect_read is not None
    # DEV-698: symbols the editable files call that the whole served set never
    # defines. Computed once from the full context, not from the budget-trimmed
    # render, so a file dropped for size is not reported as undefined.
    unresolved = reviewer_stage._unresolved_for(view)
    # DEV-730: the files the spec says it MODIFIES that this context cannot
    # show. Until now this was a warning in the journal and nothing in the
    # prompt, so the architect could not tell an empty editable section from
    # a spec with nothing to modify. Computed from the full context, like
    # `unresolved` above: a file dropped for budget is a different statement
    # (it is named as not-shown, and it WAS read) and is reported elsewhere.
    unreadable = [(o.path, _context.omission_status(o.reason), o.reason)
                  for o in ctx.unreadable_modifications()]
    if unreadable:
        logger.warning("spec %s: %d declared modification(s) could not be read "
                       "at %s — telling the architect so, by name (DEV-730): %s",
                       spec.id, len(unreadable), ctx.base_ref,
                       ", ".join(p for p, _, _ in unreadable))

    standing_rules = languages.render_target_rules(
        build_check._operator_test_strategy(spec))   # DEV-784

    def _architect_prompt(existing, reference, omitted_e=None, omitted_r=None):
        return build_architect_message(
            spec_md, rejection_notes=rejection_notes, plan_yaml=plan_yaml,
            existing_files=existing, reference_files=reference,
            approval_conditions=plan_conditions,
            omitted_existing=omitted_e, omitted_reference=omitted_r,
            unresolved=unresolved, unreadable=unreadable,
            base_ref=ctx.base_ref, tools=use_tools,
            standing_rules=standing_rules or None)

    # DEV-633: the architect's editable render was the pipeline's one entirely
    # unbudgeted file section — a raw join of every modified file into a model
    # whose whole reply fits in 8000 tokens (DEV-543 watched it spend that
    # budget and return empty). Which architect runs is an eval decision
    # (DEV-99), so the only candidates are the same model at longer windows
    # (DEV-1008): a design whose files the 64K architect cannot hold goes to
    # 160K, then 192K, instead of being refused (DEV-927).
    architect_default = settings.role_to_agent("architect")
    alloc = budgeting._prompt_budget(
        spec.id, "architect",
        fixed_chars=budgeting._message_chars(_architect_prompt([], [])),
        completion_tokens=arch_max_tokens,
        agent=architect_default,
        candidates=settings.ARCHITECT_WINDOW_FALLBACKS,
        sections=[
            _context.Section(_context.SECTION_EDITABLE, view.existing_files,
                             settings.EXISTING_FILES_MAX_CHARS),
            _context.Section(_context.SECTION_PROTECTED, view.reference_files,
                             settings.PROTECTED_FILES_MAX_CHARS),
        ])
    architect_agent = alloc.agent or architect_default
    if architect_agent != architect_default:
        budgeting._note_reroute(db, spec, task, architect_default, architect_agent)
    # DEV-714: tool results are prompt text like any other, and they arrive
    # AFTER the allocation above has already sized the window. Bound them by
    # what the allocation actually left free, or an architect that reads three
    # files answers a 413 instead of a design. The fixed cost was measured with
    # the protocol included, so withdrawing the offer here only frees space.
    tool_chars = min(architect_tools.DEFAULT_MAX_CHARS,
                     max(0, alloc.input_budget_chars - alloc.section_chars))
    if use_tools and tool_chars < architect_tools.MIN_USEFUL_CHARS:
        logger.info("spec %s: architect tools withdrawn — the served context "
                    "leaves only %d chars of headroom (DEV-714)",
                    spec.id, tool_chars)
        use_tools = False
    # Built after the decision: the closure reads `use_tools` at call time, so
    # a withdrawn offer is also absent from the prompt.
    messages = _architect_prompt(
        alloc.files(_context.SECTION_EDITABLE),
        alloc.files(_context.SECTION_PROTECTED),
        omitted_e=alloc.dropped(_context.SECTION_EDITABLE),
        omitted_r=alloc.not_shown(_context.SECTION_PROTECTED))

    # Architect output is structured (<<<DESIGN>>> / <<<COMPLEXITY>>> blocks).
    # The model occasionally drifts and returns prose without the markers; one
    # such miss used to fail the whole spec. We now retry the call up to
    # ARCHITECT_PARSE_RETRIES times before giving up. Each failed response is
    # persisted alongside spec.md so the post-mortem isn't blind.
    max_attempts = settings.ARCHITECT_PARSE_RETRIES + 1
    result = None
    for attempt in range(1, max_attempts + 1):
        meta: dict = {}
        raw = _http.call_agent("architect", messages, meta=meta, agent=architect_agent,
                         max_tokens=arch_max_tokens)
        common._note_truncation(db, spec, task, "architect", meta, arch_max_tokens)
        # DEV-714: a reply that asks for files is answered and re-sent. A fresh
        # budget per parse attempt, because a retry is a fresh conversation and
        # would otherwise inherit a spend it never made. The loop cannot run
        # away: refusals cost a round too, so a model that only ever emits an
        # unavailable tool still terminates.
        budget = (architect_tools.ToolBudget(max_chars=tool_chars)
                  if use_tools else None)
        convo = messages
        while budget is not None and not budget.exhausted():
            if not architect_tools.is_tool_request(raw):
                break
            answer = architect_tools.resolve_round(
                architect_tools.parse_tool_markers(raw),
                read=architect_read, budget=budget)
            logger.info("spec %s: architect asked for %s (round %d/%d)",
                        spec.id, ", ".join(budget.calls[-6:]),
                        budget.rounds_used, budget.max_rounds)
            convo = [*convo, {"role": "assistant", "content": raw},
                     {"role": "user", "content": answer}]
            meta = {}
            raw = _http.call_agent("architect", convo, meta=meta, agent=architect_agent,
                             max_tokens=arch_max_tokens)
            common._note_truncation(db, spec, task, "architect", meta, arch_max_tokens)
        tool_fields = (architect_tools.summary(budget) if budget is not None
                       else {})
        if budget is not None and budget.rounds_used:
            # Its own line in the ledger: what the architect fetched for itself
            # is context the CONTEXT_ASSEMBLED row does not know about.
            db.record_event(EventKind.CONTEXT_ASSEMBLED, spec_id=spec.id,
                            payload={"trigger": "architect_tools",
                                     "repo": ctx.repo,
                                     "base_ref": ctx.base_ref, **tool_fields})
        # Markers cannot reach the design: the testability checker reads
        # backticked spans and would score one as content.
        if use_tools:
            raw = architect_tools.strip_tool_markers(raw)
        result = parse_architect_response(raw)
        db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                        payload={"role": "architect",
                                 "result_kind": type(result).__name__,
                                 "attempt": attempt, **tool_fields,
                                 **agent_event_fields(meta)})
        if not isinstance(result, ParseError):
            if attempt > 1:
                logger.info("spec %s: architect parsed cleanly on attempt %d/%d",
                            spec.id, attempt, max_attempts)
            break

        # ParseError — persist the raw response and either retry or give up.
        try:
            (spec_dir / f"architect_failed_response_attempt{attempt}.txt").write_text(
                f"# parse error: {result.reason}\n\n{raw}"
            )
        except OSError as e:
            logger.warning("spec %s: could not persist failed architect "
                           "response (attempt %d): %s", spec.id, attempt, e)
        logger.warning(
            "spec %s: architect parse failed attempt %d/%d: %s",
            spec.id, attempt, max_attempts, result.reason,
        )

    if isinstance(result, ParseError):
        # DEV-629: an empty or length-cut completion is no verdict on the
        # architect — requeue without charging instead of failing the spec.
        no_verdict = classify_model_output(
            raw, meta, role="architect", parse_reason=result.reason,
            strip_thinking=_strip_thinking)
        if no_verdict is not None and no_verdict.outcome is _outcome.Outcome.NO_VERDICT:
            core._dispose(db, spec, task, no_verdict)
            return
        # DEV-543: on a REVISION cycle (retry_count > 0) the architect has
        # already produced a design that parsed — and cleared or gate-annotated
        # testability/review — on a previous cycle; it is on disk as design.md.
        # A parse-flaky revision must not discard that shippable design and fail
        # the whole spec over parse noise. Fall back to the last-good design and
        # send it to the human gate (the backstop) instead of failing; the
        # revision that failed to parse is abandoned, and going straight to the
        # gate avoids re-triggering the automated revision that would loop back
        # through the same flaky model.
        prior_design = ""
        if task.retry_count > 0:
            try:
                prior_design = (spec_dir / "design.md").read_text()
            except OSError:
                prior_design = ""
        if prior_design.strip():
            logger.warning(
                "spec %s: architect exhausted %d parse-retry attempt(s) on a "
                "revision — falling back to the last-good design.md and going "
                "to the gate instead of failing the spec (DEV-543)",
                spec.id, max_attempts)
            common._anomaly(db, spec, task, "architect",
                     anomaly="parse_retry_exhausted_kept_prior_design",
                     retry=task.retry_count)
            db.block_task_on_gate(
                spec_id=spec.id,
                task_id=task.id,
                gate_type=GateType.DESIGN_APPROVAL,
                prompt_md=(
                    f"## Design ready for review: {spec.title}\n\n"
                    f"Spec ID: `{spec.id}`\n\n"
                    f"> ⚠ The latest revision attempt failed to parse "
                    f"({settings.ARCHITECT_PARSE_RETRIES + 1} tries); this is "
                    f"the last design that parsed cleanly, carried forward "
                    f"rather than failing the spec (DEV-543). Review it on its "
                    f"merits.\n\n"
                    f"The architect has produced the following design. Approve "
                    f"to begin implementation, or reject with notes.\n\n---\n\n"
                    f"{prior_design}\n"
                ),
            )
            logger.info("spec %s: design_approval gate created from last-good "
                        "design after parse-retry exhaustion (DEV-543)", spec.id)
            return
        logger.error("spec %s: architect exhausted %d parse-retry attempt(s) on "
                     "real output — charging a design revision. Raw responses "
                     "persisted as architect_failed_response_attempt*.txt",
                     spec.id, max_attempts)
        core._dispose(db, spec, task, Failure(
            FailureClass.PARSE_FAILURE, "architect", "parse", result.reason,
            feedback=(f"The previous design response was unparseable: "
                      f"{result.reason}. Emit the complete design inside "
                      f"<<<DESIGN>>> ... <<<END>>> markers, followed by the "
                      f"<<<COMPLEXITY>>> block.")))
        return
    # The parse loop runs at least once (ARCHITECT_PARSE_RETRIES >= 0), and a
    # ParseError has returned above, so a result exists here.
    assert result is not None

    # Write design.md. DEV-647: the outcome used to be discarded, so a refused
    # write was one WARNING followed by an unqualified "architect done" and a
    # gate over whatever document was still on disk — on run 26, the one the
    # reviewer had just failed. The content guards no longer apply to a DESIGN
    # artifact, so this should now be unreachable; if a guard we add later
    # does refuse a design, the run must stop rather than proceed over stale
    # bytes.
    ledger = ArtifactLedger.open(db, spec, spec_dir)
    design_write = ledger.write("design.md", result.design_md, role="architect",
                                kind=ArtifactKind.DESIGN, task_id=task.id,
                                retry=task.retry_count)
    if not design_write.ok:
        logger.error("spec %s: the design write was REFUSED (%s) — the "
                     "workspace still holds the previous design, so there is "
                     "nothing to review (DEV-647)",
                     spec.id, design_write.describe())
        common._anomaly(db, spec, task, "architect", anomaly="design_write_refused",
                 action=design_write.action, detail=design_write.detail,
                 retry=task.retry_count)
        core._dispose(db, spec, task, Failure(
            FailureClass.UNKNOWN_EXCEPTION, "architect", "daemon",
            f"the ledger refused the design write: {design_write.describe()}",
            extra={"action": design_write.action}))
        return

    # Persist complexity assessment as a workspace artifact. None when the
    # architect skipped or malformed the COMPLEXITY block — _run_implementer
    # falls back to the env-default agent in that case.
    if result.complexity:
        import json as _json
        ledger.note("complexity.json",
                    _json.dumps(result.complexity, indent=2) + "\n")
        logger.info("spec %s: architect complexity assessment: tier=%r agent=%r",
                    spec.id, result.complexity.get("tier"),
                    result.complexity.get("recommended_agent"))

    # Testability check (DEV-481 fix 1): before spending a design-review call or
    # a human's attention, verify mechanically that the design's own Criterion
    # Seams resolve against the API it specifies. This runs FIRST because it is
    # free, deterministic, and catches the class that has now killed two runs —
    # a criterion whose type is never declared Equatable. Bounded separately from
    # the design review so a testability bounce cannot consume the review's
    # single revision, and capped so it can never loop.
    #
    # DEV-545: the check ALWAYS runs. Its budget bounds how many revisions it
    # may force, not whether it may look — and the two were the same knob until
    # run 9, where both rounds went on drafts no human ever saw and the two
    # designs that did reach a human arrived unchecked. Run 11 repeated it: the
    # unchecked design carried 11 prose seams, exactly the class the check had
    # found 11 of one revision earlier.
    #
    # The budget is also counted from the check's OWN prior firings rather than
    # from task.retry_count. retry_count is shared with human rejections,
    # DEV-468's upstream routing and crash recovery, so the check used to
    # retire itself for reasons that had nothing to do with it.
    findings = []
    checked = False  # DEV-1120: the check ran to the end, findings or not
    if settings.TESTABILITY_CHECK_ENABLED:
        # DEV-722: the served content is what makes the mutability check
        # possible — the type's declaration is read from the real file
        # rather than guessed. `view` holds exactly what the roles saw.
        served_for_check = {**dict(view.reference_files),
                            **dict(view.existing_files)}

        def check(design_md: str) -> list:
            # DEV-509 runs alongside DEV-481's check: same gate, same budget,
            # same feedback file. Completeness first — a design missing a type
            # declaration strands its seams too, and naming the root cause
            # beats reporting the symptom.
            return (
                design_testability.check_design_completeness(
                    design_md, served_for_check)
                + design_testability.check_design_testability(design_md)
                + design_testability.check_declared_mutability(
                    design_md, served_for_check))

        try:
            findings = check(result.design_md)
            checked = True
        except Exception as exc:
            # Regex-heavy parsing of LLM prose. A crash here must not cost a
            # spec that has an otherwise usable design — the design review and
            # the human gate both still sit downstream.
            logger.warning("spec %s: testability check raised (%s) — "
                           "proceeding without it", spec.id, exc)
            findings = []

    # DEV-1118: when only the seams section is badly written, only that section
    # is written again. A finding about the design itself needs a new design,
    # which brings a new section with it.
    if findings and all(f.kind in design_testability.FORM_KINDS for f in findings):
        design_md, findings = _seams_section_turn(
            db, spec, task, convo, raw, result.design_md, findings, check,
            agent=architect_agent, max_tokens=arch_max_tokens)
        if design_md != result.design_md:
            result.design_md = design_md
            ledger.write("design.md", design_md, role="architect",
                         kind=ArtifactKind.DESIGN, task_id=task.id,
                         retry=task.retry_count)

    testability_note = ""
    if checked and not findings:
        # DEV-1120: a clean pass is recorded too, so "how many designs passed"
        # is a count and the last check event before a design gate is the
        # check's last word. One event covers the completeness, testability
        # and mutability checks, as it does when they find something.
        db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                        payload={"role": "testability_check",
                                 "model_call": False, "findings": 0,
                                 "kinds": [], "details": [],
                                 "rounds_used": _testability_rounds_used(
                                     db, spec.id),
                                 "revised": False})
    if findings:
        kinds = sorted({f.kind for f in findings})
        rounds_used = _testability_rounds_used(db, spec.id)
        form_only = all(f.kind in design_testability.FORM_KINDS for f in findings)
        may_revise = (not form_only
                      and rounds_used < settings.TESTABILITY_CHECK_MAX_ROUNDS)
        db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                        payload={"role": "testability_check",
                                 "model_call": False,
                                 "findings": len(findings), "kinds": kinds,
                                 # DEV-822: the text, not just the kinds. The
                                 # feedback file is overwritten each round and
                                 # the design with it, so run 61's round-1
                                 # file_without_type could never be judged.
                                 "details": [
                                     (f"{f.kind} {f.criterion}: "
                                      f"{f.detail}")[:300]
                                     for f in findings[:20]],
                                 "rounds_used": rounds_used,
                                 "revised": may_revise})
        if may_revise:
            logger.info("spec %s: testability check found %d finding(s) %s — "
                        "revising (round %d/%d)", spec.id, len(findings),
                        kinds, rounds_used + 1,
                        settings.TESTABILITY_CHECK_MAX_ROUNDS)
            try:
                (spec_dir / "design_review_feedback.md").write_text(
                    design_testability.format_findings(findings))
            except OSError as e:
                logger.warning("spec %s: could not persist testability "
                               "feedback: %s", spec.id, e)
            db.increment_task_retry(task.id)
            db.update_task_status(task.id, TaskStatus.PENDING)
            # DEV-652: the routing above is this loop's own and stays its own
            # — but the charge belongs in the classifier's stream like every
            # other charge, or the architect's budget drains invisibly.
            _outcome.record_local_charge(
                db, spec, db.get_task(task.id), _outcome.Failure(
                    _outcome.FailureClass.REVIEW_REJECTED, "architect",
                    "review", f"testability check: {len(findings)} finding(s) "
                    f"{kinds}", phase="testability_check"),
                f"round {rounds_used + 1}/"
                f"{settings.TESTABILITY_CHECK_MAX_ROUNDS}")
            return
        # No revision left, or none worth a new design. The findings are still
        # true, and the human about to read this design is the only one left who
        # can act on them — so they go ON the gate rather than into a log line
        # nobody opens.
        why = ("They are about how the Criterion Seams section is written. The "
               "architect was asked for that section once more and these are left"
               if form_only else
               f"The check's revision budget "
               f"({settings.TESTABILITY_CHECK_MAX_ROUNDS} rounds) is spent")
        logger.warning(
            "spec %s: testability check found %d finding(s) %s and sends nothing "
            "back (%s) — carrying them to the gate instead of silently approving "
            "an unchecked design", spec.id, len(findings), kinds,
            "form only" if form_only else
            f"{rounds_used}/{settings.TESTABILITY_CHECK_MAX_ROUNDS} rounds used")
        testability_note = (
            f"\n\n---\n\n"
            f"## ⚠ Automated testability check: {len(findings)} unresolved "
            f"finding(s)\n\n"
            f"{why}, so the architect was NOT sent back to fix these. They are "
            f"still present in the design below.\n\n"
            f"{design_testability.format_findings(findings)}\n"
        )

    # Design review (#3): critique the design BEFORE implementation, since the
    # implementer follows it exactly. Bounded by the architect retry budget and
    # fail-open (a flaky review never blocks). On a substantive FAIL, bounce back
    # to the architect with the notes instead of building a known-flawed design.
    if (settings.DESIGN_REVIEW_ENABLED
            and task.retry_count < settings.DESIGN_REVIEW_MAX_REVISIONS):
        verdict, notes = _run_design_review(db, spec, task, spec_dir,
                                            spec_md, result.design_md)
        if verdict == "FAIL" and notes:
            logger.info("spec %s: design review REJECTED the design — revising "
                        "(architect retry %d)", spec.id, task.retry_count + 1)
            try:
                (spec_dir / "design_review_feedback.md").write_text(notes)
            except OSError as e:
                logger.warning("spec %s: could not persist design-review feedback: %s",
                               spec.id, e)
            db.increment_task_retry(task.id)
            db.update_task_status(task.id, TaskStatus.PENDING)
            # DEV-652: as above — local routing, shared record.
            _outcome.record_local_charge(
                db, spec, db.get_task(task.id), _outcome.Failure(
                    _outcome.FailureClass.REVIEW_REJECTED, "architect",
                    "review", f"design review FAILed: {notes.splitlines()[0][:200]}"
                    if notes else "design review FAILed",
                    phase="design_review"))
            return

    # Create design_approval gate
    db.block_task_on_gate(
        spec_id=spec.id,
        task_id=task.id,
        gate_type=GateType.DESIGN_APPROVAL,
        prompt_md=(
            f"## Design ready for review: {spec.title}\n\n"
            f"Spec ID: `{spec.id}`\n\n"
            f"The architect has produced the following design. Approve to "
            f"begin implementation, or reject with notes.\n\n---\n\n"
            f"{result.design_md}\n"
            f"{testability_note}"
        ),
    )
    logger.info("spec %s: architect done, design_approval gate created",
                spec.id)


def _latest_architect_feedback(db: Database, spec: Spec, spec_dir: Path) -> "str | None":
    """Feedback for an architect re-run, combining the two sources:
      * human_design_feedback.md — the human's design-rejection notes, read on
        every pass of the round and cleared on design approval (DEV-569).
      * design_review_feedback.md — the design-review rejection (#3), consumed
        once (deleted after reading so it doesn't bleed into a later cycle).
    Returns the combined notes, or None when there's nothing to inject."""
    parts: list[str] = []
    # DEV-569: the human's design-rejection notes survive the whole round —
    # read on every pass, never deleted here; cleared on design approval.
    human = ""
    human_file = spec_dir / "human_design_feedback.md"
    if human_file.is_file():
        try:
            human = human_file.read_text()
        except OSError:
            pass
        if human.strip():
            parts.append("## The human reviewer's rejection notes "
                         "(address every point)\n\n" + human)
    fb_file = spec_dir / "design_review_feedback.md"
    if fb_file.is_file():
        try:
            transient = fb_file.read_text()
        except OSError:
            transient = ""
        try:
            fb_file.unlink()
        except OSError:
            pass
        # The legacy rejection path may have parked the same human notes in
        # the transient slot; injecting them twice wastes prompt space.
        if transient.strip() and transient.strip() != human.strip():
            parts.append(transient)
    combined = "\n\n".join(p.strip() for p in parts if p and p.strip())
    return combined or None


def _run_design_review(db: Database, spec: Spec, task, spec_dir,
                       spec_md: str, design_md: str) -> "tuple[str, str]":
    """LLM critique of the architect's design before implementation (#3).

    Returns (verdict, notes) with verdict in {"PASS","FAIL"}. FAIL-OPEN: any
    transport error, truncation, or unparseable verdict returns ("PASS", "") so
    a flaky review never blocks the pipeline. Uses the light/fast design-review
    agent (Coder-30B by default) for turnaround."""
    meta: dict = {}
    try:
        raw = _http.call_agent(
            "reviewer",
            build_design_review_message(spec_md, design_md),
            agent=settings.DESIGN_REVIEW_AGENT,
            max_tokens=settings.DESIGN_REVIEW_MAX_TOKENS,
            meta=meta,
        )
    except Exception as exc:  # transport/HTTP — never let it kill the spec
        logger.warning("spec %s: design review call failed (%s) — proceeding "
                       "without it", spec.id, exc)
        return "PASS", ""
    if meta.get("truncated"):
        logger.warning("spec %s: design review truncated (agent=%s) — proceeding "
                       "without it", spec.id, meta.get("agent"))
        return "PASS", ""
    verdict, notes = parse_design_review(raw)
    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                    payload={"role": "design_review", "verdict": verdict,
                             **agent_event_fields(meta)})
    try:
        (spec_dir / "design_review.md").write_text(f"VERDICT: {verdict}\n\n{raw}")
    except OSError:
        pass
    logger.info("spec %s: design review verdict=%s", spec.id, verdict)
    return verdict, notes
