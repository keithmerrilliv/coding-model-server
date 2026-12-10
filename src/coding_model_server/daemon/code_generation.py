"""Generating the implementation: single-call, manifest and per-file modes, and the edits they apply.

Moved out of orchestrator_daemon.py (DEV-1007).
"""
from __future__ import annotations

import logging
import dataclasses
import json
import os
import re
from coding_model_autonomous import (
    Database,
    EventKind,
    GateType,
    SpecStatus,
)
from coding_model_autonomous.models import Spec
from coding_model_autonomous import (
    apply_edits, languages, settings,
)
from coding_model_autonomous.retry_policy import (
    rotation as _implementer_rotation,)
from coding_model_autonomous.parsers import (
    ImplementerResult,
    ManifestEntry,
    ManifestResult,
    parse_implementer_response,
    parse_manifest_response,
    ParseError,
)
from coding_model_autonomous.messages import (
    build_implementer_message,
    build_manifest_message,
    build_per_file_message,
    estimate_design_file_count,
    file_memory_query,
    implementer_max_tokens_for,
    spec_memory_query,
    summarize_written_files,
    use_manifest_mode,
)
from coding_model_autonomous._http import (
    accumulate_agent_fields,
    agent_event_fields,
)
from coding_model_autonomous.retrieval_terms import retrieval_terms
from coding_model_server.daemon import common
from coding_model_server.daemon import core
from coding_model_server.daemon import budgeting
from coding_model_server.daemon import build_feedback
from coding_model_server.daemon import planning
from coding_model_server.daemon import reviewer_stage
from coding_model_server.daemon import build_check
from coding_model_autonomous.workspace import (
    ArtifactLedger,
    artifact_path, read_bytes_nofollow, symlink_in_path,
)
from coding_model_autonomous import diagnostics as _diagnostics
from coding_model_autonomous import context as _context
from coding_model_autonomous import _http

logger = logging.getLogger("orchestrator")


_change_surface = _context.change_surface  # DEV-630: the typed reading


