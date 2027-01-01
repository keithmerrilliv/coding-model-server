"""Context assembly — one fetch per spec, sections every role selects from (DEV-632).

Phase 3 of the pipeline-kernel refactor. Before it, every role assembled
its own context: the implementer got the files it must modify in DEV-571,
the architect in DEV-599, manifest mode in DEV-604 — three tickets for one
fact ("here are the files this plan will modify, as they exist at
base_ref"). Each plumbing had its own runner round-trip (at least seven per
run, none cached), its own outage handling (the editable fetch parked, the
protected fetch failed soft — DEV-544's blind design) and its own log line,
so each could be starved independently and a fix to one never reached the
others.

``assemble`` is now the only place the runner's read path is called for
prompt context. It runs once per spec — first at plan acceptance, when the
DEV-492 probe already had to read the declared modifications — and the
result is persisted as ``context.json`` beside the ledger, where it
survives every retry wipe. Later roles load it; the runner is asked again
only when the candidate set grew (a manifest named a path the plan did
not), the plan's ``base_ref`` or ``protected_paths`` changed, or a
*symbolic* ref (``main``, ``HEAD``) is older than ``REFRESH_SECONDS`` — a
pinned commit cannot move, so it is never re-read. A refresh that finds
the runner down keeps the last good context and says so, instead of
handing the role nothing (DEV-544); a first fetch that finds the runner
down raises :class:`RunnerOutage`, which the daemon parks on at zero cost
(DEV-620's semantics, now for every role).

The context has three sections:

* **editable** — the declared modification set that reads at base_ref:
  change-surface rows (keyword and backticked), the plan's implement
  outputs, and whatever the caller adds (manifest entries). A candidate
  that reads is a modification whatever the spec called it; one that does
  not is a creation.
* **protected** — ``test_strategy.protected_paths``, read-only. A path in
  both sets is protected: the write path drops it regardless.
* **omitted** — every requested path that did not read, with the runner's
  reason. What a role was NOT shown is recorded, not just what it was.

Roles call :meth:`SpecContext.select` and get a :class:`RoleContext`
with exactly the lists the prompt builders take; the per-role "supplied N
existing file(s) to the architect" line is emitted there, so a journal
still says who saw what. Prior artifacts by role — the reviewer's section
— come from the artifact ledger through :func:`prior_artifacts`; they are
workspace state, not repository state, and need no runner.

Budgeting is pattern 5 (DEV-633), at the bottom of this module.
``allocate`` is the one place the prompt's sections are summed against the
window of the agent that will receive them; ``plan_dispatch`` picks the
agent and the sections together. The per-section knobs in ``executor``
survive as each section's preference — what it gets when the sum fits, and
a ceiling it never exceeds — instead of N independent ceilings whose worst
case was N knobs' worth of prompt.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import languages, test_runner
from .models import ArtifactKind
from .workspace import read_bytes_nofollow, symlink_in_path

logger = logging.getLogger("orchestrator.context")

CONTEXT_FILE = "context.json"

# A symbolic base_ref (main, HEAD, a branch) can move under a running spec;
# re-verify it against the runner once this old. 0 re-verifies at every role
# boundary (one round-trip per role, as before the stage); a pinned commit
# is never re-verified whatever this says.
REFRESH_SECONDS = int(os.getenv("AUTONOMOUS_CONTEXT_REFRESH_SECONDS", "600"))
# The runner serves at most this many paths per read (its own
# READ_FILES_MAX_PATHS); a longer request is split so nothing is silently
# dropped past the cap.
FETCH_CHUNK = max(1, int(os.getenv("AUTONOMOUS_CONTEXT_FETCH_CHUNK", "40")))

SECTION_EDITABLE = "editable"
SECTION_PROTECTED = "protected"

_PINNED_REF = re.compile(r"^[0-9a-f]{7,40}$")

FetchFn = Callable[..., tuple[list[tuple[str, str]], list[str]]]


class RunnerOutage(RuntimeError):
    """The runner did not answer the context fetch at all (transport-level,
    DEV-620) while paths were pending and no earlier context exists. Raised
    BEFORE any model call, so the catcher can park the task at zero cost
    instead of letting a role work blind — run 19's blind rewrite, run 9's
    blind design (DEV-544)."""


# ── candidate derivation ─────────────────────────────────────────────────────

# A fenced code block (``` or ~~~, CommonMark's fence rules) quotes text: a
# table row inside one is an example the spec is showing, not a row it
# declares (DEV-894). The three table parsers below read the spec with every
# fenced line blanked; blanking rather than deleting keeps line numbers put.
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _without_fenced_blocks(spec_md: str) -> str:
    """``spec_md`` with every line of every fenced code block made empty.

    A fence opens on a line indented at most three spaces that starts with
    three or more backticks or tildes (a backtick fence's info string may not
    contain a backtick). It closes on a line indented at most three spaces
    holding only the same character, at least as many times, and optional
    trailing whitespace. A fence that never closes runs to the end.
    """
    out: list[str] = []
    fence = ""
    for line in spec_md.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        if not fence:
            m = _FENCE_OPEN.match(body)
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                fence = m.group(1)
                out.append(ending)
            else:
                out.append(line)
            continue
        stripped = body.lstrip(" ").rstrip()
        if (len(body) - len(body.lstrip(" ")) <= 3
                and len(stripped) >= len(fence)
                and stripped == fence[0] * len(stripped)):
            fence = ""
        out.append(ending)
    return "".join(out)


# A change-surface row whose second column marks the path as modified.
_CHANGE_SURFACE_ROW = re.compile(
    r"^\|\s*`?([^`|]+?)`?\s*\|\s*(?:\*\*)?(modif\w*)\b",
    re.IGNORECASE | re.MULTILINE,
)
# DEV-621: run 19's hand-written table used a descriptive second column
# ("What changes here"), so every row failed the keyword match above and
# the existing-file fetch lost the table entirely. Backticked-path rows
# are a WEAKER tier of declaration: they become fetch candidates
# (existence at base_ref is the real test), but they never carry the
# DEV-492 hard-stop, which stays keyword-only so greenfield tables keep
# planning.
_TABLE_PATH_ROW = re.compile(r"^\|\s*`([^`|]+?)`\s*\|", re.MULTILINE)


def declared_modifications(spec_md: str) -> list[str]:
    """Paths a spec's change-surface table marks as modified, not created."""
    if not spec_md:
        return []
    spec_md = _without_fenced_blocks(spec_md)
    return [
        m.group(1).strip()
        for m in _CHANGE_SURFACE_ROW.finditer(spec_md)
        if m.group(1).strip() and m.group(1).strip().lower() != "path"
    ]


def change_surface_path_rows(spec_md: str) -> list[str]:
    """Backticked first-column paths of any table row (DEV-621)."""
    if not spec_md:
        return []
    seen: dict[str, None] = {}
    for m in _TABLE_PATH_ROW.finditer(_without_fenced_blocks(spec_md)):
        p = m.group(1).strip()
        if p and p.lower() != "path" and ("/" in p or "." in p):
            seen.setdefault(p)
    return list(seen)


# DEV-630: any markdown table row that is not a separator. The change-surface
# parsers above answer "which paths?"; this answers the prior question "was
# there a table to read at all?" — without it, a spec with NO table and a spec
# with a table the parsers could not read both come back as [], and every
# guard keyed on that list disarms the same way for "nothing to do" as for
# "could not tell" (DEV-621 was exactly this, on run 19).
_ANY_TABLE_ROW = re.compile(r"^\|(?![\s:\-|]*\|\s*$).*\|\s*$", re.MULTILINE)


