"""The planner phase: plan generation, validation, clarification and plan-review gates, and the spec context.

Moved out of orchestrator_daemon.py (DEV-1007).
"""
from __future__ import annotations

import logging
import os
import time
from typing import Iterable
import requests
from coding_model_autonomous import (
    ArtifactKind,
    Database,
    EventKind,
    GateStatus,
    GateType,
    SpecStatus,
)
from coding_model_autonomous.models import Spec
from coding_model_autonomous.planner import (
    PlannerClarify,
    PlannerYaml,
    call_planner,
)
from coding_model_autonomous import (
    plan_paths,
    repository_facts,
    target_preflight,
    test_runner,
)
from coding_model_autonomous.parsers import (
    _strip_thinking,
)
from coding_model_autonomous._http import (
    agent_event_fields,
)
from coding_model_server.daemon import common
from coding_model_server.daemon import core
from coding_model_server.daemon import policy_gate
from coding_model_server.daemon import plan_phases as _plan_phases
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous import plan_criteria as _plan_criteria
from coding_model_autonomous import context as _context
from coding_model_autonomous.test_strategy import (  # DEV-837: moved out
    overlay_operator_test_strategy as _overlay_operator_test_strategy,
    parse_spec_test_strategy,
    validate_test_strategy as _validate_test_strategy,
)
from coding_model_autonomous.context import RunnerOutage, SpecContext
from coding_model_autonomous.outcome import (
    Failure, FailureClass, classify_exception,
)

logger = logging.getLogger("orchestrator")


# Transport errors that mean "couldn't reach the server" rather than "the work
# failed". _http already backs off and retries these; if one still escapes, the
# server was down longer than the backoff window (e.g. a slow redeploy), so the
# spec/task is left re-runnable instead of being FAILED and its approved work
# discarded. HTTPError (a real 4xx/5xx the server returned) is deliberately NOT
# here — that is a genuine failure and still fails the spec.
_TRANSPORT_ERRORS = (requests.ConnectionError, requests.Timeout)


def _spec_runtime(markdown: str) -> str:
    """What the spec's own repository says about its runtime (DEV-1236).

    Read from the spec's test-strategy block, which is the operator's own
    declaration of where this work lands. A spec that names no repository is a
    new project with nothing to read, and the planner is then told nothing it
    did not already have: the message stays exactly as it was.
    """
    keys = parse_spec_test_strategy(markdown).keys
    repo = keys.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        return ""
    declared_ref = keys.get("base_ref")
    ref = declared_ref.strip() if isinstance(declared_ref, str) else ""
    # Only for a repository whose tests run on this host: a copy of any other
    # would be made for this one question.
    framework = keys.get("framework")
    source = (test_runner.repository_source(repo, fetch=True)
              if test_runner.tests_on_this_host(framework) or not test_runner.lives_elsewhere(repo) else None)
    return repository_facts.runtime(source,
                                    ref or "HEAD")


def _process_pending_plan(db: Database, spec: Spec) -> None:
    """Run the planner agent against a spec in PENDING_PLAN state.

    Three possible outcomes:
      * PlannerYaml      → spec → PLAN_REVIEW + plan_approval gate
      * PlannerClarify   → spec → NEEDS_CLARIFICATION + clarification gate
      * PlannerError     → spec → FAILED with the parse error in the event log
    """
    spec_dir = db.spec_dir(spec.id)
    md_path = spec_dir / spec.source_md_path
    if not md_path.exists():
        common._abort(db, spec, None,
               f"source markdown missing at {md_path}",
               phase="source_md", role="planner")
        return

    markdown = md_path.read_text()
    rounds = common._collect_clarification_rounds(db, spec.id)
    logger.info("spec %s: running planner (md=%d bytes, rounds=%d)",
                spec.id, len(markdown), len(rounds))

    # DEV-734: the planner's own telemetry. `tally` is filled in place, so the
    # error paths below record what the attempts cost even though call_planner
    # never returned — a plan that died after burning two generations is the
    # case most worth costing, and it was previously the emptiest record.
    tally: dict = {}
    # Told before the call, not from the plan: the plan is what the planner
    # writes, and the version is one of the things it is not to ask for.
    runtime = _spec_runtime(markdown)
    try:
        result = call_planner(markdown, clarifications=rounds, tally=tally,
                              runtime=runtime)
    except _TRANSPORT_ERRORS as e:
        # Couldn't reach the server (redeploy race, or a read timeout). Leave the
        # spec in PENDING_PLAN so the next tick re-runs the planner rather than
        # discarding it. Recorded, not FAILED.
        logger.warning("spec %s: planner call hit transport error (%s) — "
                       "leaving PENDING_PLAN for retry", spec.id, type(e).__name__)
        db.record_event(
            EventKind.PLANNER_RAN,
            spec_id=spec.id,
            payload={"transient_error": f"{type(e).__name__}: {e}",
                     **agent_event_fields(tally)},
        )
        return
    except Exception as e:
        # DEV-629: a refusal, a malformed body or a daemon fault produced no
        # plan to judge — leave the spec in PENDING_PLAN and count it; a run
        # of them asks a human whether the infrastructure is back.
        failure = classify_exception(e, role="planner", phase="planner")
        if failure.cls is FailureClass.UNKNOWN_EXCEPTION:
            logger.exception("spec %s: planner call raised %s", spec.id,
                             type(e).__name__)
        db.record_event(
            EventKind.PLANNER_RAN,
            spec_id=spec.id,
            payload={"error": f"{type(e).__name__}: {e}", "no_verdict": True,
                     **agent_event_fields(tally)},
        )
        _planner_no_verdict(db, spec, failure)
        return

    db.record_event(
        EventKind.PLANNER_RAN,
        spec_id=spec.id,
        payload={
            "result_kind": type(result).__name__,
            "rounds_provided": len(rounds),
            "role": "planner",
            # DEV-734: agent, duration_ms, token counts, calls, truncated and
            # finish_reason, spelled as every other role spells them. Kept on
            # PLANNER_RAN rather than emitted as a second AGENT_RAN: five
            # readers drive rotation and crash recovery off AGENT_RAN
            # (retry_policy, outcome, _crash_recoveries_used), and a telemetry
            # ticket must not put rows into a stream that decides retries.
            **agent_event_fields(tally),
        },
    )

    if isinstance(result, PlannerYaml):
        _accept_plan(db, spec, spec_dir, result)
    elif isinstance(result, PlannerClarify):
        _emit_clarification(db, spec, result)
    else:
        # PlannerError
        logger.error("spec %s: planner output unparseable: %s",
                     spec.id, result.reason)
        db.record_event(
            EventKind.PLANNER_RAN,
            spec_id=spec.id,
            payload={
                "error": result.reason,
                "raw_excerpt": result.raw_response[:500],
            },
        )
        if not _strip_thinking(result.raw_response or "").strip():
            # An empty completion is no plan at all — not a verdict on one.
            _planner_no_verdict(db, spec, Failure(
                FailureClass.EMPTY_COMPLETION, "planner", "model_call",
                result.reason, phase="planner"))
            return
        _outcome.terminate(db, spec, None, Failure(
            FailureClass.DESIGN_EXHAUSTED, "planner", "parse",
            f"planner output unparseable after its re-rolls: {result.reason}"))


