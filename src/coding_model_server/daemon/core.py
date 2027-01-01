"""Shared spec and plan helpers below every stage: the plan, the spec's language and outputs,
role files, retry disposition (dispose), and the daemon's exceptions.

Moved out of orchestrator_daemon.py (DEV-1007).
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from coding_model_autonomous import (
    ArtifactKind,
    Database,
    EventKind,
    GateStatus,
    apply_edits,
    settings,
)
from coding_model_autonomous import context as _context
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous.models import Spec
from coding_model_autonomous.outcome import (
    Failure,
    Hooks,
    repo_packages,
)
from coding_model_autonomous.workspace import (
    ACTION_RENAMED,
    ArtifactLedger,
)
from coding_model_server.daemon import common

logger = logging.getLogger("orchestrator")


class SpecCancelled(RuntimeError):
    """The operator cancelled the spec while a pass was in flight (DEV-583).
    Classified like a shutdown: the work stops, nothing is judged."""


class ShutdownRequested(RuntimeError):
    """Raised between per-file manifest calls when SIGTERM arrived; the
    task is reset to PENDING so the next daemon start re-runs it."""


def _note_baseline(db: Database, spec: Spec, files, role: str) -> None:
    """DEV-642: remember the repository version of every file a role was
    shown, so a later write (any role, including synthesis after every
    attempt failed) is judged against the real file, not the prior write."""
    if not files:
        return
    try:
        n = ArtifactLedger.open(db, spec).record_baseline(files)
    except Exception:
        logger.warning("spec %s: could not record repository baselines from "
                       "the %s fetch", spec.id, role, exc_info=True)
        return
    logger.info("spec %s: ledger recorded %d repository baseline(s) from the "
                "%s fetch", spec.id, n, role)


def _apply_given_files(spec_dir, files, role: str) -> tuple[list, list[str], list[str]]:
    """Take a role's list through the files the spec gives finished.

    A test file a model copies can come back with an assertion less and
    still pass, so a given file is written from the spec itself. The
    reviewer may add tests beside a given file but must not write over it,
    so its entries for given paths are dropped. Every other role gets the
    spec's text for a given path, and a given path nobody wrote and that is
    not yet on disk is added. Returns the new list, the sorted paths whose
    text differed, and the added paths.
    """
    try:
        spec_path = spec_dir / "spec.md"
        if not spec_path.is_file():
            return list(files), [], []
        given = _context.given_files(spec_path.read_text())
    except OSError:
        return list(files), [], []
    if not given:
        return list(files), [], []
    if role == "reviewer":
        return [(p, c) for p, c in files if p not in given], [], []
    present = {p for p, _ in files}
    replaced: list[str] = []
    modified: list = []
    for path, content in files:
        if path in given:
            if content != given[path]:
                replaced.append(path)
            modified.append((path, given[path]))
        else:
            modified.append((path, content))
    added: list[str] = []
    for path, text in given.items():
        if path not in present and not (spec_dir / path).is_file():
            modified.append((path, text))
            added.append(path)
    return modified, sorted(replaced), added


def _write_role_files(db: Database, spec: Spec, task, spec_dir, files,
                      *, role: str, kind: ArtifactKind = ArtifactKind.CODE,
                      retry: "int | None" = None):
    """Write a role's files through the artifact ledger (DEV-642).

    Returns ``(landed, outcomes)``: *landed* is the (path, content) list of
    what actually reached the workspace, with FINAL paths (a collision under
    the rename policy lands at a sibling path), so the tested manifest, the
    reviewer's file list and delivery all describe what is on disk. Every
    refusal and rename is recorded on one AGENT_RAN anomaly event.
    """
    retry = task.retry_count if retry is None else retry
    files, replaced, added = _apply_given_files(spec_dir, files, role)
    if replaced or added:
        db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                        payload={"role": role, "model_call": False,
                                 "mode": "given_files", "replaced": replaced,
                                 "added": added, "retry": retry})
    ledger = ArtifactLedger.open(db, spec, spec_dir)
    landed, outcomes = [], []
    for rel_path, content in files:
        out = ledger.write(rel_path, content, role=role, kind=kind,
                           task_id=task.id, retry=retry)
        outcomes.append(out)
        if out.ok:
            landed.append((out.path, content))
    refused = [o for o in outcomes if o.refused]
    renamed = [o for o in outcomes if o.action == ACTION_RENAMED]
    if refused or renamed:
        db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                        payload={"role": role, "model_call": False,
                                 "anomaly": "artifact_ledger",
                                 "refused": [{"path": o.requested,
                                              "action": o.action,
                                              "prior_role": o.prior_role,
                                              "detail": o.detail}
                                             for o in refused],
                                 "renamed": [{"path": o.requested,
                                              "written_as": o.path,
                                              "prior_role": o.prior_role}
                                             for o in renamed],
                                 "retry": retry})
    return landed, outcomes


class SynthesisNoVerdict(Exception):
    """The synthesis call itself produced no verdict (transport, refusal,
    empty or truncated completion). Carries the Failure so the caller can
    dispose of it without failing the spec."""
    def __init__(self, failure: Failure) -> None:
        super().__init__(failure.detail)
        self.failure = failure


def _hooks() -> Hooks:
    """What outcome.dispose needs from the daemon (DEV-629).

    Synthesis sits above every stage that disposes, so it is looked up at call
    time: the one place the layering bends, and the only late import here.
    """
    def synthesize(*args, **kwargs):
        from coding_model_server.daemon import synthesis_stage
        return synthesis_stage._synthesize_or_fail(*args, **kwargs)

    return Hooks(
        max_retries=lambda: settings.MAX_RETRIES,
        synthesize=synthesize,
        reviewer_parse_retries=lambda: settings.REVIEWER_PARSE_RETRIES,
    )


def _dispose(db: Database, spec: Spec, task, failure: Failure, *,
             reviewer_task=None) -> "_outcome.Disposition":
    return _outcome.dispose(db, spec, task, failure, _hooks(),
                            reviewer_task=reviewer_task)


def _repo_packages_for_spec(spec: Spec) -> set[str]:
    """Top-level packages the target repo owns, for telling a sandbox that
    cannot import them (no verdict) from an implementer that imported the
    wrong thing (a verdict)."""
    return repo_packages(_planned_implement_outputs(spec))


def _load_plan(spec: Spec) -> dict:
    """Parse spec.normalized_yaml into a dict; {} when absent or malformed.

    Callers that merely want to *read* plan fields — implementer
    clarifications, reviewer test_strategy, synthesis framework opts — each
    used to re-implement this guard, and not all of them got it right. A plan
    that does not parse into a mapping already fails loudly in
    _bootstrap_tasks, before the spec can reach EXECUTING, so by the time
    these readers run the YAML is known good and {} means "nothing to read"
    rather than "silently wrong". Keep _bootstrap_tasks itself on raw
    safe_load: that is the one caller that must fail the spec.
    """
    import yaml as _yaml
    if not spec.normalized_yaml:
        return {}
    try:
        plan = _yaml.safe_load(spec.normalized_yaml)
    except _yaml.YAMLError as exc:
        logger.warning("spec %s: failed to parse plan.yaml: %s", spec.id, exc)
        return {}
    return plan if isinstance(plan, dict) else {}


def _planned_implement_outputs(spec: Spec) -> list[str]:
    """File paths the approved plan's implement phase says it will write
    (DEV-571; the derivation lives in the context stage since DEV-632)."""
    return _context.planned_outputs(_load_plan(spec))


def _approved_gate_conditions(db: Database, spec_id: str, gate_type) -> "str | None":
    """Notes a human attached when APPROVING a gate of *gate_type* (DEV-546).

    Rejection notes propagate and demonstrably work — three design rejections
    on run 9 each produced a design that addressed the named items. Approval
    notes were stored on the gate row, mirrored to Jira, and read by nobody,
    while the API accepted `notes` identically on both decisions and the gate
    prompt invited them. Nothing told the reviewer the difference.

    That is not merely a gap, it forces a false choice. The correct review of
    run 9's design 6 was "approve, and fix these three one-liners while you
    implement". The options on offer were "approve and say nothing that
    matters" or "reject and spend another architect round on three lines".
    Taking the former cost an implementer attempt rediscovering, through the
    compiler, a defect that was already written down.
    """
    gate = common._latest_gate_of_type(db, spec_id, gate_type)
    if gate is None or gate.status != GateStatus.APPROVED:
        return None
    notes = (gate.reviewer_notes or "").strip()
    return notes or None


# Matches `path/to/file.ext:LINE` — the citation format the reviewer prompt
# directs the LLM to use in `### Verdict Evidence`. Tolerates 0+ subdirs and
# any extension so we don't have to enumerate languages.
#
# The extension must contain at least one letter (`\w*[A-Za-z]\w*`) and the
# match cannot follow `://`, so `host.tld:port` / `IP:port` inside a URL is no
# longer mistaken for a `path/file.ext:line` citation. Observed false positive:
# `http://192.0.2.10:3001/` matched `50.101:3001` and got annotated
# mid-URL, logging a spurious "100% unverified" on clean reviews.
_CITE_RE: re.Pattern[str] = re.compile(
    r'(?<!://)\b((?:[\w\-]+/)*[\w\-]+\.\w*[A-Za-z]\w*):(\d+)\b'
)


def _verify_review_citations(review_md: str, spec_dir: Path) -> tuple[str, int, int]:
    """Annotate `path:line` citations in *review_md* that don't resolve to
    real files in *spec_dir*. Returns (annotated_md, n_checked, n_unverified).

    The reviewer LLM hallucinates ~1/3 of file-existence claims per
    project_implementer_rotation. Stripping the verdict outright is
    risky — sometimes the cite is a typo on a real bug — so we keep the
    LLM's verdict text and append `[unverified — file not in spec dir]`
    inline after each bogus cite. Human gate sees the discrediting
    annotations alongside the verdict; downstream synthesis can also
    weight unverified claims lower.

    Falls back to a no-op if any citation resolves outside spec_dir
    (path traversal attempts, absolute paths, etc.).
    """
    checked = 0
    unverified = 0
    spec_root = spec_dir.resolve()
    line_counts: dict[Path, int] = {}

    def _annotate(match: re.Match[str]) -> str:
        nonlocal checked, unverified
        path, line = match.group(1), match.group(2)
        candidate = (spec_dir / path).resolve()
        # Refuse to validate paths that escape spec_dir (../etc/passwd-style).
        try:
            candidate.relative_to(spec_root)
        except ValueError:
            return match.group(0)
        checked += 1
        if not candidate.is_file():
            unverified += 1
            return f"{match.group(0)} [unverified — file not in spec dir]"
        # DEV-561: a line number past EOF is the cheapest hallucination
        # signal there is — run 12's fabricated finding cited
        # World.swift:209 in a 192-line file and both citations "verified".
        # Count once per file; a review often cites the same file repeatedly.
        if candidate not in line_counts:
            try:
                with candidate.open("rb") as fh:
                    line_counts[candidate] = sum(1 for _ in fh)
            except OSError:
                line_counts[candidate] = -1  # unreadable — don't judge
        total = line_counts[candidate]
        if total >= 0 and int(line) > total:
            unverified += 1
            return (f"{match.group(0)} [unverified — {path} has only "
                    f"{total} lines]")
        return match.group(0)

    annotated = _CITE_RE.sub(_annotate, review_md)
    return annotated, checked, unverified


def _tolerant_apply_block(applies: "list[dict] | None") -> str:
    """Gate-prompt block naming edits that landed on a non-exact ladder tier
    (DEV-638), or "" when every block matched byte-for-byte."""
    nonexact = [a for a in (applies or [])
                if a.get("tier") not in (None, apply_edits.TIER_EXACT)]
    if not nonexact:
        return ""
    rows = []
    for a in nonexact:
        row = f"- `{a.get('path')}` block #{a.get('block')}: {a.get('tier')}"
        if a.get("tier") == apply_edits.TIER_FUZZY:
            row += f" (similarity {float(a.get('ratio') or 0):.2f})"
        if a.get("line"):
            row += f" at line {a['line']}"
        rows.append(row)
    return (
        "\n\n⚠ **EDITS APPLIED WITH TOLERANT MATCHING** (DEV-638) — these "
        "SEARCH anchors did not match byte-for-byte; the applier matched them "
        "ignoring trailing whitespace or indentation, by similarity, or took "
        "an empty-SEARCH block as a whole new file. Check the diff at each:\n\n"
        + "\n".join(rows) + "\n"
    )


def _tolerant_apply_summary_from_events(db: Database, spec_id: str) -> str:
    """The latest implementer attempt's non-exact applies, as a gate block.

    Reads the most recent implementer generation event (the one carrying
    ``result_kind``); an attempt that applied no edit blocks yields "".
    Never raises — a gate must open even if the event log is odd."""
    try:
        for ev in db.list_events_by_kind(spec_id=spec_id,
                                         kind=EventKind.AGENT_RAN, limit=50):
            payload = getattr(ev, "payload", None) or json.loads(
                getattr(ev, "payload_json", None) or "{}")
            if payload.get("role") != "implementer" or "result_kind" not in payload:
                continue
            return _tolerant_apply_block(payload.get("edit_applies_nonexact"))
    except Exception:
        logger.debug("spec %s: could not summarise edit applies", spec_id,
                     exc_info=True)
    return ""


def _prior_new_files_as_editable(
    spec_dir, retry_count: int, new_files: "list[str]"
) -> "tuple[list[tuple[str, str]], list[str]]":
    """Split the plan's NEW paths into (served-as-editable, still-new) on a
    single-call retry (DEV-790).

    Retry 0 sees only files that exist at base_ref; every planned NEW path is
    emitted whole. From retry 1 on, the previous attempt's version of each
    such path sits in the newest ``retry_history/retry_<N>/`` snapshot, so it
    is returned as ``(path, content)`` for the editable section — anchorable
    with SEARCH/REPLACE and shown under EDIT ONLY like any existing file —
    and dropped from the still-new list. A path no snapshot holds stays new.
    Run 52's retry 1 lost an attempt to SEARCH/REPLACE against files it was
    never shown; run 53's retry 1 omitted a cited file it had never seen.
    """
    if retry_count <= 0 or not new_files:
        return [], list(new_files)
    served: "list[tuple[str, str]]" = []
    still_new: "list[str]" = []
    for rel in new_files:
        content = _newest_snapshot_content(spec_dir, rel)
        if content is None:
            still_new.append(rel)
        else:
            served.append((rel, content))
    return served, still_new


def _newest_snapshot_content(spec_dir, rel_path: str) -> "str | None":
    """*rel_path* as the newest ``retry_history/retry_<N>/`` snapshot has it,
    or None when no snapshot holds it."""
    hist = spec_dir / "retry_history"
    if not hist.is_dir():
        return None

    def _index(p):
        try:
            return int(p.name.rsplit("_", 1)[1])
        except (IndexError, ValueError):
            return -1

    for snap in sorted(hist.glob("retry_*"), key=_index, reverse=True):
        fp = snap / rel_path
        if fp.is_file():
            try:
                return fp.read_text()
            except OSError:
                continue
    return None
