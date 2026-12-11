"""Env-derived settings for the agent layer: which agent plays each role,
the token and time budgets, the parse-retry counts and the mode switches.

The one home for every AUTONOMOUS_* knob the agent layer reads. Callers and
tests read and patch these here; executor re-exports them for old importers
only, and a patch on executor does not reach this module.
"""
from __future__ import annotations

import logging
import os
import re

# The language names are the language packs'; re-exported for callers of
# the agent layer that already read them here.
from .languages import language_from_paths, normalize_language  # noqa: F401

logger = logging.getLogger("orchestrator.executor")


# ── Configuration ────────────────────────────────────────────────────────────

ARCHITECT_AGENT = os.getenv("AUTONOMOUS_ARCHITECT_AGENT", "dense_architect")
# Larger-window agents the architect falls back to, in order, only when a
# design prompt does not fit its own window (DEV-1008). Empty restores the
# DEV-927 refusal for any prompt the architect's window cannot hold.
ARCHITECT_WINDOW_FALLBACKS = tuple(
    a.strip() for a in os.getenv(
        "AUTONOMOUS_ARCHITECT_WINDOW_FALLBACKS",
        "qwen38_architect_160k,qwen38_architect_192k").split(",") if a.strip())
IMPLEMENTER_AGENT = os.getenv("AUTONOMOUS_IMPLEMENTER_AGENT", "implementer")
REVIEWER_AGENT = os.getenv("AUTONOMOUS_REVIEWER_AGENT", "deep_reviewer")

# Design review (#3): a pre-implementation LLM critique of the architect's design.
# Uses the light/fast `reviewer` (Coder-30B) by default — design input is small,
# and turnaround matters. Bounded + fail-open in the orchestrator.
#
# DEFAULT OFF since DEV-440 (2026-09-17). Over its entire life this stage
# returned **37 FAIL and 1 PASS** across 38 runs (2026-07-12 to 2026-09-16):
#   2026-07  15 FAIL /  0 PASS
#   2026-08  13 FAIL /  1 PASS
#   2026-09   9 FAIL /  0 PASS
# A verdict that is FAIL 97.4% of the time carries no information. It is not a
# reviewer that is sometimes wrong; as a signal it is a constant, and the
# pipeline was paying an architect revision for a constant. The calls are cheap
# (38 runs, median 47s) but each FAIL bounced the design back, so ~37 architect
# re-runs at a median 268s — roughly 2.8 hours — plus the regression risk
# DEV-440 documents: revising a CORRECT design invites the architect to change
# things that were right (it silently dropped an acceptance criterion doing
# exactly that on spec_cc7dd609).
#
# Deliberately disabled rather than deleted: the idea is sound and the ticket
# lists the fixes that would make it earn its place (a FAIL must name inputs and
# a wrong output; explicitness requests are advisory, not blocking). Re-enable
# with AUTONOMOUS_DESIGN_REVIEW=1 once there is a replay corpus on which the
# PASS rate is not zero. `testability_check` and the human design_approval gate
# cover this ground in the meantime.
DESIGN_REVIEW_ENABLED = os.getenv("AUTONOMOUS_DESIGN_REVIEW", "0").lower() not in ("0", "false", "no")
DESIGN_REVIEW_AGENT = os.getenv("AUTONOMOUS_DESIGN_REVIEW_AGENT", "deep_reviewer")
DESIGN_REVIEW_MAX_TOKENS = int(os.getenv("AUTONOMOUS_DESIGN_REVIEW_MAX_TOKENS", "8000"))
DESIGN_REVIEW_MAX_REVISIONS = int(os.getenv("AUTONOMOUS_DESIGN_REVIEW_MAX_REVISIONS", "1"))

# DEV-481 fix 1: mechanical testability check on the design's Criterion Seams.
# Its own budget, so a testability bounce never spends the design review's
# single revision. Two rounds: one to add a missing section, one to fix what
# the section then reveals.
TESTABILITY_CHECK_ENABLED = os.getenv(
    "AUTONOMOUS_TESTABILITY_CHECK", "1").lower() not in ("0", "false", "no")