def _planner_no_verdict(db: Database, spec: Spec, failure: Failure) -> None:
    """A planner-stage no-verdict: stay in PENDING_PLAN (the next tick
    re-runs the planner) up to the cap, then ask a human via a
    clarification gate — the same channel a planner question uses."""
    prior = _outcome.count_own_records(
        db, spec.id, EventKind.FAILURE_CLASSIFIED,
        lambda p: (p.get("phase") == "planner" and
                   p.get("outcome") == _outcome.Outcome.NO_VERDICT.value),
        what="planner cap",
        # An approved park is where a human answered; counting across it
        # re-parked on the first blip after the approval (DEV-1005).
        stop=lambda p: (p.get("phase") == "planner" and
                        p.get("disposition") == "park"))
    consecutive = prior + 1
    cap = failure.cap
    base = {"role": "planner", "outcome": failure.outcome.value,
            "cls": failure.cls.value, "source": failure.source,
            "detail": failure.detail[:600], "signature": failure.signature,
            "phase": "planner", "consecutive": consecutive, "cap": cap}
    if cap is not None and consecutive > cap:
        db.record_event(EventKind.FAILURE_CLASSIFIED, spec_id=spec.id,
                        payload={**base, "disposition": "park"})
        db.create_gate(
            spec_id=spec.id, gate_type=GateType.CLARIFICATION,
            prompt_md=(f"## Infrastructure gate: {failure.cls.value} ×{consecutive} "
                       f"on the planner (DEV-629)\n\nSpec ID: `{spec.id}`\n\n"
                       f"The planner has not produced a plan to judge in "
                       f"{consecutive} consecutive tries:\n\n```\n"
                       f"{failure.detail[:1500]}\n```\n\nApprove (with any "
                       f"notes) once the model server is back to plan again, "
                       f"or reject to abort."))
        db.update_spec_status(spec.id, SpecStatus.NEEDS_CLARIFICATION)
        logger.error("spec %s: planner %s ×%d — parked behind an infrastructure "
                     "gate", spec.id, failure.cls.value, consecutive)
        return
    db.record_event(EventKind.FAILURE_CLASSIFIED, spec_id=spec.id,
                    payload={**base, "disposition": "requeue"})
    logger.warning("spec %s: planner %s (%s) — leaving PENDING_PLAN for retry "
                   "(%d/%s consecutive)", spec.id, failure.cls.value,
                   failure.detail.splitlines()[0] if failure.detail else "",
                   consecutive, cap if cap is not None else "∞")


# How many times validation may bounce a plan back before the spec fails, so a
# planner that cannot produce a valid block does not loop forever.
PLAN_VALIDATION_MAX_ROUNDS = int(
    os.getenv("AUTONOMOUS_PLAN_VALIDATION_MAX_ROUNDS", "2"))


_AUTO_PLAN_REJECT_MARKER = "## Plan validation failure (DEV-426)"


def _test_log_path(db: "Database | None", spec: Spec) -> "str | None":
    """Where the FULL test output lives, for the gate to name (DEV-731).

    The gate shows a bounded excerpt; a reviewer who wants the rest should not
    have to know the layout. Returns None when there is no workspace.
    """
    if db is None:
        return None
    try:
        return str(db.spec_dir(spec.id) / "test_output.txt")
    except Exception:
        return None