@dataclass(frozen=True)
class ChangeSurface:
    """What the spec's change-surface table said, and whether it said it.

    ``kind`` is the part the guards care about:

    * ``"absent"``       — no table rows at all. Nothing declared; a greenfield
                           spec. Guards may stand down.
    * ``"unrecognised"`` — table rows exist but neither tier read a path from
                           them. The spec SAID something and we could not tell
                           what. Guards must arm — warn by name at minimum —
                           not stand down.
    * ``"recognised"``   — at least one path read. Business as usual.
    """
    rows: int
    declared: list[str]
    paths: list[str]

    @property
    def kind(self) -> str:
        if self.declared or self.paths:
            return "recognised"
        return "unrecognised" if self.rows else "absent"

    @property
    def any(self) -> bool:
        """The truthiness the two consumers used before DEV-630 — unchanged."""
        return bool(self.declared or self.paths)


def change_surface(spec_md: str) -> ChangeSurface:
    """The typed reading of the change-surface table (DEV-630).

    The list-returning helpers above are kept exactly as DEV-621 pinned them;
    this wraps them with the one fact they could not express.
    """
    md = spec_md or ""
    return ChangeSurface(rows=len(_ANY_TABLE_ROW.findall(_without_fenced_blocks(md))),
                         declared=declared_modifications(md),
                         paths=change_surface_path_rows(md))


def given_files(spec_md: str) -> dict[str, str]:
    """Files the spec gives finished, as path to the file's exact text.

    Two signs are needed, and one without the other gives nothing: a
    change-surface row whose first column holds the path and whose row
    contains the words "given below", and exactly one line outside any
    fenced block holding only the path in backticks and a colon, with the
    next non-empty line opening a fenced block. A model copying a given
    file can drop an assertion and stay green, so the text is taken from
    the spec itself.
    """
    if not spec_md:
        return {}
    marked: list[str] = []
    for line in _without_fenced_blocks(spec_md).splitlines():
        m = re.match(r"^\|\s*`([^`|]+?)`\s*\|", line)
        if m and "given below" in line.lower():
            path = m.group(1).strip()
            if path and path.lower() != "path" and path not in marked:
                marked.append(path)
    if not marked:
        return {}
    lines = spec_md.splitlines(keepends=True)
    out: dict[str, str] = {}
    for path in marked:
        label = f"`{path}`:"
        hits: list[int] = []
        fence = ""
        for i, raw in enumerate(lines):
            body = raw.rstrip("\r\n")
            if fence:
                stripped = body.lstrip(" ").rstrip()
                if (len(body) - len(body.lstrip(" ")) <= 3
                        and len(stripped) >= len(fence)
                        and stripped == fence[0] * len(stripped)):
                    fence = ""
                continue
            if body == label:
                hits.append(i)
            m = _FENCE_OPEN.match(body)
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                fence = m.group(1)
        if len(hits) != 1:
            continue
        j = hits[0] + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j >= len(lines):
            continue
        m = _FENCE_OPEN.match(lines[j].rstrip("\r\n"))
        if not m or (m.group(1)[0] == "`" and "`" in m.group(2)):
            continue
        fence = m.group(1)
        content: list[str] = []
        closed = False
        for raw in lines[j + 1:]:
            body = raw.rstrip("\r\n")
            stripped = body.lstrip(" ").rstrip()
            if (len(body) - len(body.lstrip(" ")) <= 3
                    and len(stripped) >= len(fence)
                    and stripped == fence[0] * len(stripped)):
                closed = True
                break
            content.append(raw)
        if closed:
            out[path] = "".join(content)
    return out


def planned_outputs(plan: dict) -> list[str]:
    """File paths the plan's implement phase says it will write (DEV-571).

    The single-call path's candidates, from the plan the operator approved
    rather than from prose parsing. Paths that do not exist in the repo are
    simply new files — the fetch's own not-found branch sorts them — so a
    wrong guess costs nothing.
    """
    phases = plan.get("phases") if isinstance(plan, dict) else None
    if not isinstance(phases, list):
        return []
    out: list[str] = []
    for phase in phases:
        if not isinstance(phase, dict):
            continue
        if str(phase.get("name", "")).strip().lower() != "implement":
            continue
        for path in phase.get("outputs") or []:
            if isinstance(path, str) and path.strip():
                out.append(path.strip())
    return list(dict.fromkeys(out))


def _strategy(plan: dict) -> dict:
    strategy = plan.get("test_strategy") if isinstance(plan, dict) else None
    return strategy if isinstance(strategy, dict) else {}


def protected_paths(plan: dict) -> list[str]:
    raw = _strategy(plan).get("protected_paths") or []
    return list(dict.fromkeys(str(p).strip() for p in raw if p and str(p).strip()))


# ── the context ──────────────────────────────────────────────────────────────

@dataclass
class Omission:
    """A requested path that was not read, and why."""
    path: str
    section: str
    reason: str


# DEV-630: a path that did not read is one of two different things. The runner
# said it is not there — a creation, the prompt may say EMIT WHOLE (DEV-638) —
# or the runner could not tell (a read error, a transport problem on that
# chunk, a daemon-side failure before any answer), in which case NOTHING may
# be inferred about it: it may well be a 147K file the implementer must not
# re-invent. The reasons the runner gives for the first shape are git's own
# words; everything else is the second.
STATUS_FOUND = "found"
STATUS_ABSENT = "absent"
STATUS_UNKNOWN = "unknown"
_ABSENT_RE = re.compile(r"does not exist|not found|no such file|exists on disk, "
                        r"but not in", re.IGNORECASE)


def omission_status(reason: str) -> str:
    """``absent`` when the runner positively said the path is not at base_ref,
    ``unknown`` for every other reason (including "not returned")."""
    return STATUS_ABSENT if _ABSENT_RE.search(reason or "") else STATUS_UNKNOWN


# ── DEV-698: symbols the served set does not define ──────────────────────────
#
# Run 39's spec listed World.swift, Game.swift and GameTests.swift as editable
# with ten protected paths. Game.tick() calls spawnWaveChain(), defined in a
# five-line Wave.swift that was neither editable, protected nor requested — so
# it was never served, and context.json recorded `omitted: []`. Nothing told
# the architect, the daemon or the human that the context could not do the job.
# It burned five attempts across two rounds and the spec was cancelled. Adding
# Wave.swift and changing nothing else produced a valid design on the FIRST
# attempt.
#
# This is not a compiler and does not try to be. A false positive costs one
# line of prompt; a false negative costs five model calls.

# A BARE call: an identifier followed by `(` that is NOT preceded by `.`, so it
# is not a method on a receiver whose type we cannot resolve from here. That
# narrowness is what keeps the noise down, and it is exactly the shape of
# `spawnWaveChain()`.
#
# DEV-698: not preceded by `@` either. `@escaping (`, `@Test(` and `@Suite(`
# are attributes, not calls, and all three were reported as missing symbols.
_BARE_CALL_RE = re.compile(r"(?<![\w.@])([A-Za-z_]\w{2,})\s*\(")

