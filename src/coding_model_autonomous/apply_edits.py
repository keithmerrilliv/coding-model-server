"""Pure application of anchored SEARCH/REPLACE edit blocks (DEV-581).

When diff-based edits are enabled, the IMPLEMENTER emits, for every file that
ALREADY EXISTS in the repository, one or more anchored SEARCH/REPLACE blocks
instead of re-emitting the whole file:

    ### path/to/File.swift
    <<<<<<< SEARCH
    <exact contiguous lines copied from the current file>
    =======
    <replacement lines>
    >>>>>>> REPLACE

Multiple blocks per file are allowed. Each SEARCH must match the current file
content EXACTLY ONCE. Matching is a ladder (DEV-638): byte-exact first, then
per-line trailing whitespace ignored, then indent-relative (the block may sit
at a different indentation than the model copied), then a unique high-
similarity window. Each tier runs only when the previous found nothing, and
every tier refuses when it finds more than one place — a model that transcribes
a 20-line anchor with one slipped space lands its edit; one that quotes
something present twice still does not. New files are unaffected: they keep
whole-file emission and never reach this module.

Why this module exists: re-emitting a whole existing file makes the model
corrupt large files and re-corrupt them on every retry (the "whole-file
re-emission" failure). Applying a small, anchored edit mechanically removes that
failure mode for the parts of the file the change does not touch.

Everything here is PURE: it reads no files, touches no globals, logs nothing,
and is fully unit-testable in isolation. The orchestrator supplies the current
file contents and decides how to route failures.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

from .thinking import unwritable_tags

# Conflict-style fence markers. Git/aider use exactly seven characters; we
# accept 5+ to tolerate a model that miscounts, and require the marker to own
# its whole line (leading whitespace allowed, trailing label optional). The
# SEARCH/REPLACE labels are optional so `<<<<<<<` alone still opens a block.
_SEARCH_RE = re.compile(r"^[ \t]*<{5,}[ \t]*(?:SEARCH)?[ \t]*$")
_DIVIDER_RE = re.compile(r"^[ \t]*={5,}[ \t]*$")
_REPLACE_RE = re.compile(r"^[ \t]*>{5,}[ \t]*(?:REPLACE)?[ \t]*$")
# A file header: `### path`. Only recognised OUTSIDE a SEARCH/REPLACE body, so a
# `###` heading inside replacement content is treated as content, not a header.
_HEADER_RE = re.compile(r"^[ \t]*#{2,4}[ \t]+(.+?)[ \t]*$")
# A header joined to the end of the sentence before it. Muse Glimmer 1.5 opens
# with a one-line note in a message of its own, and llama.cpp puts the next
# message straight after it: "...and the test file.### Sources/A.swift".
_JOINED_HEADER_RE = re.compile(r"^.*[^\s#](#{2,4}[ \t]+[^#]+?)[ \t]*$")
# DEV-770: a whole-file marker used as the header of an edit set. Runs 48 and
# 49 (deep_implementer, retry 0 both times) wrapped the one Package.swift
# SEARCH/REPLACE block in `<<<FILE: Package.swift>>> ... <<<END_FILE>>>` and
# were refused as "no ### path header" — a block inside a FILE block can only
# mean "edit that file". Same tolerance DEV-638 gave the SEARCH text.
_FILE_OPEN_RE = re.compile(r"^[ \t]*<{1,3}FILE:[ \t]*([^\n>]+?)>{1,3}[ \t]*$",
                           re.IGNORECASE)
_FILE_CLOSE_RE = re.compile(r"^[ \t]*<{1,3}END_FILE>{1,3}[ \t]*$", re.IGNORECASE)


@dataclass(frozen=True)
class EditBlock:
    """One anchored replacement: find `search` exactly once, swap in `replace`."""
    search: str
    replace: str


@dataclass
class FileEdits:
    """All edit blocks the model emitted for a single file path (in order)."""
    path: str
    blocks: list[EditBlock]


@dataclass
class ParsedEdits:
    """Result of parsing edit-block text.

    ``files`` holds the per-file edit blocks, in first-seen path order.
    ``malformed`` holds human-readable diagnostics for structurally broken
    blocks (a SEARCH with no target header, an unterminated block, …). The
    caller decides how to surface them; the parser never raises.
    """
    files: list[FileEdits] = field(default_factory=list)
    malformed: list[str] = field(default_factory=list)
    # Parallel to ``malformed``: the file each broken block was headed for, or
    # None when it had no `### path` header.
    malformed_paths: list["str | None"] = field(default_factory=list)
    # Blocks read through a misplaced-marker repair (parse_edit_blocks):
    # one note per repaired block, so a test or an archive replay can see
    # which blocks needed one. A repaired block is an ordinary block from here on.
    repaired: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not self.files and not self.malformed


@dataclass
class ApplyResult:
    """Outcome of applying a file's edit blocks to its current content.

    On failure the block that stopped the apply is carried whole
    (``failed_block``, 1-based ``failed_index``, machine-readable ``reason``)
    so a caller can keep the COMPLETE SEARCH body for diagnosis; ``error`` is
    the human-readable text, which previews only the first few lines
    (DEV-637: the preview alone left run 21's six anchor misses
    unclassifiable).
    """
    ok: bool
    content: str | None = None      # new full-file content when ok
    error: str | None = None        # precise diagnostic when not ok
    failed_index: int | None = None  # 1-based index of the block that failed
    failed_block: EditBlock | None = None
    reason: str | None = None       # "empty_search" | "not_found" | "ambiguous" | "consumed_by_earlier"
    # DEV-638: how each block landed, in order — which ladder tier matched it
    # and (for the fuzzy tier) how similar the matched window was.
    applied: list["AppliedBlock"] = field(default_factory=list)


@dataclass(frozen=True)
class AppliedBlock:
    """How one edit block was matched (DEV-638)."""
    index: int          # 1-based block index within the file
    tier: str           # TIER_EXACT | TIER_TRAILING_WS | TIER_INDENT | TIER_FUZZY
    ratio: float        # 1.0 for the exact tiers; difflib ratio for the fuzzy tier
    line: int | None    # 1-based line of the matched window's first line (None for exact)


@dataclass(frozen=True)
class EditApplied:
    """Per-file view of AppliedBlock for the resolve result (DEV-638)."""
    path: str
    block: int
    tier: str
    ratio: float
    line: int | None


@dataclass(frozen=True)
class EditFailure:
    """One edit block (or file) that could not be applied, kept in full.

    ``search`` is the complete SEARCH text as the model emitted it — never the
    4-line preview ``_snippet`` puts in the prose diagnostic. ``block`` is the
    1-based index within the file's blocks, or 0 for a file-level failure
    (no base content to edit against, malformed block structure).
    """
    path: str
    block: int
    reason: str      # "not_found" | "ambiguous" | "empty_search" | "no_base"
                     # | "malformed" | "placeholder_path" (DEV-690)
                     # | "mislabelled_marker" (DEV-938)
    search: str
    detail: str      # the same human-readable text that appears in ``errors``


@dataclass
class ResolveResult:
    """Combined new-files + applied-edit-files, plus any apply/parse errors.

    ``files`` is the write-ready ``(path, full_content)`` list. When ``errors``
    is non-empty the caller MUST NOT write anything — an unappliable edit routes
    the whole attempt back to the implementer rather than partially applying.
    ``failures`` is parallel to ``errors`` (same order, same length) and carries
    the structured record — path, block index, reason and the COMPLETE SEARCH
    body — for the retained diagnostics (DEV-637).
    """
    files: list[tuple[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    failures: list[EditFailure] = field(default_factory=list)
    # DEV-638: every block that landed, with its tier — exact applies included,
    # so an event can count tiers and a gate can show the non-exact ones.
    applied: list[EditApplied] = field(default_factory=list)
    # What a cut-off response's edits lost: one line per block left out
    # (resolve_edits with ``cut_off``).
    dropped: list[str] = field(default_factory=list)


_CONDITIONAL_LINE_RE = re.compile(r"^\s*#(if|elseif|else)\b(.*)$")


def _describe_ambiguity(content_lines: list[str], starts: list[int]) -> str:
    """Where the copies are, and whether they sit under different `#if`
    branches (DEV-763 / DEV-777 class 6).

    Run 47 lost two of three attempts to a SEARCH that matched both
    byte-identical `draw(in:)` bodies of a `#if os(macOS)` / `#elseif os(iOS)`
    pair; the refusal said "add surrounding lines", which cannot work when
    the whole enclosing class is duplicated. Naming the branches tells the
    retry to anchor on a branch-unique line instead. Empty when *starts* is
    empty (the caller had no positions).
    """
    if not starts:
        return ""
    lines = ", ".join(str(s + 1) for s in starts)
    branches: list[str] = []
    for s in starts:
        found = None
        for k in range(s, -1, -1):
            m = _CONDITIONAL_LINE_RE.match(content_lines[k])
            if m:
                found = f"`#{m.group(1)}{m.group(2).strip() and ' ' + m.group(2).strip()}` at line {k + 1}"
                break
        branches.append(found or "no #if above")
    text = f" at lines {lines}"
    distinct = set(branches)
    if len(distinct) > 1 and any(b != "no #if above" for b in branches):
        text += (" — the copies sit under different conditional-compilation "
                 "branches (" + "; ".join(branches) + "); widening the block "
                 "will not make it unique, so include a branch-unique line "
                 "(the #if/#elseif line itself, or a declaration only that "
                 "branch has, e.g. makeNSView vs makeUIView)")
    return text


# A run of this many consecutive lines, repeated byte-for-byte, is a region a
# SEARCH cannot address without a line only one copy has. Shorter repeats are
# ordinary boilerplate and the match ladder's context lines disambiguate them.
# Eight lines flags 3.7% of this repository's code files; six flagged 9%, mostly
# incidental `try:`/`with` blocks.
_DUP_MIN_LINES = 8
# Fewer significant characters than this and the run is brace and blank-line
# scaffolding, which says nothing about where an edit belongs.
_DUP_MIN_CHARS = 160
_DUP_MAX_REPORTED = 3


def duplicated_regions(content: str) -> list[tuple[int, list[int], str]]:
    """Regions of *content* that occur more than once, longest first.

    Each is ``(length_in_lines, [1-based start line of every copy], first
    line)``. At most ``_DUP_MAX_REPORTED``, none overlapping a longer one.
    Run 47's `Coordinator` class was duplicated under `#if os(macOS)` and
    `#elseif os(iOS)`; two attempts were spent on a SEARCH that matched both
    copies before anything told the model the copies existed (DEV-763).
    """
    lines = [ln.rstrip() for ln in content.split("\n")]
    n = len(lines)
    if n < 2 * _DUP_MIN_LINES:
        return []

    def significant(i: int) -> int:
        return sum(len(ln.strip()) for ln in lines[i:i + _DUP_MIN_LINES])

    windows: dict[tuple, list[int]] = {}
    for i in range(n - _DUP_MIN_LINES + 1):
        if significant(i) >= _DUP_MIN_CHARS:
            windows.setdefault(tuple(lines[i:i + _DUP_MIN_LINES]), []).append(i)

    found: list[tuple[int, list[int], str]] = []
    for starts in windows.values():
        # Copies closer than one window are a repeating pattern (a table of
        # similar rows), not a duplicated region.
        if len(starts) < 2 or min(b - a for a, b in zip(starts, starts[1:])) < _DUP_MIN_LINES:
            continue
        length = _DUP_MIN_LINES
        # Grow the region while every copy continues identically; stop at the
        # file end and before a copy would run into the next one.
        gap = min(b - a for a, b in zip(starts, starts[1:]))
        while (length < gap
               and all(s + length < n for s in starts)
               and len({lines[s + length] for s in starts}) == 1):
            length += 1
        found.append((length, starts, lines[starts[0]].strip()))

    found.sort(key=lambda r: (-r[0], r[1][0]))
    chosen: list[tuple[int, list[int], str]] = []
    covered: list[tuple[int, int]] = []
    for length, starts, first in found:
        spans = [(s, s + length) for s in starts]
        if any(a < d and c < b for a, b in spans for c, d in covered):
            continue                      # a window of a region already reported
        covered.extend(spans)
        chosen.append((length, [s + 1 for s in starts], first))
        if len(chosen) == _DUP_MAX_REPORTED:
            break
    return chosen


def describe_duplicated_regions(content: str) -> str:
    """One bullet per duplicated region, or "" when the file has none."""
    regions = duplicated_regions(content)
    if not regions:
        return ""
    lines = content.split("\n")
    out = []
    for length, starts, first in regions:
        out.append(
            f"- {length} lines beginning `{first[:70]}` appear {len(starts)}x"
            + _describe_ambiguity(lines, [s - 1 for s in starts]))
    return "\n".join(out)


def _snippet(text: str, max_lines: int = 4) -> str:
    """A short, indented preview of a SEARCH body for diagnostics."""
    lines = text.splitlines()
    head = lines[:max_lines]
    preview = "\n".join("    " + ln for ln in head)
    if len(lines) > max_lines:
        preview += f"\n    … (+{len(lines) - max_lines} more line(s))"
    return preview or "    (empty)"


# DEV-842: a label the model appended to an edit header, e.g.
# `### LSystem.cpp (Edit 1 - createRootModule)`, echoing the spec's own
# "Edit 1." labels. Only a trailing parenthetical, and only when what is left
# is a file the caller knows exists.
_HEADER_LABEL_RE = re.compile(r"^(.*\S)[ \t]+\([^()]*\)$")
# DEV-938: the label can also follow the path after a dash or a colon, as in
# `README.md — Edit 1 (replace the bullet)`, the shape spec_c3f76d6f's
# implementer copied from the spec's own prose. A path has no whitespace, so
# the first whitespace-delimited token is the only candidate.
_LABEL_SPLIT_RE = re.compile(r"[ \t]+(?:[—–:-][ \t]*)?|[ \t]*:[ \t]+")


def _known_path(path: str, known_paths: "set[str] | None") -> str:
    if known_paths is None or path in known_paths:
        return path
    m = _HEADER_LABEL_RE.match(path)
    if m and m.group(1) in known_paths:
        return m.group(1)
    head = _LABEL_SPLIT_RE.split(path, maxsplit=1)[0].strip().strip("`")
    if head and head in known_paths:
        return head
    return path


def _looks_like_a_label(path: str) -> bool:
    """A marker that carries prose after the path, not a path at all."""
    return bool(re.search(r"\s", path.strip()))


def _second_half(lines: list[str], start: int) -> "tuple[list[str], int] | None":
    """The body of a dividerless SEARCH block opening after blank lines at
    ``start``, and the index just past its REPLACE marker; None unless that
    block exists, ends in a REPLACE marker, and holds no divider or nested
    SEARCH."""
    j = start
    while j < len(lines) and not lines[j].strip():
        j += 1
    if j >= len(lines) or not _SEARCH_RE.match(lines[j]):
        return None
    body: list[str] = []
    j += 1
    while j < len(lines):
        if _REPLACE_RE.match(lines[j]):
            return body, j + 1
        if _DIVIDER_RE.match(lines[j]) or _SEARCH_RE.match(lines[j]):
            return None
        body.append(lines[j])
        j += 1
    return None


def parse_edit_blocks(text: str,
                      known_paths: "set[str] | None" = None) -> ParsedEdits:
    """Extract per-file SEARCH/REPLACE blocks from model output.

    Scans line by line. A `### path` line sets the current target file. A
    `<<<<<<< SEARCH` line opens a block: lines up to `=======` are the search
    body, lines up to `>>>>>>> REPLACE` are the replacement body. Bodies are
    captured verbatim (whitespace preserved); their trailing newline is dropped
    so a block matches a mid-file line span naturally.

    Anything outside a block that is not a header is ignored, so prose the model
    interleaves does not break parsing.

    ``known_paths`` are the files that exist. A header naming one of them
    plus a trailing parenthetical label is read as that file (DEV-842).

    Two misplaced-marker shapes are read as the edit they plainly are, and
    noted in ``repaired`` (DEV-989, Ornith-1.5-35B wrote both):

    * a REPLACE marker directly in front of the divider;
    * the old text and the new text in two consecutive blocks, neither with
      a divider.

    Anything else without a divider stays malformed.

    A header joined to the end of a sentence counts, and is noted there too,
    when it names a file that exists and a SEARCH line follows it (DEV-1208).
    """
    lines = text.splitlines()
    parsed = ParsedEdits()
    by_path: dict[str, FileEdits] = {}
    current_path: str | None = None
    i = 0
    n = len(lines)

    def file_for(path: str) -> FileEdits:
        fe = by_path.get(path)
        if fe is None:
            fe = FileEdits(path=path, blocks=[])
            by_path[path] = fe
            parsed.files.append(fe)
        return fe

    while i < n:
        line = lines[i]
        if _SEARCH_RE.match(line):
            # Collect the search body until the divider.
            search_lines: list[str] = []
            i += 1
            while i < n and not _DIVIDER_RE.match(lines[i]):
                if _SEARCH_RE.match(lines[i]) or _REPLACE_RE.match(lines[i]):
                    break  # nested/again marker → malformed, stop the body here
                search_lines.append(lines[i])
                i += 1
            if (i + 1 < n and _REPLACE_RE.match(lines[i])
                    and _DIVIDER_RE.match(lines[i + 1])):
                # `SEARCH old >>>>>>> REPLACE ======= new >>>>>>> REPLACE`: a
                # REPLACE marker standing in front of the divider. The divider
                # still separates old from new, so read it as the divider.
                parsed.repaired.append(
                    f"{current_path or '(no file header)'}: REPLACE marker "
                    "before the divider")
                i += 1
            elif i < n and _REPLACE_RE.match(lines[i]):
                paired = _second_half(lines, i + 1)
                if paired is not None:
                    # `SEARCH old >>>>>>> REPLACE` then `SEARCH new >>>>>>>
                    # REPLACE`, neither with a divider: one edit split in two
                    # blocks, the old text in the first and the new in the
                    # second. Only a dividerless second block is taken, so a
                    # well-formed block after a broken one is never consumed.
                    replace_body, i = paired
                    parsed.repaired.append(
                        f"{current_path or '(no file header)'}: old and new "
                        "text in two blocks with no divider")
                    if current_path is None:
                        parsed.malformed.append(
                            "SEARCH/REPLACE block found with no `### path` "
                            "header before it — cannot tell which file to edit")
                        parsed.malformed_paths.append(None)
                        continue
                    file_for(current_path).blocks.append(
                        EditBlock(search="\n".join(search_lines),
                                  replace="\n".join(replace_body)))
                    continue
            if i >= n or not _DIVIDER_RE.match(lines[i]):
                parsed.malformed.append(
                    f"SEARCH block for {current_path or '(no file header)'} "
                    "has no `=======` divider")
                parsed.malformed_paths.append(current_path)
                continue
            # Collect the replace body until the closing marker.
            replace_lines: list[str] = []
            i += 1
            while i < n and not _REPLACE_RE.match(lines[i]):
                if _SEARCH_RE.match(lines[i]) or _DIVIDER_RE.match(lines[i]):
                    break
                replace_lines.append(lines[i])
                i += 1
            if i >= n or not _REPLACE_RE.match(lines[i]):
                parsed.malformed.append(
                    f"SEARCH block for {current_path or '(no file header)'} "
                    "has no `>>>>>>> REPLACE` terminator")
                parsed.malformed_paths.append(current_path)
                continue
            i += 1  # consume the REPLACE marker
            if current_path is None:
                parsed.malformed.append(
                    "SEARCH/REPLACE block found with no `### path` header before "
                    "it — cannot tell which file to edit")
                parsed.malformed_paths.append(None)
                continue
            file_for(current_path).blocks.append(
                EditBlock(search="\n".join(search_lines),
                          replace="\n".join(replace_lines)))
            continue

        m = _HEADER_RE.match(line)
        if m is None and i + 1 < n and _SEARCH_RE.match(lines[i + 1]):
            joined = _JOINED_HEADER_RE.match(line)
            header = _HEADER_RE.match(joined.group(1)) if joined else None
            if header and _known_path(header.group(1).strip().strip("`"),
                                      known_paths) in (known_paths or ()):
                m = header
                parsed.repaired.append(
                    f"{header.group(1)}: header joined to the sentence before it")
        if m:
            current_path = _known_path(
                m.group(1).strip().strip("`").lstrip("/").strip(), known_paths)
        else:
            fm = _FILE_OPEN_RE.match(line)
            if fm:
                current_path = _known_path(
                    fm.group(1).strip().strip("`").lstrip("/").strip(), known_paths)
            elif _FILE_CLOSE_RE.match(line):
                # The FILE block is over; a later stray block must not be
                # attributed to it.
                current_path = None
        i += 1

    # A header with no blocks is not an edit for that file; drop empties.
    parsed.files = [fe for fe in parsed.files if fe.blocks]
    return parsed


TIER_EXACT = "exact"
TIER_TRAILING_WS = "trailing_ws"
TIER_INDENT = "indent"
TIER_FUZZY = "fuzzy"
# The synthetic "tier" recorded when a NEW path's single empty-SEARCH block is
# taken as the whole file (resolve_edits, DEV-638 item 2).
TIER_WHOLE_FROM_EMPTY_SEARCH = "whole_from_empty_search"
# A malformed block for a NEW path that the same response also emits as a
# well-formed whole file: the block is dropped, the whole file stands (DEV-842).
TIER_SUPERSEDED = "superseded"

# Fuzzy tier: a window must reach this similarity to count, and the best must
# beat any NON-overlapping runner-up by the margin. Calibration: a one-token
# slip scores 0.99+ at any anchor length; ONE DROPPED LINE scores roughly
# 1 - 1/(2L) — 0.94 for a 9-line anchor, 0.97 for 18 lines — and that is the
# slip a 6,000-line file must still land, so the floors sit just under it.
# Large files get a slightly stricter floor because they hold more
# near-duplicates; the non-overlapping-rival rule is the real guard there.
FUZZY_RATIO = 0.93
FUZZY_RATIO_LARGE = 0.95
FUZZY_LARGE_FILE_LINES = 2000
FUZZY_MARGIN = 0.02
# Below this many anchor lines the fuzzy tier is not attempted — a 2-line
# anchor at 95% similarity is a coincidence, not a transcription slip.
FUZZY_MIN_LINES = 3
# Anchors this long may also match a window one line shorter or longer (the
# model dropped or duplicated a line while copying).
FUZZY_SIZE_SLACK_MIN_LINES = 6


def _leading_ws(line: str) -> str:
    return line[:len(line) - len(line.lstrip(" \t"))]


def _common_indent(lines: list[str]) -> str:
    """The whitespace prefix shared by every non-blank line, or "" when the
    prefixes disagree (tabs vs spaces) or nothing is indented."""
    nonblank = [ln for ln in lines if ln.strip()]
    if not nonblank:
        return ""
    prefix = _leading_ws(nonblank[0])
    for ln in nonblank[1:]:
        ws = _leading_ws(ln)
        k = 0
        while k < len(prefix) and k < len(ws) and prefix[k] == ws[k]:
            k += 1
        prefix = prefix[:k]
        if not prefix:
            break
    return prefix


def _dedent(lines: list[str], prefix: str) -> list[str]:
    if not prefix:
        return list(lines)
    return [ln[len(prefix):] if ln.startswith(prefix) else ln for ln in lines]


def _reindent(lines: list[str], old: str, new: str) -> list[str]:
    """Move REPLACE lines from the SEARCH's indentation to the window's."""
    out = []
    for ln in lines:
        if not ln.strip():
            out.append(ln)
        elif old and ln.startswith(old):
            out.append(new + ln[len(old):])
        elif not old:
            out.append(new + ln)
        else:
            out.append(ln)  # shallower than the anchor: leave it alone
    return out


def _windows_equal(content_lines: list[str], target: list[str],
                   norm) -> list[int]:
    """Start indexes of every window whose normalised lines equal ``target``."""
    L = len(target)
    hits: list[int] = []
    for i in range(len(content_lines) - L + 1):
        for j in range(L):
            if norm(content_lines[i + j]) != target[j]:
                break
        else:
            hits.append(i)
    return hits


def _indent_relative_windows(content_lines: list[str],
                             search_lines: list[str]) -> list[int]:
    """Windows whose lines equal the search's after both are dedented to their
    own common indent (trailing whitespace ignored)."""
    target = [ln.rstrip() for ln in _dedent(search_lines,
                                            _common_indent(search_lines))]
    L = len(target)
    hits: list[int] = []
    for i in range(len(content_lines) - L + 1):
        window = content_lines[i:i + L]
        dedented = _dedent(window, _common_indent(window))
        if all(dedented[j].rstrip() == target[j] for j in range(L)):
            hits.append(i)
    return hits


def _fuzzy_windows(content_lines: list[str], search_lines: list[str],
                   threshold: float) -> list[tuple[float, int, int]]:
    """(ratio, start, size) for every window scoring at least ``threshold``.

    Windows are the anchor's line count, plus one line either side for
    anchors of FUZZY_SIZE_SLACK_MIN_LINES or more. Cheap upper bounds
    (real_quick_ratio / quick_ratio) gate the O(n*m) ratio so a 6,000-line
    file costs milliseconds, not seconds.
    """
    L = len(search_lines)
    sizes = {L}
    if L >= FUZZY_SIZE_SLACK_MIN_LINES:
        sizes |= {L - 1, L + 1}
    target = "\n".join(ln.rstrip() for ln in search_lines)
    sm = difflib.SequenceMatcher(autojunk=False)
    sm.set_seq2(target)
    stripped = [ln.rstrip() for ln in content_lines]
    out: list[tuple[float, int, int]] = []
    for size in sorted(sizes):
        if size < 1:
            continue
        for i in range(len(stripped) - size + 1):
            sm.set_seq1("\n".join(stripped[i:i + size]))
            if sm.real_quick_ratio() < threshold or sm.quick_ratio() < threshold:
                continue
            r = sm.ratio()
            if r >= threshold:
                out.append((r, i, size))
    return out


def _overlaps(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] < b[0] + b[1] and b[0] < a[0] + a[1]


def _splice(content: str, start: int, size: int,
            replacement: list[str]) -> str:
    """Replace ``size`` lines from ``start`` with ``replacement``, preserving
    the file's own line structure (a trailing newline stays a trailing
    newline; a file without one stays without one)."""
    lines = content.split("\n")
    lines[start:start + size] = replacement
    return "\n".join(lines)


def _line_run_in(needle: list[str], haystack: list[str]) -> bool:
    """Whether ``needle`` occurs as a contiguous run of ``haystack``'s lines."""
    n = len(needle)
    return any(haystack[i:i + n] == needle
               for i in range(len(haystack) - n + 1))


