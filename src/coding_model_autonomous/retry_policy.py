"""Retry policy for autonomous specs: what to preserve, what to wipe, who retries.

Extracted from orchestrator_daemon.py (DEV-152). These are the decision and
state-reading helpers of the retry path — snapshotting a failed attempt,
deciding which artifacts survive a wipe, rotating the implementer agent, and
reading back prior attempts. None of them touch the daemon's globals, so they
are exercisable without importing the daemon and triggering its import-time
load_dotenv()/basicConfig().

Deliberately NOT moved: _attempt_retry and the synthesis pass. Those drive the
state machine through outcome.dispose and the daemon's role runners, so moving
them would either drag half the daemon along or introduce an import cycle.
This module has no edges back into the daemon, and none into executor either:
the tier map lives here (DEV-837), so the kernel loads without the agent layer.
"""
from __future__ import annotations

import json
import logging
import hashlib
import os
import random
import shutil
from dataclasses import asdict, dataclass, replace
from itertools import zip_longest
from pathlib import Path
from typing import Any, Iterable, Optional

from . import outcome as _outcome, settings
from .db import Database
from .models import EventKind
from .context import CONTEXT_FILE, fits
from .workspace import (
    LEDGER_FILE,
    attempt_files_from_ledger,
    copy_tree_nofollow,
    ensure_real_dir,
    read_entries,
)

logger = logging.getLogger("orchestrator.retry_policy")


_PRESERVE_ON_RETRY: frozenset[str] = frozenset({
    # Pipeline inputs / outputs of earlier phases — must persist so the
    # next implementer sees the same plan + design + complexity decision.
    "spec.md", "plan.yaml", "design.md", "complexity.json",
    # Diagnostic artifacts from prior runs. Not used as inputs (rejection
    # notes come from the gate, not these files), but useful for postmortem.
    "failure_report.md", "review_report.md", "test_output.txt",
    # DEV-642: the artifact ledger is the record of every attempt's writes
    # and of the repository baselines; the synthesis corpus is built from it.
    LEDGER_FILE,
    # DEV-632: the context stage's fetch — what every role selected from;
    # re-fetching it per retry is what the stage exists to stop.
    CONTEXT_FILE,
})

# Run diagnostics that live beside the code in a workspace and must never be
# offered to synthesis as "attempt code" (DEV-639). Everything the workspace
# carries across retries is the pipeline's own state, never an attempt's
# output, so _PRESERVE_ON_RETRY is part of this set by construction: a file
# added there cannot reach the corpus by being forgotten here (DEV-987, where
# the 700K-char context.json was the whole "attempt" of every snapshot whose
# attempt wrote nothing). Dotted top-level directories (.repo_overlay,
# .pytest_cache) are excluded by shape.
_CORPUS_DENYLIST: frozenset[str] = _PRESERVE_ON_RETRY | frozenset({
    "spec.md", "plan.yaml", "design.md", "complexity.json",
    "review_report.md", "failure_report.md", "implementer_response.md",
    "build_check_output.txt", "build_failure.txt", "build_warnings.txt",
    "design_review.md", "design_review_feedback.md", "human_design_feedback.md",
    "tested_manifest.json", "manifest.json", "delivery_report.md",
    "reviewer_failed_response.txt", LEDGER_FILE,
})


def _snapshot_into(spec_dir: Path, label: str) -> None:
    """Copy spec_dir (less retry_history) into retry_history/<label>/.

    spec_dir is writable from the test sandbox, so any entry, retry_history
    itself included, may be a symlink planted by model-written code. Links are
    skipped and logged, never followed (DEV-1003): following one let a snapshot
    write ~/.bashrc or copy /proc/self/environ. Best-effort: a failure here
    is a gap in evidence, never a reason to stop the daemon.
    """
    try:
        snap = ensure_real_dir(ensure_real_dir(spec_dir / "retry_history") / label)
        skipped = copy_tree_nofollow(spec_dir, snap, skip=("retry_history",))
    except OSError as exc:
        logger.warning("snapshot %s: %s", label, exc)
        return
    if skipped:
        logger.warning("snapshot %s: skipped %d symlink(s) or special file(s), "
                       "not followed (DEV-1003): %s", label, len(skipped),
                       ", ".join(skipped[:8]) + (" …" if len(skipped) > 8 else ""))


def _snapshot_retry(spec_dir: Path, retry_index: int) -> None:
    """Copy the current state of spec_dir into retry_history/retry_<N>/
    (excluding retry_history itself). Called BEFORE cleanup so each retry's
    output is preserved for the synthesis pass.
    """
    _snapshot_into(spec_dir, f"retry_{retry_index}")