TESTABILITY_CHECK_MAX_ROUNDS = int(
    os.getenv("AUTONOMOUS_TESTABILITY_CHECK_MAX_ROUNDS", "2"))

# Robustness: how many times to re-run the reviewer when its output is
# truncated/unparseable before treating it as a soft FAIL (→ retry)
# instead of failing the whole spec. The 122B reviewer's degenerate truncation
# is intermittent, so one re-run often recovers it.
REVIEWER_PARSE_RETRIES = int(os.getenv("AUTONOMOUS_REVIEWER_PARSE_RETRIES", "1"))

# Roles allowed to receive server-side RAG context, comma-separated
# (e.g. "implementer" or "implementer,architect"). EMPTY BY DEFAULT, which
# preserves the long-standing behaviour: _http.post_chat_completion defaults
# skip_memory=True for the whole autonomous package, so no autonomous agent has
# ever seen a retrieved chunk.
#
# Opt in per role rather than globally because the value depends entirely on
# prompt shape. Retrieval uses the LAST USER MESSAGE as its embedding query, so
# it only works when that message reads like a question about an API. A planner
# prompt ("decompose this spec") or a manifest-mode implementer prompt (a list
# of 12 file paths) embeds diffusely and retrieves noise — or, worse, retrieves
# confidently-irrelevant docs that then get appended to the system prompt.
#
# Injection is bounded: get_context_string takes the top 5 hits and truncates to
# ~1000 tokens, and MEMORY_RELEVANCE_THRESHOLD discards anything past the cosine
# cutoff, so an off-topic task should retrieve nothing rather than filler.
def _parse_memory_roles(raw: str) -> set[str]:
    """Split the env value into a normalised role set.

    Separate function so tests can exercise the parsing without reloading this
    module — reloading rebinds module-scope objects that sibling modules and
    other tests already hold references to.
    """
    return {r.strip().lower() for r in (raw or "").split(",") if r.strip()}


AUTONOMOUS_MEMORY_ROLES = _parse_memory_roles(os.getenv("AUTONOMOUS_MEMORY_ROLES", ""))

# DEV-657 part 1: the OTHER half of the opt-in. Retrieval was conditioned on
# the role and nothing else, so an all-Apple corpus was queried for every
# opted-in call whatever the spec was written in — on run 29, on every
# implementer call of a Python self-target spec. Across the 82 stored plans,
# 32 (39%) are Python or JavaScript: two in five retrievals were asking a
# Swift documentation corpus about code it has nothing to say on.
#
# This is config, not a hardcoded "swift", because it is a statement about
# what the CORPUS covers rather than about the pipeline. The day a Python
# corpus is indexed, this is the line that changes.
#
# The corpus is Apple API documentation, so it applies to every language that
# calls those APIs: Swift, Objective-C and the Objective-C half of
# Objective-C++ (DEV-781; probed 2026-09-21 — Objective-C phrasings land on
# the same framework chunks at 0.43–0.46 distance).
AUTONOMOUS_MEMORY_LANGUAGES = {
    normalize_language(x) for x in _parse_memory_roles(
        os.getenv("AUTONOMOUS_MEMORY_LANGUAGES",
                  "swift,objective-c,objective-c++"))
    if normalize_language(x)}


# DEV-924: the third condition, for roles whose query cannot say which
# framework it is about. The implementer's retrieval was retired in October
# because its query (the spec title) pulled chunks from the wrong framework:
# RealityKit audio pages for an AVAudioSourceNode spec, `dismissImmersiveSpace`
# for a CompositorServices one. More query text is not the fix (DEV-494: the
# spec's opening paragraph is what brought the noise in); what the code
# imports is the signal the title lacks. A role listed here retrieves only
# when the source it is shown imports a framework the corpus covers, and the
# search is then restricted to those frameworks.
#
# A refinement of the opt-in, not an opt-in: a role named here and absent
# from AUTONOMOUS_MEMORY_ROLES still does not retrieve. Set it empty to lift
# the gate.
AUTONOMOUS_MEMORY_FRAMEWORK_GATED_ROLES = _parse_memory_roles(
    os.getenv("AUTONOMOUS_MEMORY_FRAMEWORK_GATED_ROLES", "implementer"))