# Anything the served files declare, across the languages this pipeline sees.
_DECL_RES = (
    re.compile(r"\bfunc\s+(\w+)"),                               # Swift
    re.compile(r"\b(?:class|struct|enum|protocol|actor|extension)\s+(\w+)"),
    re.compile(r"\bdef\s+(\w+)"),                                # Python
    re.compile(r"\bclass\s+(\w+)"),
    re.compile(r"\bfunction\s+(\w+)"),                           # JS/TS
    # Any binding, not only one followed by `:` or `=`. DEV-698: SwiftUI's
    # `@Environment(\.dismiss) var dismiss` has neither, and `dismiss()`,
    # `openImmersiveSpace()` and `dismissImmersiveSpace()` read as missing.
    re.compile(r"\b(?:let|var|const)\s+(\w+)"),
    re.compile(r"\btypealias\s+(\w+)"),
    # DEV-698: a Swift enum case with an associated value, `case downloading(
    # progress: Double)`, is a declaration that looks exactly like a bare call.
    # `error`, `downloading`, `segment` and `mushroom` were reported on six
    # specs for that reason alone. `case .x(` is a pattern, not a declaration,
    # and the leading dot keeps it out.
    re.compile(r"\bcase\s+(\w+)\s*\("),
    # A closure-typed parameter or property, `pick: @escaping () -> PromptQuote`,
    # is called by name in the body: `onPick(pick())` was reported on run 61.
    re.compile(r"\b(\w+)\s*:\s*(?:@\w+\s+)*\("),
)

# Anything matching these is never a missing repository symbol. The prefix rule
# covers XCTest's assertion family, which is large, stable and not worth
# enumerating.
_NOISE_PREFIXES = ("XCTAssert", "XCTUnwrap", "NS", "UI", "CG", "SIMD",
                   "Unsafe")                       # the stdlib pointer family

# Language keywords. `except (KeyError, ValueError):` and `private(set)` both
# read as a bare call to the regex, and both were false positives on the real
# corpus.
_KEYWORDS = frozenset("""
    if elif else for while switch guard return catch throw try throws rethrows
    defer repeat do in is as not and or await async yield with lambda pass
    case default break continue fallthrough where let var func class struct
    enum protocol extension actor init deinit subscript typealias import
    private public internal fileprivate open final static mutating nonmutating
    override required convenience lazy weak unowned inout some any
    def global nonlocal assert del raise from except finally elif
""".split())

# Control flow and the stdlib names common enough to be noise in every language
# here. Kept to what the real corpus actually produced: an unfamiliar name is
# better reported and dismissed than silently dropped.
_CALL_NOISE = frozenset("""
    KeyError ValueError TypeError RuntimeError OSError IndexError StopIteration
    NotImplementedError AttributeError FileNotFoundError Exception
    Path PurePosixPath timedelta datetime date time deque defaultdict Counter
    namedtuple dataclass field frozenset partial wraps deepcopy copy
    Decimal UUID uuid4 Enum IntEnum StrEnum auto cached_property
    NamedTuple Optional Union Any Callable Iterable Iterator Sequence Mapping
    asdict astuple cls self super reversed next iter repr vars dir hash id
    callable staticmethod classmethod property getattr setattr hasattr
    bytes bytearray divmod pow ord chr bin hex oct slice memoryview
    CACurrentMediaTime CompositorLayer ImmersiveSpace WindowGroup Text
    MLXArray softmax log withAnimation withTaskGroup DispatchQueue

    if else for while switch guard return catch throw defer repeat do
    init deinit super self print assert precondition fatalError
    String Int Double Float Bool Array Dictionary Set Optional Result
    len str int float bool list dict set tuple range print type super
    isinstance hasattr getattr setattr enumerate zip map filter sorted
    min max sum abs round any all open format join split strip
    require import export await async yield typeof instanceof
    describe it expect beforeEach afterEach test
    XCTAssert XCTAssertEqual XCTAssertTrue XCTAssertFalse XCTAssertNil
    XCTAssertNotNil XCTAssertThrowsError XCTFail Task MainActor

    Int8 Int16 Int32 Int64 UInt UInt8 UInt16 UInt32 UInt64
    Float16 Float32 Float64 Character Substring stride MemoryLayout
    ObjectIdentifier repeatElement withUnsafeBytes withUnsafeMutableBytes
    withUnsafePointer withUnsafeMutablePointer
""".split())


# Comments and string literals are prose, and prose is full of words followed
# by a bracket: "Returns (", "Approve (", "the block (". Scanning them produced
# 330 false positives on one real stored context, which would have flooded the
# architect's prompt with symbols that do not exist. Strip them first.
_STRIP_RES = (
    re.compile(r'"{3}.*?"{3}', re.DOTALL),
    re.compile(r"'{3}.*?'{3}", re.DOTALL),
    re.compile(r"/\*.*?\*/", re.DOTALL),
    re.compile(r"//[^\n]*"),
    re.compile(r"#[^\n]*"),
    re.compile(r'"[^"\n]*"'),
    re.compile(r"'[^'\n]*'"),
)

# How many names to SHOW. Not a suppression threshold — that premise was wrong.
#
# The first version of this stood down entirely above six candidates, on the
# theory that a long list meant the heuristic was confused. Run 1 of the
# Electric Sheep queue disproved it: three editable files, ZERO protected
# files, and 17 candidates of which ELEVEN were real project types the
# architect could not see (TokenMetrics, HallucinationSimulator, AudioManager,
# HalluRenderer, ...). A long list did not mean confusion; it meant the served
# context was very short — which is exactly the case the check exists for, and
# exactly the case the cap silenced.
UNRESOLVED_SHOW = 8

# A ceiling that really does mean confusion rather than a thin context. Well
# above anything a genuinely short modification set produces.
UNRESOLVED_ABSURD = 40


def _strip_prose(source: str) -> str:
    for pattern in _STRIP_RES:
        source = pattern.sub(" ", source)
    return source


def unresolved_symbols(editable: dict, served: dict) -> list[str]:
    """Bare calls in *editable* that nothing in *served* declares.

    *served* is every file the context holds — editable and protected — so a
    symbol defined in a read-only reference file is correctly resolved.
    Returns a sorted list; empty means everything the editable files call is
    visible somewhere in the served set.
    """
    declared: set[str] = set()
    for source in served.values():
        for decl in _DECL_RES:
            # Scan the raw text for declarations: a definition inside a doc
            # example still tells us the name exists. Only CALLS are read from
            # stripped text, because that is where prose creates ghosts.
            declared.update(decl.findall(source))
    called: set[str] = set()
    for path, source in editable.items():
        # What this file's own imports provide, per its language pack. Scoped
        # per file (DEV-775): a module one file imports says nothing about
        # another file's calls.
        provided, prefixes = languages.provided_symbols(path, source)
        called.update(
            n for n in _BARE_CALL_RE.findall(_strip_prose(source))
            if n not in provided and not (prefixes and n.startswith(prefixes)))
    names = sorted(
        n for n in called - declared - _CALL_NOISE - _KEYWORDS
        if not n.isupper()                        # SCREAMING_CASE is a constant
        and not n.startswith(_NOISE_PREFIXES))
    if len(names) > UNRESOLVED_ABSURD:
        logger.info(
            "context: %d candidate unresolved symbols is past the absurdity "
            "ceiling of %d — standing down rather than reporting a list that "
            "large (DEV-698)", len(names), UNRESOLVED_ABSURD)
        return []
    return names


@dataclass
class RoleContext:
    """What one role selects from the spec context — the prompt builders'
    argument shapes, nothing more."""
    role: str
    existing_files: list[tuple[str, str]]     # editable, in candidate order
    reference_files: list[tuple[str, str]]    # protected, read-only
    new_files: list[str]                      # planned outputs that did not read
    omitted: list[Omission]
    stale: bool = False                       # a refresh failed; this is the last good fetch
    unknown_files: list[str] = field(default_factory=list)  # planned, could not be read (DEV-630)

    @property
    def existing_by_path(self) -> dict[str, str]:
        return dict(self.existing_files)