def snapshot_phase(spec_dir: Path, label: str) -> None:
    """Keep a NAMED snapshot of spec_dir under retry_history/<label>/.

    DEV-755. The implementer's attempts are preserved because each retry
    snapshots the previous one on its way past. Synthesis and its repair have
    no such successor: synthesis wipes the live attempt, the repair overwrites
    ``test_output.txt`` in place, and a rolled-back repair restores the files
    underneath it. So the two artifacts the pipeline produces LAST are the two
    it keeps NOTHING of.

    That is not academic. Run 45's repair was rolled back on a comparison that
    could not see its own diagnostics, and afterwards there was no way to tell
    whether the discarded repair had been correct — the evidence had already
    overwritten itself. A narrow bug therefore looked like a broad one for as
    long as it took to read the predicate instead of the message.

    Best-effort by design, like _snapshot_retry: losing a snapshot must never
    take down the daemon loop, and a missing directory is a gap in evidence
    rather than a failure of the run.
    """
    _snapshot_into(spec_dir, label)


def _clean_spec_dir_for_retry(spec_dir: Path, retry_count: int) -> None:
    """Wipe implementer / reviewer artifacts from spec_dir, keeping the
    inputs (spec, plan, design) and prior-run diagnostics.

    Snapshots the prior retry's state into retry_history/retry_<N-1>/
    BEFORE wiping, so the synthesis pass at MAX_RETRIES has the full
    rotation corpus to work from.

    Why: the orchestrator does not isolate retries — earlier retries leave
    files (implementer code, reviewer-written pytest tests) behind. When
    retry-N picks a different file layout than retry-(N-1) (e.g. flat
    `test_*.py` vs `tests/test_*.py`), pytest sees duplicate module names
    and aborts collection with `import file mismatch` before any test
    actually runs. Surfaced 2026-05-04 in spec_099515d1 retry-1; see
    project_orchestrator_spec_dir_contamination.md.

    Called at the start of _run_implementer for retry_count > 0. retry-0
    runs against an empty (post-design) spec dir so cleanup is a no-op.
    """
    if retry_count == 0:
        return
    _snapshot_retry(spec_dir, retry_count - 1)
    removed = 0
    for path in spec_dir.iterdir():
        if path.name in _PRESERVE_ON_RETRY or path.name == "retry_history":
            continue
        try:
            # A symlink is removed as a link: is_dir() would follow it, and
            # rmtree/unlink on what it names is the DEV-1003 escape.
            if path.is_symlink() or not path.is_dir():
                path.unlink()
            else:
                shutil.rmtree(path)
            removed += 1
        except OSError as exc:
            logger.warning("spec dir cleanup: failed to remove %s: %s",
                           path, exc)
    logger.info(
        "spec dir cleaned for retry=%d (snapshot retry_%d, %d items removed, %d preserved)",
        retry_count, retry_count - 1, removed, len(_PRESERVE_ON_RETRY),
    )


# The architect's COMPLEXITY block names a tier and may recommend an agent.
# Every tier starts on `implementer`. `fast_implementer` had the low one until
# DEV-1211: there it delivered 30 of 38 live specs on the first attempt, where
# `implementer` delivered 25 of 27 of the specs it started, and it passed 18 of
# 24 first-attempt cases of golden set v2 against 27 of 27. It saved under a
# minute of model time an attempt.
TIER_TO_IMPLEMENTER = {
    "low": "implementer",
    "medium": "implementer",
    "high": "implementer",
    # No agent on the roster passes a golden-set case `implementer` fails
    # (DEV-978), so the hardest tier has nothing better to start on.
    "extreme": "implementer",
}

ALLOWED_IMPLEMENTER_AGENTS = {
    "implementer",
}


def _select_implementer_agent(spec_dir) -> "str | None":
    """Read complexity.json and pick the implementer agent.

    Precedence: architect's specific `recommended_agent` (if it's in the
    whitelist) → tier default (if tier is recognized) → None (caller uses the
    env-default IMPLEMENTER_AGENT). Returns None silently on any error so a
    malformed or absent complexity.json never blocks the pipeline.
    """
    import json as _json
    cpath = spec_dir / "complexity.json"
    if not cpath.exists():
        return None
    try:
        c = _json.loads(cpath.read_text())
    except (OSError, _json.JSONDecodeError):
        return None
    rec = (c.get("recommended_agent") or "").strip()
    if rec in ALLOWED_IMPLEMENTER_AGENTS:
        return rec
    tier = (c.get("tier") or "").strip().lower()
    return TIER_TO_IMPLEMENTER.get(tier)