def _resolve_plan_phase_paths(
    db: "Database | None", spec: Spec, spec_md: str, yaml_text: str,
) -> "tuple[str, list[str]]":
    """Resolve the plan's phase paths against the repo — DEV-601.

    Returns (yaml_text, problems). The text is rewritten when a path is a
    PATH ERROR rather than a new file: it does not read at base_ref, but its
    basename reads uniquely under a directory the plan already knows is real
    (in practice `test_strategy.protected_paths`, which the operator writes
    with full paths).

    Why this is a rewrite and not a rejection. A bare filename is the planner's
    mistake, not the operator's, and bouncing it costs a planner round of
    7-11k tokens to fix something mechanically derivable. DEV-573 made the same
    call for dropped operator keys — restore, do not re-ask.

    Why it matters more than a tidy plan. On run 42 three bare paths produced
    five distinct failures: two roles served zero editable files, whole-file
    emission over three existing files (DEV-604 treats "cannot read" as "new"),
    a planned-output check that could never pass, and feedback instructing the
    implementer to create root-level files. The corrections are seeded into the
    context fetch here, so the roles downstream get the real files too.

    Placeholders (`<source files>`) are the one hard problem: never a path,
    never correctable, and a plan carrying one has not finished being written.
    """
    import yaml as _yaml
    try:
        plan = _yaml.safe_load(yaml_text)
    except _yaml.YAMLError:
        return yaml_text, []          # malformed YAML is _bootstrap_tasks' job
    if not isinstance(plan, dict):
        return yaml_text, []

    entries = plan_paths.phase_paths(plan)
    if not entries:
        return yaml_text, []

    strategy = plan.get("test_strategy")
    strategy = strategy if isinstance(strategy, dict) else {}
    protected = [p for p in (strategy.get("protected_paths") or [])
                 if isinstance(p, str)]
    if not strategy.get("repo"):
        # Nothing to resolve against. Placeholders are still worth catching:
        # they are wrong whatever the repo is. So are quotes and brackets
        # around a path, and the path inside them needs no repo to be read.
        report = plan_paths.resolve_plan_paths(plan, lambda _p: False, protected)
        if report.corrections:
            logger.warning("spec %s: %d phase path(s) unwrapped: %s", spec.id,
                           len(report.corrections), ", ".join(sorted(report.corrections)))
            yaml_text = _yaml.safe_dump(
                plan_paths.apply_corrections(plan, report.corrections), sort_keys=False)
        return yaml_text, [
            f"`phases` carries the literal {ph!r} where a file path belongs — "
            f"a placeholder is never a path (DEV-601)"
            for ph in report.placeholders]

    # Probe the corrections alongside the plan's own paths, so one fetch answers
    # both "does this read?" and "does the prefixed form read?".
    directories = plan_paths.known_directories(protected)
    probes: list[str] = []
    for _, _, _, path in entries:
        if plan_paths.is_placeholder(path) or plan_paths.is_run_artifact(path):
            continue
        for cand in plan_paths.correction_candidates(path, directories):
            if cand not in probes:
                probes.append(cand)
    try:
        ctx = _spec_context(db, spec, spec_md, role="plan paths", plan=plan,
                            extra_candidates=probes)
    except Exception as exc:
        # DEV-620 semantics: a runner outage must not fail the plan. Say so —
        # silence here is what let this bug live for five weeks.
        logger.warning(
            "spec %s: could not resolve plan paths against the repo (%s) — "
            "the DEV-601 check is NOT armed for this plan", spec.id, exc)
        return yaml_text, []

    # DEV-733: the spec's change surface is the second anchor. A path the repo
    # cannot confirm is either a new file or a typo in a new file's NAME, and
    # only the spec can tell them apart — run 43 lost a plan gate to one
    # missing letter that this table had spelled correctly all along.
    declared_surface = _context.change_surface_path_rows(spec_md)
    report = plan_paths.resolve_plan_paths(
        plan, lambda pth: ctx.existing(pth) is not None, protected,
        declared_paths=declared_surface)

    for res in report.ambiguous:
        if res.source == "declared":
            logger.warning(
                "spec %s: plan path %r is within a typo's distance of more "
                "than one path in the spec's change surface (%s) — left as a "
                "new file rather than guessed (DEV-733)",
                spec.id, res.path, ", ".join(sorted(res.ambiguous)))
        else:
            logger.warning(
                "spec %s: plan path %r does not read at base_ref and its basename "
                "resolves under more than one known directory (%s) — left as a new "
                "file rather than guessed (DEV-601)",
                spec.id, res.path, ", ".join(sorted(res.ambiguous)))
    if report.new_paths:
        logger.info(
            "spec %s: plan declares %d path(s) that do not exist at base_ref "
            "and will be CREATED: %s (DEV-601)",
            spec.id, len(report.new_paths), ", ".join(report.new_paths))

    problems = [
        f"`phases` carries the literal {ph!r} where a file path belongs — a "
        f"placeholder is never a path (DEV-601)"
        for ph in report.placeholders]

    corrections = report.corrections
    if corrections:
        plan = plan_paths.apply_corrections(plan, corrections)
        yaml_text = _yaml.safe_dump(plan, sort_keys=False)
        by_source = {r.path: r.source for r in report.resolutions
                     if r.status == "corrected"}
        logger.warning(
            "spec %s: planner emitted %d unresolvable phase path(s); rewritten "
            "to the files they name (DEV-601/DEV-733): %s", spec.id,
            len(corrections),
            ", ".join(f"{k} -> {v} [{by_source.get(k) or 'directory'}]"
                      for k, v in sorted(corrections.items())))
        if db is not None:
            common._anomaly(db, spec, None, "plan_paths", corrected=corrections,
                     new_paths=report.new_paths, placeholders=report.placeholders,
                     summary=report.summary())
    else:
        logger.info("spec %s: plan paths verified against the repo at %s — %s "
                    "(DEV-601)", spec.id, strategy.get("base_ref") or "HEAD",
                    report.summary())
    return yaml_text, problems