def _generate_implementation(
    db: Database, spec: Spec, task, spec_dir,
    spec_md: str, design_md: str, chosen_agent: "str | None",
    clarifications: list, rejection_notes: "str | None",
    tally: "dict | None" = None,
) -> "ImplementerResult | ParseError":
    """Produce the implementation for a spec.

    Large designs go file-by-file via a manifest (no single-call output
    ceiling); small designs use the legacy one-shot call. Both return an
    ImplementerResult (list of (path, content)) or a ParseError, which the
    caller handles identically (rotation retry on ParseError).
    """
    n_files = estimate_design_file_count(design_md)
    # DEV-546: conditions the reviewer attached when APPROVING this design.
    # Fetched here so both generation paths get them from one place.
    approval_conditions = core._approved_gate_conditions(
        db, spec.id, GateType.DESIGN_APPROVAL)
    if approval_conditions:
        logger.info("spec %s: carrying %d chars of design-approval conditions "
                    "into the implementer prompt (DEV-546)",
                    spec.id, len(approval_conditions))
    if use_manifest_mode(design_md):
        logger.info("spec %s: manifest mode (design enumerates ~%d files >= "
                    "threshold %d)", spec.id, n_files, settings.MANIFEST_FILE_THRESHOLD)
        return _generate_via_manifest(
            db, spec, task, spec_dir, spec_md, design_md,
            chosen_agent, clarifications, rejection_notes, tally=tally,
            approval_conditions=approval_conditions,
        )

    # Single-call path: one response with every file, budget scaled to the design.
    # The implementer selects from the context stage (DEV-632): the declared
    # modification set — change-surface rows plus the approved plan's
    # implement.outputs (DEV-571) — as it exists at base_ref, and the
    # protected references, from one fetch shared with the architect.
    planned = core._planned_implement_outputs(spec)
    view = planning._spec_context(db, spec, spec_md, role="implementer").select(
        "implementer", planned=planned)
    # DEV-638: the plan's implement outputs that are NOT existing files are the
    # new ones — the prompt names each path's mandatory form so a NEW path
    # never draws SEARCH/REPLACE blocks (five of run 21's eleven rotations).
    new_files = view.new_files
    # DEV-790: on a retry, the previous attempt's NEW files are served as
    # editable content — a cited one-line fix becomes a one-line SEARCH/REPLACE
    # instead of a five-file regeneration by a model that never saw them.
    prior_new, new_files = core._prior_new_files_as_editable(
        spec_dir, task.retry_count, new_files)
    editable_seed = list(view.existing_files) + prior_new
    if prior_new:
        logger.info("spec %s: retry %d — %d prior-attempt new file(s) served as "
                    "editable content: %s (DEV-790)", spec.id, task.retry_count,
                    len(prior_new), ", ".join(p for p, _ in prior_new))
    impl_max_tokens = implementer_max_tokens_for(design_md)
    # DEV-698: the implementer writes the stubs and meets the compiler, so it
    # needs this more than the architect did. Computed from the full context,
    # not the budget-trimmed render.
    unresolved = reviewer_stage._unresolved_for(view)

    standing_rules = languages.render_target_rules(
        build_check._operator_test_strategy(spec))   # DEV-784

    def _implementer_prompt(existing, reference, omitted_e=None, omitted_r=None):
        return build_implementer_message(
            spec_md, design_md, rejection_notes=rejection_notes,
            clarifications=clarifications, existing_files=existing,
            reference_files=reference,
            approval_conditions=approval_conditions,
            unresolved=unresolved,
            edit_mode=settings.DIFF_BASED_EDITS and bool(existing),
            new_files=new_files,
            omitted_existing=omitted_e, omitted_reference=omitted_r,
            standing_rules=standing_rules or None)

    # DEV-633: budget the two file sections against the window that will
    # actually receive them, BEFORE rendering. fixed_chars is what this exact
    # prompt costs with both sections empty — measured, not estimated a second
    # time. (The per-path file-mode lines edit mode adds scale with the path
    # count, not with content; they are inside the allocator's headroom.)
    alloc = budgeting._prompt_budget(
        spec.id, "implementer",
        fixed_chars=budgeting._message_chars(_implementer_prompt([], [])),
        completion_tokens=impl_max_tokens, agent=chosen_agent,
        sections=[
            _context.Section(_context.SECTION_EDITABLE, editable_seed,
                             settings.EXISTING_FILES_MAX_CHARS),
            _context.Section(_context.SECTION_PROTECTED, view.reference_files,
                             settings.PROTECTED_FILES_MAX_CHARS),
        ],
        candidates=_implementer_rotation())
    budgeting._note_budget(tally, alloc, impl_max_tokens)
    if alloc.agent != chosen_agent:
        budgeting._note_reroute(db, spec, task, chosen_agent, alloc.agent)
    chosen_agent = alloc.agent
    existing_files = alloc.files(_context.SECTION_EDITABLE)
    # DEV-581: emit anchored SEARCH/REPLACE edits for existing files instead of
    # re-emitting them whole — but only when the flag is on AND there is at least
    # one existing file to edit. With the flag off this is byte-identical to the
    # legacy whole-file path (build_implementer_message + parse_implementer_response).
    # The list is the ALLOCATED one: an edit block can only be anchored against
    # content the prompt actually carried.
    edit_mode = settings.DIFF_BASED_EDITS and bool(existing_files)
    surface = _change_surface(spec_md)
    if settings.DIFF_BASED_EDITS and not existing_files and surface.kind == "unrecognised":
        # DEV-630: same distinction as the plan-validation guard. The spec has
        # a table; edit mode could not read a path from it; the "edit mode
        # DISARMED" warning below only fires when a path WAS read, so this
        # case used to disarm with no line at all — DEV-621's run 19.
        logger.warning(
            "spec %s: the change-surface table has %d row(s) but no path could "
            "be read from any of them — edit mode cannot tell whether existing "
            "files are involved and is NOT armed (DEV-630)", spec.id, surface.rows)
    if settings.DIFF_BASED_EDITS and not existing_files and surface.any:
        # DEV-620: the silent version of this was run 19's only trace — a log
        # line missing its "[diff-based edits]" suffix.
        logger.warning(
            "spec %s: diff-based edits configured and the spec names existing "
            "files, but none were supplied — edit mode DISARMED, implementer "
            "will re-emit whole files", spec.id)
    reference_shown = alloc.files(_context.SECTION_PROTECTED)
    messages = _implementer_prompt(
        existing_files, reference_shown,
        omitted_e=alloc.dropped(_context.SECTION_EDITABLE),
        omitted_r=alloc.not_shown(_context.SECTION_PROTECTED))
    logger.info("spec %s: single-call implementer budget=%d tokens (~%d files)%s",
                spec.id, impl_max_tokens, n_files,
                " [diff-based edits]" if edit_mode else "")
    meta: dict = {}
    # DEV-497: the single-call path retrieved on its last user message — the
    # DEV-546 conditions block plus the spec preamble — the DEV-489 defect
    # back again. The title is the query, as the architect already does.
    # DEV-924: retrieval is built from what this prompt carries — the
    # ALLOCATED files, since a file the budget dropped is not in front of the
    # model — with the design, the spec and, on a retry, the compiler errors
    # in the rejection note. retrieval_terms decides the frameworks and the
    # lookups together; the title alone is the same query on every attempt
    # and reads like product prose.
    shown = [c for _, c in existing_files] + [c for _, c in reference_shown]
    terms = retrieval_terms(shown, design=design_md, spec=spec_md,
                            feedback=rejection_notes)
    raw = _http.call_agent("implementer", messages, agent=chosen_agent,
                     max_tokens=impl_max_tokens, meta=meta,
                     memory_query=spec_memory_query(spec_md),
                     language=core._spec_language(spec),
                     frameworks=terms.frameworks,
                     implied_frameworks=terms.implied,
                     memory_symbols=terms.symbols,
                     memory_members=terms.members,
                     memory_queries=terms.queries)
    common._note_truncation(db, spec, task, "implementer", meta, impl_max_tokens)
    if tally is not None:
        accumulate_agent_fields(tally, meta)
        if meta.get("truncated"):
            tally["truncated"] = True
            tally["max_tokens"] = impl_max_tokens
    if not edit_mode:
        return parse_implementer_response(raw)
    return _resolve_edit_mode_response(raw, existing_files)