# Rotation chain for implementer retries, ORDERED BY WHAT AN ATTEMPT COSTS:
# cheapest first, so the retries most specs need are the ones that take
# minutes, and a slow model is reached only after a fast one has failed. A retry is far more often a second look with feedback than a problem
# only one model can solve, and the walk is failure-triggered, so every slot
# ahead of the one that delivers is paid in full. Measured from 2026-09-20:
#
#   implementer          165 s per call, 64 tok/s decode
#   ornith               65 tok/s decode but ~1.6x the implementer's tokens
#                        per task (DEV-931), so ~250 s per call: a second
#                        training lineage on the same 35B-A3B shape, served
#                        with a 4096-token reasoning budget
#
# Two training lineages (Qwen4, Ornith) are what gets a spec out of one model's
# blind spot. `fast_implementer` sat between them until DEV-1211: on golden set
# v2 it passed 30 of 82 retries against `implementer`'s 63 of 91, and none that
# `implementer` never passes. A third model has to bring some of those.
#
# Neither holds more than 64K. A larger prompt goes to the same
# models at a larger window (settings.IMPLEMENTER_WINDOW_TIERS), so its
# retries still change model: Qwen4, then Ornith (DEV-1043). What no window
# holds is cut to the largest one, lowest-priority sections first, or refused.
#
# GLM (Zhipu) is absent on purpose: as a reasoning model it burns the
# per-file/manifest budget on reasoning (even with --reasoning-budget 0, which
# it ignores) and truncates without emitting usable code.
#
# ORNITH IS RETRY-ONLY, and deliberately so. It is in this list but NOT in
# ALLOWED_IMPLEMENTER_AGENTS or TIER_TO_IMPLEMENTER, so no architect
# recommendation and no complexity tier can put it on attempt 1.
# Attempt 1 is the only attempt whose agent is chosen rather than rotated
# into, so it is the only one comparable across runs (DEV-431); keeping it
# off it leaves that comparison intact while the model earns its record on
# retries. Ornith entered 2026-10-21 on DEV-931's 4-3-1 over the incumbent
# with 8/8 answered, a margin inside the judge's noise on an 8-task set and a
# 57% token premium: evidence for a retry slot, not for attempt 1.
#
_IMPLEMENTER_ROTATION = [
    "implementer", "ornith",
]

# DEV-989: one agent for every implementer attempt, for measuring that agent.
# The architect's recommendation picks attempt 0 and a retry changes model, so
# a run says little about any one of them. Pinned, the chain is this agent
# alone: it makes the first attempt and every retry, nothing is injected, and
# a prompt that outgrows its window has no larger one to go to. A chain of one
# is what DEV-676 calls a sole fit, so its second identical failure is
# invariant and goes to synthesis. Empty (the default) changes nothing.
IMPLEMENTER_PIN = (os.getenv("AUTONOMOUS_IMPLEMENTER_PIN") or "").strip()


def rotation() -> "list[str]":
    """The implementer chain in force: the pinned agent alone, else the
    rotation. Read this, not the list, wherever the chain is walked."""
    return [IMPLEMENTER_PIN] if IMPLEMENTER_PIN else _IMPLEMENTER_ROTATION


def base_agent(agent: str) -> str:
    """The rotation agent *agent* is a larger window of, or *agent* itself."""
    for base, tiers in settings.IMPLEMENTER_WINDOW_TIERS.items():
        if agent in tiers:
            return base
    return agent


def dispatch_candidates(agent: "str | None") -> "list[str]":
    """Where a prompt may go when *agent*'s window cannot hold it, in order:
    the rotation, the same model at a larger window, then the other models'.
    A pinned run stays on its agent; the replay steps its window itself."""
    if IMPLEMENTER_PIN:
        return rotation()
    tiers = settings.IMPLEMENTER_WINDOW_TIERS
    own = tiers.get(base_agent(agent or ""), ())
    by_window = [t for level in zip_longest(*tiers.values()) for t in level if t]
    return [*rotation(), *own, *(t for t in by_window if t not in own)]


def _same_window(agent: "str | None") -> "list[str] | None":
    """Every model's tier at *agent*'s window, or None for a rotation agent."""
    for tiers in settings.IMPLEMENTER_WINDOW_TIERS.values():
        if agent in tiers:
            level = tiers.index(agent)
            return [t[level] for t in settings.IMPLEMENTER_WINDOW_TIERS.values()
                    if len(t) > level]
    return None


def eligible_agents(needed_tokens: int, window_of: Any,
                    chain: "list[str] | None" = None) -> "list[str] | None":
    """The rotation agents whose KNOWN window holds *needed_tokens*, each at the
    smallest of its windows that does, in rotation order — or None when no known window does (the caller keeps the
    full chain and says so; DEV-633's fit check still escalates at dispatch).

    DEV-676: the fit check used to run AFTER the rotation had picked, so a
    prompt that fit only one window was "rotated" five times onto that one
    agent while every plan recorded a different one. Runs 32 and 34 each
    spent six attempts that way.

    DEV-843: judged by the allocator's own rule (``context.fits``: the
    window's HEADROOM share), so an agent listed here is one the dispatch-time fit check will accept. Run 69 planned
    three retries onto 64K agents that the allocator then refused, and every
    one went back to the same 116K agent.
    """
    def holds(agent: str) -> bool:
        try:
            w = window_of(agent)
        except Exception:
            return False
        return w is not None and fits(int(needed_tokens), int(w))

    tiers = {} if IMPLEMENTER_PIN else settings.IMPLEMENTER_WINDOW_TIERS
    ok = []
    for a in (chain or rotation()):
        fit = next((t for t in (a, *tiers.get(a, ())) if holds(t)), None)
        if fit:
            ok.append(fit)
    return ok or None


