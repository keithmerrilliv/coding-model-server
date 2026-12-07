"""What a framework-gated call asks the corpus for, beyond its title (DEV-924).

The title of a spec describes product behaviour and the corpus is Apple API
reference pages. "Show the HUD" retrieved "Customizing the Metal Performance
HUD"; "exiting the immersive space leaves the cancelled frame alone" retrieved
``dismissImmersiveSpace()`` when the API in question was CompositorServices
frame submission. A near-verbatim symbol name scores about 0.28 against this
corpus while prose sits at 0.41 to 0.48, and between 0.46 and 0.51 distance
cannot tell signal from noise. The title also never changes, so every attempt
on a spec used to get byte-identical context.

So the call names what the code and the compiler name:

* the type-like identifiers in the code the prompt carries (the design's
  skeletons and the source files), which the server looks up by exact page
  title inside the gated frameworks;
* on a retry, the types and members the compiler's errors quote, ahead of
  those, and up to three of the error messages as short queries of their own.

Nothing here knows which candidate is a framework symbol. The server's title
lookup, scoped to the frameworks the code imports, is the filter: a local
``Renderer`` matches no page and costs one string in a request.

Pure: every function works on text the caller already holds.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable

from . import diagnostics as _diagnostics
from . import settings

# The limits the server enforces too (memory_service.EXACT_MAX_SYMBOLS and
# friends); sending more would only be dropped there.
# One metadata lookup carries every candidate, so the list is kept short;
# ordered by frequency, what the cap drops is the names seen least.
MAX_SYMBOLS = 60
# Members are matched by probing document text, not by an indexed equality.
MAX_MEMBERS = 6
# Embedding queries in total, the title included: the chat route abandons
# retrieval after two seconds and each one is an encode plus a search.
MAX_QUERIES = 4
# all-MiniLM-L6-v2 reads 256 tokens; a diagnostic's subject is in its opening.
MAX_DIAGNOSTIC_QUERY_CHARS = 200

# Standard-library, Foundation-basics and test names. They are in nearly every
# file, so by frequency they would crowd the API names out of the cap, and a
# page titled `String` is not what a Metal retry needs.
_STOP_NAMES = frozenset({
    "String", "Substring", "Character", "Int", "Int8", "Int16", "Int32",
    "Int64", "UInt", "UInt8", "UInt16", "UInt32", "UInt64", "Bool", "Double",
    "Float", "Float16", "Float32", "Float64", "Array", "Dictionary", "Set",
    "Optional", "Result", "Error", "Data", "URL", "Date", "UUID", "Void",
    "Any", "AnyObject", "Self", "Never", "Range", "ClosedRange", "Sequence",
    "Collection", "Equatable", "Hashable", "Comparable", "Codable",
    "Encodable", "Decodable", "Sendable", "Identifiable", "CaseIterable",
    "CustomStringConvertible", "Task", "MainActor", "TimeInterval", "Type",
    "Protocol", "Element", "Key", "Value", "Index", "Iterator", "Some",
    "None", "True", "False", "Test", "Suite", "Swift", "Foundation",
    "MemoryLayout",
})
# XCTestCase, XCTAssertEqual, XCTUnwrap and the rest; UnsafeMutableRawPointer
# and its family.
_STOP_PREFIXES = ("XCT", "Unsafe")

# Words the compiler quotes that are not API members.
_MEMBER_NOISE = frozenset({
    "init", "deinit", "self", "super", "let", "var", "func", "nil", "true",
    "false", "some", "any", "async", "await", "throws", "rethrows", "try",
    "public", "private", "internal", "fileprivate", "open", "static", "class",
    "mutating", "nonmutating", "override", "case", "return", "subscript",
    "main", "inout", "weak", "unowned", "lazy", "final", "import", "where",
})

_FENCE = re.compile(r"```([^\n]*)\n(.*?)(?:```|\Z)", re.DOTALL)
# Fences a design labels as Apple-platform code. Most are unlabelled (376 of
# 554 in the archive), and an unlabelled fence is as often a file tree or a
# table as a skeleton, so those must show a line that opens like code.
_CODE_FENCE_TAGS = frozenset({
    "swift", "objc", "objective-c", "objectivec", "objc++", "objective-c++",
    "objectivec++", "c", "cpp", "c++", "metal", "h", "m", "mm"})
_CODE_LINE = re.compile(
    r"^[ \t]*(?:(?:@\w+(?:\([^)\n]*\))?|public|private|fileprivate|internal|open"
    r"|final|static|override|nonisolated|mutating)[ \t]+)*"
    r"(?:func|let|var|struct|class|enum|protocol|extension|actor|typealias"
    r"|import|init|case|return|guard|if|for|switch)\b"
    r"|^[ \t]*(?:#import|#include|@interface|@implementation|@property|@import)\b",
    re.MULTILINE)
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_IMPORT_LINE = re.compile(
    r"^[ \t]*(?:(?:@\w+[ \t]+)*(?:\w+[ \t]+)?import\b|#[ \t]*(?:import|include)\b"
    r"|@import\b)[^\n]*$", re.MULTILINE)
_STRING_LITERAL = re.compile(r'"(?:\\.|[^"\\\n])*"')
_LINE_COMMENT = re.compile(r"//[^\n]*")

# A capitalised identifier, with any capitalised components dotted onto it:
# `MTLDevice`, `LayerRenderer.Frame`, `MTLDeviceError.Code`. Not mid-word and
# not after a dot, so `view.Frame` and the `Device` in `myDevice` are left.
_TYPE_CHAIN = re.compile(
    r"(?<![\w.])[A-Z][A-Za-z0-9]*(?:\.[A-Z][A-Za-z0-9]*)*(?!\w)")

# Names the code itself declares. `extension X` is deliberately not here: an
# extension of MTKView is still about MTKView. The lookbehind keeps
# `import struct Metal.MTLOrigin` from declaring `Metal`.
_SWIFT_DECLARATION = re.compile(
    r"(?<!import )\b(?:struct|class|enum|protocol|actor|typealias)\s+([A-Z]\w*)")
# `@interface Renderer : NSObject`, not the category `@interface MTKView (X)`.
_OBJC_DECLARATION = re.compile(
    r"@(?:interface\s+([A-Z]\w*)\s*(?=[:<{\n]|$)|protocol\s+([A-Z]\w*))",
    re.MULTILINE)

_QUOTED = re.compile(r"'([^'\n]+)'")
# The message forms whose quoted token is the member (or free name) at fault.
_MEMBER_FORMS = (
    re.compile(r"has no member '([^'\n]+)'"),
    re.compile(r"no member named '([^'\n]+)'"),
    re.compile(r"cannot find '([^'\n]+)' in scope"),
    re.compile(r"'([^'\n]+)' is (?:only )?(?:un)?available"),
    re.compile(r"'([^'\n]+)' (?:has been renamed|was deprecated|is deprecated)"),
    re.compile(r"reference to member '([^'\n]+)'"),
    re.compile(r"use of undeclared identifier '([^'\n]+)'"),
    re.compile(r"declares the selector '([^'\n]+)'"),
)
_MEMBER_NAME = re.compile(r"[a-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class DiagnosticTerms:
    """What the compiler's errors name."""
    types: list[str] = field(default_factory=list)
    members: list[str] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RetrievalTerms:
    """One call's lookups, each list in priority order and already capped."""
    symbols: list[str] = field(default_factory=list)
    members: list[str] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)