def _resolve_edit_mode_response(
    raw: str, existing_files: "list[tuple[str, str]]"
) -> "ImplementerResult | ParseError":
    """Turn a diff-based-edit response into write-ready files (DEV-581).

    New files arrive as whole-file <<<FILE>>> blocks (parsed the normal way) and
    pass through. Existing files arrive as `### path` + SEARCH/REPLACE edit
    blocks and are applied mechanically against the current repo content in
    ``existing_files``. The apply is pure (apply_edits.resolve_edits) — an anchor
    that is missing or ambiguous never overwrites, drops or partially applies a
    file; it becomes an ``apply_errors`` entry that the caller routes back to the
    implementer.
    """
    parsed = parse_implementer_response(raw)
    whole = parsed.files if isinstance(parsed, ImplementerResult) else []
    dup = parsed.duplicate_paths if isinstance(parsed, ImplementerResult) else []
    marker_anomalies = (parsed.marker_anomalies
                        if isinstance(parsed, ImplementerResult) else [])
    resolved = apply_edits.resolve_edits(whole, raw, dict(existing_files))
    if not resolved.files and not resolved.errors:
        # No whole-file blocks and no edit blocks: genuinely unparseable, same as
        # the whole-file path's "no blocks" ParseError (drives rotation-retry).
        return ParseError(
            "No <<<FILE: path>>>…<<<END_FILE>>> blocks and no SEARCH/REPLACE "
            "edit blocks found", raw)
    return ImplementerResult(
        files=resolved.files, raw=raw, duplicate_paths=dup,
        marker_anomalies=marker_anomalies,
        apply_errors=resolved.errors,
        # DEV-637: parallel to apply_errors, with the COMPLETE SEARCH text.
        apply_failures=[dataclasses.asdict(f) for f in resolved.failures],
        # DEV-638: which ladder tier landed each block.
        edit_applies=[dataclasses.asdict(a) for a in resolved.applied])


def _persist_manifest(spec_dir, entries) -> None:
    """Write manifest.json so a later retry can reuse the file set and regenerate
    only the reviewer-cited files (targeted retry, #4b)."""
    try:
        data = [{"path": e.path, "purpose": e.purpose, "exports": e.exports}
                for e in entries]
        (spec_dir / "manifest.json").write_text(json.dumps(data, indent=2))
    except OSError as exc:
        logger.warning("could not persist manifest.json: %s", exc)


def _load_prior_manifest_run(spec_dir, retry_count: int):
    """Load the previous attempt's manifest + file contents from its snapshot.

    Returns (entries, {path: content}) for a targeted retry, or None when no
    usable prior manifest is available (e.g. the prior attempt used single-call
    mode, or the snapshot is missing). The snapshot for attempt N-1 lives at
    ``retry_history/retry_<N-1>/`` (written by _clean_spec_dir_for_retry before
    the wipe)."""
    snap = spec_dir / "retry_history" / f"retry_{retry_count - 1}"
    mpath = snap / "manifest.json"
    if not mpath.is_file():
        return None
    try:
        data = json.loads(mpath.read_text())
        entries = [ManifestEntry(path=d["path"], purpose=d.get("purpose", ""),
                                          exports=d.get("exports", ""))
                   for d in data]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("targeted retry: failed to load prior manifest.json: %s", exc)
        return None
    prior_files: dict = {}
    for e in entries:
        # manifest.json sits in a workspace the code under test could write,
        # so its paths get the same traversal and symlink refusals as any
        # artifact read.
        try:
            artifact_path(snap, e.path)
        except ValueError as exc:
            logger.warning("targeted retry: prior manifest entry refused: %s", exc)
            continue
        fp = snap / e.path
        if symlink_in_path(snap, e.path) or not fp.is_file():
            continue
        try:
            prior_files[e.path] = read_bytes_nofollow(fp).decode("utf-8")
        except (OSError, UnicodeDecodeError):
            pass
    if not entries or not prior_files:
        return None
    return entries, prior_files


# DEV-434: how many consecutive attempts may repeat the same diagnostics before
# the targeted retry gives up and regenerates everything. 1 means "the second
# identical failure widens".
TARGETED_RETRY_MAX_REPEATS = int(
    os.getenv("AUTONOMOUS_TARGETED_RETRY_MAX_REPEATS", "1"))


_unattributed_errors = _diagnostics.unattributed_errors