_TEST_STRATEGY_GUIDANCE = (
    "The plan's `test_strategy` cannot be dispatched as written. This was "
    "caught automatically before review, so no reviewer has seen it yet.\n\n"
    "{bullets}\n\n"
    "Re-emit the plan with these as structured keys under `test_strategy`. "
    "Keep whatever prose you have in `notes` — it is useful to the "
    "implementer — but the values must also exist as keys, because the "
    "runner dispatch is built from the keys and `notes` is never parsed.\n"
)


def _reject_plan_for_validation(db: Database, spec: Spec, problems: list[str],
                                yaml_text: str, *,
                                guidance: "str | None" = None) -> bool:
    """Bounce an invalid plan back to the planner. True if the round was issued.

    Uses the same channel a human rejection uses — an approved CLARIFICATION
    gate carrying the feedback, then PENDING_PLAN — so the planner sees it as
    a normal revision round and no operator attention is consumed.

    ``guidance`` is the paragraph that tells the planner what kind of fix the
    problems need; it defaults to the test_strategy one (DEV-426). A check
    with a different remedy (DEV-483's criteria) passes its own, so the
    planner is not told to move an acceptance criterion under test_strategy.
    """
    prior = sum(1 for g in db.list_gates_for_spec(spec.id, GateType.CLARIFICATION)
                if (g.prompt_md or "").startswith(_AUTO_PLAN_REJECT_MARKER))
    if prior >= PLAN_VALIDATION_MAX_ROUNDS:
        common._abort(db, spec, None,
               f"plan still invalid after {prior} validation round(s): {'; '.join(problems)}",
               phase="plan_validation", role="planner")
        return False

    bullets = "\n".join(f"- {p}" for p in problems)
    if guidance is None:
        body = _TEST_STRATEGY_GUIDANCE.format(bullets=bullets)
    else:
        body = (f"{guidance} This was caught automatically before review, so "
                f"no reviewer has seen it yet.\n\n{bullets}\n")
    notes = "## Plan rejection feedback\n\n" + body
    gate = db.create_gate(
        spec_id=spec.id,
        gate_type=GateType.CLARIFICATION,
        prompt_md=_AUTO_PLAN_REJECT_MARKER,
    )
    db.respond_to_gate(gate.id, "approved", notes=notes,
                       responded_by=("pipeline", "plan_validation_replan"))
    db.update_spec_status(spec.id, SpecStatus.PENDING_PLAN)
    logger.info("spec %s: plan failed validation (round %d/%d), replanning: %s",
                spec.id, prior + 1, PLAN_VALIDATION_MAX_ROUNDS,
                "; ".join(problems))
    return True


# DEV-492: the pipeline can create files; it cannot modify one. The implementer
# never receives existing sources — build_implementer_message takes spec, design,
# rejection notes and clarifications, and the Mac runner exposes no read path — so
# a file marked "modify" is re-emitted from imagination and written over the real
# thing. On spec_f47132ab that replaced ~120 lines of working UI with a 45-line
# reconstruction; it was caught only because the invention happened not to compile.
#
# Until the read path exists, refuse rather than corrupt. Set this to "1" to
# override once the implementer is actually given the files.
ALLOW_UNREAD_FILE_MODIFICATION = (
    os.getenv("AUTONOMOUS_ALLOW_UNREAD_FILE_MODIFICATION", "0") == "1"
)


# Matches a spec's change-surface table row: | `path` | modify (...) |
#
# Deliberately keyed on the TABLE rather than on the word "modify" anywhere in
# the prose. Greenfield specs routinely say "extend an existing package" or
# "do not modify Package.swift" while every file they write is new — the
# Centipede spec does both and must not be blocked. A change-surface row is an
# explicit declaration that an existing file is an output.
# DEV-632: candidate derivation lives in the context stage
# (coding_model_autonomous.context).