def _parse_memory_frameworks(raw: str) -> set[str]:
    """Split the env value into a framework set, case kept.

    Not _parse_memory_roles: a framework name is case-sensitive and has to
    equal the `framework` metadata the corpus was indexed with, since it is
    sent to the server as the search filter.
    """
    return {f.strip() for f in (raw or "").split(",") if f.strip()}


# The frameworks the gate counts. Foundation, Swift, XCTest, Testing and
# PackageDescription are deliberately absent, although the corpus holds pages
# for some of them: nearly every file imports or implies them, so a gate on
# them is no gate.
AUTONOMOUS_MEMORY_FRAMEWORKS = _parse_memory_frameworks(os.getenv(
    "AUTONOMOUS_MEMORY_FRAMEWORKS",
    "Metal,MetalKit,MetalFX,MetalPerformanceShaders,CompositorServices,"
    "RealityKit,ARKit,ModelIO,GameController,SwiftUI"))

# Line-anchored on purpose: `// import Metal` is a comment and prose that
# mentions an import mid-sentence is not a statement. The module is the first
# dotted component, so `import struct Metal.MTLOrigin` and
# `import RealityKit.Entity` both name their framework.
_SWIFT_IMPORT = re.compile(
    r"^[ \t]*(?:@\w+[ \t]+)*"
    r"(?:(?:public|package|internal|fileprivate|private)[ \t]+)?"
    r"import[ \t]+"
    r"(?:(?:typealias|struct|class|enum|protocol|let|var|func)[ \t]+)?"
    r"([A-Za-z_]\w*)(?=\.|[ \t\r]*(?:$|;|//|/\*))", re.MULTILINE)
_OBJC_INCLUDE = re.compile(
    r"^[ \t]*#[ \t]*(?:import|include)[ \t]*<([A-Za-z_]\w*)/", re.MULTILINE)
_OBJC_MODULE_IMPORT = re.compile(
    r"^[ \t]*@import[ \t]+([A-Za-z_]\w*)[ \t]*[.;]", re.MULTILINE)


def covered_frameworks(*texts: "str | None") -> list[str]:
    """The covered frameworks imported by any of *texts*, sorted, no repeats.

    Pure: the caller passes source it already holds (existing files, read-only
    references, a design's code skeletons). Sorted so the same code yields the
    same list, which is what the server filters on and what the event records.

    A line inside a multi-line block comment still counts. Telling those apart
    takes a lexer per language, and the cost of the miss is one filtered
    retrieval, not an unfiltered one.
    """
    found: set[str] = set()
    for text in texts:
        if not text:
            continue
        for pattern in (_SWIFT_IMPORT, _OBJC_INCLUDE, _OBJC_MODULE_IMPORT):
            found.update(pattern.findall(text))
    return sorted(found & AUTONOMOUS_MEMORY_FRAMEWORKS)


# DEV-924: the framework a type name belongs to, read off its prefix. An
# import can only speak for code that exists: a spec that adopts
# GameController for the first time names `GCController` while nothing
# imports the framework yet, so the search was scoped to MetalKit and the one
# page worth finding was outside it. Adopting a framework is exactly when its
# pages help most.
#
# Longest prefix first, so `MTLFXSpatialScaler` is MetalFX and not Metal.
# `MTL4` is listed although `MTL` would catch it, so the digit is part of a
# prefix and not left to the rule below. CompositorServices, RealityKit and
# SwiftUI have no prefix and stay import-only. A fact about Apple's naming,
# not a deployment setting, so not an env knob.
FRAMEWORK_TYPE_PREFIXES = (
    ("MTLFX", "MetalFX"),
    ("MTL4", "Metal"),
    ("MTL", "Metal"),
    ("MTK", "MetalKit"),
    ("MPS", "MetalPerformanceShaders"),
    ("MDL", "ModelIO"),
    ("GC", "GameController"),
    ("AR", "ARKit"),
)
# What must follow the prefix: a capitalised word (`GC` + `Controller`), with
# digits allowed before it (`MTL` + `4` + `CommandQueue`). An uppercase letter
# followed by another is refused, which is what keeps `ARCHITECTURE`, `MTLS`,
# `MTLSContext` and `GCDQueue` out. It also refuses the few API names that
# run two acronyms together (`MPSCNNConvolution`, `ARSCNView`,
# `MTLIOCommandQueue`); those still count once their framework is imported.
_AFTER_TYPE_PREFIX = re.compile(r"\d*[A-Z][a-z]")