def _consumed_by_earlier(blocks: list[EditBlock],
                         idx: int) -> "tuple[int, str] | None":
    """Why block ``idx`` (1-based) cannot be found, when an earlier block of
    the same file is the reason: ``(earlier index, "lies inside" | "contains")``.

    Both SEARCH texts were quoted from the file as it was shown, but blocks
    apply one after another. When one SEARCH is a run of lines of the other,
    the earlier block has already replaced the lines the later one quotes, so
    no retry of the same edit set can apply — the two changes must share a
    block. Asked only once the ladder has found nothing: an earlier REPLACE
    that keeps the quoted lines leaves the later block findable, and that is
    not an error. Lines compare with trailing whitespace ignored, the loosest
    difference the model introduces when it quotes the same lines twice.
    """
    mine = [ln.rstrip() for ln in blocks[idx - 1].search.split("\n")]
    if not any(mine):
        return None
    for other in range(idx - 1, 0, -1):  # nearest earlier block first
        theirs = [ln.rstrip() for ln in blocks[other - 1].search.split("\n")]
        if not any(theirs):
            continue
        if _line_run_in(mine, theirs):
            return other, "lies inside"
        if _line_run_in(theirs, mine):
            return other, "contains"
    return None


def apply_search_replace(current: str, blocks: list[EditBlock]) -> ApplyResult:
    """Apply anchored edit blocks to ``current``; return new content or an error.

    Blocks apply SEQUENTIALLY against the evolving content. Each SEARCH must
    locate EXACTLY ONE place in the content at the moment it is applied, found
    by the first ladder tier that finds anything (DEV-638):
      1. exact — the SEARCH occurs byte-for-byte (substring, as before);
      2. trailing_ws — per-line equality with trailing whitespace ignored;
      3. indent — per-line equality after dedenting both the anchor and the
         candidate window to their own common indentation; the REPLACE is
         re-indented to the window's indentation;
      4. fuzzy — the unique window (same line count, ±1 for long anchors)
         whose difflib similarity reaches FUZZY_RATIO (FUZZY_RATIO_LARGE on
         files over FUZZY_LARGE_FILE_LINES lines) and beats every
         non-overlapping runner-up by FUZZY_MARGIN.
    A tier that finds MORE than one place refuses as ambiguous — it never falls
    through, because every later tier is looser. An empty SEARCH is rejected
    (it would match everywhere / nowhere). An empty REPLACE is a deletion and
    is fully supported. ``applied`` records the tier per block.
    """
    if not blocks:
        return ApplyResult(ok=True, content=current)
    content = current
    applied: list[AppliedBlock] = []
    for idx, block in enumerate(blocks, start=1):
        if block.search == "":
            return ApplyResult(
                ok=False,
                error=(f"edit block #{idx} has an empty SEARCH — a SEARCH must "
                       "quote the exact lines to replace"),
                failed_index=idx, failed_block=block, reason="empty_search",
                applied=applied)

        # Tier 1: exact substring, byte-identical to the pre-ladder behaviour.
        count = content.count(block.search)
        if count == 1:
            content = content.replace(block.search, block.replace, 1)
            applied.append(AppliedBlock(idx, TIER_EXACT, 1.0, None))
            continue
        if count > 1:
            starts, pos = [], 0
            while True:
                pos = content.find(block.search, pos)
                if pos < 0:
                    break
                starts.append(content.count("\n", 0, pos))
                pos += 1
            return ApplyResult(
                ok=False,
                error=(f"edit block #{idx}: SEARCH text matches {count} places "
                       f"(ambiguous){_describe_ambiguity(content.split(chr(10)), starts)}"
                       " — add surrounding lines until it is unique. "
                       f"The SEARCH was:\n{_snippet(block.search)}"),
                failed_index=idx, failed_block=block, reason="ambiguous",
                applied=applied)

        content_lines = content.split("\n")
        search_lines = block.search.split("\n")
        replace_lines = block.replace.split("\n") if block.replace != "" else []

        def _ambiguous(tier: str, n: int, starts: list[int] = ()) -> ApplyResult:  # type: ignore[assignment]
            return ApplyResult(
                ok=False,
                error=(f"edit block #{idx}: SEARCH text matches {n} places "
                       f"(ambiguous, {tier} match)"
                       f"{_describe_ambiguity(content_lines, list(starts))}"
                       " — add surrounding lines until it is unique. "
                       f"The SEARCH was:\n{_snippet(block.search)}"),
                failed_index=idx, failed_block=block, reason="ambiguous",
                applied=applied)

        # Tier 2: trailing whitespace ignored on both sides.
        target = [ln.rstrip() for ln in search_lines]
        hits = _windows_equal(content_lines, target, str.rstrip)
        if len(hits) > 1:
            return _ambiguous(TIER_TRAILING_WS, len(hits), hits)
        if hits:
            content = _splice(content, hits[0], len(search_lines), replace_lines)
            applied.append(AppliedBlock(idx, TIER_TRAILING_WS, 1.0, hits[0] + 1))
            continue

        # Tier 3: indent-relative.
        hits = _indent_relative_windows(content_lines, search_lines)
        if len(hits) > 1:
            return _ambiguous(TIER_INDENT, len(hits), hits)
        if hits:
            window = content_lines[hits[0]:hits[0] + len(search_lines)]
            new_lines = _reindent(replace_lines,
                                  _common_indent(search_lines),
                                  _common_indent(window))
            content = _splice(content, hits[0], len(search_lines), new_lines)
            applied.append(AppliedBlock(idx, TIER_INDENT, 1.0, hits[0] + 1))
            continue

        # Tier 4: unique high-similarity window.
        threshold = (FUZZY_RATIO_LARGE
                     if len(content_lines) > FUZZY_LARGE_FILE_LINES
                     else FUZZY_RATIO)
        closest = ""
        if len(search_lines) >= FUZZY_MIN_LINES:
            cands = _fuzzy_windows(content_lines, search_lines, threshold)
            if cands:
                cands.sort(key=lambda c: (-c[0], c[1]))
                best = cands[0]
                rivals = [c for c in cands[1:]
                          if not _overlaps((best[1], best[2]), (c[1], c[2]))]
                if rivals and best[0] - rivals[0][0] < FUZZY_MARGIN:
                    return _ambiguous(TIER_FUZZY, 1 + len(rivals))
                content = _splice(content, best[1], best[2], replace_lines)
                applied.append(AppliedBlock(idx, TIER_FUZZY, round(best[0], 4),
                                            best[1] + 1))
                continue
            # No window reached the threshold: say how close the best got so
            # the retry (and a human) can see whether it was a near miss.
            near = _fuzzy_windows(content_lines, search_lines, 0.80)
            if near:
                near.sort(key=lambda c: -c[0])
                closest = (f" Closest window: {near[0][0]:.2f} similarity at "
                           f"line {near[0][1] + 1}, below the {threshold:.2f} "
                           "threshold.")
        earlier = _consumed_by_earlier(blocks, idx)
        if earlier is not None:
            other, relation = earlier
            return ApplyResult(
                ok=False,
                error=(f"edit block #{idx}: its SEARCH {relation} edit block "
                       f"#{other}'s SEARCH, and block #{other} has already "
                       "rewritten those lines — blocks apply in order, each "
                       "against the file as the blocks before it left it. "
                       f"Make both changes in ONE block, or anchor block "
                       f"#{idx} on lines no earlier block touches. "
                       f"The SEARCH was:\n{_snippet(block.search)}"),
                failed_index=idx, failed_block=block,
                reason="consumed_by_earlier", applied=applied)
        return ApplyResult(
            ok=False,
            error=(f"edit block #{idx}: SEARCH text not found in the current "
                   f"file.{closest} The SEARCH was:\n{_snippet(block.search)}"),
            failed_index=idx, failed_block=block, reason="not_found",
            applied=applied)
    return ApplyResult(ok=True, content=content, applied=applied)


