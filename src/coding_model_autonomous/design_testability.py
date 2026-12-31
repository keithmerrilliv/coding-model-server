"""Mechanical testability check on the architect's design — DEV-481 fix 1.

A design can pass review, be implemented faithfully, compile completely, and
still fail because the API it specifies makes its own acceptance checklist
impossible to test. Run 4 of DEV-102 died on three of those at once; run 6 died
on one, `Mushroom` needing `Equatable` for the criterion "same seed produces an
identical mushroom field", with every source file compiled.

DEV-481 shipped the prompt half of the fix first — architect rule 10 and the
design-review AFFORDANCE check. Run 6's design complied with most of rule 10
(a settable `chains`, a test-visible initialiser, a named `PLAYER_ZONE_START_ROW`)
and still stranded a criterion, because rule 10's conformance bullet is written
about *enums* and run 6's gap was a struct reached through `Dictionary`'s
conditional `Equatable`. A rule the model must notice is not the same as a check
that runs.

So this module is the mechanical half. It reads the design's own
`## Criterion Seams` section — the architect naming, per checklist item, the API
a test would use to set up, act and assert — and verifies the seams actually
resolve against the API the same document specifies.

DESIGN PRINCIPLE: **fail open.** Every rule here returns nothing when it cannot
resolve something confidently. A false rejection costs an architect revision out
of a budget of one (DEV-440), which is worse than a missed defect — the human
gate and the design review both still sit downstream. Each rule below is narrow
and cites the run that motivates it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import languages
from .languages import (
    RULE_COMPLETENESS,
    RULE_EQUATABLE,
    RULE_SEAM_IMPORTS,
    RULE_TUPLE_CONFORMANCE,
    RULE_VALUE_MUTABILITY,
)

# Rules are keyed so callers (and tests) can assert on kind rather than prose.
KIND_NO_SECTION = "no_seams_section"
KIND_COUNT_MISMATCH = "seam_count_mismatch"
KIND_INCOMPLETE_SEAM = "incomplete_seam"
KIND_UNRESOLVED_SYMBOL = "unresolved_symbol"
KIND_MISSING_EQUATABLE = "missing_equatable"
KIND_UNTYPED_COMPARISON = "untyped_comparison"
KIND_READONLY_SETUP = "readonly_setup"
# DEV-509: the design's named types and its allocated files must agree.
KIND_TYPE_WITHOUT_FILE = "type_without_file"
KIND_FILE_WITHOUT_TYPE = "file_without_type"
KIND_DUPLICATE_TYPE = "duplicate_type_declaration"
# DEV-523: a seam step that names no call is not a seam. Every other rule in
# this module reads backticked spans, so a step written as English prose is
# not merely unchecked — it makes all of them unreachable.
KIND_PROSE_SEAM = "prose_seam"
KIND_ELIDED_STEP = "elided_step"
# DEV-710: prose_seam asks only whether a backticked span EXISTS, never whether
# it does anything. Under repeated rejection the cheapest way to clear a
# syntactic rule is a syntactically valid nullity, and on run 41 the architect
# found it — replacing two CORRECT seams with `act: _ = "testName" |
# assert: true`. The check made the design worse.
KIND_VACUOUS_SEAM = "vacuous_seam"
# DEV-525: a collection of tuples on a type declaring Equatable. Unlike the
# rules above this needs no seam — it is wrong in the declaration itself.
KIND_TUPLE_CONFORMANCE = "tuple_conformance"
# DEV-661: a Python seam that calls the code under test without ever importing
# it leaves the implementer to guess the import root — run 24 guessed `src.`.
KIND_SEAM_NO_IMPORT = "seam_no_import"
# DEV-722: a design that adds stored state to an existing Swift VALUE type
# without saying whether it stays one. DEV-511's preamble already states the
# rules and they are correct — they are jointly unsatisfiable until someone
# decides what the type is. Mark the members `mutating` and every `let` call
# site breaks; leave them and the assignment breaks. Run 2 spent three
# implementers and 6 -> 15 -> 25 diagnostics discovering that.
KIND_UNDECLARED_MUTABILITY = "undeclared_mutability"
# DEV-1118: asked for the seams section again, the architect answered that its
# API cannot reach a criterion. Only a changed design answers that.
KIND_API_GAP = "api_gap"

# Findings about how the Criterion Seams section is written and not about the
# design it describes. In December these forced 49 whole new designs, and 8 of
# the 31 that can be followed came back clean; the section alone is asked for
# again instead (DEV-1118).
FORM_KINDS = frozenset({
    KIND_NO_SECTION, KIND_COUNT_MISMATCH, KIND_INCOMPLETE_SEAM, KIND_PROSE_SEAM,
    KIND_ELIDED_STEP, KIND_VACUOUS_SEAM, KIND_SEAM_NO_IMPORT})

FILE_STRUCTURE_HEADING = "File Structure"

SEAMS_HEADING = "Criterion Seams"
CHECKLIST_HEADING = "Acceptance Criteria Checklist"
DATA_MODELS_HEADING = "Data Models"

_LABELS = ("setup", "act", "assert")
_IMPORT_RE = re.compile(r"\b(?:from\s+[\w.]+\s+import\s+\w|import\s+[\w.]+)")
_SRC_IMPORT_RE = re.compile(r"\b(?:from|import)\s+src\.")
_SRC_PATH_RE = re.compile(r"(?<![\w/])src/\w")
_BARE_CALL_RE = re.compile(r"(?<![\w.])([A-Za-z_]\w*)\s*\(")
_PY_BUILTINS = frozenset("len isinstance list dict set str int float bool tuple range sorted any all print repr type getattr hasattr open enumerate zip map filter min max sum abs round".split())


@dataclass(frozen=True)
class Finding:
    """One stranded criterion. `detail` is written to be pasted to the architect."""
    kind: str
    criterion: str
    detail: str


@dataclass(frozen=True)
class Seam:
    criterion: str
    setup: str
    act: str
    assert_: str

    def missing(self) -> list[str]:
        return [name for name, val in
                (("setup", self.setup), ("act", self.act),
                 ("assert", self.assert_)) if not val.strip()]


# ── parsing ──────────────────────────────────────────────────────────────────

def _section(design_md: str, heading: str) -> str:
    """Body of a `## heading` section, to the next heading of the same or
    higher level. Returns "" when absent — every caller treats that as
    'cannot check', not 'defect'."""
    pattern = re.compile(
        r"^(#{1,6})\s*" + re.escape(heading) + r"\s*$", re.MULTILINE | re.IGNORECASE)
    m = pattern.search(design_md)
    if not m:
        return ""
    level = len(m.group(1))
    rest = design_md[m.end():]
    nxt = re.search(r"^#{1," + str(level) + r"}\s+\S", rest, re.MULTILINE)
    return rest[:nxt.start()] if nxt else rest


def _bullets(body: str) -> list[str]:
    """Top-level list entries, each joined with its indented continuations.

    Accepts `- `/`* ` bullets AND ordered markers (`1. ` / `1) `) — run 13's
    architect numbered its seams and the section parsed as empty, which both
    burned revision rounds on `no_seams_section` and silently skipped every
    per-seam rule (DEV-564). The architect may emit a seam as one line or as
    an entry with a nested list; both collapse to the same string here so the
    label scan below does not care which it got.
    """
    out: list[str] = []
    for raw in body.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        # Indent decides parent vs child. An indented `- ` is a NESTED bullet
        # and belongs to the entry above it, not beside it — otherwise a seam
        # written as a bullet with three sub-bullets parses as four seams and
        # the count check fires on a design that did nothing wrong.
        if indent <= 1 and re.match(r"^(?:[-*]|\d{1,3}[.)])\s+", line.lstrip()):
            out.append(line.strip())
        elif out:
            out[-1] += " " + line.strip().lstrip("-*").strip()
    return out


# Leading list marker of either family, for stripping off a parsed entry.
_LIST_MARKER_RE = re.compile(r"^(?:[-*]|\d{1,3}[.)])\s*")


def parse_checklist(design_md: str) -> list[str]:
    """Checklist items, checkbox markers and emphasis stripped."""
    items = []
    for b in _bullets(_section(design_md, CHECKLIST_HEADING)):
        text = _LIST_MARKER_RE.sub("", b)
        text = re.sub(r"^\[[ xX]?\]\s*", "", text)
        if text.strip():
            items.append(text.strip())
    return items


# A seam entry written without its list marker, `C1 | setup: ...` at the start
# of a line: the section used to read as empty (DEV-1118).
_UNMARKED_SEAM_RE = re.compile(
    r"^(?!\d{1,3}[.)]\s)(?=[*_`]{0,3}[A-Za-z]{0,3}\d+[a-z]?\b[^\n]*?"
    r"(?:\bsetup\s*[:=]|suite[-_ ]level))", re.MULTILINE | re.IGNORECASE)


def parse_seams(design_md: str) -> list[Seam]:
    """Seam entries, matched to criteria BY POSITION.

    Position, not text similarity, is deliberate: fuzzy matching a seam to a
    criterion invents disagreements, and a disagreement here costs a revision
    (DEV-440). A count mismatch is reported once and plainly instead.
    """
    body = _UNMARKED_SEAM_RE.sub("- ", _section(design_md, SEAMS_HEADING))
    if not body.strip():
        return []
    seams: list[Seam] = []
    for entry in _bullets(body):
        entry = _LIST_MARKER_RE.sub("", entry)
        # Split on the labels wherever they appear, in any order.
        parts = re.split(r"(?i)\b(" + "|".join(_LABELS) + r")\s*[:=]", entry)
        head = parts[0].strip(" |—-\t")
        found = {}
        for i in range(1, len(parts) - 1, 2):
            found[parts[i].lower()] = parts[i + 1].strip(" |—-\t")
        if not found:
            # DEV-715: a suite-level entry has no setup/act/assert BY DESIGN —
            # that is what the marker instructs. Dropping it here made it
            # invisible to the count, so a design that used the hatch exactly
            # as told still read as "6 criteria but 3 seams". Keep it, with
            # empty steps, and let is_suite_level skip the per-seam rules.
            if is_suite_level_text(entry):
                seams.append(Seam(criterion=_clean_criterion(head),
                                  setup="", act="", assert_=""))
            continue
        seams.append(Seam(criterion=_clean_criterion(head),
                          setup=found.get("setup", ""),
                          act=found.get("act", ""),
                          assert_=found.get("assert", "")))
    return seams


# A served file declaring a Swift value type at top level. Column 0 only
# (DEV-822): run 61's `HallucinationEngine.swift` is a `final class` whose only
# enums, `ModelState` and `AvailableModel`, are nested inside it. Matching any
# indentation read them as the file's value types and demanded a struct-or-class
# decision about a class — the design's new state went on the class, and said so.
_VALUE_TYPE_DECL_RE = re.compile(
    r"^(?:public |internal |fileprivate |private |final )*"
    r"(struct|enum)\s+(\w+)", re.MULTILINE)

# A top-level reference type: a class or actor at column 0, after any attributes
# and modifiers. Its presence means a file's lone struct is not the only place the
# design's new state can go (DEV-1083).
_REFERENCE_TYPE_DECL_RE = re.compile(
    r"^(?:@\w+(?:\([^)\n]*\))?\s+)*"
    r"(?:public |internal |fileprivate |private |open |final |nonisolated )*"
    r"(?:class|actor)\s+\w+", re.MULTILINE)

# Saying what a type IS. Matched near the TYPE NAME, never document-wide: run
# 2's design says "Lightweight value type" about an unrelated helper, and a
# document-wide match let that suppress the check entirely.
_CONTRACT_WORDS_RE = re.compile(
    r"\bmutating\b|\bvalue type\b|\breference type\b|\bfinal class\b"
    r"|\bbecomes a class\b|\bremains a struct\b|\bstays a struct\b"
    r"|\bnonmutating\b|\bconvert(?:ed|s)? to a class\b",
    re.IGNORECASE)

# Adding state, as opposed to merely listing a file.
_ADDS_STATE_RE = re.compile(
    r"\bADD\b|\badds?\b|\bstore[ds]?\b|\bcursor\b|\bcounter\b"
    r"|\bstate\b|\btrack(?:ing)?\b", re.IGNORECASE)


# SwiftUI App/View/Scene structs mutate through property wrappers (@State,
# @Binding, @StateObject) and need no `mutating` contract — adding
# `@State private var task` to one is ordinary SwiftUI, not the DEV-722
# defect. Flagging them would push the architect toward declaring a
# contract that is wrong for the framework, which is the DEV-710 mistake:
# a badly aimed check makes the design worse.
_SWIFTUI_CONFORMANCE_RE = re.compile(
    r"\b(struct|enum)\s+(\w+)\s*:[^{\n]*\b(App|View|Scene|"
    r"ViewModifier|PreviewProvider)\b")


def served_value_types(served: dict) -> dict:
    """{path: [type names]} for served Swift files declaring a struct or enum.

    SwiftUI view types are excluded: their state lives in property wrappers,
    so they have no mutability contract to declare.

    Opt-in, per served file (DEV-831): Swift declares it. The contract this
    check asks for — `mutating`, value or reference — is Swift's. Run 66
    served LLab's C++ `LSystem.h`, whose only column-0 `struct|enum` is
    `enum NodeType`; the design added a member to `class LSystem`, and the
    single-type rule charged it to the enum.
    """
    out: dict = {}
    for path, source in (served or {}).items():
        if not languages.path_opts_in(str(path), RULE_VALUE_MUTABILITY):
            continue
        src = source or ""
        swiftui = {m.group(2) for m in _SWIFTUI_CONFORMANCE_RE.finditer(src)}
        names = [n for _kind, n in _VALUE_TYPE_DECL_RE.findall(src)
                 if n not in swiftui]
        if names:
            out[path] = names
    return out


def _states_contract_for(design_md: str, type_name: str) -> bool:
    """True when the design says what THIS type is, not merely what some type is.

    Scoped to the LINE (and the sentence within it) that names the type.
    Document-wide matching made the first version silently never fire — run
    2's design says "Lightweight value type" about an unrelated helper. A
    character window is no better: in a compact design one type's contract
    sits a few dozen characters from another type's name. Designs state a
    contract where they name the type — a bullet, a table row, a sentence —
    so that is the unit to read.
    """
    name_re = re.compile(r"\b" + re.escape(type_name) + r"\b")
    for line in design_md.splitlines():
        if not name_re.search(line):
            continue
        if not _CONTRACT_WORDS_RE.search(line):
            continue
        # Same line is usually enough, but a line can carry two clauses about
        # two types. Require them in the same sentence.
        for sentence in re.split(r"(?<=[.;])\s+", line):
            if name_re.search(sentence) and _CONTRACT_WORDS_RE.search(sentence):
                return True
    return False


def _types_gaining_state(names: list, line: str, declared: set,
                         has_reference_type: bool = False) -> list:
    """Which of a file's value types the design adds state to (DEV-828).

    A type the File Structure line names (a file named after its type names it
    through the filename), or one Data Models declares. A file whose only type is
    a single value type needs neither: there is nowhere else for the state to go.
    A file that also declares a class or actor has somewhere else, so its lone
    struct must be named like any other (DEV-1083). A file with several that the
    design names none of cannot be attributed, and a finding would be a guess
    about the wrong type, so it yields nothing (DEV-630: cannot tell, stay
    silent)."""
    if len(names) == 1 and not has_reference_type:
        return list(names)
    return [n for n in names
            if n in declared or re.search(r"\b" + re.escape(n) + r"\b", line)]


def check_declared_mutability(design_md: str, served: dict) -> list:
    """DEV-722: a design modifying a served value type must say what it is.

    DEV-511's value-semantics rules are correct and already in the prompt. They
    are JOINTLY UNSATISFIABLE until someone decides what the type is: mark the
    members `mutating` and every `let` call site breaks, leave them and the
    assignment breaks. Run 2 spent three implementers and 6 -> 15 -> 25
    diagnostics discovering that, because its design never said.

    Fires only when every one of these holds, so it cannot nag a design that
    is not making this mistake:

      * the File Structure names a file the context actually served;
      * that file declares a `struct` or `enum` at top level;
      * the entry describes ADDING state, not merely listing a reference;
      * the type is the one gaining it — named for that file, declared in
        Data Models, or the file's only value type (DEV-828);
      * and the design states no contract NEAR that type's name.
    """
    if not served:
        return []                      # cannot tell; DEV-630 says stay silent
    fs = _section(design_md, FILE_STRUCTURE_HEADING)
    if not fs.strip():
        return []
    value_types = served_value_types(served)
    # DEV-828: the state goes on a TYPE, not a file. Run 64 added `hud` to
    # `FrameSnapshot`, stated its contract, and was still sent back twice for
    # `GridPosition` and `CellKind`, which share the file and which the design
    # never touched. Only a type the design names for that file counts.
    declared = declared_types(design_md) | _heading_types(design_md)
    findings = []
    seen: set = set()
    for line in fs.splitlines():
        if not _ADDS_STATE_RE.search(line):
            continue
        for path, names in value_types.items():
            # File Structure is often a tree with bare filenames, so match the
            # basename too — requiring the full path is why this missed.
            base = path.rsplit("/", 1)[-1]
            if path not in line and base not in line:
                continue
            touched = _types_gaining_state(
                names, line, declared,
                has_reference_type=bool(
                    _REFERENCE_TYPE_DECL_RE.search(served.get(path) or "")))
            undeclared = [n for n in touched
                          if not _states_contract_for(design_md, n)]
            if not undeclared or path in seen:
                continue
            seen.add(path)
            findings.append(Finding(
                kind=KIND_UNDECLARED_MUTABILITY,
                criterion="",
                detail=(
                    f"`{base}` declares the value type "
                    + ", ".join("`" + n + "`" for n in undeclared[:3])
                    + ", and this design adds stored state to it without "
                    "saying what the type IS. Decide it here: either it "
                    "REMAINS a struct — then name which members become "
                    "`mutating` and which call sites must bind `var`, "
                    "INCLUDING in the tests — or it becomes a `final class`. "
                    "Leaving it unstated is not neutral: the value-semantics "
                    "rules are jointly unsatisfiable without it, so each "
                    "implementer invents a different contract and none of "
                    "them agree (DEV-722)."),
            ))
            break
    return findings


def rule_applies(design_md: str, rule: str) -> bool:
    """True when every language the design's File Structure allocates files
    in opts into *rule* (``languages.RULE_*``). A rule built on one
    language's conventions then never judges another language's files."""
    return languages.rule_applies(
        _section(design_md, FILE_STRUCTURE_HEADING), rule)


# DEV-710: not every criterion HAS a call. "at least 6 new tests exist and the
# pre-existing ones still pass" is a property of the file and the suite result,
# not a test. With nowhere for those to go, the seam rules fail on them forever
# and teach the architect to fake a seam instead — which is exactly what run 41
# did. A criterion may declare itself suite-level and be skipped by the rules
# that need a reachable API. The marker stays visible in the design, so a human
# can see what was claimed rather than it being silently exempt.
_SUITE_LEVEL_RE = re.compile(
    r"\b(?:suite[-_ ]level|meta[-_ ]criterion|no[-_ ]seam)\b", re.IGNORECASE)


def is_suite_level_text(text: str) -> bool:
    """True when a criterion's own wording declares it suite-level.

    Needed on the CHECKLIST as well as on seams: a suite-level criterion has
    no seam by design, so the count check has to recognise it from the
    checklist text alone or it punishes the very behaviour the marker exists
    to produce (DEV-715).
    """
    return bool(_SUITE_LEVEL_RE.search(text or ""))


def is_suite_level(seam: "Seam") -> bool:
    """True when the criterion declares itself a property of the suite."""
    return (is_suite_level_text(seam.criterion)
            or is_suite_level_text(seam.setup))


def _clean_criterion(text: str) -> str:
    text = re.sub(r"^\[[ xX]?\]\s*", "", text)
    return text.strip(" *_`").strip()


def _code_spans(text: str) -> list[str]:
    """Backticked spans — the only part of a seam treated as code."""
    return re.findall(r"`([^`]+)`", text)


# A span that stands in for a call rather than naming one: a bare ellipsis, or
# an assignment whose right-hand side is elided (`let snapshot = ...`). Run 7's
# criterion 15 was the latter — it carries a span, so requiring a span alone
# does not reach it. `world.step(...)` is unaffected: no `=`, not bare.
_PLACEHOLDER_SPAN_RE = re.compile(r"^(?:\.{3}|…)$|=\s*(?:\.{3}|…)\s*$")


def _is_placeholder_span(span: str) -> bool:
    return bool(_PLACEHOLDER_SPAN_RE.search(span.strip()))


# A span that is syntactically valid and does nothing. Every one of these was
# observed in an accepted design (DEV-710): an unconditional truth, the unit
# value, a metatype discarded into `_`, and a bare string literal naming the
# test instead of calling it. Anchored whole-span, so `XCTAssertTrue(g.isOver)`
# and `g.state.score == 900` are untouched — only a step that is ENTIRELY one
# of these forms is vacuous.
_VACUOUS_SPAN_RE = re.compile(
    r"""^(?:
          true | false | True | False | nil | None      # an unconditional truth
        | \(\s*\)                                       # ()
        | pass                                          # python's no-op
        | assert\s+True                                 # the same, spelled out
        | _\s*=\s*\(\s*\)                               # _ = ()
        | _\s*=\s*[\w.]+\.(?:self|class)                # _ = GameTests.self
        | _\s*=\s*"[^"]*"                               # _ = "testName"
        | _\s*=\s*'[^']*'
        | "[^"]*"                                       # a bare string literal
        | '[^']*'
      )$""",
    re.VERBOSE)


def _is_vacuous_span(span: str) -> bool:
    return bool(_VACUOUS_SPAN_RE.match(span.strip()))


# ── the design's own vocabulary ──────────────────────────────────────────────

# A Data Models bullet declares a type only when the name is code-quoted:
# ``- `Position`: {col, row}``. The bare form is how architects write labels —
# ``- Input: CGPoint``, ``- Internal: World stays internal``, ``- Top-K Indices``
# — and reading those as types charges the design for files it never needs
# (DEV-872). Every bullet-form type in the spec archive is backticked.
_TYPE_BULLET_RE = re.compile(r"^[-*]\s*`([A-Z]\w*)`\s*[:—-]")


def declared_types(design_md: str) -> set[str]:
    """Type names the design declares in Data Models.

    Two spellings, because architects use both and reading only one produces
    false findings: a bullet list (``- `Position`: {col, row}``) and a fenced
    code block (``struct Position { ... }``). Run 7's design used the code
    block exclusively, and reading bullets alone reported four types as
    undeclared that were declared perfectly well — precisely the false
    rejection DEV-440 warns about.
    """
    body = _section(design_md, DATA_MODELS_HEADING)
    types = set()
    for b in _bullets(body):
        m = _TYPE_BULLET_RE.match(b)
        if m:
            types.add(m.group(1))
    for m in re.finditer(
            r"\b(?:struct|class|enum|protocol|actor|typealias|interface)\s+"
            r"([A-Z]\w*)", body):
        types.add(m.group(1))
    return types


def top_level_types(design_md: str) -> set[str]:
    """Declared types that need a file of their own.

    A NESTED declaration lives in its enclosing type's file and must never be
    reported as unallocated. Run 7's design v4 nested `MushroomEntry` inside
    `WorldSnapshot` — correctly, and at my own suggestion — and a rule that
    ignored nesting flagged it immediately. That is the DEV-440 false rejection
    arriving on the first live design it ever saw.

    Indentation is the signal: a declaration indented inside a fenced block is
    inside something else.
    """
    body = _section(design_md, DATA_MODELS_HEADING)
    decl = re.compile(
        r"^(\s*)(?:struct|class|enum|protocol|actor|typealias|interface)\s+"
        r"([A-Z]\w*)")
    top = set()
    for line in body.splitlines():
        m = decl.match(line)
        if m and not m.group(1):
            top.add(m.group(2))
    for b in _bullets(body):
        m = _TYPE_BULLET_RE.match(b)
        if m:
            top.add(m.group(1))
    return top


def top_level_type_counts(design_md: str) -> dict[str, int]:
    """How many times Data Models declares each top-level type — DEV-554.

    `top_level_types` returns a set, so a type declared three times is
    indistinguishable from one declared once. Run 11's design 4 declared
    `HitResult` three times in a row with the architect's own working notes
    between the versions ("Actually simpler… No, criterion says… Let's just
    track damage"), and its Criterion Seams then referenced cases from two of
    the three mutually exclusive definitions.

    Only fenced declarations are counted. The bullet spelling is prose and an
    architect legitimately mentions a type in several bullets; counting those
    would fire on ordinary writing.
    """
    body = _section(design_md, DATA_MODELS_HEADING)
    decl = re.compile(
        r"^(\s*)(?:struct|class|enum|protocol|actor|typealias|interface)\s+"
        r"([A-Z]\w*)")
    counts: dict[str, int] = {}
    for line in body.splitlines():
        m = decl.match(line)
        if m and not m.group(1):
            counts[m.group(2)] = counts.get(m.group(2), 0) + 1
    return counts


def declared_members(design_md: str) -> dict[str, str]:
    """member name → the declared type text on its right-hand side.

    Built from every `name: Type` pair in Data Models, which is how this
    codebase's designs consistently spell members. Used only to answer "what
    type does `.cells` hold" for the Equatable rule.
    """
    members: dict[str, str] = {}
    body = _section(design_md, DATA_MODELS_HEADING)
    for name, typ in re.findall(r"\b([a-z]\w*)\s*:\s*([^,;)}`\n]+)", body):
        # DEV-1113: `var x: Float = IntensityCurve.defaultSlider` declares a
        # Float; the initialiser after `=` is not part of the type.
        members.setdefault(name, typ.split("=", 1)[0].strip())
    return members


def _declares_equatable(design_md: str, type_name: str) -> bool:
    """True when any line names both the type and Equatable/Hashable.

    Hashable counts: it refines Equatable, so a design asking for Hashable has
    supplied `==` too. Deliberately loose — this gates whether we STAY SILENT,
    so loose means fewer false rejections.
    """
    for line in design_md.splitlines():
        if re.search(r"\b" + re.escape(type_name) + r"\b", line) and \
                re.search(r"\b(Equatable|Hashable)\b", line):
            return True
    return False


# DEV-525: a collection whose element is a tuple. Swift tuples conform to no
# protocol, so such a property can never be Equatable and the enclosing type
# can never synthesise `==`. `->` excluded so an array of closures — a
# different (and rarer) problem — does not land in this message.
_TUPLE_COLLECTION_RE = re.compile(r"\[[^\]]*\([^)]*,[^)]*\)[^\]]*\]")


def _tuple_collection_members(design_md: str) -> list[tuple[str, str, str]]:
    """(enclosing type, member, declared type) for the one shape always wrong.

    Scoped to members of a type that declares Equatable/Hashable, because that
    is where the conformance cannot be synthesised and therefore where the
    design is definitely broken. A tuple collection on a type nobody compares
    is legal Swift and must stay silent (DEV-440).

    Indentation gives the nesting: run 7 v4 nested `MushroomEntry` inside
    `WorldSnapshot`, and both declared Equatable, so the enclosing declaration
    is whichever one is still open at the member's indent.
    """
    body = _section(design_md, DATA_MODELS_HEADING)
    decl_re = re.compile(
        r"^(\s*)(?:struct|class|enum|actor)\s+([A-Z]\w*)([^{]*)")
    member_re = re.compile(r"^(\s*)(?:let|var)\s+([a-z]\w*)\s*:\s*(.+?)\s*$")

    out: list[tuple[str, str, str]] = []
    stack: list[tuple[int, str, bool]] = []  # (indent, name, declares_eq)
    for line in body.splitlines():
        if m := decl_re.match(line):
            indent = len(m.group(1))
            while stack and stack[-1][0] >= indent:
                stack.pop()
            stack.append((indent, m.group(2),
                          bool(re.search(r"\b(Equatable|Hashable)\b", m.group(3)))))
            continue
        if m := member_re.match(line):
            indent = len(m.group(1))
            while stack and stack[-1][0] >= indent:
                stack.pop()
            if not stack or not stack[-1][2]:
                continue  # no enclosing type, or it claims no conformance
            typ = m.group(3).rstrip(",")
            hit = _TUPLE_COLLECTION_RE.search(typ)
            if hit and "->" not in hit.group(0):
                out.append((stack[-1][1], m.group(2), typ))
    return out


def _readonly_members(design_md: str) -> set[str]:
    """Members the design declares as not directly writable."""
    out = set()
    body = _section(design_md, DATA_MODELS_HEADING)
    for b in _bullets(body):
        m = re.search(r"`?\b([a-z]\w*)\b`?\s*:", b)
        if m and re.search(r"private\(set\)|read-only|readonly|\blet\b", b):
            out.add(m.group(1))
    return out


# ── the rules ────────────────────────────────────────────────────────────────

def _check_symbols(seam: Seam, types: set[str], design_md: str) -> list[Finding]:
    """A seam naming `Type.member` the design never declares (run 4).

    Run 4's player-zone criterion lived in prose with no symbol, so the test
    invented `Field.bottomPlayerZoneStart` and did not compile. Only dotted
    references whose BASE is a design-declared type are considered: a bare
    `world.chains` says nothing, because `world` is a local the design need
    not name.
    """
    findings = []
    for segment in (seam.setup, seam.act, seam.assert_):
        for span in _code_spans(segment):
            for base, member in re.findall(r"\b([A-Z]\w*)\.(\w+)", span):
                if base not in types:
                    continue
                # Does the member appear anywhere else in the document?
                elsewhere = re.findall(r"\b" + re.escape(member) + r"\b", design_md)
                if len(elsewhere) <= 1:
                    findings.append(Finding(
                        kind=KIND_UNRESOLVED_SYMBOL,
                        criterion=seam.criterion,
                        detail=(
                            f"the seam names `{base}.{member}`, but `{member}` is "
                            f"declared nowhere in this design. Either declare it on "
                            f"`{base}` or change the seam to a symbol that exists — "
                            f"a test cannot assert against a value that is only "
                            f"described in prose."),
                    ))
    return findings


_STRING_LITERAL_RE = re.compile(r'"(?:[^"\\\n]|\\.)*"')


_STATIC_MEMBER_RE = re.compile(r"\b(?:static|class)\s+(?:func|let|var)\s+(\w+)")
_CASE_LIST_RE = re.compile(r"\bcase\s+([^;\n}]+)")
_PAREN_RE = re.compile(r"\([^()]*\)")


def static_members(design_md: str) -> frozenset[str]:
    """Names the design declares `static`/`class` (func, let or var) and never
    as an enum `case` (DEV-1113).

    `Type.name` with such a name reads a static member or calls a static
    function, so the compared value is that member's result, not a `Type`.
    A name that is also a case stays out: `HitOutcome.miss == x` compares a
    HitOutcome."""
    cases = {name.strip().split("=")[0].strip()
             for listed in _CASE_LIST_RE.findall(design_md)
             for name in _PAREN_RE.sub("", listed).split(",")}
    return frozenset(n for n in _STATIC_MEMBER_RE.findall(design_md)
                     if n not in cases)


def _compared_types(assert_text: str, types: set[str],
                    members: dict[str, str],
                    statics: frozenset[str] = frozenset()) -> set[str]:
    """Types an assert compares for equality.

    Three narrow resolutions, each from a real failure:
      * the type is named outright in the compared span — except where every
        mention reads a static member, `IntensityCurve.strength(…) == 0`
        (DEV-1113, spec_22667c13: a caseless namespace enum);
      * the span reads a member whose declared type mentions it — run 6's
        `w1.field.cells == w2.field.cells`, where `cells` is
        `[Position: Mushroom]` and `Dictionary` is Equatable only if its Value
        is (nothing in that expression says "Mushroom");
      * the span compares against a leading-dot enum literal `== .empty`, so
        the type is whichever declared type lists that case — run 4's
        `HitOutcome`.
    """
    spans = [s for s in _code_spans(assert_text) if re.search(r"[=!]=", s)]
    if not spans:
        # Unbackticked assert: fall back to the raw text, still requiring `==`.
        spans = [assert_text] if re.search(r"[=!]=", assert_text) else []
    hits: set[str] = set()
    for span in spans:
        # A string literal is a value, not a type reference (DEV-833): run 68's
        # `nsErr.domain == "USDSceneParserError"` compares Strings, and an
        # NS_ERROR_ENUM's domain string conventionally IS the type's name.
        span = _STRING_LITERAL_RE.sub('""', span)
        for t in types:
            for m in re.finditer(r"\b" + re.escape(t) + r"\b(?:\s*\.\s*(\w+))?",
                                 span):
                if m.group(1) and m.group(1) in statics:
                    continue
                hits.add(t)
                break
        # Only the LAST member of a dotted path is the compared value.
        # `w1.field.cells == w2.field.cells` compares `cells`, not `field` —
        # resolving every step flags `MushroomField`, which is merely traversed.
        for path in re.findall(r"\b\w+(?:\.\w+)+", span):
            member = path.rsplit(".", 1)[-1]
            declared = members.get(member)
            if not declared:
                continue
            for t in types:
                if re.search(r"\b" + re.escape(t) + r"\b", declared):
                    hits.add(t)
    return hits


def _enum_literal_types(assert_text: str, types: set[str],
                        design_md: str) -> set[str]:
    """Declared types that list a `.case` the assert compares against."""
    hits: set[str] = set()
    for span in _code_spans(assert_text) or [assert_text]:
        if not re.search(r"[=!]=", span):
            continue
        for case in re.findall(r"[=!]=\s*\.(\w+)", span):
            for b in _bullets(_section(design_md, DATA_MODELS_HEADING)):
                m = _TYPE_BULLET_RE.match(b)
                if m and m.group(1) in types and \
                        re.search(r"\." + re.escape(case) + r"\b", b):
                    hits.add(m.group(1))
    return hits


def _check_equatable(seam: Seam, types: set[str], members: dict[str, str],
                     design_md: str) -> list[Finding]:
    """A criterion comparing a design-declared type that is not Equatable.

    Run 4 (`HitOutcome`) and run 6 (`Mushroom`) both died here, one word short
    each time.

    Opt-in (DEV-687): Swift declares it. Python has no conformance to
    declare: `==` works on any object, and a `@dataclass` generates `__eq__`
    for free. Run 37 and run 38 both drew this finding on a design comparing
    dataclass instances, and an architect cannot satisfy it — run 37's
    revision added `@dataclass(frozen=True, eq=True)` and an Implementation
    Note explaining that "the previous design failed because OverlayRef was
    not declared Equatable", which is not a defect the design had.
    """
    if not rule_applies(design_md, RULE_EQUATABLE):
        return []
    if not re.search(r"[=!]=", seam.assert_):
        return []
    candidates = (_compared_types(seam.assert_, types, members,
                                  static_members(design_md))
                  | _enum_literal_types(seam.assert_, types, design_md))
    findings = []
    for t in sorted(candidates):
        if _declares_equatable(design_md, t):
            continue
        findings.append(Finding(
            kind=KIND_MISSING_EQUATABLE,
            criterion=seam.criterion,
            detail=(
                f"the assert compares values of type `{t}`, but this design "
                f"never declares `{t}` Equatable, so the comparison does not "
                f"compile. Declare the conformance on the type. Note this "
                f"applies through the standard library too: a collection of "
                f"`{t}` is only Equatable if `{t}` is."),
        ))
    return findings


def _check_untyped_comparison(seam: Seam, members: dict[str, str]) -> list[Finding]:
    """An assert comparing two whole aggregates whose type the design never states.

    This is run 6's REAL design, and it is why the Equatable rule alone was not
    enough. That design compares `w1.field.cells == w2.field.cells` but declares
    `cells` nowhere in Data Models — so nothing can resolve what is being
    compared, and nobody, human or machine, can tell whether the comparison
    compiles. It did not: `cells` is `[Position: Mushroom]` and `Mushroom` was
    not Equatable.

    Narrow on purpose. It fires only when BOTH sides are dotted paths ending in
    the SAME member, which is the shape of "these two aggregates are identical".
    `w.chains.count == 2` compares against a literal and is left alone.
    """
    m = re.search(r"([\w.]+)\s*[=!]=\s*([\w.]+)", seam.assert_)
    if not m:
        return []
    left, right = m.group(1), m.group(2)
    if "." not in left or "." not in right:
        return []
    member = left.rsplit(".", 1)[-1]
    if member != right.rsplit(".", 1)[-1] or member in members:
        return []
    return [Finding(
        kind=KIND_UNTYPED_COMPARISON,
        criterion=seam.criterion,
        detail=(
            f"the assert compares `{left}` with `{right}` in full, but this "
            f"design never declares the type of `{member}`. State it in Data "
            f"Models, and declare the conformance that comparison needs — if "
            f"`{member}` is a collection, its ELEMENT type is what must be "
            f"Equatable."),
    )]


def _check_readonly(seam: Seam, readonly: set[str]) -> list[Finding]:
    """A setup writing state the design declares read-only (run 4's `chains`).

    Run 4's criterion "chains descending past the bottom row are purged" had no
    way to place a chain near the bottom row: `chains` was `public private(set)`
    with `init(seed:)` as its only constructor.
    """
    findings = []
    for member in sorted(readonly):
        for span in _code_spans(seam.setup) or [seam.setup]:
            if re.search(r"\.\s*" + re.escape(member) +
                         r"\s*(=[^=]|\.append|\.insert|\+=)", span):
                findings.append(Finding(
                    kind=KIND_READONLY_SETUP,
                    criterion=seam.criterion,
                    detail=(
                        f"the setup writes `{member}`, which this design declares "
                        f"read-only. A criterion whose starting state cannot be "
                        f"constructed is stranded — give `{member}` a test-visible "
                        f"initialiser or an entry point that places the state."),
                ))
                break
    return findings


# DEV-809: "setup: (none — static palette lookup)". A static function or a
# helper that builds its own state needs no fixture, and prose_seam burned both
# revision rounds on run 57 and two more on run 60 demanding a call for it.
_NO_FIXTURE_RE = re.compile(r"^\(?\s*none\b", re.IGNORECASE)


# DEV-822: "setup: (continues from C5a state)". The check is RIGHT to fire —
# run 61's implementer wrote C5b as its own test and lost C5a's state — but the
# generic "names no API" message never said what was wrong, so both revision
# rounds left the continuations in place. Only the message changes.
_CONTINUATION_RE = re.compile(
    r"\b(?:continu\w*|same as|following|as in|reus\w*)\b.*?\b(C\d+[a-z]?)\b",
    re.IGNORECASE)


def _real_spans(step: str) -> bool:
    """At least one backticked span that is neither elided nor vacuous."""
    return any(not _is_placeholder_span(s) and not _is_vacuous_span(s)
               for s in _code_spans(step))


def _declares_no_fixture(seam: Seam) -> bool:
    """An explicitly empty setup, accepted only when act AND assert are real
    calls — so "none" cannot stand in for a criterion with no reachable API,
    which is the DEV-710 direction this hatch must not open."""
    return (bool(_NO_FIXTURE_RE.match(seam.setup.strip()))
            and _real_spans(seam.act) and _real_spans(seam.assert_))


def _check_names_a_call(seam: Seam) -> list[Finding]:
    """DEV-523: every seam step must name a call, not describe one.

    Run 7 emitted 16 seams for 16 criteria and produced zero findings, while
    four of those criteria had no reachable setup at all. The reason is
    structural rather than a missing rule: `_check_symbols` resolves
    `Type.member` inside backticked spans, `_check_readonly` looks for an
    assignment, `_check_equatable` needs a `==`. A step written as English
    prose — "place single-segment chain at rightmost column" — offers none of
    those, so every rule fails open and the seam is recorded as complete.

    So this is not one more rule alongside the others. It is the precondition
    that makes them reachable at all.

    Deliberately narrow, because a false finding here costs an architect
    revision out of a budget shared with human rejections and DEV-468's
    routing (DEV-440). "This step contains no backticked span" is not a
    judgement call, which is what makes it safe to enforce.
    """
    prose: list[str] = []
    elided: list[str] = []
    vacuous: list[str] = []
    for label, step in (("setup", seam.setup), ("act", seam.act),
                        ("assert", seam.assert_)):
        if not step.strip():
            continue  # empty steps are Seam.missing()'s business, not ours
        spans = _code_spans(step)
        if not spans:
            if label == "setup" and _declares_no_fixture(seam):
                continue
            prose.append(label)
        elif all(_is_placeholder_span(s) for s in spans):
            elided.append(label)
        elif all(_is_vacuous_span(s) for s in spans):
            # DEV-710. A setup of `_ = ()` is a legitimate way to say "no state
            # is needed", so only act and assert are judged — the two steps
            # that have to reach the code for the seam to mean anything.
            if label in ("act", "assert"):
                vacuous.append(label)

    findings: list[Finding] = []
    continued = (_CONTINUATION_RE.search(seam.setup)
                 if "setup" in prose else None)
    if continued:
        label = continued.group(1)
        findings.append(Finding(
            kind=KIND_PROSE_SEAM,
            criterion=seam.criterion,
            detail=(
                f"the setup step continues from {label} instead of naming its "
                f"calls. Implementers write every seam as an independent test, "
                f"so a continuation loses {label}'s state — run 61's C5b test "
                f"dropped it and could not pass. Restate {label}'s setup and act "
                f"calls in full, in backticks, as this seam's setup."),
        ))
        prose = [p for p in prose if p != "setup"]
    if prose:
        findings.append(Finding(
            kind=KIND_PROSE_SEAM,
            criterion=seam.criterion,
            detail=(
                f"the {' and '.join(prose)} step describes what a test would do "
                f"but names no API to do it with. Write each step as the actual "
                f"call in backticks — `world.place(chain, at: Position(col: 29, "
                f"row: 0))` rather than \"place a chain at the rightmost "
                f"column\". If no call exists to write, that is the defect: the "
                f"criterion has no reachable setup and the API needs a seam."),
        ))
    if vacuous:
        findings.append(Finding(
            kind=KIND_VACUOUS_SEAM,
            criterion=seam.criterion,
            detail=(
                f"the {' and '.join(vacuous)} step is syntactically valid and "
                f"does nothing — `true`, `_ = ()`, `_ = X.self` and a bare "
                f"string literal are not an act or an assert. Name the call "
                f"that exercises the criterion and the expression that "
                f"observes it. If this criterion genuinely has no reachable "
                f"API — a property of the suite rather than of the code, like "
                f"\"N new tests exist\" — say so by writing `suite-level` in "
                f"the criterion, and these rules will skip it instead."),
        ))
    if elided:
        findings.append(Finding(
            kind=KIND_ELIDED_STEP,
            criterion=seam.criterion,
            detail=(
                f"the {' and '.join(elided)} step is a placeholder — its only "
                f"code span elides the call with `...`. Name the real "
                f"expression. An elided step is how a criterion with no "
                f"reachable API reads as though it had one."),
        ))
    return findings


def _check_seam_imports(design_md: str, seams: list[Seam]) -> list[Finding]:
    """DEV-661: a Python design's seams must import the code under test —
    and never through `src.`. Swift designs are out of scope (module-level
    visibility, no import in a seam)."""
    if not rule_applies(design_md, RULE_SEAM_IMPORTS):
        return []
    body = _section(design_md, SEAMS_HEADING)
    # Where the tests import from: only a repository with a `src/` directory
    # has it on `sys.path`; elsewhere packages sit at the repository root.
    root = ("the repository's `src/` directory is the package root on `sys.path`"
            if _SRC_PATH_RE.search(design_md) else
            "the repository root is on `sys.path`")
    if _SRC_IMPORT_RE.search(body):
        return [Finding(
            kind=KIND_SEAM_NO_IMPORT, criterion="",
            detail=("the Criterion Seams import through `src.`. There is no `src` "
                    f"package: in the test sandbox {root}. Import the code under test by "
                    "its package name — `from <pkg>.<module> import <name>` — and never "
                    "through `src.`."))]
    if _IMPORT_RE.search(body):
        return []
    for seam in seams:
        for name in _BARE_CALL_RE.findall(seam.act + " " + seam.assert_):
            if name not in _PY_BUILTINS:
                return [Finding(
                    kind=KIND_SEAM_NO_IMPORT, criterion="",
                    detail=("the Criterion Seams call the code under test but never "
                            "import it. Quote the package-name import line as shared "
                            "setup above the seams — `from <pkg>.<module> import "
                            f"<name>`. In the test sandbox {root}; never import "
                            "through `src.`."))]
    return []


_SUB_SEAM_RE = re.compile(r"^(.*\d)[a-z]$")


def _criterion_count(seams: "list[Seam]") -> int:
    """Seams counted per criterion: `C6a` and `C6b` are one. Only lettered
    labels are grouped, so two seams both labelled `C1` still count twice."""
    plain = 0
    grouped: set = set()
    for s in seams:
        m = _SUB_SEAM_RE.match(s.criterion.strip())
        if m:
            grouped.add(m.group(1))
        else:
            plain += 1
    return plain + len(grouped)


# The criterion label an entry starts with — `C7`, `T1`, `C6a` → `C6` — or "".
_CRITERION_LABEL_RE = re.compile(r"^\W*([A-Za-z]{0,3}\d+)[a-z]?\b")


def _criterion_label(text: str) -> str:
    m = _CRITERION_LABEL_RE.match(text)
    return m.group(1).upper() if m else ""


# Every label in a seam's text: `C1 (M1)` is about C1 and M1.
_ANY_LABEL_RE = re.compile(r"(?<![\w.])([A-Za-z]{1,3}\d+)([a-z]?)(?!\w)")
_LEADING_LABEL_RE = re.compile(r"^\W*([A-Za-z]{0,3}\d+)([a-z]?)\b")


def _criteria_without_a_seam(criteria: list[str],
                             seams: "list[Seam]") -> "list[str] | None":
    """Labels of the *criteria* no seam names, or None when labels cannot tell.

    What strands a criterion is having no seam. Having two is a test each, and
    counting them sent back designs that covered everything (DEV-1118). A seam
    `C6a` serves the criterion `C6`, and a seam `C6` serves `C6a`.
    """
    named: set[tuple[str, str]] = set()
    for seam in seams:
        first = _LEADING_LABEL_RE.match(seam.criterion)
        if first is None and not is_suite_level(seam):
            return None
        named.update((n.upper(), letter) for n, letter in
                     ([first.groups()] if first else []) + _ANY_LABEL_RE.findall(seam.criterion))
    without = []
    for text in criteria:
        m = _LEADING_LABEL_RE.match(text)
        if m is None:
            return None
        number, letter = m[1].upper(), m[2]
        served = {(number, letter), (number, "")} if letter else {
            n for n in named if n[0] == number}
        if not served & named:
            without.append(m[1] + letter)
    return list(dict.fromkeys(without))


def _suite_level_count(criteria: list[str], seams: "list[Seam]") -> int:
    """How many criteria are exempt from needing a seam.

    The suite-level marker may sit on the criterion's checklist line or on its
    seam entry — the seam list is where the design instructions ask for it —
    and either one exempts that criterion (DEV-715 honoured only the checklist
    side; DEV-907). Labels identify a criterion marked on both sides so it is
    exempted once; without labels on every marker, the larger side's count is
    the best available estimate.
    """
    on_checklist = [c for c in criteria if is_suite_level_text(c)]
    on_seams = [s.criterion for s in seams if is_suite_level(s)]
    labels = [_criterion_label(t) for t in on_checklist + on_seams]
    if labels and all(labels):
        return len(set(labels))
    return max(len(on_checklist), len(on_seams))


def check_design_testability(design_md: str) -> list[Finding]:
    """Findings for a design whose checklist its own API cannot carry out.

    Empty list means "nothing mechanically detectable", NOT "the design is
    testable" — the design review and the human gate remain the real checks.
    """
    # DEV-525 runs FIRST, whenever the design's languages opt in: this defect
    # is in the type declaration, so it holds whether or not the design has a
    # checklist or a seam section to strand. Every other rule below reasons
    # about criteria; this one reasons about Swift.
    tuple_members = (_tuple_collection_members(design_md)
                     if rule_applies(design_md, RULE_TUPLE_CONFORMANCE) else [])
    tuple_findings = [
        Finding(
            kind=KIND_TUPLE_CONFORMANCE,
            criterion=f"{owner}.{member}",
            detail=(
                f"`{owner}` declares Equatable but `{member}: {typ}` is a "
                f"collection of TUPLES. Swift tuples conform to no protocol, "
                f"so this element can never be Equatable and `{owner}` cannot "
                f"synthesise `==` — this does not compile however it is "
                f"written. Replace the tuple with a named struct that declares "
                f"Equatable, and check every sibling property for the same "
                f"shape before re-emitting."),
        )
        for owner, member, typ in tuple_members
    ]

    criteria = parse_checklist(design_md)
    if not criteria:
        # No checklist to strand. Nothing criterion-shaped can be assessed.
        return tuple_findings

    seams = parse_seams(design_md)
    if not seams:
        return tuple_findings + [Finding(
            kind=KIND_NO_SECTION,
            criterion="",
            detail=(
                f"this design has {len(criteria)} acceptance criteria and no "
                f"`## {SEAMS_HEADING}` section. For each criterion, name the API "
                f"a test would use to set up the state, invoke the behaviour, and "
                f"assert the outcome, in checklist order. A criterion you cannot "
                f"name a seam for is a design defect, not a test problem."),
        )]

    findings: list[Finding] = list(tuple_findings)
    # DEV-715: a criterion marked suite-level has NO seam BY DESIGN — that is
    # what the marker instructs. Counting it here made the check punish the
    # exact behaviour the hatch exists to produce: run 2's architect marked
    # three criteria suite-level, wrote three real seams for the other three,
    # and was rejected for "6 criteria but 3 seams". The prompt half of the
    # hatch shipped without this half.
    seam_bearing = [c for c in criteria if not is_suite_level_text(c)]
    skipped = _suite_level_count(criteria, seams)
    needed = len(criteria) - skipped
    # A suite-level SEAM entry is a marker, not a seam; count only real ones.
    real_seams = [s for s in seams if not is_suite_level(s)]
    # DEV-809: lettered sub-seams (C6a, C6b) are steps of one criterion. Run
    # 60 split two criteria that way and was told "9 need a seam but 13 were
    # emitted" for a design with exactly one seam per criterion.
    seam_count = _criterion_count(real_seams)
    without = _criteria_without_a_seam(seam_bearing, seams)
    if without:
        findings.append(Finding(
            kind=KIND_COUNT_MISMATCH, criterion="",
            detail=(f"{', '.join(without)} {'has' if len(without) == 1 else 'have'} "
                    f"no seam. Add one for each; the others are complete in number.")))
    elif without is None and seam_count != needed and len(seams) != len(criteria):
        detail = (f"{needed} acceptance criteria need a seam but "
                  f"{seam_count} were emitted. Emit exactly one seam per "
                  f"criterion, in checklist order.")
        if skipped:
            detail += (f" ({skipped} criterion/criteria are marked "
                       f"suite-level and correctly have none.)")
        findings.append(Finding(
            kind=KIND_COUNT_MISMATCH, criterion="", detail=detail))

    types = declared_types(design_md)
    members = declared_members(design_md)
    readonly = _readonly_members(design_md)


    for i, seam in enumerate(seams):
        # Prefer the checklist's own wording when the counts line up, so the
        # architect reads back the criterion it wrote.
        labelled = seam
        if len(seams) == len(seam_bearing):
            labelled = Seam(criterion=seam_bearing[i], setup=seam.setup,
                            act=seam.act, assert_=seam.assert_)
        # DEV-710/DEV-715: checked FIRST. A suite-level criterion has no
        # reachable API, so every rule below is meaningless for it — including
        # the missing-steps rule, whose whole point is that a test needs three
        # steps. Running them on it is what taught the architect to fake one.
        if is_suite_level(labelled) or is_suite_level(seam):
            continue
        if missing := labelled.missing():
            findings.append(Finding(
                kind=KIND_INCOMPLETE_SEAM,
                criterion=labelled.criterion,
                detail=(
                    f"the seam names no {' and no '.join(missing)} step. A test "
                    f"needs all three — construct the state, invoke the "
                    f"behaviour, observe the outcome."),
            ))
        findings.extend(_check_names_a_call(labelled))
        findings.extend(_check_symbols(labelled, types, design_md))
        findings.extend(_check_equatable(labelled, types, members, design_md))
        findings.extend(_check_untyped_comparison(labelled, members))
        findings.extend(_check_readonly(labelled, readonly))
    findings.extend(_check_seam_imports(design_md, seams))
    return findings


# ── DEV-509: the type set and the file set must agree ───────────────────────

def allocated_files(design_md: str) -> set[str]:
    """Basenames the File Structure allocates, without extension.

    The manifest is generated from this section at implementer time, and
    manifest mode creates exactly the files enumerated there — so a type with
    no file here can never come into existence, whatever the design says.
    """
    body = _section(design_md, FILE_STRUCTURE_HEADING)
    return {m.group(1)
            for m in re.finditer(r"\b(\w+)\.(?:swift|py|ts|tsx|js|kt|java|go|rs)\b",
                                 body)}


def _type_references(design_md: str) -> set[str]:
    """Capitalised names used AS TYPES in the design's declarations.

    Only positions where something must already be a type: after `:` in a
    property or parameter, and after `->`. Bare prose mentions do not count —
    a design may discuss a concept it does not declare.
    """
    body = _section(design_md, DATA_MODELS_HEADING)
    refs: set[str] = set()
    for m in re.finditer(r"(?::|->)\s*\[?\[?([A-Z]\w*)", body):
        refs.add(m.group(1))
    return refs


# Types the standard library supplies. Only needs to cover what shows up in a
# design's signatures — anything missed here is silent, never a false finding,
# because a name must ALSO have a file allocated before it is ever reported.
_STDLIB = frozenset({
    "Int", "Int8", "Int16", "Int32", "Int64", "UInt", "UInt8", "UInt16",
    "UInt32", "UInt64", "Double", "Float", "Bool", "String", "Character",
    "Array", "Dictionary", "Set", "Optional", "Result", "Data", "Date",
    "UUID", "Void", "Any", "AnyObject", "Self", "Error", "Range",
    "ClosedRange", "Sequence", "Collection", "Equatable", "Hashable",
    "Comparable", "Codable", "Encodable", "Decodable", "List", "Tuple",
    "None", "True", "False",
})


_FILE_LINE_RE = re.compile(r"\b\w+\.(?:swift|py|ts|tsx|js|kt|java|go|rs)\b")


def _types_named_beside_a_file(design_md: str) -> set[str]:
    """Types a File Structure line places in a file it names — DEV-809.

    Run 60 declared `OffsetStubStrategy` as a file-private test helper and
    wrote `ForcingIntensityTests.swift — new: XCTest suite with
    OffsetStubStrategy helpers`, and was told the type had no file. A type
    named on the same line as a file is allocated to that file; a type named
    nowhere in File Structure still is not.
    """
    body = _section(design_md, FILE_STRUCTURE_HEADING)
    housed: set[str] = set()
    for line in body.splitlines():
        if not _FILE_LINE_RE.search(line):
            continue
        verb = bool(_HOUSING_VERB_RE.search(line))
        for name in set(re.findall(r"\b([A-Z]\w*)\b", line)):
            n = re.escape(name)
            if (verb
                    or re.search(rf"\b(?:{_DECL_WORDS})\s+{n}\b", line)
                    or re.search(rf"\b{n}\s+(?:{_DECL_WORDS}|types?|helpers?"
                                 rf"|extensions?)\b", line)
                    or re.search(rf"\b{n}\s*,\s*[A-Z]\w*|\b[A-Z]\w*\s*,\s*"
                                 rf"(?:and\s+)?{n}\b", line)
                    or re.search(rf"\b{n}\+\w+\.\w+\b", line)):
                housed.add(name)
    return housed


# A mention is not an allocation: `World.swift — add removeMushroom(at:
# Position)` uses Position, it does not house it. Only these say a line puts a
# type in its file.
_DECL_WORDS = "struct|class|enum|protocol|actor|typealias|interface|extension"
_HOUSING_VERB_RE = re.compile(
    r"(?i)\b(?:declares?|defines?|created|new\s*:|contains|holds|houses"
    r"|modif(?:y|ies))\b")


_HEADING_TYPE_RE = re.compile(r"^#{3,6}\s+`?([A-Z]\w*)`?(?:\s*\(.*\))?\s*$")


def _heading_types(design_md: str) -> set[str]:
    """Types declared by a Data Models subheading — DEV-809.

    Run 60 declared `HallucinationForcer` as `### HallucinationForcer (existing
    type, reference declaration)` over a members table, and was told Data
    Models never declares it. Only a heading that IS a type name (optionally
    with a parenthetical) counts; prose headings do not. Used only by the
    completeness check, so it never widens what the seam rules resolve.
    """
    body = _section(design_md, DATA_MODELS_HEADING)
    return {m.group(1) for line in body.splitlines()
            if (m := _HEADING_TYPE_RE.match(line.strip()))}


# DEV-855: a Data Models bullet can name a type the design only USES. Run 73's
# test-only design wrote "No new types declared. The design references only
# pre-existing symbols" over bullets for HalluRenderer and
# HallucinationSimulator, and was told to allocate a file for each. Three
# signals say a bullet-form type is used, not created; a fenced declaration is
# always a claim to create.
_NO_NEW_TYPES_RE = re.compile(
    r"(?i)\bno\s+new\s+(?:types?|data\s+(?:models?|structures?)|declarations?)\b")
# "No new types except `Foo`" still creates Foo.
_CARVE_OUT_RE = re.compile(
    r"(?i)\b(?:except|beyond|besides|other\s+than|apart\s+from|but|save)\b")
_EXISTING_DECL_WORDS = "struct|class|enum|protocol|actor|typealias"


def _types_used_not_created(design_md: str,
                            served: "dict[str, str] | None") -> set[str]:
    """Bullet-form Data Models types the design says, or the served code shows,
    already exist — DEV-855.

    * the section states it adds no new types, with no carve-out in the same
      sentence;
    * the type's own bullet marks it existing: ``- `Foo` (existing)``;
    * a file the roles were served declares it.
    """
    body = _section(design_md, DATA_MODELS_HEADING)
    bulleted = set()
    marked_existing = set()
    for b in _bullets(body):
        m = re.match(r"^[-*]\s*`([A-Z]\w*)`\s*[:—(-]", b)
        if not m:
            continue
        bulleted.add(m.group(1))
        if re.match(rf"^[-*]\s*`?{m.group(1)}`?\s*(?:\(|[:—-])\s*\(?"
                    r"(?:pre-?)?existing\b", b, re.IGNORECASE):
            marked_existing.add(m.group(1))

    used = set(marked_existing)
    for stated in _NO_NEW_TYPES_RE.finditer(body):
        sentence = re.split(r"[.\n]", body[stated.end():], maxsplit=1)[0]
        if not _CARVE_OUT_RE.search(sentence):
            used |= bulleted
            break
    for name in bulleted - used:
        decl = re.compile(rf"\b(?:{_EXISTING_DECL_WORDS})\s+{re.escape(name)}\b")
        if any(decl.search(text) for text in (served or {}).values()):
            used.add(name)

    fenced = {m.group(2) for m in re.finditer(
        rf"^(\s*)(?:{_EXISTING_DECL_WORDS}|interface)\s+([A-Z]\w*)",
        body, re.MULTILINE)}
    return used - fenced


def check_design_completeness(design_md: str,
                              served: "dict[str, str] | None" = None
                              ) -> list[Finding]:
    """Findings where the design's types and its files disagree — DEV-509.

    Two directions of one invariant, each from a run that died on it:

      * run 6 (spec_1ba2db3d) declared `SeededRNG` in Data Models and allocated
        no file for it. Manifest mode generates exactly the enumerated files, so
        the implementer improvised one, the next regeneration dropped it, and the
        diagnostic alternated between "the RNG is wrong" and "there is no RNG" —
        so `_persistent_diagnostics` found an empty intersection and DEV-468's
        architect routing never fired. Both budgets went.

      * run 7 (spec_9e190582) did the reverse: `MushroomField` had a file, was
        the type of `GameWorld.field` and a parameter of `init(field:chains:)`,
        and was never declared. The design then stated outright that every seam
        symbol "is declared above". Nothing checked the claim.

    Fail-open: a name is only reported when the design commits to it in BOTH a
    file and a signature, or declares it outright. Ambiguity stays silent.

    Opt-in (DEV-687): Swift declares it. Both directions compare declared
    type names against FILE BASENAMES, which is meaningful under Swift's
    one-type-per-eponymous-file convention and meaningless in Python, where
    one module holds many classes and is named for the module:
    `test_runner.py` declaring `OverlayRef` is correct and ordinary, and there
    will never be an `OverlayRef.py`. Runs 37 and 38 each spent a revision
    round on that finding, and the architect can only satisfy it by inventing
    a file the spec does not want.

    C-family does not opt in either (DEV-831), for the same reason: run 66's
    round-2 design listed `NodeType`, `ProductionMap` and `LSystem` in Data
    Models, all housed in existing headers, and was told to allocate a file
    for each.

    *served* is what the roles were shown, path → content; a type one of those
    files already declares is used, not created (DEV-855).
    """
    if not rule_applies(design_md, RULE_COMPLETENESS):
        return []
    declared = declared_types(design_md) | _heading_types(design_md)
    files = allocated_files(design_md)
    housed = _types_named_beside_a_file(design_md)
    used = _types_used_not_created(design_md, served)
    findings: list[Finding] = []

    # No File Structure section, or one that parsed to nothing, means we cannot
    # tell "allocated nowhere" from "we failed to read it". Judging every
    # declared type unallocated on that basis would reject a whole design over
    # a parsing gap, so this direction stays silent instead.
    for name in (sorted(top_level_types(design_md) - files - housed - used)
                 if files else ()):
        findings.append(Finding(
            kind=KIND_TYPE_WITHOUT_FILE,
            criterion="",
            detail=(
                f"`{name}` is declared in Data Models but no file in the File "
                f"Structure holds it. The manifest is built from that section "
                f"and generates exactly the files it names, so `{name}` can "
                f"never be created — the implementer improvises one, the next "
                f"regeneration deletes it, and the retry loop cannot converge. "
                f"Allocate a file for `{name}`."),
        ))

    # The reverse: a file was allocated and something is typed by that name,
    # but nothing declares it. Capitalised only — `main.py` implies no type.
    referenced = _type_references(design_md)
    for name in sorted(files & referenced):
        if name in declared or name in _STDLIB:
            continue
        findings.append(Finding(
            kind=KIND_FILE_WITHOUT_TYPE,
            criterion="",
            detail=(
                f"`{name}` has a file in the File Structure and is used as a "
                f"type in a declaration, but Data Models never declares it. The "
                f"implementer is told to fill `{name}`'s file with no statement "
                f"of what goes in it, so every attempt invents a different "
                f"shape. Declare `{name}` with its storage and its entry "
                f"points."),
        ))

    # DEV-554: the same type declared twice. `extension` is absent from the
    # regex, so extending a type is never reported — that is the correct way to
    # add to one. Nested declarations are excluded by the indentation guard, as
    # in top_level_types.
    for name, n in sorted(top_level_type_counts(design_md).items()):
        if n < 2:
            continue
        findings.append(Finding(
            kind=KIND_DUPLICATE_TYPE,
            criterion="",
            detail=(
                f"`{name}` is declared {n} times in Data Models. Only one can "
                f"exist — the rest are `invalid redeclaration of '{name}'`. "
                f"This happens when a design is revised in place and the "
                f"earlier version is left in the document; the reader cannot "
                f"tell which one is meant, and a design over the manifest "
                f"threshold is generated file-by-file, so each file's "
                f"generation may resolve it differently. Worse, seams written "
                f"against the abandoned version keep referencing members the "
                f"surviving one does not have. Keep exactly one declaration of "
                f"`{name}`, delete the others and the prose between them, and "
                f"re-check every seam that mentions it."),
        ))
    return findings


def seams_section(reply: str) -> str:
    """The Criterion Seams section of *reply*, heading included, or ""."""
    body = re.split(r"^<<<", _section(reply, SEAMS_HEADING), maxsplit=1,
                    flags=re.MULTILINE)[0]
    body = re.sub(r"\n```\s*$", "", body.rstrip())
    return f"## {SEAMS_HEADING}\n{body.strip()}\n" if body.strip() else ""


def with_seams_section(design_md: str, section: str) -> str:
    """*design_md* with its Criterion Seams section replaced, or added at the end."""
    old = _section(design_md, SEAMS_HEADING)
    heading = re.search(r"^#{1,6}\s*" + re.escape(SEAMS_HEADING) + r"\s*$",
                        design_md, re.MULTILINE | re.IGNORECASE)
    if heading is None:
        return design_md.rstrip() + "\n\n" + section
    rest = design_md[heading.end() + len(old):]
    return design_md[:heading.start()] + section + ("\n" + rest if rest.strip() else "")


_API_GAP_RE = re.compile(r"^\W*API GAP:\s*(\S.*)$", re.MULTILINE)


def api_gaps(reply: str) -> list[Finding]:
    """What the architect says its own API cannot reach."""
    return [Finding(kind=KIND_API_GAP, criterion="",
                    detail=(f"you answered that no test can reach this: {gap.strip()} "
                            "Change the API so that one can."))
            for gap in _API_GAP_RE.findall(reply)]


def seams_section_request(findings: list[Finding]) -> str:
    """Ask for the section alone, in the conversation that wrote the design."""
    listed = "\n".join(
        f"{i}. {f'{f.criterion}: ' if f.criterion else ''}{f.detail}"
        for i, f in enumerate(findings, 1))
    return (
        f"The design is kept as it is. Only its `## {SEAMS_HEADING}` section has to "
        f"be written again, because a check found:\n\n{listed}\n\n"
        f"Reply with the complete corrected `## {SEAMS_HEADING}` section and nothing "
        "else: no other section, no delimiters, no explanation. Keep the entries that "
        "are right as they are. Use only calls the design above declares.\n\n"
        "If a criterion cannot be reached by any call in the design, do not invent one. "
        "Write a line `API GAP: <criterion>: <what is missing>` under the section, and "
        "the whole design will be revised.\n")


def format_findings(findings: list[Finding]) -> str:
    """Architect-facing feedback. Same shape as design_review_feedback.md."""
    if not findings:
        return ""
    lines = [
        "## Testability check failed (DEV-481)",
        "",
        "These are mechanical findings against the design's own "
        "`## Criterion Seams`: each names a criterion your API cannot carry "
        "out as specified. Fix the DESIGN — the criteria are not the problem.",
        "",
    ]
    for i, f in enumerate(findings, 1):
        where = f' — criterion "{f.criterion}"' if f.criterion else ""
        lines.append(f"{i}. [{f.kind}]{where}: {f.detail}")
    return "\n".join(lines) + "\n"