def previous_needed_tokens(db: Database, spec_id: str, role: str) -> Optional[int]:
    """What the largest call of the newest *role* attempt needed from a window,
    in the allocator's units (prompt estimate plus completion reserve), or
    None when that attempt predates the record (DEV-843)."""
    try:
        events = db.list_events_by_kind(spec_id=spec_id, kind=EventKind.AGENT_RAN, limit=200)
    except Exception:
        return None
    for ev in events:  # newest first
        p = _outcome._payload(ev)
        if p.get("role") == role and p.get("prompt_tokens"):
            try:
                return int(p["budget_needed_tokens"]) if p.get("budget_needed_tokens") else None
            except (TypeError, ValueError):
                return None
    return None


def previous_prompt_tokens(db: Database, spec_id: str, role: str) -> Optional[int]:
    """The largest single prompt of the newest AGENT_RAN for *role*, or None.
    The next attempt's prompt is the same spec, the same design and a little
    more feedback: the last one is the best estimate there is.

    DEV-823: a manifest-mode attempt is several calls, and its `prompt_tokens`
    is their SUM. Every call has to fit the window on its own, so the estimate
    is the largest one. A multi-call event from before that was recorded has
    no per-call figure; it answers None ("cannot tell"), and the dispatch-time
    budget check guards the real fit, as it does on a first attempt."""
    try:
        events = db.list_events_by_kind(spec_id=spec_id, kind=EventKind.AGENT_RAN, limit=200)
    except Exception:
        return None
    for ev in events:  # newest first
        p = _outcome._payload(ev)
        if p.get("role") == role and p.get("prompt_tokens"):
            try:
                if p.get("max_call_prompt_tokens"):
                    return int(p["max_call_prompt_tokens"])
                if int(p.get("calls") or 1) > 1:
                    return None
                return int(p["prompt_tokens"])
            except (TypeError, ValueError):
                continue
    return None


def _rotation_pick(initial_agent: "str | None", retry_count: int,
                   eligible: "list[str] | None" = None) -> "str | None":
    """Advance to the next implementer in the rotation chain on retry.

    Retry 0 returns ``initial_agent`` unchanged — the architect's complexity
    recommendation wins on first attempt. From retry 1 onward, walks the
    rotation chain so each retry uses a different model and we get out of
    any single-model fragility pattern (see
    project_implementer_revision_fragility.md).

    The chain starts with ``initial_agent`` so retry index N maps to the
    Nth agent in a stable order; consecutive retries never repeat the same
    model.
    """
    if retry_count == 0 or not initial_agent:
        return initial_agent
    full = rotation()
    initial_agent = base_agent(initial_agent)
    if initial_agent in full:
        chain = [initial_agent] + [a for a in full if a != initial_agent]
    else:
        chain = full
    if eligible:
        # DEV-676: rotate only among the agents whose window holds the
        # prompt, in the same order, so every retry is a real change of
        # model — or, with one eligible agent, an honest repeat. A larger
        # window of a model takes that model's place in the order.
        fit = {base_agent(a): a for a in eligible}
        filtered = [a for a in chain if a in fit] or list(fit)
        if chain[0] not in filtered:
            # DEV-823: the offset below counts from chain[0], the agent that
            # made attempt 0. When the filter removed it, index 1 skips the
            # first agent that fits — [moe, deep] went to deep on retry 1.
            return fit[filtered[(retry_count - 1) % len(filtered)]]
        return fit[filtered[retry_count % len(filtered)]]
    return chain[retry_count % len(chain)]


# ── DEV-530 option 1: a stated fraction of attempts is assigned at random ────
# Rotation is failure-triggered, so position in the rotation and attempt
# difficulty are the same variable and per-agent rates rank agents
# backwards. On this fraction of dispatches the agent is drawn uniformly
# from the rotation instead, which decouples the two. 0 (the default) means
# the shipped behaviour exactly; the assignment is recorded on the
# ATTEMPT_PLANNED event either way, so stratified reads can tell them apart.
ROTATION_RANDOM_FRACTION = float(
    os.getenv("AUTONOMOUS_ROTATION_RANDOM_FRACTION", "0") or 0)
_rng = random.Random()


