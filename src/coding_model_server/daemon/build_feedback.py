"""Turning build and test output into feedback a model can act on: diagnostics, citations, re-emit instructions.

Moved out of orchestrator_daemon.py (DEV-1007).
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any
from coding_model_autonomous import (
    settings,
)
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous import diagnostics as _diagnostics

logger = logging.getLogger("orchestrator")


_diagnostic_messages = _diagnostics.diagnostic_messages


BuildWarning = _diagnostics.BuildWarning


def _format_build_warnings(warnings: "list[BuildWarning]") -> str:
    """One `path:line:col: message [#id]` bullet per warning."""
    return "\n".join(
        f"  - {w.located()}: {w.message}"
        + (f"  [#{w.diag_id}]" if w.diag_id else "")
        for w in warnings)


def _reemit_instruction(whole_file_text: str) -> str:
    """How the retry feedback should tell the implementer to resubmit (DEV-581).

    With diff-based edits on, "re-emit ALL files" is exactly the whole-file
    behaviour we are trying to avoid, and it contradicts the edit-mode task
    instruction the implementer message carries — so point it at edits instead.
    With the flag OFF this returns ``whole_file_text`` verbatim, keeping the
    pre-DEV-581 feedback byte-identical.
    """
    if settings.DIFF_BASED_EDITS:
        return ("Fix the problem above, then re-emit anchored SEARCH/REPLACE "
                "edit blocks for the existing files you change (whole-file "
                "blocks for new files). Leave every other file untouched.")
    return whole_file_text


def _build_warning_feedback(warnings: "list[BuildWarning]") -> str:
    """Implementer-facing note for a build that compiled but is not trustworthy.

    Careful not to repeat DEV-477's mistake in the other direction: this build
    *did* compile, and saying otherwise would send the implementer looking for
    a syntax error that does not exist.
    """
    listed = _format_build_warnings(warnings)
    return (
        "## The build succeeded, but the compiler contradicted the code\n\n"
        "No review was performed. The code compiled — this is not a build "
        "failure — but the compiler proved that the following lines do not do "
        "what they read as doing, and every one is in a file this spec "
        "generated:\n\n"
        f"{listed}\n\n"
        "These are not style notes. A conditional binding reported as unused "
        "means the condition is not testing what it appears to test; "
        "unreachable code and always-true comparisons mean a branch cannot "
        "run. Each one is a defect that compiles.\n\n"
        f"{_reemit_instruction('Fix every warning above and re-emit ALL files.')}\n"
    )


def _persistent_diagnostics(db, spec_id: str, current_notes: str,
                            *, lookback: int) -> set:
    """Diagnostics present in this failure AND each of the previous *lookback*
    verdicts — DEV-541's routing signal. Read from the failure_classified
    stream (DEV-631), where dispose records every verdict's diagnostics; the
    gates used to be re-parsed for this and were the only place it lived.
    Verified against spec_cc7dd609's five real build failures: no two
    consecutive attempts had identical error SETS, yet `'mutating' is not
    valid on instance methods in classes` was present in four of five."""
    return _outcome.persistent_diagnostics(
        db, spec_id, _diagnostic_messages(current_notes), lookback=lookback)


def _consecutive_identical_failures(db, spec_id: str, current_notes: str,
                                    *, already_recorded: bool = True) -> int:
    """How many prior consecutive verdicts failed with the same diagnostics
    (DEV-434's widening signal), read from the failure_classified stream
    (DEV-631). Targeted retry regenerates only the files the compiler
    cited; when the fix lies outside them the cited files get rewritten
    forever and the defect never moves. Repetition is the signal that the
    selection is wrong, not the generation. See
    outcome.consecutive_same_diagnostics for ``already_recorded``."""
    return _outcome.consecutive_same_diagnostics(
        db, spec_id, _diagnostic_messages(current_notes),
        already_recorded=already_recorded)


# DEV-539: a citation has a POSITION. `X.swift` in a `path:line` diagnostic
# and `X.swift` in the sentence "the bug is not in X.swift" used to be the
# same substring match, so a note written to narrow the search regenerated
# the files it ruled out — and regeneration of a spec-authored file is a
# fresh attempt that can lose ground (run 8: CentipedeChain.swift compiled
# at retry 4, came back missing its initialiser at retry 5).
CITED_BY_DIAGNOSTIC = "diagnostic"   # `path:line` — the compiler named it


CITED_BY_FENCE = "fenced"            # inside a ``` block the reviewer pasted


CITED_BY_PROSE = "prose"             # named in prose, nothing positional — weak


_FENCE_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)


def _token_re(name: str) -> "re.Pattern":
    return re.compile(r"(?<![\w./-])" + re.escape(name) + r"(?![\w])")


def _positional_mentions(text: str, name: str) -> bool:
    """*name* immediately followed by `:<line>` — a diagnostic position."""
    return re.search(r"(?<![\w./-])" + re.escape(name) + r":\d+", text) is not None


def _cite_paths(rejection_notes: str, known_paths) -> "dict[str, str]":
    """Manifest paths the notes cite, each with WHY it counts (DEV-539).

    Three tiers, strongest first, and a stronger tier present means the
    weaker ones do not count at all:

    1. ``diagnostic`` — the path or its basename at a ``path:line`` position.
       This is the compiler's own list, and when it exists it is the whole
       cited set; a file the compiler did not name is not regenerated
       because a sentence mentioned it.
    2. ``fenced`` — the path inside a ``` block the reviewer pasted (a
       diagnostic the regex above did not recognise, a diff, a stack).
    3. ``prose`` — only when nothing positional exists (a human review with
       no build output, "please fix main.js"): the pre-DEV-539 rule, a full
       path or a basename as a whole token anywhere in the notes. Weak, and
       logged as such — but the alternative when nothing else cites is full
       regeneration, which rewrites every file the prose named AND every
       file it did not.

    ``resolver.ts:129`` resolves by basename as DEV-434 needs; once a
    diagnostic or a fenced block exists, the prose is free to say "not in
    X" without putting X at risk.
    """
    notes = rejection_notes or ""
    known = [p for p in known_paths if p]
    fenced = "\n".join(_FENCE_RE.findall(notes))
    tiers: "list[tuple[str, Any]]" = [
        (CITED_BY_DIAGNOSTIC, lambda p, b: _positional_mentions(notes, p)
         or (b and _positional_mentions(notes, b))),
        (CITED_BY_FENCE, lambda p, b: p in fenced
         or (b and _token_re(b).search(fenced) is not None)),
        (CITED_BY_PROSE, lambda p, b: p in notes
         or (b and _token_re(b).search(notes) is not None)),
    ]
    for why, hit in tiers:
        cited = {p: why for p in known if hit(p, os.path.basename(p))}
        if cited:
            return cited
    return {}


def _parse_cited_paths(rejection_notes: str, known_paths) -> set:
    """Manifest file paths the reviewer cited in its rejection notes — the
    keys of :func:`_cite_paths`."""
    return set(_cite_paths(rejection_notes, known_paths))


def _log_citations(spec_id: str, notes: str, cited: "dict[str, str]",
                   known_paths) -> None:
    """Why each file entered the cited set, and which mentioned files did
    not — so an over-match is visible in the log rather than inferred three
    failures later (DEV-539)."""
    if cited:
        logger.info("spec %s: cited for regeneration — %s", spec_id,
                    "; ".join(f"{p} ({why})" for p, why in sorted(cited.items())))
    mentioned = sorted(
        p for p in known_paths if p not in cited
        and (p in (notes or "") or _token_re(os.path.basename(p)).search(notes or "")))
    if mentioned:
        logger.info("spec %s: mentioned in the notes but NOT cited (no "
                    "diagnostic or fenced position) — %s (DEV-539)",
                    spec_id, ", ".join(mentioned))