def _build_from_manifest(
    db, spec, task, spec_md, design_md, entries, chosen_agent,
    clarifications, rejection_notes, *, prior_files, only, raw,
    tally: "dict | None" = None,
    approval_conditions: "str | None" = None,
) -> "ImplementerResult | ParseError":
    """Produce every file in the manifest, in dependency order.

    When *only* is a set of paths (targeted retry), files NOT in it are reused
    verbatim from *prior_files*; the cited files are regenerated with the
    reviewer feedback. When *only* is None, every file is generated."""
    written: list = []
    failures: list = []
    stale_fallbacks: list = []
    generated = 0
    # Fetched once for the whole manifest rather than per file: one runner call
    # instead of N, which matters on a link that drops every ~66s (DEV-518).
    # The manifest's own paths are candidates too (DEV-571): a manifest path
    # that already exists in the repo is a modification even when the spec's
    # change-surface table forgot it. Entries are ManifestEntry dataclasses —
    # the old isinstance(e, dict) filter silently emptied this list, which is
    # how manifest mode ran blind and regenerated existing files from priors
    # (DEV-604, runs 18 and 19).
    # DEV-632: the manifest's paths join the stage's candidate set; a path
    # the plan did not name is the one case that costs a second fetch.
    view = planning._spec_context(
        db, spec, spec_md, role="implementer",
        extra_candidates=[e.path for e in entries if getattr(e, "path", None)],
    ).select("implementer")
    existing_by_path = view.existing_by_path
    if existing_by_path:
        editable = [e.path for e in entries if e.path in existing_by_path]
        if editable:
            logger.info(
                "spec %s: manifest: %d of %d entries already exist and will "
                "be %s: %s", spec.id, len(editable), len(entries),
                "edited via SEARCH/REPLACE blocks (DEV-581)"
                if settings.DIFF_BASED_EDITS else "regenerated whole",
                ", ".join(editable))
    # Selected once for the whole manifest, same as the editable files: each
    # per-file call is isolated and would otherwise be blind to what the
    # protected scaffold already declares (Centipede run 8).
    reference_files = view.reference_files
    for entry in entries:
        # Manifest mode chains one blocking agent call per file — the
        # longest uninterruptible stretch in the daemon. Check for a
        # pending SIGTERM between files so systemd stop doesn't escalate
        # to SIGKILL mid-manifest (DEV-141).
        if common._shutdown_flag.set:
            raise core.ShutdownRequested(
                f"shutdown requested after {generated} of {len(entries)} files")
        # DEV-583: the operator's cancel is honoured at the same granularity
        # — between files — rather than after every remaining call.
        current = db.get_spec(spec.id)
        if current is not None and current.status is SpecStatus.CANCELLED:
            raise core.SpecCancelled(
                f"spec cancelled after {generated} of {len(entries)} files")
        if only is not None and entry.path not in only and prior_files \
                and entry.path in prior_files:
            content = prior_files[entry.path]  # reuse prior — not cited
        else:
            content = _generate_one_file(
                db, spec, task, spec_md, design_md, entries, entry,
                written, chosen_agent, clarifications, rejection_notes,
                existing_by_path=existing_by_path, tally=tally,
                reference_files=reference_files,
                approval_conditions=approval_conditions,
            )
            generated += 1
        if content is None and prior_files and entry.path in prior_files:
            # Regeneration of a cited file failed. Dropping it would leave a
            # manifest-declared file absent from the workspace, and every
            # test run after that fails on the missing module instead of a
            # code defect — unrecoverable (DEV-106). The prior attempt's
            # version is stale but keeps the file set complete; the reviewer
            # can re-cite it next round.
            content = prior_files[entry.path]
            stale_fallbacks.append(entry.path)
            logger.warning("spec %s: regeneration failed for cited file %s — "
                           "falling back to the prior attempt's version",
                           spec.id, entry.path)
        if content is None:
            failures.append(entry.path)
            logger.warning("spec %s: per-file generation failed for %s",
                           spec.id, entry.path)
            continue
        written.append((entry.path, content))

    if failures or stale_fallbacks:
        db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                        payload={"role": "manifest",
                                 "agent": chosen_agent or settings.role_to_agent("implementer"),
                                 "model_call": False,
                                 "anomaly": "per_file_failures",
                                 "paths": failures,
                                 "stale_fallbacks": stale_fallbacks})
    if not written:
        return ParseError(
            f"manifest mode produced no usable files ({len(failures)} failures)", raw)
    logger.info("spec %s: manifest build wrote %d/%d files "
                "(%d generated, %d reused, %d failed)", spec.id, len(written),
                len(entries), generated, len(written) - generated, len(failures))
    return ImplementerResult(files=written, raw=raw)


