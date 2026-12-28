#!/usr/bin/env python3
"""DEV-978: replay one archived implementer attempt through a named agent.

    venv/bin/python scripts/replay_implementer.py <agent> <spec_id> <retry>
        [--golden FILE] [--out DIR]

The start-from-state replay behind the golden set (``eval/golden_set_v2.json``).
The workspace and the task database are rebuilt as they stood the moment the
archived attempt began:

* the earlier attempts' snapshots under ``retry_history/``, and the pipeline's
  preserved inputs (spec, plan, design, context, ledger) as the previous
  attempt left them, or, for a first attempt, as the approved design left
  them;
* the database cut at the attempt's start, so the rejection note the attempt
  was given is the one served back, and the task set to that attempt.

Then the daemon's own ``implementer_stage._run_implementer`` runs. Only these
are swapped:

* the agent is pinned (``retry_policy.IMPLEMENTER_PIN``), and the DEV-631
  difference injection, which would replace it, is off;
* the repository read is served from the archived ``context.json``, and a
  path it does not hold from the repository at the attempt's commit
  (``faithful_fetch``);
* the build and tests run at the commit the attempt was planned against: the
  Mac runner at the recorded ``local_sha``; the self-target overlay at main as
  it stood when the attempt began (``replay_synthesis.pinned_ref``);
* the retry cap is lifted, so a failure is recorded, never synthesised.

The verdict is the pipeline's own pre-gate build check: ``pass`` when it ran
and passed (compiled, and the suite passed), ``fail`` otherwise, with the
reason. Read-only against the archive and the live database; nothing is
delivered. The model call goes to the live server: run only with nothing in
flight. A state that cannot be rebuilt is ``unreproducible``, never a fail.

Agent ``__empty__`` is the negative control: every model call returns an
empty response, and must score 0.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import sqlite3
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

import replay_synthesis as rs  # noqa: E402  (shared scratch and pinning helpers)

# Settings read the environment at import time, so it is loaded before any
# coding_model module is imported (they are all imported inside functions).
rs.load_env()

ARCHIVE_DB = rs.ARCHIVE_DB
ARCHIVE_SPECS = rs.ARCHIVE_SPECS
# The check never judged the code: the runner did not answer, or its test VM
# failed before the tests. eval_repeat runs such a replay again on a resume.
NO_VERDICT = "the build check never ran the code"
# The code compiled and its tests never ended. No verdict either, but another
# try costs the full test timeout, so a resume leaves it alone.
TESTS_HUNG = "the tests ran into the time limit"
GOLDEN = REPO / "eval" / "golden_set_v2.json"
EMPTY_AGENT = "__empty__"
logger = logging.getLogger("replay_implementer")


def faithful_fetch(context_json: Path, *, framework: str, repo: str | None,
                   ref: str | None, real_fetch):
    """The repository read as the archived attempt saw it.

    The archived context first, as ``replay_synthesis.archived_fetch`` does.
    A path the context does not hold was read live by the original attempt
    (context archiving came later, DEV-632), so it is read again at the commit
    the attempt was planned against: ``git show`` for this repository, the Mac
    runner at the recorded commit for a Mac repository. A path the archive
    records as unreadable keeps that reason. Without a pinned commit the
    archive's answer stands."""
    archived = rs.archived_fetch(context_json)

    def fetch(repo_name, paths, base_ref="HEAD", timeout=30, ref_state=None):
        files, problems = archived(repo_name, paths, base_ref, timeout, ref_state)
        missing = [p.split(":", 1)[0] for p in problems if p.endswith("not found in the archive")]
        kept = [p for p in problems if not p.endswith("not found in the archive")]
        if not missing or ref is None:
            return files, problems
        if repo == rs.SELF_REPO and framework not in rs.MAC_FRAMEWORKS:
            import subprocess
            for path in missing:
                out = subprocess.run(["git", "-C", str(REPO), "show", f"{ref}:{path}"],
                                     capture_output=True, text=True)
                if out.returncode == 0:
                    files.append((path, out.stdout))
                else:
                    kept.append(f"{path}: not in {ref[:12]}")
        elif framework in rs.MAC_FRAMEWORKS:
            got, errs = real_fetch(repo_name, missing, base_ref=ref, timeout=timeout)
            files.extend(got)
            kept.extend(errs)
        else:
            kept.extend(f"{p}: not found in the archive" for p in missing)
        return files, kept

    return fetch