def framework_for_symbol(name: "str | None") -> "str | None":
    """The covered framework a type name's prefix implies, or None.

    Only the root of a dotted name is read (`MTLDeviceError.Code` is Metal),
    and only frameworks in ``AUTONOMOUS_MEMORY_FRAMEWORKS`` are returned: a
    prefix cannot widen what the corpus is said to cover.

    A project's own `ARCade` reads exactly like `ARCamera` and is taken for
    ARKit. Callers pass names the project does not declare, and the cost of
    the miss is a title lookup that matches nothing.
    """
    root = (name or "").split(".")[0]
    for prefix, framework in FRAMEWORK_TYPE_PREFIXES:
        if root.startswith(prefix):
            # The longest prefix decides, even when it refuses: `MTLFXx` is
            # not handed down to `MTL`.
            if (_AFTER_TYPE_PREFIX.match(root, len(prefix))
                    and framework in AUTONOMOUS_MEMORY_FRAMEWORKS):
                return framework
            return None
    return None


def retrieval_decision(role: str, language: "str | None",
                       frameworks: "list[str] | None" = None) -> tuple[bool, str]:
    """Whether RAG runs for this call, and the reason in either direction.

    The reason is returned rather than logged here so the caller can put it
    on the event (DEV-657 part 2) — "retrieval did not run" and "retrieval
    ran and found nothing" look identical downstream otherwise, which is
    exactly how DEV-488 hid for weeks (DEV-501).

    An unknown language does NOT retrieve. The corpus is Apple-specific, so
    "we could not tell what this spec is" is not evidence that it is Swift,
    and the cost of a wrong guess is asymmetric: injecting irrelevant docs is
    a measured harm, while the benefit of retrieving is exactly what part 3
    has yet to establish. Every one of the 82 stored plans carries a readable
    language, so this branch is a guard, not a routine path — and it says so
    out loud rather than quietly disarming retrieval.

    *frameworks* is what ``covered_frameworks`` found in the code the call is
    shown (DEV-924). Only a framework-gated role needs it, and it is checked
    last so a role that never opted in, or a Python spec, still reads as that
    decision rather than as a missing framework.
    """
    if role.lower() not in AUTONOMOUS_MEMORY_ROLES:
        return False, "role_not_opted_in"
    lang = normalize_language(language)
    if not lang:
        return False, "language_unknown"
    if lang not in AUTONOMOUS_MEMORY_LANGUAGES:
        return False, "language_not_covered"
    if role.lower() in AUTONOMOUS_MEMORY_FRAMEWORK_GATED_ROLES and not frameworks:
        return False, "no_covered_framework"
    return True, "retrieved"

ARCHITECT_TIMEOUT = float(os.getenv("AUTONOMOUS_ARCHITECT_TIMEOUT", "2700"))
IMPLEMENTER_TIMEOUT = float(os.getenv("AUTONOMOUS_IMPLEMENTER_TIMEOUT", "1800"))
REVIEWER_TIMEOUT = float(os.getenv("AUTONOMOUS_REVIEWER_TIMEOUT", "2700"))