@dataclass
class SpecContext:
    """One spec's repository context at base_ref, as persisted in context.json."""
    spec_id: str
    repo: Optional[str]
    base_ref: str
    candidates: list[str]           # editable candidates requested, in order
    declared: list[str]             # keyword-declared modifications (DEV-492 tier)
    protected_paths: list[str]
    editable: dict[str, str] = field(default_factory=dict)
    protected: dict[str, str] = field(default_factory=dict)
    # DEV-701: which commit the read was served from, and whether the clone
    # that served it is current. Empty when the runner predates the field —
    # unknown, which is not the same as in sync.
    ref_state: dict = field(default_factory=dict)
    omitted: list[Omission] = field(default_factory=list)
    fetched_at: float = 0.0
    fetched_by: str = ""            # the role whose call ran the fetch
    fetches: int = 0                # runner round-trips this context has cost
    # The plan's test framework. It decides where a read is served from
    # (test_runner.tested_repository), so a mid-dispatch read through
    # reader() comes from the same tree as the files assembled here.
    framework: Optional[str] = None
    stale: bool = False             # runtime only: a refresh found the runner down

    # ── construction ────────────────────────────────────────────────────────

    @classmethod
    def empty(cls, spec_id: str, *, repo: Optional[str] = None,
              base_ref: str = "HEAD") -> "SpecContext":
        return cls(spec_id=spec_id, repo=repo, base_ref=base_ref,
                   candidates=[], declared=[], protected_paths=[])

    @classmethod
    def from_files(cls, spec_id: str,
                   editable: Iterable[tuple[str, str]] = (),
                   protected: Iterable[tuple[str, str]] = (),
                   *, declared: Iterable[str] = ()) -> "SpecContext":
        """A context built from in-memory files — for tests and callers that
        already hold the content (no runner involved)."""
        editable = list(editable)
        protected = list(protected)
        return cls(spec_id=spec_id, repo=None, base_ref="HEAD",
                   candidates=[p for p, _ in editable], declared=list(declared),
                   protected_paths=[p for p, _ in protected],
                   editable=dict(editable), protected=dict(protected),
                   fetched_at=time.time(), fetched_by="caller", fetches=0)

    # ── sections ────────────────────────────────────────────────────────────

    @property
    def editable_files(self) -> list[tuple[str, str]]:
        return list(self.editable.items())

    @property
    def protected_files(self) -> list[tuple[str, str]]:
        return list(self.protected.items())

    def existing(self, path: str) -> Optional[str]:
        """Repository content of *path* at base_ref, or None when it does not
        exist there (a creation) or was never a candidate."""
        return self.editable.get(path)

    def status(self, path: str) -> str:
        """``found`` / ``absent`` / ``unknown`` for *path* (DEV-630).

        ``absent`` needs the runner to have SAID the path is not at base_ref.
        A read that failed for any other reason, or a path this context never
        got an answer about, is ``unknown``. With no registered repo there is
        nothing to read from and every path is a creation by construction, as
        the local-framework prompts always assumed.
        """
        if path in self.editable or path in self.protected:
            return STATUS_FOUND
        if self.repo is None:
            return STATUS_ABSENT
        for o in self.omitted:
            if o.path == path:
                return omission_status(o.reason)
        return STATUS_UNKNOWN

    def new_files(self, planned: Iterable[str]) -> list[str]:
        """Planned paths the runner said are NOT at base_ref — the ones a
        prompt must mark EMIT WHOLE (DEV-638). A path that could not be read
        is not here: telling a model a file is new when it is merely unread
        is how a retry is aimed at re-inventing an existing file (DEV-630).
        """
        return [p for p in dict.fromkeys(planned)
                if self.status(p) == STATUS_ABSENT]

    def unknown_files(self, planned: Iterable[str]) -> list[str]:
        """Planned paths this context can say nothing about (DEV-630)."""
        return [p for p in dict.fromkeys(planned)
                if self.status(p) == STATUS_UNKNOWN]

    def unreadable_modifications(self) -> list[Omission]:
        """Files the spec DECLARES it modifies that this context cannot show.

        DEV-730. This is the gap a role needs told about, and it is the one
        the journal reported only to itself: run 42 served the architect zero
        editable files, and the prompt simply omitted the section, so the
        model had no way to distinguish "there was nothing to show you" from
        "there is nothing to modify". It designed blind, and the attempt was
        thrown away.

        Every omission is reported, including the ones the runner called
        ABSENT. That looks wrong for a moment — absent means "create it", and
        a creation is not a defect — but a declared MODIFICATION that is not
        at base_ref is not a creation, it is a wrong path, and git answers
        both with the same sentence (DEV-601, all five manifestations). A
        filter on status here would have disarmed this on exactly the run
        that motivated it.

        Creations are excluded structurally instead, and for free: a path
        reaches ``declared`` only by being marked as a modification in the
        spec, so a new file is never in this list to begin with.
        """
        if not self.repo:
            # Nothing to read from; every path is a creation by construction
            # and no role can be told otherwise.
            return []
        served = set(self.editable) | set(self.protected)
        by_path = {o.path: o for o in self.omitted}
        return [by_path.get(p) or Omission(p, SECTION_EDITABLE,
                                           "not returned by the fetch")
                for p in dict.fromkeys(self.declared) if p not in served]

    def select(self, role: str, *, planned: Iterable[str] = ()) -> RoleContext:
        """The role's view, with the journal lines that say what it saw."""
        existing = self.editable_files
        reference = self.protected_files
        if existing:
            logger.info("spec %s: supplied %d existing file(s) to the %s: %s",
                        self.spec_id, len(existing), role,
                        ", ".join(p for p, _ in existing))
        elif self.declared:
            logger.warning("spec %s: %d file(s) marked modify but none could be "
                           "read — %s is working blind", self.spec_id,
                           len(self.declared), role)
        if reference:
            logger.info("spec %s: supplied %d protected file(s) as read-only "
                        "context to the %s: %s", self.spec_id, len(reference),
                        role, ", ".join(p for p, _ in reference))
        if self.stale:
            logger.warning("spec %s: the %s is working from the last good "
                           "context fetch (%s) — the runner did not answer "
                           "the refresh", self.spec_id, role,
                           _stamp(self.fetched_at))
        unknown = self.unknown_files(planned)
        if unknown:
            # DEV-630: these used to be listed as NEW. Say what is true — the
            # file-mode guidance (DEV-638) is not armed for them — by name.
            logger.warning("spec %s: %d planned file(s) could not be read at "
                           "%s and are neither EXISTING nor NEW to the %s — "
                           "the DEV-638 file-mode guidance is NOT armed for "
                           "%s (DEV-630)", self.spec_id, len(unknown),
                           self.base_ref, role, ", ".join(unknown))
        return RoleContext(role=role, existing_files=existing,
                           reference_files=reference,
                           new_files=self.new_files(planned),
                           omitted=list(self.omitted), stale=self.stale,
                           unknown_files=unknown)

    def reader(self) -> Optional[Callable[[Iterable[str]],
                                          tuple[list[tuple[str, str]],
                                                list[str]]]]:
        """A read into THIS context's repo at THIS context's base_ref.

        DEV-632 made this module the daemon's only door to the runner's read
        path, because every role used to grow its own fetch with its own
        outage handling. DEV-714 needs a role to read a file mid-dispatch —
        so the door opens, rather than a second one being cut beside it. The
        repo and the ref are bound here and the caller cannot vary them.

        None when the spec names no repository: there is nothing to read, and
        that is a different answer from a read that found nothing.
        """
        if not self.repo:
            return None
        repo, base_ref, framework = self.repo, self.base_ref, self.framework

        def read(paths: Iterable[str]) -> tuple[list[tuple[str, str]],
                                                list[str]]:
            return test_runner.fetch_repo_files(repo, list(paths),
                                                base_ref=base_ref,
                                                framework=framework)
        return read

    # ── reuse policy ────────────────────────────────────────────────────────

    def covers(self, candidates: Iterable[str], protected: Iterable[str]) -> bool:
        return (set(candidates) <= set(self.candidates)
                and set(protected) <= set(self.protected_paths))

    def fresh(self, now: float) -> bool:
        if _PINNED_REF.match(self.base_ref or ""):
            return True
        return (now - self.fetched_at) < REFRESH_SECONDS

    # ── persistence ─────────────────────────────────────────────────────────

    def unresolved(self) -> list[str]:
        """Symbols the editable files call that the served set never defines."""
        return unresolved_symbols(self.editable,
                                  {**self.protected, **self.editable})

    def summary(self) -> dict[str, Any]:
        """Event payload: what was fetched and what was omitted, no content."""
        return {
            "repo": self.repo,
            "base_ref": self.base_ref,
            "fetched_by": self.fetched_by,
            "fetches": self.fetches,
            "editable": list(self.editable),
            "protected": list(self.protected),
            "omitted": [f"{o.path} ({o.section}): {o.reason[:120]}"
                        for o in self.omitted],
            "unknown": [o.path for o in self.omitted
                        if omission_status(o.reason) == STATUS_UNKNOWN],
            # DEV-698: what the editable files reference and the served set
            # cannot show. `omitted: []` used to be the only signal, and it is
            # empty precisely when nobody knew to request the file.
            **({"unresolved": self.unresolved()} if self.unresolved() else {}),
            "editable_chars": sum(len(c) for c in self.editable.values()),
            "protected_chars": sum(len(c) for c in self.protected.values()),
            # DEV-701: the commit this context was built from. Without it,
            # working out which tree a delivered branch was written against
            # is forensics; with it, it is one glance at the event.
            **({"ref_state": self.ref_state} if self.ref_state else {}),
        }

    def save(self, spec_dir: Path) -> Path:
        path = spec_dir / CONTEXT_FILE
        data = asdict(self)
        data.pop("stale", None)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, path)
        return path

    @classmethod
    def load(cls, spec_dir: Path) -> "SpecContext | None":
        path = spec_dir / CONTEXT_FILE
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text())
            data["omitted"] = [Omission(**o) for o in data.get("omitted") or []]
            data.pop("stale", None)
            return cls(**data)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("context.json unreadable at %s (%s) — will re-fetch",
                           path, exc)
            return None