def _unreadable_declared_modifications(
    spec: Spec, yaml_text: str, spec_md: str, db: "Database | None" = None,
) -> list[str]:
    """Declared-modify paths the pipeline still cannot read (DEV-492).

    Empty means every file the spec says it will modify can be fetched at
    base_ref, so the implementer will be editing rather than inventing and the
    plan is safe to run. Non-empty is the original hazard and still blocks.

    Reads the plan from *yaml_text* rather than spec.normalized_yaml: at plan
    acceptance the plan has not been persisted yet. This probe is also the
    context stage's first run (DEV-632): with *db* it persists what it read,
    so the architect and implementer select from that fetch instead of
    asking the runner again.
    """
    import yaml as _yaml

    paths = _context.declared_modifications(spec_md)
    if not paths:
        return []
    try:
        plan = _yaml.safe_load(yaml_text) or {}
    except _yaml.YAMLError:
        plan = {}
    if not isinstance(plan, dict):
        plan = {}
    strategy = plan.get("test_strategy")
    if not isinstance(strategy, dict) or not strategy.get("repo"):
        # No registered repo to read from — unchanged from before the read path.
        return paths
    try:
        ctx = _probe_context_with_retry(db, spec, spec_md, plan)
    except PlanProbeOutage:
        raise
    except Exception as e:
        logger.warning("spec %s: could not probe declared modifications (%s)",
                       spec.id, e)
        return paths
    return [p for p in paths if ctx.existing(p) is None]


class PlanProbeOutage(RunnerOutage):
    """The plan probe could not reach the runner after its bounded retries.

    DEV-762: a 30 s tunnel flap during the DEV-492 probe used to read as
    "every declared path is unreadable" and terminate the spec — run 47's
    first submission died 23 s before the runner was back. Unreachable is not
    unreadable; the caller leaves the spec in PENDING_PLAN so the next tick
    re-runs the planner, exactly as a planner transport error already does.
    """


# DEV-762: the bounded retry that covers the flaps we have measured (the
# ECONNRESET class on DEV-188 lasts seconds, not hours) before the park.
PLAN_PROBE_RETRIES = 3


PLAN_PROBE_RETRY_SECONDS = 10.0


def _probe_context_with_retry(db, spec: Spec, spec_md: str, plan: dict):
    """`_spec_context` for the plan probe, retried on RunnerOutage only."""
    last: "RunnerOutage | None" = None
    for attempt in range(PLAN_PROBE_RETRIES + 1):
        if attempt:
            logger.warning("spec %s: plan probe found the runner down (%s) — "
                           "retry %d/%d in %.0fs", spec.id, last, attempt,
                           PLAN_PROBE_RETRIES, PLAN_PROBE_RETRY_SECONDS)
            time.sleep(PLAN_PROBE_RETRY_SECONDS)
        try:
            return _spec_context(db, spec, spec_md, role="plan probe", plan=plan)
        except RunnerOutage as e:
            last = e
    raise PlanProbeOutage(str(last))


def _drop_undeliverable_manifest_entries(spec: Spec, entries: list) -> list:
    """Remove manifest entries that can never be delivered (DEV-499).

    In manifest mode each file costs its own agent call, so an entry on
    `protected_paths` is a guaranteed-wasted call: DEV-427 strips those paths
    before dispatch, the worktree keeps base_ref's copy, and whatever was
    generated is discarded. On Centipede run 5 that was 1 of 7 calls.

    It also corrupts a signal. The runner banners every off-limits file the
    implementer touched, which is how a reviewer spots an implementer going out
    of bounds — but when the manifest *told* it to write the file, the banner
    reports a violation that never happened and buries the real ones.

    Filtered here rather than in the manifest prompt because a prompt rule is
    advisory and this one has to hold.
    """
    strategy = core._load_plan(spec).get("test_strategy")
    protected = set()
    if isinstance(strategy, dict):
        protected = {str(p).strip() for p in (strategy.get("protected_paths") or []) if p}
    if not protected:
        return entries
    kept: list = []
    dropped: list = []
    for e in entries:
        (dropped if e.path.strip() in protected else kept).append(e)
    if dropped:
        # Logged, never silent: _verify_manifest_workspace (DEV-106) treats a
        # manifest-declared file missing from the workspace as an anomaly, and
        # this is a deliberate omission rather than that.
        logger.info("spec %s: dropped %d protected path(s) from the manifest — "
                    "they cannot be delivered and each would cost a generation "
                    "call: %s", spec.id, len(dropped),
                    ", ".join(e.path for e in dropped))
    return kept


def _drop_undeclared_manifest_entries(spec: Spec, entries: list) -> list:
    """Remove manifest entries the approved plan never declared (DEV-604).

    The plan's implement.outputs are operator-approved; a manifest that adds
    paths beyond them is inventing scope. Run 18's manifest added
    DtypeValidation.swift — a file the design designates read-only — at a bare
    path that could never compile, and spent a generation call producing junk
    that would have ridden into the delivered branch (DEV-499's signature).

    Two deliberate outs: a plan that declares no implement outputs gives
    nothing to constrain against, and a manifest with NO declared match at all
    is more likely path drift (DEV-601) than pure invention — emptying it
    would turn one path-shape mismatch into a no-file build, so both cases
    keep every entry.
    """
    declared = set(core._planned_implement_outputs(spec))
    if not declared:
        return entries
    kept: list = []
    dropped: list = []
    for e in entries:
        (kept if e.path.strip() in declared else dropped).append(e)
    if not kept:
        logger.warning(
            "spec %s: no manifest entry matches any of the plan's %d "
            "implement output(s) — path drift (DEV-601)? keeping all %d "
            "entries rather than emptying the manifest",
            spec.id, len(declared), len(entries))
        return entries
    if dropped:
        logger.warning(
            "spec %s: dropped %d manifest entr%s the plan never declared "
            "(implement.outputs constrain the manifest, DEV-604): %s",
            spec.id, len(dropped), "y" if len(dropped) == 1 else "ies",
            ", ".join(e.path for e in dropped))
    return kept