ARCHITECT_MAX_TOKENS = int(os.getenv("AUTONOMOUS_ARCHITECT_MAX_TOKENS", "8000"))
# DEV-760: a rejection retry is a harder generation than the first pass. It
# must hold the previous design and the feedback and still re-derive the whole
# document, and since DEV-556 its reasoning shares this budget with the answer.
# Run 46 (spec_c6f4902f): the first pass finished a 9,505-byte design in 4,879
# completion tokens; the retry spent 10,000 four times and its last call was
# cut off forty words into the correct design. So a retry gets twice the room.
ARCHITECT_RETRY_MAX_TOKENS = int(os.getenv(
    "AUTONOMOUS_ARCHITECT_RETRY_MAX_TOKENS", str(2 * ARCHITECT_MAX_TOKENS)))


def architect_max_tokens(is_retry: bool) -> int:
    """The architect's completion budget for a first pass or a retry."""
    return ARCHITECT_RETRY_MAX_TOKENS if is_retry else ARCHITECT_MAX_TOKENS


IMPLEMENTER_MAX_TOKENS = int(os.getenv("AUTONOMOUS_IMPLEMENTER_MAX_TOKENS", "16000"))
REVIEWER_MAX_TOKENS = int(os.getenv("AUTONOMOUS_REVIEWER_MAX_TOKENS", "16000"))

# Dynamic implementer output budget. The single-call implementer must emit
# EVERY file in one response, so a large multi-file spec needs far more output
# headroom than a small one. A fixed cap is wrong both ways: it truncates big
# specs (the trailing file loses its <<<END_FILE>>>, the reviewer reports it as
# a false "missing file" FAIL, and the retry truncates at the same spot) and
# wastes latency budgeting 16k for a two-file job. We scale max_tokens by the
# number of files the design enumerates, clamped to
# [IMPLEMENTER_MAX_TOKENS (floor), IMPLEMENTER_MAX_TOKENS_CEILING].
IMPLEMENTER_MAX_TOKENS_CEILING = int(os.getenv("AUTONOMOUS_IMPLEMENTER_MAX_TOKENS_CEILING", "48000"))
IMPLEMENTER_TOKENS_PER_FILE = int(os.getenv("AUTONOMOUS_IMPLEMENTER_TOKENS_PER_FILE", "1500"))
IMPLEMENTER_TOKENS_BASE = int(os.getenv("AUTONOMOUS_IMPLEMENTER_TOKENS_BASE", "4000"))

MAX_RETRIES = int(os.getenv("AUTONOMOUS_MAX_RETRIES", "5"))

# DEV-581: diff-based edits. When ON, the single-call implementer emits anchored
# SEARCH/REPLACE edit blocks for files that ALREADY EXIST (their current content
# is shown in the prompt) instead of re-emitting the whole file, which the model
# corrupts on large files and re-corrupts on every retry. New files keep
# whole-file emission. Default ON, the value production has run since DEV-581
# (DEV-836 moved the code default to match). 0 is the rollback lever: the
# implement path is then byte-identical to the pre-DEV-581 whole-file
# behaviour, and the seam tier pins it off. See docs/EDITS.md.
DIFF_BASED_EDITS = os.getenv(
    "AUTONOMOUS_DIFF_BASED_EDITS", "1").lower() in ("1", "true", "yes")

# Manifest mode (#4): for large multi-file specs, generate a file MANIFEST first,
# then one bounded call per file — removing the single-call output ceiling that
# truncates big repos. (A 29-file design overran even a 47,500-token budget; see
# project_coding_model_autonomous_output_token_fix.) Mode selection:
#   auto     — manifest mode when the design enumerates >= threshold files (default)
#   manifest — always manifest mode
#   single   — always the legacy one-shot call
IMPLEMENTER_MODE = os.getenv("AUTONOMOUS_IMPLEMENTER_MODE", "auto").lower()
MANIFEST_FILE_THRESHOLD = int(os.getenv("AUTONOMOUS_MANIFEST_FILE_THRESHOLD", "8"))
# Defaults raised from 4000/8000 after validation runs: a 24-file manifest
# overran 4000, and substantial single files (resolver/probe/player/ui) overran
# 8000 on retries that thread rejection notes. See project_coding_model_autonomous_output_token_fix.
MANIFEST_MAX_TOKENS = int(os.getenv("AUTONOMOUS_MANIFEST_MAX_TOKENS", "8000"))
PER_FILE_MAX_TOKENS = int(os.getenv("AUTONOMOUS_PER_FILE_MAX_TOKENS", "16000"))
PER_FILE_PARSE_RETRIES = int(os.getenv("AUTONOMOUS_PER_FILE_PARSE_RETRIES", "2"))