def repository_versions(spec_dir: Path) -> dict[str, str]:
    """The repository's version of every file the context stage fetched for
    the spec in *spec_dir*, from what it persisted beside the ledger: no
    runner call. Empty when nothing was fetched or the record is unreadable,
    so a caller with no base behaves as it did before it could read one."""
    try:
        ctx = SpecContext.load(spec_dir)
    except Exception:
        return {}
    if ctx is None:
        return {}
    return {**dict(ctx.protected), **dict(ctx.editable)}


def _stamp(epoch: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch)) if epoch else "never"


# ── assembly ─────────────────────────────────────────────────────────────────

def _fetch_all(fetch: FetchFn, repo: str, paths: list[str], base_ref: str,
               ref_state: Optional[dict] = None,
               ) -> tuple[list[tuple[str, str]], list[str]]:
    """Every path, in runner-sized chunks. Raises RunnerOutage on a
    transport-class answer (one unprefixed problem, no files).

    *ref_state*, when given, is filled with which commit served the read
    (DEV-701). Every chunk resolves the same ref against the same clone, so
    the first answer that carries one is the answer; later chunks would only
    restate it. Passed as a keyword so a *fetch* that predates the parameter
    still works — the seam fakes take ``(repo, paths, base_ref)``.
    """
    files: list[tuple[str, str]] = []
    problems: list[str] = []
    for i in range(0, len(paths), FETCH_CHUNK):
        chunk = paths[i:i + FETCH_CHUNK]
        if ref_state is None or ref_state:
            got, bad = fetch(repo, chunk, base_ref)
        else:
            try:
                got, bad = fetch(repo, chunk, base_ref, ref_state=ref_state)
            except TypeError:
                got, bad = fetch(repo, chunk, base_ref)
        if not got and test_runner.problems_indicate_runner_outage(bad, chunk):
            raise RunnerOutage(bad[0])
        files.extend(got)
        problems.extend(bad)
    return files, problems


def _reason_for(path: str, problems: list[str]) -> str:
    prefix = f"{path}:"
    for p in problems:
        if p.startswith(prefix):
            return p[len(prefix):].strip()
    return "not returned by the runner"