def build_workspace(spec_id: str, retry: int, dest: Path,
                    archive: Path = ARCHIVE_SPECS) -> Path:
    """The spec directory as attempt *retry* found it."""
    from coding_model_autonomous.retry_policy import _PRESERVE_ON_RETRY
    src = archive / spec_id
    retries = rs._numbered_retries(src / "retry_history")
    missing = [i for i in range(retry) if i not in retries]
    if missing:
        raise rs.Unreproducible(f"the archive lacks retry_{missing[0]}")
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    # The preserved inputs as the previous attempt left them. A first attempt
    # takes them from its own snapshot (the design it was given), minus the
    # ledger, which by then already held that attempt's own writes.
    origin = retries.get(retry - 1) if retry > 0 else retries.get(0)
    if origin is None:
        origin = src
    for name in _PRESERVE_ON_RETRY:
        if retry == 0 and name in ("ledger.json", "review_report.md",
                                   "failure_report.md", "test_output.txt"):
            continue
        for base in (origin, src):
            if (base / name).is_file():
                shutil.copy2(base / name, dest / name)
                break
    for i in range(retry):
        shutil.copytree(retries[i], dest / "retry_history" / f"retry_{i}")
    if not (dest / "design.md").is_file():
        raise rs.Unreproducible("no design for the attempt")
    return dest


def build_db(spec_id: str, retry: int, cutoff: str, dest: Path,
             source: Path = ARCHIVE_DB) -> Path:
    """The database cut at *cutoff*, with the implementer task set to attempt
    *retry*, running."""
    rs.build_scratch_db(spec_id, cutoff, dest, source=source)
    conn = sqlite3.connect(dest)
    try:
        n = conn.execute(
            "UPDATE tasks SET retry_count=?, status='running', completed_at=NULL "
            "WHERE spec_id=? AND role='implementer'", (retry, spec_id)).rowcount
        conn.execute("UPDATE specs SET status='executing' WHERE id=?", (spec_id,))
        conn.commit()
    finally:
        conn.close()
    if n != 1:
        raise rs.Unreproducible(f"{n} implementer tasks before the attempt")
    return dest


def no_verdict_reason(output: str) -> str:
    """Why a build check that was put down had no verdict."""
    return TESTS_HUNG if re.search(r"^Tests timed out after \d+s", output or "", re.M) else NO_VERDICT


def replay(case: dict, agent: str, scratch: Path, *, archive_db: Path = ARCHIVE_DB,
           archive_specs: Path = ARCHIVE_SPECS, tiers: "dict[str, list[str]] | None" = None,
           once=None) -> dict:
    """Replay one golden case through *agent*; return the JSONL row.

    DEV-1036: when the agent's window cannot hold the case and the roster
    gives it larger-window tiers (the same model at 128K, then 192K), the case
    is replayed on the next tier that can. The row keeps the agent that was
    asked for and names the tier that answered in ``tier``, so a pass rate
    stays one agent's, and ``tiers_tried`` lists the windows that were too
    small. With every tier too small the row is ``ineligible`` as before.
    """
    if tiers is None:
        from coding_model_autonomous.settings import IMPLEMENTER_WINDOW_TIERS as tiers
    once = once or _replay_once
    row = once(case, agent, scratch, archive_db=archive_db, archive_specs=archive_specs)
    tried: list[str] = []
    for tier in tiers.get(agent, ()):
        if row.get("status") != "ineligible":
            break
        tried.append(row["agent"])
        row = once(case, tier, scratch, archive_db=archive_db, archive_specs=archive_specs)
        row["tier"] = tier
    if tried:
        row["tiers_tried"] = tried
    row["agent"] = agent
    return row


