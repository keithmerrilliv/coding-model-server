"""What a framework-gated call asks the corpus for, beyond its title (DEV-924).

The title of a spec describes product behaviour and the corpus is Apple API
reference pages. "Show the HUD" retrieved "Customizing the Metal Performance
HUD"; "exiting the immersive space leaves the cancelled frame alone" retrieved
``dismissImmersiveSpace()`` when the API in question was CompositorServices
frame submission. A near-verbatim symbol name scores about 0.28 against this
corpus while prose sits at 0.41 to 0.48, and between 0.46 and 0.51 distance
cannot tell signal from noise. The title also never changes, so every attempt
on a spec used to get byte-identical context.

So the call names what the spec, the design, the code and the compiler name,
as candidates the server looks up by exact page title inside the gated
frameworks. In priority order:

1. on a retry, the types the compiler's errors quote (with the members, and
   up to three of the messages as short queries of their own);
2. the names the spec or the design writes as code that the shown source does
   not use yet. That is the API about to be written, and it is the part a
   model knows least: a spec about the Metal 4 command model names
   `MTL4CommandQueue` in its text while every existing file still says
   `MTLCommandQueue`;
3. the names the spec or the design writes that the shown source already uses;
4. the names only the shown source uses.

An API is sometimes named only by its calls: the spec for a CompositorServices
frame-submission fix writes `startSubmission()`, `endSubmission()` and
`queryDrawables()` and no type at all. Call-shaped spans are sent as members,
after the members the compiler faulted.

The frameworks the lookup is scoped to are decided here too, in the same call,
so no site can pair one site's symbols with another's filter: the frameworks
the shown code imports, plus the ones a tier-1 or tier-2 name implies by its
prefix (``settings.framework_for_symbol``). The second part is what lets a
spec adopt a framework nothing imports yet.

Nothing here knows which candidate is a framework symbol. The server's title
lookup, scoped to those frameworks, is the filter: a local ``Renderer``
matches no page and costs one string in a request.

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
    "MemoryLayout", "Testing", "PackageDescription",
})
# XCTestCase, XCTAssertEqual, XCTUnwrap and the rest; UnsafeMutableRawPointer
# and its family.
_STOP_PREFIXES = ("XCT", "Unsafe")
# A test suite or test target, by the naming every archived project follows:
# `LiveGenerationTests` was the commonest name "new to the code" in the
# archive's specs (12 of 33), and no API type ends this way.
_STOP_SUFFIXES = ("Tests",)

# Words the compiler quotes that are not API members.
_MEMBER_NOISE = frozenset({
    "init", "deinit", "self", "super", "let", "var", "func", "nil", "true",
    "false", "some", "any", "async", "await", "throws", "rethrows", "try",
    "public", "private", "internal", "fileprivate", "open", "static", "class",
    "mutating", "nonmutating", "override", "case", "return", "subscript",
    "main", "inout", "weak", "unowned", "lazy", "final", "import", "where",
})

# Standard-library and everyday names a spec calls in passing (`min(a, b)`,
# `values.count`). Each is the title of pages in every framework, so as a
# member it is ambiguous by construction and only uses up the probe's rows.
# `min` alone was the commonest spec-named member in the archive.
_COMMON_MEMBERS = frozenset({
    "min", "max", "abs", "round", "floor", "ceil", "sqrt", "pow", "print",
    "map", "filter", "reduce", "forEach", "compactMap", "flatMap", "sorted",
    "sort", "append", "remove", "removeAll", "insert", "contains", "count",
    "first", "last", "prefix", "suffix", "isEmpty", "description", "string",
    "random", "zip", "stride", "exit", "fatalError", "precondition", "assert",
    "run", "start", "stop", "reset", "clear", "update", "step", "value",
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
# A single-backtick span, read after the fences are taken out (a fence's
# own backticks would otherwise pair up as empty spans).
_ANY_FENCE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_INLINE_SPAN = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
# What marks a span as a path rather than a symbol: a slash, or a file name.
# The extensions are listed because `MTLDevice.label` has the same shape as
# `Renderer.swift` and is exactly the kind of span to keep.
_SOURCE_SUFFIXES = (".swift", ".m", ".mm", ".h", ".hpp", ".c", ".cc", ".cpp",
                    ".metal")
_FILE_SUFFIXES = _SOURCE_SUFFIXES + (
    ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".plist", ".xcodeproj",
    ".pbxproj", ".xcconfig", ".xcassets", ".entitlements", ".strings",
    ".storyboard", ".xib", ".resolved", ".lock", ".sh", ".py", ".js", ".ts",
    ".tsx", ".html", ".css", ".png", ".jpg", ".usda", ".usdz", ".gitignore")
_PATH_WORD = re.compile(r"[\w.)]/[\w.(]")
# The first word of a span that is a command line, not code.
_COMMANDS = frozenset({
    "swift", "xcodebuild", "xcrun", "git", "cd", "ls", "rm", "mv", "cp",
    "mkdir", "cat", "echo", "export", "open", "make", "bash", "sh", "zsh",
    "curl", "brew", "npm", "npx", "node", "python", "python3", "pip",
    "pytest", "sudo", "docker", "$"})
# Punctuation that makes a several-word span code and not a quoted sentence.
_CODE_PUNCTUATION = frozenset("(){}<>:=[]")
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

# A span that is one call: `endSubmission()`, `render(_:width:)`,
# `frame.endSubmission()`, `LayerRenderer.Frame.endSubmission()`. The whole
# span, so anything with a space or an operator outside the parentheses
# (`a.b() == 3`, `x: { y() }`) is not one. Lower-camel names only: a
# capitalised call is an initialiser and already a symbol.
_CALL_SPAN = re.compile(
    r"(?:[A-Za-z_][\w.]*\.)?([a-z][A-Za-z0-9]*)\([^()]*\)")
# Functions the project declares, in a file or in a spec's or design's code.
_FUNC_DECLARATION = re.compile(r"\bfunc\s+([a-z_]\w*)")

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


# Where a symbol came from, which is also its priority.
TIER_DIAGNOSTIC = 1      # quoted by a compiler error
TIER_NEW_TO_CODE = 2     # written in the spec or design, not in the shown code
TIER_NAMED_AND_USED = 3  # written in the spec or design, and in the shown code
TIER_CODE_ONLY = 4       # only in the shown code


# Where a member came from, which is also its priority.
MEMBER_FROM_ERROR = "error"    # a compiler error put it at fault
MEMBER_FROM_SPEC = "spec"      # the spec or design writes a call to it


@dataclass(frozen=True)
class RetrievalTerms:
    """One call's retrieval inputs: the frameworks the search is scoped to and
    the lookups, each list in priority order and already capped.

    ``frameworks`` is what the call passes as its filter and what opens the
    gate; ``implied`` is the part of it no shown code imports (see
    ``retrieval_terms``). ``tiers`` runs parallel to ``symbols`` and
    ``member_origins`` to ``members``.
    """
    symbols: list[str] = field(default_factory=list)
    members: list[str] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)
    tiers: list[int] = field(default_factory=list)
    frameworks: list[str] = field(default_factory=list)
    implied: list[str] = field(default_factory=list)
    member_origins: list[str] = field(default_factory=list)


def _type_like(name: str) -> bool:
    """CapWords: three characters or more with a lowercase letter among them,
    which leaves out `T`, `ID`, `URL`, `TODO` and `MARK`."""
    return len(name) >= 3 and any(c.islower() for c in name)


def _stopped(name: str) -> bool:
    return (name in _STOP_NAMES or name.startswith(_STOP_PREFIXES)
            or name.endswith(_STOP_SUFFIXES))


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


def _fenced_code(document: "str | None") -> str:
    """The code a spec or design shows in fences, less the fences that are not
    code. Prose is sentences, and a sentence opens with a capitalised word; so
    do the rows of a file tree."""
    blocks = []
    for tag, body in _FENCE.findall(document or ""):
        tag = tag.strip().lower()
        if tag in _CODE_FENCE_TAGS or (not tag and _CODE_LINE.search(body)):
            blocks.append(body)
    return "\n".join(blocks)


def _inline_spans(document: "str | None") -> list[str]:
    """Every single-backtick span outside the fences."""
    return _INLINE_SPAN.findall(_ANY_FENCE.sub("\n", document or ""))


def _is_path(span: str) -> bool:
    """`Sources/Render/Renderer.swift`, `README.md`, `Sources/Render`."""
    span = span.strip()
    if " " in span or "(" in span:
        return False
    return bool(_PATH_WORD.search(span)) or span.endswith(_FILE_SUFFIXES)


def _is_code_span(span: str) -> bool:
    """Whether a span is worth reading for symbols: not a path, not a command
    line, and not a sentence someone put in backticks.

    `swift test`, `Tests/RenderTests/HUDTests.swift` and `that direction is
    dropped` are all real spans from archived specs. `struct RGBA: Equatable,
    Hashable` is one too, and is code: it has the punctuation.
    """
    words = span.split()
    if not words or _is_path(span):
        return False
    if len(words) > 1 and (words[0] in _COMMANDS or words[0].startswith("./")):
        return False
    if any(_PATH_WORD.search(word) for word in words[1:]):
        return False          # `open docs/guide.md`, `-o build/out`
    if len(words) >= 4 and not _CODE_PUNCTUATION & set(span):
        return False
    return True


def _span_code(document: "str | None") -> str:
    """The inline spans of a spec or design that read as code, one a line."""
    return "\n".join(s for s in _inline_spans(document) if _is_code_span(s))


def _path_names(document: "str | None") -> set[str]:
    """The names a document's paths give away as the project's own.

    `Sources/CentipedeRender/Metal4Renderer.swift` says three things are local:
    the directory, the target and the type the file is named after. Without
    this the type a spec asks for (`Metal4Renderer`, written nowhere yet)
    would lead the list of names new to the code.
    """
    names: set[str] = set()
    for span in _inline_spans(document):
        if not _is_path(span):
            continue
        for part in span.strip().strip("/").split("/"):
            stem = part
            for suffix in _SOURCE_SUFFIXES:
                if part.endswith(suffix):
                    stem = part[:-len(suffix)]
                    break
            if stem.isidentifier():
                names.add(stem)
    return names


def _bare_code(text: str) -> str:
    """Source with its comments, imports and string literals removed: a
    comment's prose and a log message's wording are not symbols, and a module
    name is the filter, not a page worth a slot."""
    text = _BLOCK_COMMENT.sub(" ", text)
    text = _IMPORT_LINE.sub("", text)
    text = _STRING_LITERAL.sub('""', text)
    return _LINE_COMMENT.sub("", text)


def _document_code(documents: Iterable["str | None"]) -> list[str]:
    """What a spec and a design write as code: their code fences and their
    inline spans. Nothing outside backticks or fences is read."""
    out = []
    for document in documents:
        for text in (_bare_code(_fenced_code(document)), _span_code(document)):
            if text.strip():
                out.append(text)
    return out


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


def _count(texts: Iterable[str], declared: "set[str]") -> "Counter[str]":
    """How often each candidate name is written in *texts*, local names and
    the stop-list left out. Insertion order is order of first appearance."""
    counts: Counter[str] = Counter()
    for text in texts:
        for chain in _TYPE_CHAIN.findall(text):
            for name in _candidates(chain):
                if not _local(name, declared):
                    counts[name] += 1
    return counts


def _by_count(counts: "Counter[str]") -> list[str]:
    # A Counter keeps insertion order and sorted() is stable, so equal counts
    # stay in order of first appearance and the same input gives the same list.
    return sorted(counts, key=lambda name: -counts[name])


def _local_names(sources: list[str],
                 documents: Iterable["str | None"]) -> set[str]:
    """Every name the call's own text declares: in a source file, in a spec's
    or design's code, or as a path the documents mention."""
    documents = list(documents)
    names = declared_names(*(_bare_code(s) for s in sources),
                           *_document_code(documents))
    for document in documents:
        names |= _path_names(document)
    return names