def assemble(
    *,
    spec_id: str,
    spec_dir: Optional[Path],
    plan: dict,
    spec_md: str,
    role: str,
    extra_candidates: Iterable[str] = (),
    fetch: Optional[FetchFn] = None,
    now: Optional[float] = None,
    force: bool = False,
) -> tuple[SpecContext, bool]:
    """The spec's context, fetched or reused.

    *spec_dir* None means no persistence (a probe without a workspace).
    Returns ``(context, fetched)``: *fetched* is True when the runner was
    asked on this call — the caller records baselines and the event then,
    and only then. Raises :class:`RunnerOutage` when the runner is down and
    there is no earlier context to fall back on; every other read failure
    degrades soft with a warning naming the role, as the fetches always
    did.
    """
    fetch = fetch or test_runner.fetch_repo_files
    now = time.time() if now is None else now
    strategy = _strategy(plan)
    repo = strategy.get("repo")
    base_ref = strategy.get("base_ref") or "HEAD"
    framework = strategy.get("framework")
    if test_runner.tested_repository(repo, framework) is not None:
        # The tests run on this host in a tree built from the repository's
        # delivery remote, so the files are read from there whatever reader
        # the caller supplied: a role must edit the tree its work is tested on.
        fetch = partial(test_runner.fetch_repo_files, framework=framework)
    declared = declared_modifications(spec_md)
    candidates = list(dict.fromkeys([
        *declared, *change_surface_path_rows(spec_md),
        *planned_outputs(plan), *extra_candidates]))
    protected = protected_paths(plan)

    if not repo:
        # No registered repo means no runner-side checkout to read from —
        # the local-framework case (pytest/node), where the spec dir is the
        # whole world and there is nothing to fetch.
        return SpecContext(spec_id=spec_id, repo=None, base_ref=base_ref,
                           candidates=candidates, declared=declared,
                           protected_paths=protected, fetched_at=now,
                           fetched_by=role), False

    stored = SpecContext.load(spec_dir) if spec_dir is not None else None
    reusable = (stored is not None and not force
                and stored.repo == repo and stored.base_ref == base_ref
                and stored.covers(candidates, protected))
    if reusable and stored is not None and stored.fresh(now):
        logger.info("spec %s: context reused for the %s (%d editable, %d "
                    "protected, fetched %s by the %s)", spec_id, role,
                    len(stored.editable), len(stored.protected),
                    _stamp(stored.fetched_at), stored.fetched_by)
        return stored, False

    # Protected wins when a path is in both sets: the write path drops it
    # whatever any role produces, so showing it as editable would invite an
    # edit that is discarded.
    editable_wanted = [p for p in candidates if p not in set(protected)]
    paths = list(dict.fromkeys([*editable_wanted, *protected]))
    if not paths:
        ctx = SpecContext(spec_id=spec_id, repo=repo, base_ref=base_ref,
                          candidates=candidates, declared=declared,
                          protected_paths=protected, fetched_at=now,
                          fetched_by=role, framework=framework)
        return ctx, False

    ref_err = test_runner.unsafe_ref_reason(base_ref)
    if ref_err:
        # Plan validation bounces this; reaching here means a plan skipped
        # it, and the ref must not reach a git command line on either host.
        logger.error("spec %s: refusing to read the %s's context: %s",
                     spec_id, role, ref_err)
        ctx = SpecContext(spec_id=spec_id, repo=repo, base_ref=base_ref,
                          candidates=candidates, declared=declared,
                          protected_paths=protected, fetched_at=now,
                          fetched_by=role, framework=framework)
        protected_set = set(protected)
        ctx.omitted = [
            Omission(p, SECTION_PROTECTED if p in protected_set
                     else SECTION_EDITABLE, f"read refused: {ref_err}")
            for p in paths]
        return ctx, False

    ref_state: dict = {}
    try:
        files, problems = _fetch_all(fetch, repo, paths, base_ref, ref_state)
    except RunnerOutage as exc:
        if reusable and stored is not None:
            # DEV-544: a transient outage on a refresh must not strip the
            # context a role already had. Keep the last good fetch and say so.
            logger.warning("spec %s: context refresh for the %s found the "
                           "runner down (%s) — keeping the fetch from %s",
                           spec_id, role, exc, _stamp(stored.fetched_at))
            stored.stale = True
            return stored, False
        raise
    except Exception as exc:  # a daemon-side failure, not a runner answer
        logger.warning("spec %s: existing-file read failed (%s); the %s will "
                       "not see the files it must modify", spec_id, exc, role)
        if reusable and stored is not None:
            stored.stale = True
            return stored, False
        # DEV-630: an empty context with no omissions read as "every path is
        # a creation" downstream. Record why each path is missing so its
        # status is ``unknown``, not ``absent``.
        ctx = SpecContext(spec_id=spec_id, repo=repo, base_ref=base_ref,
                          candidates=candidates, declared=declared,
                          protected_paths=protected, fetched_at=now,
                          fetched_by=role, framework=framework)
        protected_set = set(protected)
        ctx.omitted = [
            Omission(p, SECTION_PROTECTED if p in protected_set
                     else SECTION_EDITABLE, f"read failed: {exc}")
            for p in paths]
        return ctx, False

    got = dict(files)
    protected_set = set(protected)
    ctx = SpecContext(
        spec_id=spec_id, repo=repo, base_ref=base_ref,
        candidates=candidates, declared=declared, protected_paths=protected,
        editable={p: got[p] for p in editable_wanted if p in got},
        protected={p: got[p] for p in protected if p in got},
        fetched_at=now, fetched_by=role,
        fetches=(stored.fetches if stored is not None else 0) + 1,
        ref_state=ref_state, framework=framework,
    )
    if ref_state.get("in_sync") is False:
        # DEV-701: loud at the point the context is built, because this is
        # the last moment before model calls start spending on a tree that
        # is not the one the spec meant.
        logger.warning("spec %s: context for the %s was built from a STALE "
                       "clone of %s — %s", spec_id, role, repo,
                       ref_state.get("note") or "local ref is not the remote")
    for p in paths:
        if p in got:
            continue
        section = SECTION_PROTECTED if p in protected_set else SECTION_EDITABLE
        reason = _reason_for(p, problems)
        ctx.omitted.append(Omission(p, section, reason))
        # DEV-620: log every problem — a swallowed one was run 19's only
        # trace. A creation's "not found" costs one benign line.
        logger.warning("spec %s: %s-file read problem — %s: %s", spec_id,
                       section, p, reason)

    if stored is not None and stored.repo == repo and stored.base_ref == base_ref:
        before = {**stored.protected, **stored.editable}
        changed = sorted(p for p in set(ctx.editable) | set(ctx.protected)
                         if p in before and before[p] != got[p])
        appeared = sorted((set(ctx.editable) | set(ctx.protected))
                          - set(stored.editable) - set(stored.protected))
        logger.info("spec %s: context refreshed at %s for the %s — %d changed"
                    "%s, %d new%s (fetch %d)", spec_id, base_ref, role,
                    len(changed), f" ({', '.join(changed)})" if changed else "",
                    len(appeared), f" ({', '.join(appeared)})" if appeared else "",
                    ctx.fetches)
    else:
        logger.info("spec %s: context assembled at %s for the %s — %d editable, "
                    "%d protected, %d omitted", spec_id, base_ref, role,
                    len(ctx.editable), len(ctx.protected), len(ctx.omitted))
    try:
        if spec_dir is not None:
            ctx.save(spec_dir)
    except OSError as exc:
        logger.warning("spec %s: could not persist context.json (%s) — the "
                       "next role will fetch again", spec_id, exc)
    return ctx, True


# ── budgeting: one sum against the destination window (DEV-633) ──────────────
#
# Before this, each prompt section clamped itself at its own char knob and
# nothing added them up. The worst case was N knobs' worth of prompt, and an
# operator tuning one knob could not see the others: run 20's
# AUTONOMOUS_EXISTING_FILES_MAX_CHARS override silently raised the protected
# ceiling 7.5x because the two sections shared the constant, and run 21's
# implementer prompt went past 1 MB into a 413 (DEV-627). The fit check that
# was supposed to catch that (DEV-624) ran AFTER the prompt was rendered and
# could only move the prompt to a bigger agent, never make it smaller.
#
# ``allocate`` is the single sum. It is told what the prompt costs before any
# file section (``fixed_chars``), what the destination window holds, and what
# the completion needs; it hands each section, in priority order, the smaller
# of its knob and what is left. A section that runs out is trimmed rather than
# the prompt overflowing, and every trimmed path is reported so the render can
# still name it — "you were not shown X" is actionable, a missing section is
# not. The knobs stay: they are the preference each section gets WHEN THE SUM
# FITS, and a ceiling it never exceeds. They are no longer independent.

# Conservative for code-heavy prompts: real tokenizers average ~3.3-3.8
# chars/token on this repo's source, so dividing by 3 overestimates the
# prompt — the safe direction for a fit check.
CHARS_PER_TOKEN = max(1, int(os.getenv("AUTONOMOUS_PROMPT_CHARS_PER_TOKEN", "3")))
# Fraction of the window the input may claim once the completion is reserved.
# The chars/token estimate is a guess; this is the margin for it being wrong
# in the unsafe direction on a prompt that is mostly prose rather than code.
HEADROOM = float(os.getenv("AUTONOMOUS_PROMPT_HEADROOM", "0.95"))


def fits(needed_tokens: int, window_tokens: int) -> bool:
    """The allocator's fit rule for a caller that already has a total: the
    prompt, the completion and any reasoning reserve against the part of the
    window the input may claim. :func:`allocate` applies the same rule to
    sections (DEV-843)."""
    return needed_tokens <= int(window_tokens * HEADROOM)


class PromptTooLarge(RuntimeError):
    """No available window holds this prompt even with every droppable
    section dropped — the fixed part (spec, design, instructions) plus the
    completion reserve is already over. Raised BEFORE the call, so the
    catcher parks it as a no-verdict instead of the model server discovering
    it as a 413 (DEV-624's terminal failure mode)."""


class EditableFileTooLarge(PromptTooLarge):
    """A file the role must EDIT cannot be shown to any eligible window, even
    with every protected file dropped (DEV-927).

    The editable section is the declared modification set: a role that
    cannot see what it must change cannot do the job, so this is not a
    degraded prompt but no prompt at all. Run 37 designed around an unseen
    daemon file, passed its own checks and reached a human gate missing a
    required edit; the only thing that caught it was a human reading the
    design against the spec. A subclass of PromptTooLarge so the existing
    no-verdict parking applies: nothing has been spent, and no rotation can
    help, because the largest window was already tried.
    """

    def __init__(self, role: str, files: list[tuple[str, int]],
                 window_tokens: Optional[int], agent: Optional[str]) -> None:
        self.files = files
        listing = ", ".join(f"{path} (~{tokens} tok)" for path, tokens in files)
        super().__init__(
            f"the {role} prompt cannot show {len(files)} file(s) it must edit "
            f"even with every protected file dropped — {listing} — against "
            f"the largest eligible window {window_tokens or '?'} ({agent}); "
            f"refusing before any model call rather than designing or "
            f"editing around a file no role can see (DEV-927). Split the "
            f"spec so the edit targets a smaller file, or raise the window.")