def random_rotation_pick() -> Optional[str]:
    """An agent drawn uniformly from the rotation, on ROTATION_RANDOM_FRACTION
    of calls; None otherwise (use the rotation)."""
    if ROTATION_RANDOM_FRACTION <= 0 or IMPLEMENTER_PIN or not _IMPLEMENTER_ROTATION:
        return None
    if _rng.random() >= ROTATION_RANDOM_FRACTION:
        return None
    return _rng.choice(list(_IMPLEMENTER_ROTATION))


@dataclass(frozen=True)
class AgentChoice:
    agent: "str | None"
    assignment: str                 # recommended | rotation | sole_fit | random | pinned
    eligible: "list[str] | None"    # agents whose window holds the estimate
    needed_tokens: "int | None"     # that estimate; None on attempt 0


def choose_agent(db: Database, spec_id: str, task: Any, spec_dir: Path, *,
                 default_agent: "str | None", completion_tokens: int,
                 window_of: Any) -> AgentChoice:
    """Which implementer makes this attempt: the one place the pick is made
    (DEV-838).

    1. Anchor: the architect's recommendation or complexity tier, else the
       role's configured default, else the task's agent. Never the agent a
       previous pick wrote onto the task, which re-based the chain (DEV-640).
    2. From retry 1, keep only the agents whose window holds the previous
       attempt's largest call (DEV-676, DEV-823), judged by the allocator's
       own figure and rule when the attempt recorded one (DEV-843).
    3. Walk the rotation by retry count, plus the no-verdicts that asked
       for a different agent without spending the budget (DEV-629).
    4. On ROTATION_RANDOM_FRACTION of attempts, draw at random instead
       (DEV-530; 0 in production).

    Two later steps may still move the dispatch, and each records that it
    did. DEV-631's ``inject_difference`` swaps in the next agent when the
    plan would repeat an earlier attempt on every lever. The prompt
    allocator (``context.plan_dispatch``, DEV-633) escalates to a larger
    window when the prompt outgrows this one, which is recorded as a
    reroute (DEV-676).
    """
    if IMPLEMENTER_PIN:
        # DEV-989: no recommendation, window filter or random draw moves it.
        return AgentChoice(IMPLEMENTER_PIN, "pinned", None, None)
    recommended = _select_implementer_agent(spec_dir)
    initial = recommended or default_agent or task.agent
    eligible: "list[str] | None" = None
    needed: "int | None" = None
    if task.retry_count > 0:
        needed = previous_needed_tokens(db, spec_id, "implementer")
        if needed is None:
            # An attempt from before the record: the server's token count
            # plus this completion, which underestimates the allocator's sum.
            measured = previous_prompt_tokens(db, spec_id, "implementer")
            needed = measured + completion_tokens if measured else None
        if needed:
            eligible = eligible_agents(needed, window_of)
            if eligible is None:
                logger.warning("spec %s: no agent's known window holds ~%d "
                               "tokens — rotating over the full chain and "
                               "leaving the fit check to escalate (DEV-676)",
                               spec_id, needed)
    agent = _rotation_pick(
        initial, task.retry_count + _outcome.rotation_offset(db, spec_id, task),
        eligible=eligible)
    assignment = ("recommended" if task.retry_count == 0 and recommended
                  else "rotation")
    if eligible is not None and len(eligible) == 1:
        assignment = "sole_fit"
        logger.warning("spec %s: attempt %d — %r is the only agent whose window "
                       "holds ~%d tokens; the rotation is one agent and a "
                       "second identical failure on it is invariant (DEV-676)",
                       spec_id, task.retry_count, agent, needed)
    random_agent = random_rotation_pick()
    if random_agent:
        logger.info("spec %s: attempt %d assigned at random: %r (was %r; "
                    "AUTONOMOUS_ROTATION_RANDOM_FRACTION, DEV-530)", spec_id,
                    task.retry_count, random_agent, agent)
        agent, assignment = random_agent, "random"
    return AgentChoice(agent, assignment, eligible, needed)


# ── DEV-631: what will differ from the failed attempt? ───────────────────────
#
# The retry loop incremented retry_count, rotated the agent and re-dispatched;
# it had no notion of a dispatch that cannot change the outcome. `AttemptPlan`
# is what a dispatch is about to pull on — the agent, the prompt, the feedback
# in it, the temperature, the environment — recorded BEFORE the call as an
# ATTEMPT_PLANNED event with what changed since the previous attempt and why.
# A plan identical to an earlier attempt's on every lever is a dispatch that
# has already been tried; the loop injects a difference (the next agent in the
# rotation) rather than spend an attempt re-proving it. The same record is
# DEV-530's difficulty proxy: which failure preceded this attempt, produced by
# which agent, with how many diagnostics — so per-agent outcomes can be read
# at matched difficulty instead of confounded by rotation position.