def _type_like(name: str) -> bool:
    """CapWords: three characters or more with a lowercase letter among them,
    which leaves out `T`, `ID`, `URL`, `TODO` and `MARK`."""
    return len(name) >= 3 and any(c.islower() for c in name)


def _stopped(name: str) -> bool:
    return name in _STOP_NAMES or name.startswith(_STOP_PREFIXES)


def _candidates(chain: str) -> list[str]:
    """`A.B.C` as [`A.B.C`, `A.B`, `A`], most specific first; nothing when the
    root is not a usable name, since `T.Element` says nothing about `Element`."""
    parts = chain.split(".")
    # A module qualifier is the filter, not a page worth a slot:
    # `RealityKit.Entity` is `Entity`, and `canImport(Metal)` is nothing.
    if parts[0] in settings.AUTONOMOUS_MEMORY_FRAMEWORKS:
        parts = parts[1:]
    if not parts or not _type_like(parts[0]) or _stopped(parts[0]):
        return []
    out = []
    for end in range(len(parts), 0, -1):
        if _type_like(parts[end - 1]):
            out.append(".".join(parts[:end]))
    return out


def _design_code(design: "str | None") -> str:
    """The code a design shows: its fenced blocks, less the ones that are not
    code. Its prose is sentences, and a sentence opens with a capitalised
    word; so do the rows of a file tree."""
    blocks = []
    for tag, body in _FENCE.findall(design or ""):
        tag = tag.strip().lower()
        if tag in _CODE_FENCE_TAGS or (not tag and _CODE_LINE.search(body)):
            blocks.append(body)
    return "\n".join(blocks)


def _bare_code(text: str) -> str:
    """Source with its comments, imports and string literals removed: a
    comment's prose and a log message's wording are not symbols, and a module
    name is the filter, not a page worth a slot."""
    text = _BLOCK_COMMENT.sub(" ", text)
    text = _IMPORT_LINE.sub("", text)
    text = _STRING_LITERAL.sub('""', text)
    return _LINE_COMMENT.sub("", text)


def _code_texts(sources: Iterable["str | None"],
                design: "str | None") -> list[str]:
    """The call's code, design first, each text reduced by ``_bare_code``."""
    return [_bare_code(t) for t in (_design_code(design), *sources) if t]