def _spec_context(
    db: "Database | None", spec: Spec, spec_md: str, *, role: str,
    extra_candidates: "Iterable[str]" = (), plan: "dict | None" = None,
) -> SpecContext:
    """The spec's repository context (DEV-632) — the only door to the
    runner's read path for prompt context.

    Every role used to run its own fetch: the implementer's (DEV-571), the
    architect's (DEV-599), manifest mode's (DEV-604), and a protected-file
    fetch at five more sites, each with its own outage handling and log
    line. The stage fetches the declared modification set and the protected
    references together, once per spec, persists the result beside the
    ledger, and hands each role a view. It raises RunnerOutage — before
    any model call — when the runner is down and nothing earlier exists to
    fall back on (DEV-620); a refresh that finds the runner down keeps the
    last good fetch (DEV-544). *db* may be None for probes without a
    workspace: then nothing is persisted or recorded.
    """
    spec_dir = db.spec_dir(spec.id) if db is not None else None
    ctx, fetched = _context.assemble(
        spec_id=spec.id, spec_dir=spec_dir,
        plan=core._load_plan(spec) if plan is None else plan,
        spec_md=spec_md, role=role, extra_candidates=extra_candidates,
        fetch=test_runner.fetch_repo_files)
    if fetched and db is not None:
        # DEV-642: the repository version of every editable file is the
        # baseline the shrink guard judges later writes against — recorded
        # here so it is armed for every caller, not per role.
        core._note_baseline(db, spec, ctx.editable_files, role)
        # DEV-669: its own kind, with a fixed schema — no longer an AGENT_RAN
        # row that every per-agent query had to filter out.
        db.record_event(EventKind.CONTEXT_ASSEMBLED, spec_id=spec.id,
                        payload={"trigger": role, **ctx.summary()})
    return ctx


def _project_fact_file(repo: str, path: str, base_ref: str) -> "str | None":
    """One repository file, read to learn a FACT about the target (DEV-1047).

    The second door to the runner's read path, beside `_spec_context`, and
    deliberately not the same one. What comes through `_spec_context` is
    context: it is persisted in context.json and served to a role as an
    editable or protected file. A project file read to answer "is this target
    default-isolated to the main actor?" must be neither, or the implementer
    is handed a 2,000-line project.pbxproj to edit. So the caller gets the
    text and nothing is recorded.

    None when the file does not read, whatever the reason: the caller decides
    nothing from a file it did not see.
    """
    try:
        files, _problems = test_runner.fetch_repo_files(
            repo, [path], base_ref=base_ref, timeout=10)
    except Exception:
        return None
    return files[0][1] if files else None


def _protected_files_soft(db: Database, spec: Spec, spec_md: str, *,
                          role: str) -> list[tuple[str, str]]:
    """Protected files for callers that run AFTER a role's output exists —
    the post-implement normalization and synthesis. There is nothing to
    park: the generation is done, so an outage degrades to no read-only
    context, as those sites always did (the stage keeps the last fetch when
    it has one, so this is rarer than before)."""
    try:
        return _spec_context(db, spec, spec_md, role=role).protected_files
    except RunnerOutage as e:
        logger.warning("spec %s: protected files unavailable to the %s — the "
                       "runner did not answer (%s)", spec.id, role, e)
        return []


def _block_plan_for_unreadable_modification(
    db: Database, spec: Spec, paths: list[str]
) -> None:
    """Fail the spec instead of letting it overwrite files it has never read.

    NOT routed through _reject_plan_for_validation: that hands the plan back to
    the planner for another round, and replanning cannot give the pipeline an
    ability it structurally lacks — it would just loop until the round budget
    ran out. This is a hard stop that needs a human.
    """
    bullets = "\n".join(f"- `{p}`" for p in paths)
    logger.error(
        "spec %s: plan declares %d existing file(s) as modified but the "
        "implementer cannot be given their contents (DEV-492) — failing rather "
        "than overwriting: %s", spec.id, len(paths), ", ".join(paths))
    gate = db.create_gate(
        spec_id=spec.id,
        gate_type=GateType.CLARIFICATION,
        prompt_md=(
            "## Blocked — this spec modifies files the implementer cannot read\n\n"
            "The change surface marks these as **modify**:\n\n"
            f"{bullets}\n\n"
            "The implementer is never given existing file contents, so it would "
            "re-emit each of these from the spec and design alone and the runner "
            "would write that reconstruction over the real file. Where the "
            "invention happens to compile, the loss is silent.\n\n"
            "This is structural (DEV-492), not a prompt problem — no amount of "
            "instruction can make an agent preserve what it has never seen.\n\n"
            "**Options:** rewrite the spec so every output is a new file, wait "
            "for the runner read path, or set "
            "`AUTONOMOUS_ALLOW_UNREAD_FILE_MODIFICATION=1` to accept the risk "
            "deliberately."
        ),
    )
    db.respond_to_gate(gate.id, "rejected", notes="blocked by DEV-492 guard",
                       responded_by=("pipeline", "dev492_unread_file_guard"))
    common._abort(db, spec, None,
           "spec modifies files the implementer cannot read (DEV-492 guard)",
           phase="unread_file_guard", role="planner")