@dataclass(frozen=True)
class Section:
    """One droppable block of files, with the knob it prefers."""
    name: str
    files: list[tuple[str, str]]
    preferred_max_chars: Optional[int] = None

    @property
    def wanted_chars(self) -> int:
        return sum(len(c) for _, c in self.files)


@dataclass
class SectionBudget:
    """What one section actually got."""
    name: str
    kept: list[tuple[str, str]]
    dropped: list[str]
    budget: int                     # chars the allocator gave it
    preferred: Optional[int]        # its knob, for the log line
    # Named but never shown, at any budget: see _withhold_generated.
    withheld: list[str] = field(default_factory=list)

    @property
    def chars(self) -> int:
        return sum(len(c) for _, c in self.kept)

    @property
    def squeezed(self) -> bool:
        """Trimmed by the aggregate sum rather than by its own knob.

        On the budgeted path this is true of every remaining drop: the second
        pass offers each section whatever the window still has, so a file that
        is still not shown could not be held at all (DEV-648). It separates
        the two reasons only on the unbounded path, where no window is known
        and the knob really is the ceiling."""
        return bool(self.dropped) and (self.preferred is None
                                       or self.budget < self.preferred
                                       or self.budget > self.preferred)


@dataclass
class Allocation:
    """The whole prompt's budget, as one decision."""
    agent: Optional[str]
    window_tokens: Optional[int]
    completion_tokens: int
    fixed_chars: int
    input_budget_chars: int         # chars the file sections may share
    sections: dict[str, SectionBudget] = field(default_factory=dict)

    def files(self, name: str) -> list[tuple[str, str]]:
        sec = self.sections.get(name)
        return list(sec.kept) if sec else []

    def dropped(self, name: str) -> list[str]:
        sec = self.sections.get(name)
        return list(sec.dropped) if sec else []

    def not_shown(self, name: str) -> list[str]:
        """Every path of the section the prompt must still NAME: what was
        withheld by kind, then what the budget dropped. This is the list a
        render takes as ``omitted``; :meth:`dropped` alone is the budget's
        own decision, which is what escalation and the journal care about."""
        sec = self.sections.get(name)
        return [*sec.withheld, *sec.dropped] if sec else []

    @property
    def section_chars(self) -> int:
        return sum(s.chars for s in self.sections.values())

    @property
    def prompt_chars(self) -> int:
        return self.fixed_chars + self.section_chars

    @property
    def prompt_tokens(self) -> int:
        return self.prompt_chars // CHARS_PER_TOKEN

    @property
    def needed_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def dropped_any(self) -> bool:
        return any(s.dropped for s in self.sections.values())

    @property
    def fits(self) -> bool:
        # The HEADROOM share, as the section budget uses: one rule for a
        # prompt with droppable sections and one without (DEV-843).
        return self.window_tokens is None or fits(self.needed_tokens, self.window_tokens)

    def describe(self) -> str:
        parts = [f"{s.name} {s.chars}/{s.budget}"
                 + (f" (-{len(s.dropped)})" if s.dropped else "")
                 + (f" ({len(s.withheld)} generated withheld)"
                    if s.withheld else "")
                 for s in self.sections.values()]
        return (f"fixed {self.fixed_chars} + " + ", ".join(parts)
                + f" = ~{self.prompt_tokens} tok + {self.completion_tokens} "
                + f"completion vs {self.window_tokens or '?'}")


def _fill(section: Section, budget: int) -> SectionBudget:
    """Greedy, in candidate order: a file that does not fit is skipped and
    named, and a later smaller one may still fit. Order is priority — the
    caller sorts before it gets here — so skipping rather than stopping only
    ever adds content."""
    kept: list[tuple[str, str]] = []
    dropped: list[str] = []
    left = max(0, budget)
    for path, content in section.files:
        if len(content) > left:
            dropped.append(path)
            continue
        left -= len(content)
        kept.append((path, content))
    return SectionBudget(name=section.name, kept=kept, dropped=dropped,
                         budget=max(0, budget),
                         preferred=section.preferred_max_chars)


def _withhold_generated(section: Section) -> tuple[Section, list[str]]:
    """Take lockfiles and build output out of the protected section before
    anything is summed: ``(the section without them, their paths)``.

    A protected file is shown so a role can USE what it declares, and a
    lockfile declares nothing — while being routinely the largest file in the
    repository. One 252,037-character package-lock.json fit no implementer
    window but the largest, so it alone chose the slowest model for every
    call of the spec and was then re-read by it on each one.

    This has to happen ahead of the fill, not as a drop inside it: a dropped
    file makes :func:`plan_dispatch` escalate to a bigger window to keep it,
    which is the routing the withholding exists to prevent. The file stays
    protected and stays in the tree; only its text is kept out of the prompt,
    and its path is still handed to the render to be named as off-limits.

    Only the protected section. A lockfile in the EDITABLE section is there
    because the spec asks for it to be changed, and a role that cannot see
    what it must edit invents it.
    """
    if section.name != SECTION_PROTECTED:
        return section, []
    withheld = [p for p, _ in section.files if languages.is_machine_generated(p)]
    if not withheld:
        return section, []
    hidden = set(withheld)
    return replace(section, files=[(p, c) for p, c in section.files
                                   if p not in hidden]), withheld


def allocate(sections: Iterable[Section], *, fixed_chars: int,
             window_tokens: Optional[int], completion_tokens: int,
             agent: Optional[str] = None) -> Allocation:
    """Give each section, in priority order, the smaller of its knob and what
    the destination window has left.

    *sections* are in priority order: the declared modification set first
    (a role that cannot see what it must edit invents it), protected
    references next (they prevent redeclaration), prior artifacts last (they
    are recoverable from the ledger). *fixed_chars* is everything else the
    prompt costs — spec, design, notes, instructions — measured by building
    the message with the file sections empty.

    An unknown window (``window_tokens`` None: an agent not in the config)
    applies no aggregate pressure and every section gets its knob, which is
    exactly the pre-DEV-633 behaviour.
    """
    split = [_withhold_generated(s) for s in sections]
    sections = [s for s, _ in split]
    withheld = {s.name: paths for s, paths in split}
    if window_tokens is None:
        budget_chars = -1  # unbounded
    else:
        spare = int(window_tokens * HEADROOM) - completion_tokens
        budget_chars = max(0, spare * CHARS_PER_TOKEN - fixed_chars)
    alloc = Allocation(agent=agent, window_tokens=window_tokens,
                       completion_tokens=completion_tokens,
                       fixed_chars=fixed_chars,
                       input_budget_chars=budget_chars)
    left = budget_chars
    for section in sections:
        knob = section.preferred_max_chars
        if budget_chars < 0:
            share = knob if knob is not None else section.wanted_chars
        else:
            share = left if knob is None else min(knob, left)
        got = _fill(section, share)
        got.withheld = withheld[section.name]
        alloc.sections[section.name] = got
        if budget_chars >= 0:
            left = max(0, left - got.chars)

    # Second pass (DEV-648): the knob is what a section ASKS for, not a
    # ceiling. Run 28's architect was shown ZERO editable files because the
    # one file the plan modifies is 146K and the knob is 60K — against a
    # window with 343K chars free. The knob's purpose is crowding-out, and
    # crowding-out is now measurable: `fixed_chars` is known, so anything the
    # window can still hold after every section has had its preference is
    # room a dropped file may have. Priority order again, so the declared
    # modification set is refilled before the protected tree.
    if budget_chars >= 0:
        for section in sections:
            got = alloc.sections[section.name]
            if not got.dropped or left <= 0:
                continue
            # `left` is added to what the section actually USED, not to what
            # it was granted: the unused remainder of its first-pass share is
            # already counted in `left`, and adding both hands out the same
            # chars twice — which overflows the window and turns a prompt that
            # fits into a spurious PromptTooLarge.
            grown = _fill(section, got.chars + left)
            grown.withheld = got.withheld
            gained = grown.chars - got.chars
            if gained > 0:
                alloc.sections[section.name] = grown
                left = max(0, left - gained)
    # Third pass (DEV-927): priority is an ORDER, not a first-come share. The
    # first two passes let a lower-priority section keep what it took before
    # a higher one was found short: run 37's architect kept 243K chars of
    # protected references while dropping the one file the design had to
    # change. When any section still has drops and a later section holds
    # content, refill in priority order from an empty window with no knobs:
    # each section takes what it can of what is left, so the modification set
    # is whole before a reference file is shown. The later sections get back
    # whatever remains; a file that still does not fit after this could not
    # fit with the window to itself.
    if budget_chars >= 0 and _priority_inverted(sections, alloc):
        left = budget_chars
        for section in sections:
            got = _fill(section, left)
            got.withheld = withheld[section.name]
            alloc.sections[section.name] = got
            left = max(0, left - got.chars)
    return alloc