# A single-call attempt that is complete except for a file or two is finished
# in the same attempt instead of being charged and regenerated whole.
# CARRY_CITED_OUTPUTS: on a retry, a planned file the feedback cited and the
# model did not re-emit comes forward from the previous attempt, and the build
# check decides whether it needed changing. A build error often cites a file
# that is correct (an ImportError surfaces in the test, the fix is in the
# source), so "cited" is not "must change".
# FOLLOW_UP_FILES: how many files one attempt may ask for again, each in one
# short call: a planned file that exists nowhere, or an existing file whose
# edit blocks did not apply (asked for whole). 0 turns both off.
CARRY_CITED_OUTPUTS = os.getenv("AUTONOMOUS_CARRY_CITED_OUTPUTS", "1").strip().lower() not in ("0", "false", "no", "off")
FOLLOW_UP_FILES = int(os.getenv("AUTONOMOUS_FOLLOW_UP_FILES", "2"))

# An attempt whose build fails on errors the compiler located in its own files
# gets one more turn before it is charged: each cited file is shown back with
# the compiler's words and asked for again, and the build is run a second
# time. A retry costs a whole regeneration by a rotated model that never saw
# this attempt's code; the errors a compiler states plainly (a missing `try`,
# a main-actor hop, a wrong pointer type) do not need one.
# COMPILE_FIX_FILES: how many cited files one attempt may be asked to fix.
# 0 turns the turn off.
COMPILE_FIX_FILES = int(os.getenv("AUTONOMOUS_COMPILE_FIX_FILES", "2"))

# DEV-604: a large existing file cannot be faithfully re-emitted whole inside
# PER_FILE_MAX_TOKENS — runs 18 and 19 shipped fragments (33 of 117 lines;
# 43 of 5,804) exactly this way. When a manifest entry already exists, edit
# mode is unavailable, and its current content exceeds this many chars, the
# entry is refused loudly instead of generated blind. 40000 chars ≈ 10k
# tokens, comfortably inside the 16k-token per-file output budget. 0 disables.
MANIFEST_WHOLE_FILE_MAX_CHARS = int(
    os.getenv("AUTONOMOUS_MANIFEST_WHOLE_FILE_MAX_CHARS", "40000"))

# DEV-649: synthesis and its repair have no edit mode — they emit whole
# <<<FILE:>>> blocks — so re-emitting an existing file costs its whole size in
# output tokens. Run 28 asked deep_reviewer to merge a 145,825-char
# executor.py inside a 32,000-token budget: re-emitting it needs ~48,600, so
# every possible answer was a stub and the DEV-636 shrink guard refused three
# of them, 77 minutes and a 213K-token prompt later. This is the same
# arithmetic MANIFEST_WHOLE_FILE_MAX_CHARS settles for per-file mode, stated
# as a fraction of the budget rather than a second independent ceiling
# (DEV-633): the existing files synthesis must reproduce may claim at most
# this share of its output budget, leaving the rest for new files and the
# block markers. 0 disables the check.
SYNTHESIS_EMIT_HEADROOM = float(
    os.getenv("AUTONOMOUS_SYNTHESIS_EMIT_HEADROOM", "0.8"))