def _planned_output_existence(db: Database, spec: Spec, spec_md: str,
                              yaml_text: str) -> "set[str] | None":
    """Which of the plan's implement outputs exist at base_ref, or None when
    that is not known for every one of them (DEV-980).

    The tier rule that reads this makes a plan LOW for creating files only,
    so "the runner did not say" must not read as "new": one unknown path and
    the answer is None.
    """
    import yaml as _yaml
    try:
        plan = _yaml.safe_load(yaml_text)
    except _yaml.YAMLError:
        return None
    outputs = _context.planned_outputs(plan) if isinstance(plan, dict) else []
    if not outputs:
        return None
    try:
        ctx = _spec_context(db, spec, spec_md, role="tier", plan=plan)
    except Exception as exc:
        logger.info("spec %s: could not read which planned files exist (%s) — "
                    "the tier is computed without it", spec.id, exc)
        return None
    statuses = {p: ctx.status(p) for p in outputs}
    if any(s not in ("found", "absent") for s in statuses.values()):
        return None
    return {p for p, s in statuses.items() if s == "found"}


def _accept_plan(db: Database, spec: Spec, spec_dir, result: PlannerYaml) -> None:
    """Persist a YAML plan to disk and create the plan_approval gate."""
    yaml_text = result.yaml_text

    # DEV-426: a plan that cannot dispatch must never reach a human gate. Three
    # consecutive runs of the same spec lost test_strategy keys into `notes`
    # prose; each cost a review round, and a dropped `protected_paths` silently
    # disables the scaffold protection with no error at all.
    try:
        spec_md_path = spec_dir / spec.source_md_path
        spec_md = spec_md_path.read_text() if spec_md_path.exists() else ""
    except OSError:
        spec_md = ""
    # DEV-573: operator-authored protection metadata never rides on the model's
    # willingness to copy it — restore it mechanically before validating, so a
    # drop self-heals instead of burning a planner round.
    yaml_text = _overlay_operator_test_strategy(yaml_text, spec_md, spec.id)
    problems = _validate_test_strategy(yaml_text, spec_md)
    if problems:
        _reject_plan_for_validation(db, spec, problems, yaml_text)
        return

    # DEV-483: a criterion the harness cannot decide fails every implementation,
    # and only after design, implementation and a Mac dispatch. Two plans asked
    # for a pre-fix run, a `git status` listing and an exact warning count; each
    # was researched, approved, and impossible. Bounce it here, with the
    # criterion quoted and the single-run alternative, before a reviewer reads it.
    criteria_problems = _plan_criteria.unevaluable_criteria(yaml_text)
    if criteria_problems:
        _reject_plan_for_validation(db, spec, criteria_problems, yaml_text,
                                    guidance=_plan_criteria.REJECTION_GUIDANCE)
        return

    # DEV-601: the planner's phase paths are free text and nothing checked them
    # against the repo. A bare filename where the repo holds `Dir/File.swift` is
    # not cosmetic — run 42 turned three of them into five separate failures,
    # ending with the pipeline telling the implementer to create root-level
    # files. Correct what is mechanically derivable, bounce what is not a path.
    yaml_text, path_problems = _resolve_plan_phase_paths(
        db, spec, spec_md, yaml_text)
    if path_problems:
        _reject_plan_for_validation(db, spec, path_problems, yaml_text)
        return

    # Checked before the human gate for the same reason DEV-426 moved test_strategy
    # validation here: an operator should not spend a review round approving a plan
    # the pipeline cannot execute without destroying work.
    # The block is now conditional on the files actually being unreadable. When
    # DEV-492's read path can serve them the pipeline is no longer guessing, so
    # refusing would block precisely the specs the read path exists to enable.
    # Probing here doubles as a pre-flight: a change-surface row naming a path
    # that does not exist at base_ref is caught before a human reviews the plan,
    # not after the implementer has written an invention over it.
    if not ALLOW_UNREAD_FILE_MODIFICATION:
        try:
            unreadable = _unreadable_declared_modifications(
                spec, yaml_text, spec_md, db=db)
        except PlanProbeOutage as e:
            # DEV-762: the runner, not the repository, is what could not
            # answer. Park by leaving PENDING_PLAN (the planner transport-error
            # precedent) rather than the DEV-492 terminal block, which is for a
            # path that genuinely does not exist at base_ref.
            logger.warning("spec %s: plan probe could not reach the runner "
                           "after %d retries (%s) — leaving PENDING_PLAN for "
                           "the next tick", spec.id, PLAN_PROBE_RETRIES, e)
            db.record_event(
                EventKind.PLANNER_RAN, spec_id=spec.id,
                payload={"transient_error": f"RunnerOutage: {e}",
                         "phase": "plan_probe", "runner_outage": True,
                         "no_verdict": True})
            return
        if unreadable:
            _block_plan_for_unreadable_modification(db, spec, unreadable)
            return

    # DEV-1121: tasks are built from the top-level `phases` only. A plan
    # without them passed every check above (DEV-601 returns no problems when
    # it finds no phase paths), opened a plan gate, and aborted in bootstrap
    # the moment it was approved: spec_b059bd43 had `phases` nested under
    # `constraints`. Bounce it to the planner before anyone reviews it.
    phases_problems = _plan_phases.phases_problems(yaml_text)
    if phases_problems:
        _reject_plan_for_validation(db, spec, phases_problems, yaml_text,
                                    guidance=_plan_phases.REJECTION_GUIDANCE)
        return

    # DEV-980: the tier is computed from the plan as it will be approved
    # (after the path corrections above), and shown on the gate.
    tier = policy_gate.assign_plan_tier(
        db, spec, yaml_text, _planned_output_existence(db, spec, spec_md, yaml_text))
    caveats = target_preflight.check(yaml_text)

    yaml_path = spec_dir / "plan.yaml"
    yaml_path.write_text(yaml_text + "\n")
    # One commit (DEV-919): PLAN_REVIEW with no plan_approval gate is a spec
    # waiting on a decision nobody was asked for.
    with db.transaction():
        db.update_spec_status(
            spec.id,
            SpecStatus.PLAN_REVIEW,
            normalized_yaml=yaml_text,
        )
        db.create_artifact(
            spec_id=spec.id,
            kind=ArtifactKind.SPEC_YAML,
            path="plan.yaml",
        )
        db.create_gate(
            spec_id=spec.id,
            gate_type=GateType.PLAN_APPROVAL,
            prompt_md=common._format_plan_gate_prompt(
                spec, yaml_text,
                target_preflight.block(caveats) + policy_gate.tier_block(tier)),
            basis=policy_gate.plan_basis(caveats=caveats),
        )
    logger.info("spec %s: plan accepted (%d bytes), plan_approval gate created",
                spec.id, len(yaml_text))