_PLAN_LEVERS = ("agent", "prompt_digest", "feedback_digest", "temperature",
                "env_digest")
_ENV_KEYS = ("repo", "base_ref", "framework", "execution_target", "destination")


def _digest(*parts: Any) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(str(part or "").encode("utf-8", "replace"))
        h.update(b"\0")
    return h.hexdigest()[:16]


@dataclass(frozen=True)
class AttemptPlan:
    role: str
    retry: int
    agent: Optional[str]
    prompt_digest: str            # everything prompt-shaping: design, clarifications, feedback
    feedback_digest: str          # the feedback alone ("" when none)
    temperature: float
    env_digest: str               # the test_strategy the attempt is judged in
    assignment: str = "rotation"  # recommended | rotation | random | injected | fixed | sole_fit | rerouted
    # DEV-676: when the dispatch was rerouted by the fit check, the agent the
    # rotation had planned; None otherwise. Not a lever — the levers describe
    # the call that was made.
    planned_agent: Optional[str] = None
    # DEV-530 option 2 — the difficulty proxy
    prior_cls: Optional[str] = None
    prior_coarse_key: Optional[str] = None
    prior_agent: Optional[str] = None
    prior_outcome: Optional[str] = None
    diagnostics: int = 0
    feedback_chars: int = 0

    def levers(self) -> dict:
        return {k: getattr(self, k) for k in _PLAN_LEVERS}

    def changed_from(self, previous: "dict | None") -> list:
        if previous is None:
            return []
        return [k for k in _PLAN_LEVERS if previous.get(k) != getattr(self, k)]

    def same_levers(self, other: dict) -> bool:
        return all(other.get(k) == getattr(self, k) for k in _PLAN_LEVERS)


def _classified_on_task(db: Database, spec_id: str, task_id: str) -> list:
    try:
        events = db.list_events_by_kind(spec_id=spec_id,
                                        kind=EventKind.FAILURE_CLASSIFIED,
                                        limit=500)
    except Exception:
        return []
    return [_outcome._payload(ev) for ev in events
            if getattr(ev, "task_id", None) == task_id]


def plan_attempt(db: Database, spec_id: str, task, *, role: str,
                 agent: Optional[str], feedback: Optional[str],
                 prompt_inputs: Iterable[Any], strategy: "dict | None",
                 temperature: float = 0.2,
                 assignment: str = "rotation") -> AttemptPlan:
    """What this dispatch is about to pull on, and what preceded it."""
    fb = feedback or ""
    strategy = strategy if isinstance(strategy, dict) else {}
    prior: dict = {}
    for p in _classified_on_task(db, spec_id, task.id):  # newest first
        # The failure that caused attempt N was recorded at retry N-1; a
        # no-verdict requeue on THIS attempt is newer but did not cause it.
        if p.get("retry") == task.retry_count - 1:
            prior = p
            break
    if not prior and task.retry_count > 0:
        classified = _classified_on_task(db, spec_id, task.id)
        prior = classified[0] if classified else {}
    return AttemptPlan(
        role=role, retry=task.retry_count, agent=agent,
        prompt_digest=_digest(*prompt_inputs, fb),
        feedback_digest=_digest(fb) if fb else "",
        temperature=temperature,
        env_digest=_digest(json.dumps({k: strategy.get(k) for k in _ENV_KEYS},
                                      sort_keys=True, default=str)),
        assignment=assignment,
        prior_cls=prior.get("cls"), prior_coarse_key=prior.get("coarse_key"),
        prior_agent=prior.get("agent"), prior_outcome=prior.get("outcome"),
        diagnostics=len(_outcome.diagnostic_messages(fb)),
        feedback_chars=len(fb))


def previous_plans(db: Database, spec_id: str, task_id: str) -> list:
    """Newest first: the ATTEMPT_PLANNED payloads recorded for *task_id*."""
    try:
        events = db.list_events_by_kind(spec_id=spec_id,
                                        kind=EventKind.ATTEMPT_PLANNED,
                                        limit=200)
    except Exception:
        return []
    return [_outcome._payload(ev) for ev in events
            if getattr(ev, "task_id", None) == task_id]


# The feedback a retry is shown is the last attempt's alone, and the rotation
# hands each retry to a different model. Without the older verdicts, attempt
# N+2 walks into the failure attempt N already met: the model that learned of
# it is not the one being asked. The history is kept out of the feedback text
# on purpose — it grows every retry, so folding it in would change
# `feedback_digest` each time and no dispatch could ever be recognised as a
# repeat of an earlier one.
ATTEMPT_HISTORY_DETAIL_CHARS = 240