# Architect parse-retry: how many times to re-call the architect when its
# response can't be parsed for the <<<DESIGN>>> / <<<COMPLEXITY>>> blocks.
# Total attempts = ARCHITECT_PARSE_RETRIES + 1. Default 2 retries
# (3 attempts) is enough for stochastic markdown drift; deterministic
# failures still surface after the cap. Each failed response is
# persisted to spec_dir as architect_failed_response_attempt<N>.txt
# for post-mortem.
ARCHITECT_PARSE_RETRIES = int(os.getenv("AUTONOMOUS_ARCHITECT_PARSE_RETRIES", "2"))

# Manifest parse-retry (DEV-507): same idea, same default. A delimiter typo
# says nothing about whether the agent can do the work (DEV-431), so it buys a
# re-call of the manifest rather than spending one of the implementer's
# MAX_RETRIES attempts and rotating down a tier. Each failed response is
# persisted as manifest_failed_response_attempt<N>.txt.
MANIFEST_PARSE_RETRIES = int(os.getenv("AUTONOMOUS_MANIFEST_PARSE_RETRIES", "2"))

ROLE_TO_AGENT = {
    "architect": ARCHITECT_AGENT,
    "implementer": IMPLEMENTER_AGENT,
    "reviewer": REVIEWER_AGENT,
}
ROLE_TO_TIMEOUT = {
    "architect": ARCHITECT_TIMEOUT,
    "implementer": IMPLEMENTER_TIMEOUT,
    "reviewer": REVIEWER_TIMEOUT,
}
ROLE_TO_MAX_TOKENS = {
    "architect": ARCHITECT_MAX_TOKENS,
    "implementer": IMPLEMENTER_MAX_TOKENS,
    "reviewer": REVIEWER_MAX_TOKENS,
}


def role_to_agent(role: str) -> str:
    return ROLE_TO_AGENT.get(role, IMPLEMENTER_AGENT)


# Ceiling on existing-file context injected into the implementer prompt
# (DEV-492). The single-call implementer runs at 32k tokens total, and the
# spec, design and clarifications all have to fit alongside. ~60k chars is
# roughly 15k tokens — enough for the handful of files a change actually
# touches, small enough that it cannot crowd out the instructions telling the
# model what to do with them. Files past the ceiling are named, never silently
# dropped: "you were not shown X" is actionable, a missing section is not.
EXISTING_FILES_MAX_CHARS = int(
    os.getenv("AUTONOMOUS_EXISTING_FILES_MAX_CHARS", "60000"))

# The read-only protected context gets its OWN budget (DEV-627). It used to
# share EXISTING_FILES_MAX_CHARS, so an operator raising that override for a
# large modification target silently raised this ceiling too — run 21's
# implementer prompt picked up a 420K-char protected tree on top of a 293K
# existing file and the model server refused the body with a 413. The two
# sections serve different needs: existing files must be complete enough to
# anchor edits against; protected files only need to show what they declare,
# and the "Not shown" listing preserves the off-limits instruction for
# anything past the ceiling.
PROTECTED_FILES_MAX_CHARS = int(
    os.getenv("AUTONOMOUS_PROTECTED_FILES_MAX_CHARS", "60000"))

# The reviewer's implementation section and synthesis's attempt corpus — prior
# artifacts rather than repository state, and the lowest-priority section in
# the aggregate budget (DEV-633), because they are the one section the pipeline
# can regenerate. Generous by default: the reviewer's window is 192K tokens and
# reviewing a file it was not shown is worse than a long prompt. It is a
# preference, not an independent ceiling — the allocator gives the section
# less whenever the sum against the destination window demands it.
PRIOR_ARTIFACTS_MAX_CHARS = int(
    os.getenv("AUTONOMOUS_PRIOR_ARTIFACTS_MAX_CHARS", "300000"))


# How many times a delivery that was cut off before reaching any outcome (a
# redeploy mid-push) is started again before the daemon records it as failed
# and leaves it to `coding-model-autonomous redeliver`. A delivery that fails
# on its own is never retried: this bounds only the interrupted case, so a
# delivery that kills the daemon cannot do so on every start forever.
DELIVERY_MAX_ATTEMPTS = int(os.getenv("AUTONOMOUS_DELIVERY_MAX_ATTEMPTS", "3"))