def _generate_via_manifest(
    db: Database, spec: Spec, task, spec_dir,
    spec_md: str, design_md: str, chosen_agent: "str | None",
    clarifications: list, rejection_notes: "str | None",
    tally: "dict | None" = None,
    approval_conditions: "str | None" = None,
) -> "ImplementerResult | ParseError":
    """Manifest → per-file generation.

    On a retry with reviewer feedback (#4b), reuse the prior attempt's manifest
    and regenerate ONLY the cited files (reusing the rest from the snapshot),
    skipping the manifest call and the untouched files. Otherwise do a full
    generation: one manifest call, then one bounded call per file."""
    retry_count = getattr(task, "retry_count", 0) or 0

    # ── Targeted retry: regenerate only the reviewer-cited files (#4b) ─────────
    if retry_count > 0 and rejection_notes:
        prior = _load_prior_manifest_run(spec_dir, retry_count)
        if prior is not None:
            entries, prior_files = prior
            # DEV-500: repair here too, not just on full generation. A targeted
            # retry reuses the PRIOR manifest, so a corrupted directory is
            # baked in and every regeneration rewrites the file to the same
            # unbuildable path — the retry cannot fix what the manifest keeps
            # asserting. Repair before computing the cited set so the citation
            # matches the corrected path.
            _repair_manifest_dirs(db, spec, task, entries, design_md)
            # A prior manifest persisted before the DEV-604 constraint can
            # still carry undeclared junk; filter it here too so a targeted
            # retry does not keep regenerating an invented file.
            entries = planning._drop_undeclared_manifest_entries(spec, entries)
            provenance = build_feedback._cite_paths(rejection_notes, {e.path for e in entries})
            build_feedback._log_citations(spec.id, rejection_notes, provenance,
                           {e.path for e in entries})
            cited = set(provenance)
            widened = False

            # DEV-434: the cited files are the ones the compiler NAMED, which
            # is not always where the fix belongs. An access-control error, a
            # missing @testable, a signature mismatch — all of them name the
            # victim rather than the cause, so regenerating the cited set
            # rewrites the same files forever while the defect sits elsewhere.
            # Repetition is the tell, so widen on it rather than looping.
            repeats = build_feedback._consecutive_identical_failures(db, spec.id, rejection_notes)
            if cited and repeats >= TARGETED_RETRY_MAX_REPEATS:
                logger.warning(
                    "spec %s: same diagnostics as the previous %d attempt(s) — "
                    "the fix is not in the cited files; regenerating all %d "
                    "instead of %d", spec.id, repeats, len(entries), len(cited))
                db.record_event(
                    EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                    payload={"role": "manifest", "mode": "widened_after_repeat",
                             "model_call": False,
                             "repeats": repeats, "would_have_regenerated": sorted(cited),
                             "regenerating": len(entries)})
                cited, widened = set(), True  # full regeneration below

            # DEV-435: a diagnostic with no file:line cannot be attributed, so
            # the cited set is whatever cascade errors happened to carry a
            # location — usually the victims. Do not trust it.
            elif cited and _unattributed_errors(rejection_notes):
                logger.warning(
                    "spec %s: build reported an error with no file:line; the "
                    "cited files may be consequences — regenerating all %d "
                    "instead of %d", spec.id, len(entries), len(cited))
                db.record_event(
                    EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                    payload={"role": "manifest", "mode": "widened_unattributed",
                             "model_call": False,
                             "would_have_regenerated": sorted(cited),
                             "regenerating": len(entries)})
                cited, widened = set(), True

            if cited:
                logger.info("spec %s: targeted retry — regenerating %d/%d cited "
                            "files: %s", spec.id, len(cited), len(entries),
                            ", ".join(sorted(cited)))
                db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                                payload={"role": "manifest", "mode": "targeted_retry",
                                         "agent": chosen_agent or settings.role_to_agent("implementer"),
                                         "model_call": False,
                                         "regenerated": sorted(cited),
                                         "cited_by": provenance,  # DEV-539
                                         "reused": len(entries) - len(cited)})
                result = _build_from_manifest(
                    db, spec, task, spec_md, design_md, entries, chosen_agent,
                    clarifications, rejection_notes,
                    prior_files=prior_files, only=cited, raw="targeted-retry",
                    tally=tally, approval_conditions=approval_conditions,
                )
                if not isinstance(result, ParseError):
                    _persist_manifest(spec_dir, entries)
                return result
            elif not widened:
                logger.info("spec %s: targeted retry wanted but no cited files "
                            "matched the manifest — full regeneration", spec.id)

    # ── Full generation: manifest call + per-file ─────────────────────────────
    meta: dict = {}
    manifest_messages = build_manifest_message(
        spec_md, design_md, clarifications,
        approval_conditions=approval_conditions)
    # Nothing in a manifest prompt is droppable — spec, design and the
    # operator's clarifications are the whole ask — so the budget here is only
    # a fit check (DEV-633).
    dispatched = budgeting._ctx_capable_agent(spec.id, chosen_agent, manifest_messages,
                                    settings.MANIFEST_MAX_TOKENS, tally=tally)
    # DEV-676: record the move, as the single-call and per-file paths do; it
    # used to change the agent silently, so ATTEMPT_PLANNED named one that
    # never ran.
    budgeting._note_reroute(db, spec, task, chosen_agent, dispatched)
    chosen_agent = dispatched
    # DEV-507: a manifest parse failure buys a re-call of the manifest, not one
    # of the implementer's MAX_RETRIES attempts. An unreadable response says
    # nothing about whether this agent can do the work (DEV-431), so rotating
    # down a tier over a corrupted delimiter — which is what run 6 of DEV-102
    # did, from its slowest agent to its fastest — spends capability to fix a
    # typo. Only an exhausted parse budget propagates to the caller.
    manifest: ManifestResult | ParseError | None = None
    # DEV-924: a manifest prompt carries no files, so the imports come from
    # the design's skeletons and the symbols from what the spec and design
    # write as code. It carries no rejection note either, so the previous
    # attempt's diagnostics are not looked up here; the per-file calls, which
    # are shown the note, do that.
    terms = retrieval_terms((), design=design_md, spec=spec_md)
    for parse_attempt in range(settings.MANIFEST_PARSE_RETRIES + 1):
        meta = {}
        manifest_raw = _http.call_agent(
            "implementer", manifest_messages,
            agent=chosen_agent, max_tokens=settings.MANIFEST_MAX_TOKENS,
            meta=meta,
            memory_query=spec_memory_query(spec_md),   # DEV-497
            language=core._spec_language(spec),
            frameworks=terms.frameworks,
            implied_frameworks=terms.implied,
            memory_symbols=terms.symbols,
            memory_members=terms.members,
            memory_queries=terms.queries,
        )
        common._note_truncation(db, spec, task, "manifest", meta,
                         settings.MANIFEST_MAX_TOKENS)
        # Before any ParseError return: a manifest call that failed to parse
        # still cost the attempt a full generation, and that is exactly the
        # case a cost-per-attempt query wants to see.
        if tally is not None:
            accumulate_agent_fields(tally, meta)
            if meta.get("truncated"):
                tally["truncated"] = True
                tally["max_tokens"] = settings.MANIFEST_MAX_TOKENS
        manifest = parse_manifest_response(manifest_raw)
        if not isinstance(manifest, ParseError):
            break
        # DEV-507: keep the evidence, as the architect path always has.
        try:
            (spec_dir / f"manifest_failed_response_attempt"
                        f"{task.retry_count}_{parse_attempt + 1}.txt"
             ).write_text(f"# parse error: {manifest.reason}\n\n{manifest_raw}")
        except OSError as e:
            logger.warning("spec %s: could not persist failed manifest "
                           "response: %s", spec.id, e)
        remaining = settings.MANIFEST_PARSE_RETRIES - parse_attempt
        logger.warning(
            "spec %s: manifest parse failed (%s) — %s", spec.id, manifest.reason,
            f"re-calling the manifest ({remaining} parse "
            f"{'retry' if remaining == 1 else 'retries'} left)"
            if remaining else "parse budget exhausted",
        )
        db.record_event(
            EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
            payload={"role": "manifest", "parse_failed": True,
                     "parse_attempt": parse_attempt + 1,
                     "reason": manifest.reason,
                     **agent_event_fields(meta)})
    if isinstance(manifest, ParseError):
        return manifest  # the caller classifies it
    # The parse loop runs at least once (MANIFEST_PARSE_RETRIES >= 0).
    assert manifest is not None
    manifest.entries =planning._drop_undeliverable_manifest_entries(spec, manifest.entries)
    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                    payload={"role": "manifest",
                             "files": len(manifest.entries),
                             "paths": [e.path for e in manifest.entries],
                             **agent_event_fields(meta)})
    logger.info("spec %s: manifest = %d files: %s", spec.id,
                len(manifest.entries), ", ".join(e.path for e in manifest.entries))

    _repair_manifest_dirs(db, spec, task, manifest.entries, design_md)
    # After repair, so a typo'd directory on a DECLARED path is fixed rather
    # than dropped as undeclared.
    manifest.entries = planning._drop_undeclared_manifest_entries(spec, manifest.entries)

    result = _build_from_manifest(
        db, spec, task, spec_md, design_md, manifest.entries, chosen_agent,
        clarifications, rejection_notes,
        prior_files=None, only=None, raw=manifest.raw, tally=tally,
        approval_conditions=approval_conditions,
    )
    if not isinstance(result, ParseError):
        _persist_manifest(spec_dir, manifest.entries)
    return result