def _emit_clarification(db: Database, spec: Spec,
                        result: PlannerClarify) -> None:
    """Create a clarification gate and park the spec until the human responds."""
    with db.transaction():  # one commit, as in _accept_plan (DEV-919)
        db.update_spec_status(spec.id, SpecStatus.NEEDS_CLARIFICATION)
        db.create_gate(
            spec_id=spec.id,
            gate_type=GateType.CLARIFICATION,
            prompt_md=common._format_clarification_gate_prompt(spec, result.questions),
        )
    logger.info("spec %s: planner needs clarification (%d questions)",
                spec.id, len(result.questions))


def _process_needs_clarification(db: Database, spec: Spec) -> None:
    """Check the latest clarification gate; if resolved, advance the spec.

    Approved → return to PENDING_PLAN so the planner re-runs with the
    answers in the next tick. Rejected → mark the spec CANCELLED.
    """
    gate = common._latest_gate_of_type(db, spec.id, GateType.CLARIFICATION)
    if gate is None:
        common._abort(db, spec, None,
               "NEEDS_CLARIFICATION but no clarification gate exists",
               phase="clarification")
        return

    if gate.status == GateStatus.PENDING:
        return  # waiting on the human

    if gate.status == GateStatus.APPROVED:
        if not gate.reviewer_notes:
            logger.warning("spec %s: clarification approved with no notes; "
                           "planner will re-run without new context", spec.id)
        logger.info("spec %s: clarification answered, returning to "
                    "PENDING_PLAN for replanning", spec.id)
        db.update_spec_status(spec.id, SpecStatus.PENDING_PLAN)
    elif gate.status == GateStatus.REJECTED:
        logger.info("spec %s: clarification rejected, cancelling spec",
                    spec.id)
        db.update_spec_status(spec.id, SpecStatus.CANCELLED)


def _process_plan_review(db: Database, spec: Spec) -> None:
    """Look for a resolved plan_approval gate and act on it."""
    gate = common._latest_gate_of_type(db, spec.id, GateType.PLAN_APPROVAL)
    if gate is None:
        common._abort(db, spec, None, "PLAN_REVIEW without a plan_approval gate", phase="plan_review")
        return

    if gate.status == GateStatus.PENDING:
        # Waiting on a person, unless a policy rule covers this plan
        # (DEV-980); its approval is read on the next tick like any other.
        policy_gate.maybe_answer(db, spec, gate)
        return

    if gate.status == GateStatus.APPROVED:
        logger.info("spec %s: plan approved, transitioning to EXECUTING", spec.id)
        db.update_spec_status(spec.id, SpecStatus.EXECUTING)
    elif gate.status == GateStatus.REJECTED:
        # The reviewer's rejection notes become a synthetic clarification
        # round so the planner sees them on its next pass.
        logger.info("spec %s: plan rejected, replanning with notes=%r",
                    spec.id, gate.reviewer_notes)
        if gate.reviewer_notes:
            new_gate = db.create_gate(
                spec_id=spec.id,
                gate_type=GateType.CLARIFICATION,
                prompt_md=("## Plan rejection feedback\n\n"
                           "The reviewer rejected the previous plan with "
                           "the following notes — treat them as new "
                           "requirements and revise."),
            )
            db.respond_to_gate(new_gate.id, "approved",
                               notes=gate.reviewer_notes,
                               responded_by=("pipeline", "plan_rejection_feedback"))
        db.update_spec_status(spec.id, SpecStatus.PENDING_PLAN)