def attempt_history(db: Database, spec_id: str, task_id: str,
                    before_retry: int) -> list:
    """Oldest first: one ``{retry, agent, cls, detail}`` row per attempt of
    *task_id* before *before_retry* that ended in a verdict, ``detail`` being
    the first line of the failure text. Empty unless at least two attempts
    qualify — a single one is the attempt whose full feedback the prompt
    already carries, and repeating it as a history of one says nothing."""
    by_retry: dict = {}
    for p in _classified_on_task(db, spec_id, task_id):  # newest first
        retry = p.get("retry")
        if (p.get("outcome") != "verdict" or not isinstance(retry, int)
                or retry >= before_retry or retry in by_retry):
            continue
        lines = str(p.get("detail") or "").strip().splitlines()
        detail = " ".join(lines[0].split()) if lines else ""
        # The applier ends its first line by introducing a SEARCH preview
        # that sits on the lines below, which the history does not carry.
        detail = detail.removesuffix("The SEARCH was:").rstrip()
        if len(detail) > ATTEMPT_HISTORY_DETAIL_CHARS:
            detail = detail[:ATTEMPT_HISTORY_DETAIL_CHARS - 1].rstrip() + "…"
        by_retry[retry] = {"retry": retry, "agent": p.get("agent") or "",
                           "cls": p.get("cls") or "", "detail": detail}
    if len(by_retry) < 2:
        return []
    return [by_retry[r] for r in sorted(by_retry)]


def identical_earlier_attempt(plan: AttemptPlan, prior_plans: list) -> Optional[int]:
    """The retry index of an earlier attempt with the same levers, or None."""
    for p in prior_plans:
        if p.get("retry") == plan.retry:
            continue  # this attempt's own earlier dispatch (a requeue)
        if plan.same_levers(p):
            return p.get("retry")
    return None


def inject_difference(plan: AttemptPlan, prior_plans: list) -> Optional[AttemptPlan]:
    """When *plan* repeats an earlier attempt on every lever, the first agent
    along the rotation from *plan.agent* that makes it a dispatch nobody has
    tried — the one lever the loop owns. None when the plan already differs,
    or when every agent in the rotation has already had this exact dispatch
    (then there is nothing left to inject and the caller says so)."""
    if identical_earlier_attempt(plan, prior_plans) is None:
        return None
    if not plan.agent or len(rotation()) < 2:
        return None
    for step in range(1, len(rotation())):
        alternative = _rotation_pick(plan.agent, step, eligible=_same_window(plan.agent))
        if not alternative or alternative == plan.agent:
            continue
        candidate = replace(plan, agent=alternative, assignment="injected")
        if identical_earlier_attempt(candidate, prior_plans) is None:
            return candidate
    return None


def rationale_for(plan: AttemptPlan, previous: "dict | None",
                  identical_to: Optional[int]) -> str:
    if plan.assignment == "rerouted":
        # DEV-676: amends an existing record, so it needs no earlier plan.
        changed = plan.changed_from(previous)
        return (f"retry {plan.retry}: planned {plan.planned_agent!r} but the "
                f"prompt does not fit its window — dispatched to {plan.agent!r} "
                f"instead (DEV-633); the agent lever is "
                f"{'changed' if 'agent' in changed else 'unchanged'}")
    if previous is None:
        return "first attempt" if plan.retry == 0 else (
            f"retry {plan.retry} with no earlier plan on record")
    after = (f"after {plan.prior_cls or 'no classified failure'}"
             + (f" ({plan.prior_coarse_key})" if plan.prior_coarse_key else "")
             + (f" by {plan.prior_agent}" if plan.prior_agent else ""))
    changed = plan.changed_from(previous)
    if plan.assignment == "pinned":
        return (f"retry {plan.retry} {after}: {plan.agent!r} is pinned "
                f"(AUTONOMOUS_IMPLEMENTER_PIN) — a rotation of one; a second "
                f"identical failure on it is invariant (DEV-989)"
                + (f"; changed {', '.join(changed)}" if changed else ""))
    if plan.assignment == "sole_fit":
        return (f"retry {plan.retry} {after}: {plan.agent!r} is the only agent "
                f"whose window holds this prompt — a rotation of one; a second "
                f"identical failure on it is invariant (DEV-676)"
                + (f"; changed {', '.join(changed)}" if changed else ""))
    if plan.assignment == "injected":
        return (f"retry {plan.retry} {after}: the rotation's pick would have "
                f"repeated an earlier attempt on every lever — injected "
                f"agent {plan.agent!r} instead")
    if identical_to is not None:
        return (f"retry {plan.retry} {after}: identical to attempt "
                f"{identical_to} on every lever and no untried agent is left "
                f"in the rotation — this dispatch cannot change the outcome")
    if not changed:
        return (f"retry {plan.retry} {after}: NOTHING differs from the "
                f"previous attempt — this dispatch cannot change the outcome")
    return f"retry {plan.retry} {after}: changed {', '.join(changed)}"