# Directory names as the design writes them. It uses a tree layout — `Tests/`
# on one line, `└── CentipedeCoreTests/` on the next — so a full path prefix
# never appears contiguously and matching on prefixes finds nothing. Match on
# individual components instead, which is layout-agnostic.
_DESIGN_DIR_COMPONENT_RE = re.compile(r"([A-Za-z][\w.-]*)/")


def _design_dir_components(design_md: str) -> set:
    """Directory names the design mentions, e.g. {'Sources', 'CentipedeCore',
    'Tests', 'CentipedeCoreTests'} — however the document lays them out."""
    return set(_DESIGN_DIR_COMPONENT_RE.findall(design_md))


def _closest_component(candidate: str, known: set) -> "str | None":
    """The known directory name one substitution from `candidate`, if exactly
    one is.

    Deliberately strict: same length, and either one substitution or one
    adjacent transposition. Both shapes were observed on the same run —
    `CentipedeCoreTests` → `CentipegeCoreTests` (substitution) and
    `CentipedeCore` → `CentidepeCore` (transposition, which is two
    substitutions and so needs its own case). Neither can collide with a
    genuinely new directory, which differs by whole words rather than by one
    letter. Requiring a unique match leaves an ambiguous case alone rather
    than guessing.
    """
    def _near(k: str) -> bool:
        if k == candidate or len(k) != len(candidate):
            return False
        diff = [i for i, (a, b) in enumerate(zip(k, candidate)) if a != b]
        if len(diff) == 1:
            return True
        if len(diff) == 2:
            # A swap of two characters. Not necessarily adjacent: the observed
            # `Centipede` → `Centidepe` swaps the p and d two apart.
            i, j = diff
            return k[i] == candidate[j] and k[j] == candidate[i]
        return False

    matches = [k for k in known if _near(k)]
    return matches[0] if len(matches) == 1 else None


def _repair_manifest_dirs(db, spec, task, entries, design_md: str) -> int:
    """Correct manifest paths whose directory is a near-miss typo (DEV-500).

    A one-character corruption in a directory name is silent and expensive: the
    file lands where no build target claims it, so it is never compiled. The
    sources still build, the pre-existing suite still passes, and the pre-gate
    check reports "compiled and the suite passed" for a spec that delivered
    nothing. Observed live on spec_9872c963, where the implementer emitted
    `Tests/CentipegeCoreTests/CoreLogicTests.swift` after writing the correct
    `Tests/CentipedeCoreTests/` on both previous attempts.

    Repairs in place and returns the number of paths corrected. A path whose
    directory the design never mentions is left alone — the design is the
    authority on layout, and inventing a correction would be worse than the
    typo.
    """
    known = _design_dir_components(design_md)
    if not known:
        return 0
    repaired = 0
    for e in entries:
        parts = e.path.split("/")
        if len(parts) < 2:
            continue
        fixed_parts, changed = [], False
        for part in parts[:-1]:            # directories only; never the filename
            if part in known:
                fixed_parts.append(part)
                continue
            near = _closest_component(part, known)
            if near is None:
                fixed_parts.append(part)
                continue
            fixed_parts.append(near)
            changed = True
        if not changed:
            continue
        corrected = "/".join(fixed_parts + [parts[-1]])
        logger.warning(
            "spec %s: manifest path %r has a directory one character from the "
            "design's — correcting to %r. Left alone, the file lands in no "
            "build target and the suite passes having tested nothing "
            "(DEV-500).", spec.id, e.path, corrected)
        e.path = corrected
        repaired += 1
    if repaired:
        common._anomaly(db, spec, task, "manifest", repaired_paths=repaired)
    return repaired