def document_symbols(*documents: "str | None") -> list[str]:
    """Candidate API type names a spec or design writes as code, most
    mentioned first.

    Read from the code fences and from single-backtick spans; a span that is
    a path, a command line or a quoted sentence is skipped (``_is_code_span``).
    Names the documents declare, or name a file after, are left out, as are
    the stop-list's.
    """
    return _by_count(_count(_document_code(documents),
                            _local_names([], documents)))


def code_symbols(*sources: "str | None",
                 limit: int = MAX_SYMBOLS) -> list[str]:
    """Candidate API type names in source files, most frequent first.

    Only a file that imports a covered framework is read for candidates. A
    file that imports only Foundation cannot use a Metal type, and in a real
    prompt such files are most of the text: measured on the archive, the game
    logic's own `Position` and `Field` outranked every `MTL` name and filled
    the cap. A project file or a README among the sources imports nothing and
    drops out the same way.

    Names any of the files declares are left out, whichever file declares
    them, as are the stop-list's. Ties keep the order of first appearance.
    """
    shown = [s for s in sources if s]
    declared = _local_names(shown, ())
    return _by_count(_count(
        (_bare_code(s) for s in shown if settings.covered_frameworks(s)),
        declared))[:limit]


def _member_name(name: str) -> bool:
    """A name worth a member lookup: a lower-camel identifier of three
    characters or more that is neither a keyword nor an everyday name."""
    return bool(_MEMBER_NAME.fullmatch(name) and len(name) >= 3
                and name not in _MEMBER_NOISE and name not in _COMMON_MEMBERS)