def record_attempt_plan(db: Database, spec_id: str, task, plan: AttemptPlan,
                        prior_plans: "list | None" = None) -> dict:
    """Write the ATTEMPT_PLANNED event; returns its payload."""
    if prior_plans is None:
        prior_plans = previous_plans(db, spec_id, task.id)
    previous = next((p for p in prior_plans if p.get("retry") != plan.retry),
                    None)
    identical_to = identical_earlier_attempt(plan, prior_plans)
    payload = asdict(plan)
    payload.update({
        "changed": plan.changed_from(previous),
        "identical_to": identical_to,
        "rationale": rationale_for(plan, previous, identical_to),
    })
    db.record_event(EventKind.ATTEMPT_PLANNED, spec_id=spec_id,
                    task_id=task.id, payload=payload)
    return payload


def record_reroute(db: Database, spec_id: str, task, dispatched_agent: str) -> Optional[dict]:
    """The fit check sent this attempt to *dispatched_agent* instead of the
    agent its plan named: write a second ATTEMPT_PLANNED for the same retry
    that says so, so the recorded agent is the one that ran (DEV-676).
    Returns the payload, or None when there is no plan on record to amend."""
    prior_plans = previous_plans(db, spec_id, task.id)
    latest = next((p for p in prior_plans if p.get("retry") == task.retry_count), None)
    if latest is None or latest.get("agent") == dispatched_agent:
        return None
    fields = {k: latest.get(k) for k in AttemptPlan.__dataclass_fields__ if k in latest}
    plan = replace(AttemptPlan(**fields), agent=dispatched_agent,
                   assignment="rerouted", planned_agent=latest.get("agent"))
    # Compare against the attempt BEFORE this retry, as the original record did.
    return record_attempt_plan(db, spec_id, task, plan,
                               [p for p in prior_plans if p.get("retry") != task.retry_count])


def _read_retry_attempts(spec_dir: Path) -> list[dict]:
    """Walk retry_history/ + the current live spec_dir and return one dict
    per attempt for the synthesis prompt. Each dict carries:
        retry: int — 0-indexed attempt number
        agent: str — best-effort guess from the snapshot (or "current")
        files: dict[relpath, content] — implementer source (no test_*.py)
        test_summary: str — last ~1500 chars of test_output.txt for that attempt
    """
    history = spec_dir / "retry_history"
    attempts: list[dict] = []

    def _walk(root: Path) -> dict[str, str]:
        """Fallback for a workspace with no ledger: deliverable code only.

        DEV-639: the old walk kept everything not on a six-name denylist,
        which after DEV-626 meant `.repo_overlay/**` — 79 files and 1.35M
        characters of the repository's own source presented to the merge
        model as attempt code. Dotted directories and run diagnostics are
        out by shape and by name.
        """
        files: dict[str, str] = {}
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            if rel.parts and (rel.parts[0] == "retry_history"
                              or rel.parts[0].startswith(".")):
                continue
            if rel.name in _CORPUS_DENYLIST or rel.name == "test_output.txt":
                continue
            if rel.name.startswith("architect_failed_response_attempt"):
                continue
            try:
                files[str(rel)] = path.read_text(errors="replace")
            except OSError:
                continue
        return files

    def _gather(root: Path, retry_index: int) -> dict:
        test_output = ""
        try:
            test_output = (root / "test_output.txt").read_text(errors="replace")
        except OSError:
            pass
        # DEV-642: the ledger names exactly what the attempt wrote. A
        # workspace without one (pre-ledger snapshots) falls back to the
        # filtered walk.
        entries = read_entries(root)
        files = None
        source = "walk"
        if entries is not None:
            files = attempt_files_from_ledger(root, entries, retry_index)
            source = "ledger" if files else "ledger-empty"
        if files is None:
            files = _walk(root)
        chars = sum(len(c) for c in files.values())
        logger.info("synthesis corpus: attempt %d from %s — %d file(s), %d chars",
                    retry_index, source, len(files), chars)
        design = root / "design.md"
        digest = ""
        if design.is_file():
            try:
                digest = hashlib.sha1(
                    design.read_bytes()).hexdigest()[:12]
            except OSError:
                pass
        return {
            "retry": retry_index,
            "agent": "snapshot",
            "files": files,
            "test_summary": test_output[-1500:] if test_output else "",
            "design_digest": digest,
        }

    if history.exists():
        for sub in sorted(history.iterdir()):
            if not sub.is_dir() or not sub.name.startswith("retry_"):
                continue
            try:
                idx = int(sub.name.split("_", 1)[1])
            except ValueError:
                continue
            attempts.append(_gather(sub, idx))

    # Include the live spec_dir as the latest attempt.
    live = _gather(spec_dir, retry_index=len(attempts))
    live["agent"] = "current"
    if live["files"]:
        attempts.append(live)
    return attempts