def _verify_manifest_workspace(db, spec, task, spec_dir) -> "tuple[list, list]":
    """Assert every manifest.json-declared path exists in the live workspace.

    A targeted retry regenerates a subset and reuses the rest, and one
    dropped file (per-file failure, snapshot gap) leaves the workspace
    permanently missing a test-required module: node --test then fails with
    ERR_MODULE_NOT_FOUND on every retry and the spec can never converge
    (DEV-106, spec_54b2c1b3). Missing files are materialized from the newest
    retry_history snapshot that has them; whatever cannot be restored is
    surfaced loudly (error log + event + gate prompt) instead of proceeding
    silently into a doomed test run.

    Returns ``(restored, still_missing)`` path lists. No-op (empty lists)
    when the attempt didn't use manifest mode — manifest.json is wiped by
    _clean_spec_dir_for_retry and only re-persisted on a manifest build.
    """
    mpath = spec_dir / "manifest.json"
    if not mpath.is_file():
        return [], []
    try:
        declared = [d["path"] for d in json.loads(mpath.read_text())]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("spec %s: unreadable manifest.json, skipping workspace "
                       "verification: %s", spec.id, exc)
        return [], []
    missing = [p for p in declared if not (spec_dir / p).is_file()]
    if not missing:
        return [], []

    def _snap_index(p):
        try:
            return int(p.name.rsplit("_", 1)[1])
        except (IndexError, ValueError):
            return -1

    hist = spec_dir / "retry_history"
    snaps = sorted(hist.glob("retry_*"), key=_snap_index, reverse=True) \
        if hist.is_dir() else []
    restored, still_missing = [], []
    for rel in missing:
        content = None
        for snap in snaps:
            fp = snap / rel
            if fp.is_file():
                try:
                    content = fp.read_text()
                    break
                except OSError:
                    continue
        if content is None:
            still_missing.append(rel)
            continue
        ArtifactLedger.open(db, spec, spec_dir).restore(
            rel, content, role="implementer", task_id=task.id,
            retry=task.retry_count)
        restored.append(rel)
    if restored:
        logger.warning("spec %s: restored %d manifest-declared file(s) missing "
                       "from the workspace: %s", spec.id, len(restored),
                       ", ".join(restored))
    if still_missing:
        logger.error("spec %s: manifest-declared file(s) MISSING from the "
                     "workspace and unrecoverable from snapshots: %s",
                     spec.id, ", ".join(still_missing))
    common._anomaly(db, spec, task, "implementer", anomaly="manifest_files_missing",
             restored=restored, still_missing=still_missing, retry=task.retry_count)
    return restored, still_missing