def _api_texts(sources: Iterable["str | None"],
               design: "str | None") -> list[str]:
    """The part of the call's code that can name a covered framework's API:
    the design's skeletons, and the source files that import one.

    A file that imports only Foundation cannot use a Metal type, and in a real
    prompt such files are most of the text: measured on the archive, the game
    logic's own `Position` and `Field` outranked every `MTL` name and filled
    the cap. A project file or a README among the sources imports nothing and
    drops out the same way.
    """
    return [_bare_code(t) for t in (
        _design_code(design),
        *(s for s in sources if s and settings.covered_frameworks(s))) if t]


def declared_names(*texts: "str | None") -> set[str]:
    """The type names the given code declares itself."""
    names: set[str] = set()
    for text in texts:
        if not text:
            continue
        names.update(_SWIFT_DECLARATION.findall(text))
        for interface, protocol in _OBJC_DECLARATION.findall(text):
            names.add(interface or protocol)
    names.discard("")
    return names


def _local(name: str, declared: "set[str] | frozenset[str]") -> bool:
    return name.split(".")[0] in declared


def code_symbols(*sources: "str | None", design: "str | None" = None,
                 limit: int = MAX_SYMBOLS) -> list[str]:
    """Candidate API type names in the code, most frequent first.

    *sources* are source files, read whole; *design* contributes its fenced
    code only. Candidates come from the design and from the files that import
    a covered framework (see ``_api_texts``). Names any of the code declares
    are left out, as are the stop-list's. Ties keep the order of first
    appearance, so the same code yields the same list.
    """
    declared = declared_names(*_code_texts(sources, design))
    counts: Counter[str] = Counter()
    for text in _api_texts(sources, design):
        for chain in _TYPE_CHAIN.findall(text):
            for name in _candidates(chain):
                if not _local(name, declared):
                    counts[name] += 1
    # A Counter keeps insertion order and sorted() is stable, so equal counts
    # stay in order of first appearance.
    return sorted(counts, key=lambda name: -counts[name])[:limit]


def _member_of(token: str) -> "str | None":
    """The member a quoted token names: `makeBuffer(length:options:)`,
    `MTLDevice.makeBuffer`, `setLabel:` all reduce to their base name."""
    base = re.split(r"[(:<]", token.strip(), maxsplit=1)[0].strip("?! ")
    leaf = base.split(".")[-1]
    if (_MEMBER_NAME.fullmatch(leaf) and len(leaf) >= 3
            and leaf not in _MEMBER_NOISE):
        return leaf
    return None


def diagnostic_terms(feedback: "str | None",
                     declared: Iterable[str] = ()) -> DiagnosticTerms:
    """The types, members and messages in a failed build's located errors.

    *feedback* is whatever the retry was given: the rejection note or the raw
    build output. Parsed by ``diagnostics.attributed_diagnostics``, the same
    reading the failure stream uses, so only errors that name a file and line
    count and the location is already stripped.

    A type is any capitalised name an error quotes; a member only comes from
    the message forms that put the member at fault, because an error also
    quotes local variables (`'row' is a 'let' constant`). *declared* names are
    the code's own and are dropped.

    A message becomes a query only when it names something to look up: a type
    that is not the code's own, or a member. "Expected expression" and
    "'row' is a 'let' constant" are about syntax and local values, and as
    queries they can only land in the band where distance cannot tell signal
    from noise.
    """
    local = frozenset(declared)
    types: list[str] = []
    members: list[str] = []
    queries: list[str] = []
    seen_messages: set[str] = set()
    for message in _diagnostics.attributed_diagnostics(feedback or ""):
        key = _diagnostics.normalise_message(message)
        if key in seen_messages:
            continue
        seen_messages.add(key)
        named = [name for token in _QUOTED.findall(message)
                 for chain in _TYPE_CHAIN.findall(token)
                 for name in _candidates(chain)
                 if not _local(name, local)]
        faulted = [member for form in _MEMBER_FORMS
                   for member in map(_member_of, form.findall(message))
                   if member]
        for name in named:
            if name not in types:
                types.append(name)
        for member in faulted:
            if member not in members:
                members.append(member)
        if (named or faulted) and len(queries) < MAX_QUERIES - 1:
            queries.append(message[:MAX_DIAGNOSTIC_QUERY_CHARS].rstrip())
    return DiagnosticTerms(types[:MAX_SYMBOLS], members[:MAX_MEMBERS], queries)


def retrieval_terms(sources: Iterable["str | None"], *,
                    design: "str | None" = None,
                    feedback: "str | None" = None) -> RetrievalTerms:
    """Everything one call sends beside its query.

    *sources* and *design* are the texts ``settings.covered_frameworks`` was
    given for the same call; *feedback* is the previous attempt's build
    feedback, when the call is a retry that has one. What the compiler named
    comes first: it is the one part of the prompt known to be wrong.
    """
    sources = [s for s in sources if s]
    declared = declared_names(*_code_texts(sources, design))
    diag = diagnostic_terms(feedback, declared)
    symbols = list(diag.types)
    for name in code_symbols(*sources, design=design):
        if name not in symbols:
            symbols.append(name)
    return RetrievalTerms(symbols[:MAX_SYMBOLS], diag.members, diag.queries)