def _is_placeholder_path(path: str) -> bool:
    """Is this one of the prompt's own example paths (DEV-690)?

    Deferred import on purpose: this module is pure and imports nothing from
    the package at load time, while `workspace` pulls in the executor chain.
    The predicate itself is pure, and sharing it is the point — a second copy
    of the placeholder vocabulary here would drift from DEV-646/DEV-656.
    """
    from .workspace import is_placeholder_path
    return is_placeholder_path(path)


def _holds_edit_markers(content: str) -> bool:
    """True when *content* contains a SEARCH/REPLACE block (DEV-770)."""
    return any(_SEARCH_RE.match(ln) for ln in content.splitlines())


def resolve_edits(
    whole_files: list[tuple[str, str]],
    edit_text: str,
    existing: dict[str, str],
    *, cut_off: bool = False,
) -> ResolveResult:
    """Combine whole-file (new) blocks with applied SEARCH/REPLACE (existing) edits.

    ``cut_off``: the response stopped at the output limit. A model that has
    finished can go on to repeat its edits until it is stopped (DEV-1200), and
    the repeats no longer apply. Each block is then taken or left on its own,
    the ones left are listed in ``dropped``, and none is an error. The result
    is a guess at a finished answer: only a green build check may accept it.

    * ``whole_files`` — ``(path, content)`` pairs the model emitted as whole
      files (new files; parsed by the normal ``<<<FILE>>>`` path). Passed
      through unchanged.
    * ``edit_text`` — the raw model response, scanned for `### path` +
      SEARCH/REPLACE edit blocks.
    * ``existing`` — ``path -> current repo content`` for files that already
      exist (exactly the set shown to the model as "Current contents of files
      you must modify"). Membership here is the ground truth for "this file
      exists", so the applier and the prompt never disagree about which files
      are editable.

    Returns write-ready files plus a list of errors. When errors is non-empty
    the caller must not write anything and should route the attempt back to the
    implementer with the diagnostics.
    """
    resolved: dict[str, str] = {}
    order: list[str] = []

    def put(path: str, content: str) -> None:
        if path not in resolved:
            order.append(path)
        resolved[path] = content

    # New files pass through untouched. DEV-770: a whole-file block for an
    # EXISTING path whose body is SEARCH/REPLACE markers is an edit set that
    # parse_edit_blocks picks up below, not content — writing it would put the
    # markers into the file verbatim.
    whole_new: set[str] = set()
    edited: set[tuple[str, str]] = set()  # (path, SEARCH) already landed; cut_off only
    corrupted: list[str] = []
    for path, content in whole_files:
        if path in existing and _holds_edit_markers(content):
            continue
        if path in existing and unwritable_tags(content) < unwritable_tags(existing[path]):
            corrupted.append(path)
            continue
        put(path, content)
        if path not in existing:
            whole_new.add(path)

    errors: list[str] = []
    failures: list[EditFailure] = []
    applied: list[EditApplied] = []
    for path in corrupted:
        detail = (
            f"`{path}` was re-emitted whole and lost think or tool-call tags "
            "that its text contains. Those tags cannot be written in a "
            "response, so this file can only be changed with SEARCH/REPLACE "
            "edit blocks that do not touch the lines holding them.")
        errors.append(detail)
        failures.append(EditFailure(path=path, block=0, reason="unwritable_tags",
                                    search="", detail=detail))
    parsed = parse_edit_blocks(edit_text, set(existing))
    dropped: list[str] = []
    for note, mpath in zip(parsed.malformed, parsed.malformed_paths):
        if cut_off:
            dropped.append(note)
            continue
        # DEV-842: a model that starts a NEW file as an edit block, breaks it
        # off, and then emits the file whole has corrected itself. The whole
        # file is the right form for a new path and it is complete, so the
        # broken start is dropped and recorded. For an existing file, or with
        # no whole file to stand in, the block still refuses the attempt.
        if mpath is not None and mpath in whole_new:
            applied.append(EditApplied(mpath, 0, TIER_SUPERSEDED, 0.0, None))
            continue
        errors.append(note)
        failures.append(EditFailure(path=mpath or "", block=0, reason="malformed",
                                    search="", detail=note))

    for fe in parsed.files:
        current = existing.get(fe.path)
        if current is None:
            # DEV-638: one block whose SEARCH is empty against a path that does
            # not exist is unambiguous — the model meant "create this file with
            # the REPLACE as its content". Take it as the whole file.
            if len(fe.blocks) == 1 and fe.blocks[0].search == "":
                put(fe.path, fe.blocks[0].replace)
                applied.append(EditApplied(fe.path, 1,
                                           TIER_WHOLE_FROM_EMPTY_SEARCH, 1.0, None))
                continue
            # DEV-690: a placeholder path from the prompt's OWN edit-block
            # example is not a new file at all. The ledger refuses to write
            # one (DEV-646, DEV-656), so "EMIT WHOLE" would send the model to
            # a door that is closed — the two guards would contradict each
            # other, which is the DEV-677 shape. Say what is actually wrong.
            if cut_off:
                dropped.append(f"{len(fe.blocks)} block(s) for `{fe.path}`, "
                               "which was not shown")
                continue
            if _is_placeholder_path(fe.path):
                detail = (
                    f"`{fe.path}` is a PLACEHOLDER path from the edit-block "
                    "example in your instructions, not a file this spec "
                    "declares. Drop this block entirely and emit only the "
                    "planned outputs. Do NOT emit it as a whole file either: "
                    "a placeholder path is refused when written.")
                errors.append(detail)
                failures.append(EditFailure(
                    path=fe.path, block=0, reason="placeholder_path",
                    search=fe.blocks[0].search if fe.blocks else "",
                    detail=detail))
                continue
            # DEV-938: a "path" with whitespace in it is a marker that carries a
            # label the model copied from the spec, not a file. Telling it to
            # emit that name whole coaxes a junk path into the tree (which the
            # delivery would then push); say what the marker must be instead.
            if _looks_like_a_label(fe.path):
                head = _LABEL_SPLIT_RE.split(fe.path, maxsplit=1)[0].strip().strip("`")
                detail = (
                    f"`{fe.path}` is not a file path: a FILE marker or `###` "
                    "header must carry the bare path and nothing else. "
                    + (f"These SEARCH/REPLACE blocks belong under "
                       f"<<<FILE: {head}>>>; re-emit them there. "
                       if head and head in existing else
                       f"`{head}` was not shown to you: if it is a planned NEW "
                       f"file, emit it whole as <<<FILE: {head}>>>; otherwise "
                       "re-emit the blocks under the bare path of the file they "
                       "edit. ")
                    + "Do NOT emit a whole file at the labelled name: a path "
                    "with whitespace is refused when written.")
                errors.append(detail)
                failures.append(EditFailure(
                    path=fe.path, block=0, reason="mislabelled_marker",
                    search=fe.blocks[0].search if fe.blocks else "", detail=detail))
                continue
            # Otherwise the model emitted edit blocks for a file we never showed
            # it — there is no base content to apply against. Never invent one.
            detail = (
                f"`{fe.path}` is a NEW file — EMIT WHOLE. It is not among the "
                "existing files shown to you, so there is no content to edit "
                "and SEARCH/REPLACE blocks cannot apply to it. Emit it as one "
                f"complete whole-file block opening with <<<FILE: {fe.path}>>> "
                "and closed by the END_FILE marker on its own line.")
            errors.append(detail)
            # Keep the first block's SEARCH: a new-path block set with an empty
            # SEARCH is the "meant to emit whole" signature DEV-638 wants to
            # recognise, and only the retained text can show it.
            failures.append(EditFailure(
                path=fe.path, block=0, reason="no_base",
                search=fe.blocks[0].search if fe.blocks else "", detail=detail))
            continue
        if cut_off:
            kept = 0
            for n, block in enumerate(fe.blocks, start=1):
                # A repeat can still match: an insertion keeps its anchor. One
                # place is edited once, or the text would land twice.
                if (fe.path, block.search) in edited or (
                        block.search and block.search in block.replace
                        and block.replace in current):
                    dropped.append(f"`{fe.path}` block #{n}: repeats an edit "
                                   "already made")
                    continue
                one = apply_search_replace(current, [block])
                if not one.ok:
                    dropped.append(f"`{fe.path}` block #{n}: {one.reason}")
                    continue
                edited.add((fe.path, block.search))
                current, kept = one.content or "", kept + 1
                applied.extend(EditApplied(fe.path, n, a.tier, a.ratio, a.line)
                               for a in one.applied)
            if kept:
                put(fe.path, current)
            continue
        outcome = apply_search_replace(current, fe.blocks)
        if not outcome.ok:
            detail = f"`{fe.path}`: {outcome.error}"
            errors.append(detail)
            failures.append(EditFailure(
                path=fe.path, block=outcome.failed_index or 0,
                reason=outcome.reason or "not_found",
                search=outcome.failed_block.search if outcome.failed_block else "",
                detail=detail))
            continue
        put(fe.path, outcome.content or "")
        applied.extend(EditApplied(fe.path, a.index, a.tier, a.ratio, a.line)
                       for a in outcome.applied)

    files = [(p, resolved[p]) for p in order]
    return ResolveResult(files=files, errors=errors, failures=failures,
                         applied=applied, dropped=dropped)