def _generate_one_file(
    db: Database, spec: Spec, task, spec_md: str, design_md: str,
    manifest_entries: list, entry, written: list, chosen_agent: "str | None",
    clarifications: list, rejection_notes: "str | None",
    existing_by_path: "dict[str, str] | None" = None,
    tally: "dict | None" = None,
    reference_files: "list[tuple[str, str]] | None" = None,
    approval_conditions: "str | None" = None,
    parse_retries: "int | None" = None,
    whole_file: bool = False,
) -> "str | None":
    """Generate a single file's content, with bounded parse-retries. Returns the
    content (associated with the manifest's canonical path) or None on failure.

    ``parse_retries`` overrides ``PER_FILE_PARSE_RETRIES`` (a follow-up inside
    a single-call attempt gets exactly one call). ``whole_file`` asks for an
    existing file whole even when diff-based edits are on: the caller has just
    seen this model's edit blocks for it fail to apply. The size refusal below
    still holds, so a file too large to re-emit is never asked for.

    When the target already exists and diff-based edits are on (DEV-581), the
    model is asked for SEARCH/REPLACE edit blocks and the content returned is
    the current file with those edits applied (DEV-604) — an anchor that does
    not apply never overwrites, it retries with the diagnostics threaded into
    the next attempt's prompt."""
    written_summary = summarize_written_files(written)
    existing_content = (existing_by_path or {}).get(entry.path)
    existing_chars = len(existing_content) if existing_content is not None else 0
    edit_mode = (settings.DIFF_BASED_EDITS and existing_content is not None
                 and not whole_file)
    oversized = (existing_content is not None
                 and settings.MANIFEST_WHOLE_FILE_MAX_CHARS
                 and existing_chars > settings.MANIFEST_WHOLE_FILE_MAX_CHARS)
    if oversized and not edit_mode:
        # Whole-file re-emission at this size ships fragments — run 18 gutted a
        # 117-line class to 33 lines, run 19 emitted 43 lines of a 5,804-line
        # file (DEV-604). A loud refusal costs a manifest entry; a silent
        # fragment costs the file.
        logger.error(
            "spec %s: per-file:%s refused — file already exists with %d chars "
            "and it would be re-emitted whole (diff-based edits off, or a "
            "whole-file follow-up) and lose content (DEV-604); enable "
            "AUTONOMOUS_DIFF_BASED_EDITS or raise "
            "AUTONOMOUS_MANIFEST_WHOLE_FILE_MAX_CHARS",
            spec.id, entry.path, existing_chars)
        common._anomaly(db, spec, task, "implementer", anomaly="oversized_whole_file_refused",
                 path=entry.path, existing_chars=existing_chars)
        return None
    target_base = os.path.basename(entry.path)

    def _target_content(files):
        """The block matching the manifest path (full path or basename)."""
        for p, c in files:
            pp = p.strip().lstrip("/")
            if pp == entry.path or os.path.basename(pp) == target_base:
                return c
        return None

    def _per_file_prompt(reference, omitted=None, edit_errors=None):
        return build_per_file_message(
            spec_md, design_md, manifest_entries, entry,
            written_summary, clarifications, rejection_notes,
            existing_content=existing_content,
            reference_files=reference,
            approval_conditions=approval_conditions,
            edit_mode=edit_mode, edit_errors=edit_errors,
            omitted_reference=omitted)

    # DEV-633: the protected section is the only droppable part of a per-file
    # prompt — the target's own content and the manifest are what the call is
    # FOR. Budgeted against the same window the call will go to, and escalated
    # through the rotation before anything is dropped.
    file_alloc = budgeting._prompt_budget(
        spec.id, "implementer",
        fixed_chars=budgeting._message_chars(_per_file_prompt([])),
        completion_tokens=settings.PER_FILE_MAX_TOKENS, agent=chosen_agent,
        sections=[_context.Section(_context.SECTION_PROTECTED,
                                   list(reference_files or []),
                                   settings.PROTECTED_FILES_MAX_CHARS)],
        candidates=_implementer_rotation())
    budgeting._note_budget(tally, file_alloc, settings.PER_FILE_MAX_TOKENS)
    if file_alloc.agent != chosen_agent:
        budgeting._note_reroute(db, spec, task, chosen_agent, file_alloc.agent)
    chosen_agent = file_alloc.agent
    reference_files = file_alloc.files(_context.SECTION_PROTECTED)
    omitted_reference = file_alloc.not_shown(_context.SECTION_PROTECTED)

    # DEV-924: the code this prompt carries — the target as it exists, the
    # allocated references and the design. The same for every parse retry.
    shown = [existing_content, *(c for _, c in reference_files)]
    terms = retrieval_terms(shown, design=design_md, spec=spec_md,
                            feedback=rejection_notes)
    edit_errors = None
    retries = settings.PER_FILE_PARSE_RETRIES if parse_retries is None else parse_retries
    for attempt in range(retries + 1):
        meta: dict = {}
        raw = _http.call_agent(
            "implementer",
            _per_file_prompt(reference_files, omitted_reference, edit_errors),
            agent=chosen_agent, max_tokens=settings.PER_FILE_MAX_TOKENS, meta=meta,
            memory_query=file_memory_query(entry),
            language=core._spec_language(spec),
            frameworks=terms.frameworks,
            implied_frameworks=terms.implied,
            memory_symbols=terms.symbols,
            memory_members=terms.members,
            memory_queries=terms.queries,
        )
        # Counted before any early return below: a truncated or unparseable
        # call still spent the GPU time and the tokens, and an attempt's cost
        # that omits its failed calls understates exactly the attempts worth
        # studying.
        if tally is not None:
            accumulate_agent_fields(tally, meta)
        common._note_truncation(db, spec, task, f"per-file:{entry.path}", meta,
                         settings.PER_FILE_MAX_TOKENS)
        if meta.get("truncated"):
            # Degenerate generation: the model burned the whole budget without
            # finishing the file. Retrying the SAME model just truncates again
            # ~5.5 min later, so don't spend the remaining parse-retries on it —
            # bail now and let the caller rotate to the next implementer.
            logger.warning("spec %s: per-file:%s truncated (agent=%s) — skipping "
                           "remaining parse-retries to advance rotation",
                           spec.id, entry.path, meta.get("agent"))
            return None
        parsed = parse_implementer_response(raw)
        if edit_mode:
            assert existing_content is not None  # edit_mode requires it
            whole = parsed.files if isinstance(parsed, ImplementerResult) else []
            if oversized and _target_content(whole) is not None:
                # The model ignored rule 5 and re-emitted the file whole. At a
                # size no output budget can carry, passing that through is the
                # fragment factory this mode exists to close.
                edit_errors = (
                    f"- you re-emitted `{entry.path}` as a whole <<<FILE:>>> "
                    "block; at its size that loses content. Emit SEARCH/REPLACE "
                    "edit blocks against the shown content instead.")
                logger.warning(
                    "spec %s: per-file:%s re-emitted whole in edit mode "
                    "(attempt %d) — rejected, retrying with feedback",
                    spec.id, entry.path, attempt + 1)
                continue
            resolved = apply_edits.resolve_edits(
                whole, raw, {entry.path: existing_content})
            if resolved.errors:
                edit_errors = "\n".join(f"- {err}" for err in resolved.errors)
                logger.warning(
                    "spec %s: per-file:%s edit blocks failed to apply "
                    "(attempt %d): %s", spec.id, entry.path, attempt + 1,
                    "; ".join(resolved.errors))
                continue
            content = _target_content(resolved.files)
            if content is not None:
                return content
            continue
        if isinstance(parsed, ParseError) or not parsed.files:
            continue
        # Enforce the manifest path: take the block whose path matches (by full
        # path or basename), else the first block the model emitted.
        content = _target_content(parsed.files)
        if content is not None:
            return content
        return parsed.files[0][1]
    return None