def _replay_once(case: dict, agent: str, scratch: Path, *, archive_db: Path = ARCHIVE_DB,
                 archive_specs: Path = ARCHIVE_SPECS) -> dict:
    """One replay on exactly *agent*, no window fallback."""
    from coding_model_autonomous import _http, retry_policy, settings, test_runner
    from coding_model_autonomous.db import Database
    from coding_model_server.daemon import build_check, core, implementer_stage

    spec_id, retry = case["spec_id"], int(case["retry"])
    row: dict = {"case": f"{spec_id}:r{retry}", "kind": case.get("kind"), "agent": agent,
                 "archived": {"agent": case.get("archived_agent"),
                              "outcome": case.get("archived_outcome")},
                 "calls": [], "build": None}
    base = scratch / f"{spec_id}-r{retry}" / agent
    t_start = time.monotonic()
    try:
        workspace_root = base / "ws"
        build_workspace(spec_id, retry, workspace_root / spec_id, archive=archive_specs)
        db_path = build_db(spec_id, retry, case["cutoff"], base / "tasks.sqlite",
                           source=archive_db)
    except rs.Unreproducible as exc:
        return {**row, "status": "unreproducible", "reason": str(exc)}

    db = Database(db_path=db_path, workspace_root=workspace_root)
    try:
        spec = db.get_spec(spec_id)
        tasks = [t for t in db.list_tasks_for_spec(spec_id) if t.role == "implementer"]
        if spec is None or not tasks:
            return {**row, "status": "unreproducible", "reason": "no implementer task"}
        task = tasks[0]
        spec_dir = db.spec_dir(spec_id)
        ts = core._load_plan(spec).get("test_strategy")
        ts = ts if isinstance(ts, dict) else {}
        framework, repo = ts.get("framework", "pytest"), ts.get("repo")
        overlays_repo = repo == rs.SELF_REPO and framework not in rs.MAC_FRAMEWORKS
        ref = rs.pinned_ref(framework, repo, spec_dir / "context.json", case["cutoff"])
        row.update(framework=framework, repo=repo, pinned_ref=ref)
        if ref is None and (framework in rs.MAC_FRAMEWORKS or overlays_repo):
            return {**row, "status": "unreproducible",
                    "reason": "no recorded commit to pin the build to"}

        real_call, real_run_tests = _http.call_agent, test_runner.run_tests
        real_fetch = test_runner.fetch_repo_files
        real_check = build_check._pre_gate_build_check

        def fake_call(role, messages, **kw):
            record = {"role": role, "prompt_sha256": rs.prompt_hash(messages),
                      "prompt_chars": sum(len(m.get("content") or "") for m in messages),
                      "agent": kw.get("agent")}
            row["calls"].append(record)
            if agent == EMPTY_AGENT:
                return ""
            meta = kw.get("meta")
            t0 = time.monotonic()
            try:
                return real_call(role, messages, **kw)
            finally:
                record["wall_s"] = round(time.monotonic() - t0, 1)
                if isinstance(meta, dict):
                    record.update({k: meta.get(k) for k in (
                        "agent", "finish_reason", "prompt_tokens", "completion_tokens",
                        "reasoning_chars", "visible_chars", "thinking_fallback")
                        if k in meta})

        def pinned_run_tests(*args, **kwargs):
            fw = kwargs.get("framework", args[1] if len(args) > 1 else "pytest")
            if fw in rs.MAC_FRAMEWORKS:
                kwargs["base_ref"] = ref
            return real_run_tests(*args, **kwargs)

        captured = {"output": ""}

        def recording_check(*a, **kw):
            result = real_check(*a, **kw)
            captured["output"] = result.output or ""
            row["build"] = {"passed": result.passed, "requeued": result.requeued,
                            "reason": (result.reason or "")[:300] or None,
                            "framework": result.framework}
            return result

        with ExitStack() as stack:
            p = stack.enter_context
            p(mock.patch.object(retry_policy, "IMPLEMENTER_PIN",
                                "implementer" if agent == EMPTY_AGENT else agent))
            p(mock.patch.object(implementer_stage, "inject_difference", lambda *a, **k: None))
            p(mock.patch.object(settings, "MAX_RETRIES", 10_000))
            p(mock.patch.object(_http, "call_agent", fake_call))
            p(mock.patch.object(test_runner, "run_tests", pinned_run_tests))
            p(mock.patch.object(test_runner, "fetch_repo_files",
                                faithful_fetch(spec_dir / "context.json", framework=framework,
                                               repo=repo, ref=ref, real_fetch=real_fetch)))
            p(mock.patch.object(build_check, "_pre_gate_build_check", recording_check))
            if ref is not None and overlays_repo:
                p(mock.patch.object(test_runner, "_extract_committed_src",
                                    lambda root, into: rs._archive_pinned(
                                        root, ref, into, "src/", only="src")))
                p(mock.patch.object(test_runner, "_extract_committed_tree",
                                    lambda root, into, skip=("src/",): rs._archive_pinned(
                                        root, ref, into, "tree", skip=skip)))
            try:
                implementer_stage._run_implementer(db, spec, task, spec_dir)
            except Exception as exc:          # the replay reports; it never raises
                row["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        row["wall_s"] = round(time.monotonic() - t_start, 1)
        row["tokens"] = sum((c.get("prompt_tokens") or 0) + (c.get("completion_tokens") or 0)
                            for c in row["calls"])
        row["model_s"] = round(sum(c.get("wall_s") or 0 for c in row["calls"]), 1)
        build = row["build"]
        if (row.get("error") or "").startswith("EditableFileTooLarge"):
            # The pinned agent's window cannot hold a file the attempt must
            # edit; production would move the prompt to a larger window. A
            # property of the agent, not an attempt: kept out of pass rates.
            return {**row, "status": "ineligible", "reason": row["error"][:200]}
        if build is not None and build["requeued"]:
            return {**row, "status": "unreproducible",
                    "reason": no_verdict_reason(captured["output"])}
        assists = _assists(db, spec_id, case["cutoff"])
        if assists:
            row["assists"] = assists
        if build is not None and build["passed"]:
            return {**row, "status": "scored", "result": "pass"}
        row["failure"] = _failure_class(db, spec_id, build, since=case["cutoff"])
        classified = _classified(db, spec_id, case["cutoff"])
        detail = (classified.get("detail") or "")[:300]
        if detail:
            row["failure_detail"] = detail
        if classified.get("sub_causes"):
            row["failure_sub"] = classified["sub_causes"]
        evidence = failure_evidence(captured["output"])
        if evidence:
            row["evidence"] = evidence
            if not detail:
                row["failure_detail"] = _evidence_headline(evidence)
        return {**row, "status": "scored", "result": "fail"}
    finally:
        db.close_all()


# DEV-1044: how much of a failed check's output a row keeps. Enough to say
# which tests failed and on what, small enough that 500 rows stay readable.
EVIDENCE_NAMES, EVIDENCE_ERRORS, EVIDENCE_CHARS = 20, 8, 300
# pytest indents an E line by its depth; a "+  where" line explains the one above.
_PYTEST_E_RE = re.compile(r"^E\s+(?![+-]\s)(\S.*)$", re.MULTILINE)
_PYTEST_SUMMARY_ERROR_RE = re.compile(r"^ERROR\s+(\S.*)$", re.MULTILINE)


def failure_evidence(output: str) -> dict:
    """What a failed build check's own output says went wrong (DEV-1044).

    ``failed`` names the failing tests and ``n_failed`` counts them all;
    ``errors`` holds the first distinct error texts: located compiler
    diagnostics, pytest's ``E`` lines (the assertion or exception) and its
    collection errors. The 2026-12-09 re-baseline had 38 ``build_or_tests``
    rows with no reason at all, and its ``tests_failed`` rows named tests but
    never said what they asserted. Empty when the output names nothing, so a
    row never carries a guess.
    """
    from coding_model_autonomous import diagnostics
    text = diagnostics.ANSI_SGR_RE.sub("", output or "")
    if not text.strip():
        return {}
    summary = diagnostics.summarize_test_output(text)
    errors: list[str] = []

    def add(line: str) -> None:
        line = " ".join(line.split())[:EVIDENCE_CHARS]
        if line and line not in errors:
            errors.append(line)

    for d in diagnostics.located_diagnostics(text):
        add(f"{'/'.join(Path(d.path).parts[-2:])}:{d.line}: {d.message}")
    for line in _PYTEST_E_RE.findall(text):
        add(line)
    for line in _PYTEST_SUMMARY_ERROR_RE.findall(text):
        add(line)
    if not errors:
        for line in summary.errors:
            add(line)
    failed = list(dict.fromkeys(summary.failed))
    out: dict = {}
    if failed:
        out["n_failed"] = len(failed) + summary.unnamed_failed
        out["failed"] = failed[:EVIDENCE_NAMES]
    if errors:
        out["n_errors"] = len(errors)
        out["errors"] = errors[:EVIDENCE_ERRORS]
    return out


def _evidence_headline(evidence: dict) -> str:
    """One line for ``failure_detail`` when the pipeline classified nothing."""
    if evidence.get("errors"):
        return evidence["errors"][0][:EVIDENCE_CHARS]
    return (f"{evidence['n_failed']} test(s) failed: "
            + ", ".join(evidence["failed"]))[:EVIDENCE_CHARS]


def _failure_class(db, spec_id: str, build: dict | None, since: str = "") -> str:
    """Why an attempt failed: the class the pipeline itself recorded for it
    (the replay's own ``failure_classified`` event), else what the build
    check saw."""
    conn = sqlite3.connect(db.db_path)
    try:
        row = conn.execute(
            "SELECT payload_json FROM events WHERE spec_id=? AND kind='failure_classified' "
            "AND created_at >= ? ORDER BY created_at DESC LIMIT 1", (spec_id, since)).fetchone()
    finally:
        conn.close()
    if row:
        p = json.loads(row[0] or "{}")
        if p.get("cls"):
            return str(p["cls"])
    if build is not None and build.get("passed") is False:
        return "build_or_tests"
    if build is not None and build.get("passed") is None:
        return "no_build_check"
    return "no_code_produced"


def _classified(db, spec_id: str, since: str) -> dict:
    """The replay's own ``failure_classified`` payload, or {}."""
    conn = sqlite3.connect(db.db_path)
    try:
        row = conn.execute(
            "SELECT payload_json FROM events WHERE spec_id=? AND kind='failure_classified' "
            "AND created_at >= ? ORDER BY created_at DESC LIMIT 1", (spec_id, since)).fetchone()
    finally:
        conn.close()
    return json.loads(row[0] or "{}") if row else {}


# The recoveries an attempt may have leaned on, by the anomaly each records:
# a pass that needed one is still a pass, but a before/after comparison has
# to be able to say how many did.
_ASSIST_ANOMALIES = ("outputs_carried_forward", "missing_output_follow_up", "edit_fallback",
                     "compile_fix_turn")


def _assists(db, spec_id: str, since: str) -> dict:
    """What the daemon did to complete this attempt: files carried forward
    although the feedback cited them, files a follow-up call supplied after
    the response left them out, files asked for whole after their edit
    blocks did not apply, and files re-emitted in a compile-fix turn after
    the build failed. Empty when it did none of these."""
    conn = sqlite3.connect(db.db_path)
    try:
        payloads = [json.loads(r[0] or "{}") for r in conn.execute(
            "SELECT payload_json FROM events WHERE spec_id=? AND created_at >= ? "
            "ORDER BY created_at", (spec_id, since))]
    finally:
        conn.close()
    out: dict = {}
    for p in payloads:
        kind = p.get("anomaly")
        if kind == "outputs_carried_forward" and p.get("carried_cited"):
            out["carried_cited"] = p["carried_cited"]
        elif kind == "missing_output_follow_up":
            out["follow_up"] = {"asked": p.get("asked") or [], "supplied": p.get("supplied") or []}
        elif kind == "edit_fallback":
            out["edit_fallback"] = {"asked": p.get("asked") or [], "supplied": p.get("supplied") or [],
                                    "reasons": p.get("reasons") or {}}
        elif kind == "compile_fix_turn":
            out["compile_fix"] = {"asked": p.get("asked") or [], "supplied": p.get("supplied") or [],
                                  "diagnostics": p.get("diagnostics"),
                                  **({"skipped": p["skipped"]} if p.get("skipped") else {})}
    return out


def load_case(golden: Path, spec_id: str, retry: int) -> dict:
    for case in json.loads(golden.read_text())["cases"]:
        if case["spec_id"] == spec_id and int(case["retry"]) == retry:
            return case
    raise SystemExit(f"{spec_id}:r{retry} is not in {golden}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("agent")
    ap.add_argument("spec_id")
    ap.add_argument("retry", type=int)
    ap.add_argument("--golden", type=Path, default=GOLDEN)
    ap.add_argument("--out", type=Path, default=REPO / "var" / "eval_replay")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    rs.load_env()
    case = load_case(args.golden, args.spec_id, args.retry)
    row = replay(case, args.agent, args.out / "scratch")
    print(json.dumps(row, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