def _span_members(documents: Iterable["str | None"],
                  declared: "set[str]") -> list[str]:
    """Members a spec or design names by writing a call to them, most
    mentioned first.

    Read from single-backtick spans that are one call and nothing else
    (``_CALL_SPAN``); a command line or a path is skipped as for symbols.
    *declared* are the functions the project declares itself: a spec names
    its own new tests and helpers the same way (`slotsBalanceAcrossFrames()`).
    """
    counts: Counter[str] = Counter()
    for document in documents:
        for span in _inline_spans(document):
            span = span.strip()
            match = _CALL_SPAN.fullmatch(span)
            if not match or not _is_code_span(span):
                continue
            name = match.group(1)
            if _member_name(name) and name not in declared:
                counts[name] += 1
    return _by_count(counts)


def _declared_functions(sources: list[str],
                        documents: Iterable["str | None"]) -> set[str]:
    names: set[str] = set()
    for text in (*(_bare_code(s) for s in sources), *_document_code(documents)):
        names.update(_FUNC_DECLARATION.findall(text))
    return names


def _member_of(token: str) -> "str | None":
    """The member a quoted token names: `makeBuffer(length:options:)`,
    `MTLDevice.makeBuffer`, `setLabel:` all reduce to their base name."""
    base = re.split(r"[(:<]", token.strip(), maxsplit=1)[0].strip("?! ")
    leaf = base.split(".")[-1]
    return leaf if _member_name(leaf) else None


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
                    spec: "str | None" = None,
                    feedback: "str | None" = None) -> RetrievalTerms:
    """Everything one call needs to retrieve: its frameworks and its lookups.

    *sources* are the files the call is shown, *design* and *spec* the
    documents, and *feedback* the previous attempt's build feedback when the
    call is a retry that has one. Every implementer-role site builds its
    retrieval through this one function.

    The symbols come in four tiers (``TIER_*``), each in its own order:

    1. what the compiler named, in the order it named it. It is the one part
       of the prompt known to be wrong;
    2. what the spec or design writes as code and no shown file uses, by
       mention count: the API about to be written;
    3. what the spec or design writes and a shown file already uses, by
       mention count;
    4. what only the shown files use, by frequency, from the files that
       import a covered framework (``code_symbols``).

    The cap falls on the whole list, so it is tier 4 that it cuts first.

    The members are the ones the compiler faulted, then the ones the spec or
    design writes a call to, by mention count.

    The frameworks are the ones the design and the shown files import
    (``settings.covered_frameworks``) and the ones a tier-1 or tier-2 symbol
    implies by its prefix. Tiers 3 and 4 add none: those names are in files
    whose imports already speak for them. A call whose code imports nothing
    covered but whose spec names `GCController` therefore passes the
    framework gate, scoped to GameController.
    """
    shown = [s for s in sources if s]
    documents = (spec, design)
    declared = _local_names(shown, documents)
    diag = diagnostic_terms(feedback, declared)
    named = _count(_document_code(documents), declared)
    # "Uses" is any shown file, importing or not: a name already written in
    # the project is not new to it, wherever it is written.
    used = _count((_bare_code(s) for s in shown), declared)
    in_code = _count(
        (_bare_code(s) for s in shown if settings.covered_frameworks(s)),
        declared)

    ranked: dict[str, int] = {name: TIER_DIAGNOSTIC for name in diag.types}
    for tier, names in (
            (TIER_NEW_TO_CODE, [n for n in _by_count(named) if n not in used]),
            (TIER_NAMED_AND_USED, [n for n in _by_count(named) if n in used]),
            (TIER_CODE_ONLY, _by_count(in_code))):
        for name in names:
            ranked.setdefault(name, tier)
    symbols = list(ranked)[:MAX_SYMBOLS]

    imported = settings.covered_frameworks(design, *shown)
    implied = sorted({
        framework for framework in (
            settings.framework_for_symbol(name) for name in symbols
            if ranked[name] in (TIER_DIAGNOSTIC, TIER_NEW_TO_CODE))
        if framework and framework not in imported})

    origins = {member: MEMBER_FROM_ERROR for member in diag.members}
    for member in _span_members(documents,
                                _declared_functions(shown, documents)):
        origins.setdefault(member, MEMBER_FROM_SPEC)
    members = list(origins)[:MAX_MEMBERS]

    return RetrievalTerms(
        symbols=symbols, members=members, queries=diag.queries,
        tiers=[ranked[name] for name in symbols],
        frameworks=sorted({*imported, *implied}), implied=implied,
        member_origins=[origins[member] for member in members])