def _priority_inverted(sections: list, alloc: "Allocation") -> bool:
    """True when a section has dropped files while a lower-priority one has
    content it could yield."""
    for i, section in enumerate(sections):
        if not alloc.sections[section.name].dropped:
            continue
        return any(alloc.sections[later.name].chars > 0 for later in sections[i + 1:])
    return False


def plan_dispatch(spec_id: str, *, role: str, sections: Iterable[Section],
                  fixed_chars: int, completion_tokens: int,
                  agent: Optional[str], candidates: Iterable[str] = (),
                  window_of: Callable[[Optional[str]], Optional[int]],
                  ) -> Allocation:
    """Pick the agent AND the sections together, then say what it cost.

    The chosen agent goes first: the architect's complexity recommendation
    and the retry rotation picked it for a reason, and a prompt that fits it
    should not be moved. When it cannot hold every section's preference, the
    candidates are tried in order and the first that can holds the whole
    prompt uncut — escalating to a bigger window is always better than
    dropping context (DEV-624). Only when no window can is anything dropped,
    from the largest window available, lowest priority first.

    ``window_of`` is injected, because this module knows nothing about the
    agent config, and returns the candidate's context window.
    ``completion_tokens`` covers the model's thinking too: the server counts
    both against the one output cap, so a --reasoning-budget needs no room of
    its own (DEV-1040).

    Raises :class:`PromptTooLarge` when even that window cannot hold the
    fixed part plus the completion reserve. Nothing has been spent at that
    point, so the caller parks rather than discovering it as a 413.
    """
    sections = list(sections)
    chain: list[Optional[str]] = [agent]
    chain += [c for c in candidates if c != agent]
    best: Optional[Allocation] = None
    for cand in chain:
        window = window_of(cand)
        alloc = allocate(sections, fixed_chars=fixed_chars,
                         window_tokens=window, completion_tokens=completion_tokens,
                         agent=cand)
        # An escalation candidate must have a KNOWN window: an agent missing
        # from the config estimates as unbounded, which would make it the
        # winner of every oversized prompt for the worst possible reason. The
        # originally chosen agent is exempt — an unknown pick is left alone,
        # exactly as it was before any of this existed.
        known = window is not None or cand == agent
        if known and not alloc.dropped_any and alloc.fits:
            if cand != agent:
                logger.warning(
                    "spec %s: the %s prompt does not fit %r — dispatching to "
                    "%r (%s) instead (DEV-633: %s)", spec_id, role, agent,
                    cand, window, alloc.describe())
            # Say the sum on EVERY dispatch, not only when it had to move or
            # cut something. Run 26 dispatched five implementer prompts and
            # the journal recorded nothing about any of them, so whether the
            # budget had run at all could only be established by replaying it
            # afterwards. A guard that is silent when it passes is a guard
            # nobody can show was armed (DEV-620's lesson).
            logger.info("spec %s: %s prompt budget — %s",
                        spec_id, role, alloc.describe())
            return alloc
        if window is not None and (best is None
                                   or window > (best.window_tokens or 0)):
            best = alloc
        elif best is None:
            best = alloc
    assert best is not None  # chain is never empty
    missing = best.dropped(SECTION_EDITABLE)
    if missing:
        sizes = {path: len(content) for sec in sections if sec.name == SECTION_EDITABLE
                 for path, content in sec.files}
        raise EditableFileTooLarge(
            role, [(path, sizes.get(path, 0) // CHARS_PER_TOKEN) for path in missing],
            best.window_tokens, best.agent)
    if not best.fits:
        raise PromptTooLarge(
            f"the {role} prompt needs ~{best.needed_tokens} tokens with every "
            f"droppable section dropped and the largest window holds "
            f"{best.window_tokens} — {best.describe()}")
    for sec in best.sections.values():
        if not sec.dropped:
            continue
        # Say WHICH ceiling bit: an operator can raise a knob, but no knob
        # buys room the window does not have.
        why = (f"no window holds the whole {role} prompt"
               if sec.squeezed else
               f"the {sec.name} section is at its own {sec.preferred}-char knob")
        logger.warning("spec %s: %s — %d %s file(s) not shown to %r: %s",
                       spec_id, why, len(sec.dropped), sec.name, best.agent,
                       ", ".join(sec.dropped))
    logger.info("spec %s: %s prompt budget — %s", spec_id, role, best.describe())
    return best

# ── prior artifacts (workspace state, no runner) ─────────────────────────────

def prior_artifacts(db: Any, spec_id: str, spec_dir: Path, *,
                    roles: Optional[Iterable[str]] = None,
                    ) -> list[tuple[str, str]]:
    """Code artifacts on disk as (path, content), latest row per path.

    The reviewer's section. Artifact rows accumulate across retries (the
    retry wipe deletes files, not rows), so each path can have N+1 rows
    after N retries — reading all of them duplicated every file N+1 times
    in the reviewer prompt (DEV-143). Rows are created_at-ordered; the
    latest per path wins. Binary deliverables get a placeholder so the path
    still appears in the prompt without a UTF-8 crash.

    A symlink is never read through. The tests run with the workspace
    writable, so an artifact (or a directory above it) can come back as a
    link to any file the daemon can read, and this content goes straight into
    a model prompt. The reviewer is told the path is a link instead — that is
    a finding, not a file.
    """
    wanted = set(roles) if roles else None
    latest_by_path: dict[str, Any] = {}
    for art in db.list_artifacts(spec_id, kind=ArtifactKind.CODE):
        if wanted is not None and getattr(art, "role", None) not in wanted:
            continue
        latest_by_path[art.path] = art
    out: list[tuple[str, str]] = []
    for art in latest_by_path.values():
        link = symlink_in_path(spec_dir, art.path)
        if link is not None:
            out.append((art.path, f"[`{link}` is a symbolic link — not read; "
                                  f"an artifact must be a regular file]"))
            continue
        fpath = spec_dir / art.path
        if not fpath.is_file():
            continue
        try:
            content = read_bytes_nofollow(fpath).decode()
        except UnicodeDecodeError:
            content = (f"[binary file, {fpath.stat().st_size} bytes — "
                       f"reviewer cannot inspect content]")
        out.append((art.path, content))
    return out
