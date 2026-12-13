"""Which top-level declarations a whole-file rewrite changed.

A spec can protect a file, but not a declaration inside a file it must edit.
Synthesis emits whole files, so every declaration in one is re-derived from
memory, including the ones the spec said to leave alone, and a line-count
comparison cannot tell a reformatted class from an edited one. This module
splits the repository version and the rewritten version of a file into
top-level declarations, compares them, and sorts each changed declaration by
what the spec says about it:

* ``fenced``: the spec has a sentence telling the pipeline not to change it;
* ``unnamed``: the spec never mentions it;
* ``named``: the spec mentions it, so a change there is expected;
* ``top_level``: the file's imports and other statements outside any
  declaration, which a legitimate change touches as often as not (a new
  import), so they are shown beside a finding and never raise one.

Only the first two are a finding. Comparison ignores trailing whitespace and
the blank lines around a declaration, which move when a neighbour changes,
and nothing else: a deleted comment or a body collapsed onto one line is the
rewrite this exists to show, so no "semantically equal" filter is applied.

The split is by layout, not by parsing: a declaration is its column-0 header
line, the comment, attribute and decorator lines directly above it, and every
indented, blank or closing-bracket line below it. That holds for conventionally
formatted Swift, Python, JavaScript and TypeScript, needs no toolchain, and is
the same rule for each; what a header looks like is the language pack's.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

from . import languages
from .languages import LanguagePack

#: The name given to everything at file scope that is not a declaration:
#: imports, statements, preprocessor lines.
TOP_LEVEL_CODE = "(imports and other top-level code)"
_CLOSERS = ("}", ")", "]")


@dataclass
class Region:
    """One top-level declaration (or the file's top-level code) and its text."""
    kind: str
    name: str
    line: int                       # 1-based line of the header
    lines: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return self.name if self.kind == "code" else f"{self.kind} {self.name}"

    def body(self) -> str:
        """The text two versions are compared on."""
        out = [ln.rstrip() for ln in self.lines]
        while out and not out[0]:
            out.pop(0)
        while out and not out[-1]:
            out.pop()
        return "\n".join(out)


def split_regions(pack: LanguagePack, content: str) -> list[Region]:
    """*content* as its top-level declarations, in source order, with one
    extra region collecting the top-level code between them."""
    code = Region("code", TOP_LEVEL_CODE, 1)
    regions: list[Region] = []
    current = code
    pending: list[str] = []         # lead lines waiting for the header below
    pending_at = 0

    def flush_pending() -> None:
        # Lead lines that no header followed are ordinary top-level text.
        nonlocal current
        if pending:
            code.lines.extend(pending)
            pending.clear()
            current = code

    for number, line in enumerate(content.splitlines(), start=1):
        at_margin = bool(line) and not line[0].isspace()
        if not at_margin:
            if pending and line.strip():
                pending.append(line)        # the inside of a block comment
            else:
                if pending and not line.strip():
                    flush_pending()         # a blank line detaches a comment
                current.lines.append(line)
            continue
        if line.startswith(_CLOSERS):
            flush_pending()
            current.lines.append(line)
            continue
        header = pack.declaration_header(line)
        if header is not None:
            current = Region(header[0], header[1],
                             pending_at if pending else number,
                             pending + [line])
            pending.clear()
            regions.append(current)
            continue
        if line.startswith(pack.declaration_lead_prefixes):
            if not pending:
                pending_at = number
            pending.append(line)
            continue
        flush_pending()
        current = code
        code.lines.append(line)
    flush_pending()
    if code.body():
        regions.append(code)
    return regions


def _keyed(regions: Iterable[Region]) -> "dict[tuple[str, str, int], Region]":
    """Regions by (kind, name, occurrence): a type declared once per `#if`
    branch, or an overloaded function, appears more than once."""
    seen: dict[tuple[str, str], int] = {}
    out: dict[tuple[str, str, int], Region] = {}
    for region in regions:
        nth = seen.get((region.kind, region.name), 0)
        seen[(region.kind, region.name)] = nth + 1
        out[(region.kind, region.name, nth)] = region
    return out


@dataclass(frozen=True)
class Changed:
    """One declaration of the repository version that the rewrite changed
    or dropped."""
    label: str
    name: str
    line: int                       # in the repository version
    removed: bool
    standing: str                   # fenced | unnamed | named | top_level
    quote: str = ""                 # the spec sentence that fences it


@dataclass(frozen=True)
class FileRewrite:
    path: str
    declarations: int               # in the repository version
    changed: tuple[Changed, ...]

    def of(self, standing: str) -> list[Changed]:
        return [c for c in self.changed if c.standing == standing]

    @property
    def outside(self) -> list[Changed]:
        """Changes the spec did not ask for."""
        return [c for c in self.changed if c.standing in ("fenced", "unnamed")]


# How a spec fences a declaration. Three shapes, each needing the name in the
# position the prohibition governs, because the words alone prove nothing: on
# the spec archive "the existing tests still pass unchanged", "`Game.tick()`
# does not change in this slice" and "the rest of `ContentView.swift` does not
# change" all hold a declaration's name and one of these words, and none of
# them fences the declaration.
_EDIT_VERB = (r"(?:edit|touch|chang|modif|rewrit|alter|regenerat|reformat"
              r"|remov|delet|renam)\w*")
_KEPT = (r"(?:untouched|unchanged|unmodified|byte-identical|alone"
         r"|as[ ](?:it[ ]is|they[ ]are))")
# What may stand between names in one noun phrase: "the `A` class and the
# `B` extension".
_NOUN_FILLER = (r"(?:[`,\s]|\b(?:and|or|nor|the|its|their|class|classes|struct"
                r"|structs|enum|protocol|actor|extension|extensions|func|function"
                r"|functions|method|methods|type|types|declaration|declarations"
                r"|body|bodies|final|(?-i:[A-Z]\w*)|@\w+)\b)*")


def _fences(sentence: str, name: str) -> bool:
    """Whether *sentence* tells the pipeline to leave *name* alone."""
    # The declaration itself, not a member of it (`Game.tick()`) and not a
    # file named after it (`ContentView.swift`). Case-sensitive, unlike the
    # phrases around it: "do NOT move the player or the spider" is about a
    # game piece, not `struct Spider`.
    ident = rf"(?-i:(?<![\w.]){re.escape(name)}(?![\w]|\.\w))"
    patterns = (
        # "do not touch the `A` class or the `B` extension"
        rf"\b(?:do(?:es)?[ ]not|don't|must[ ]not|never|without)[ ]+"
        rf"(?:\w+[ ]+){{0,2}}?{_EDIT_VERB}\b"
        rf"(?:(?!\b(?:except|only|but|unless|apart[ ]from|other[ ]than)\b)[^;]){{0,160}}?"
        rf"{ident}",
        # "the `A` class and `B` extension remain untouched", and a plan's
        # verbless "A class untouched"
        rf"{ident}{_NOUN_FILLER}\s*(?:must[ ]|should[ ]|will[ ])?"
        rf"(?:(?:remains?|stays?|is|are|be|left)[ ]+)?"
        rf"(?:completely[ ]|entirely[ ]|wholly[ ])?{_KEPT}\b",
        # "leave the `A` class alone"
        rf"\bleav(?:e|es|ing)[ ]+{_NOUN_FILLER}{ident}{_NOUN_FILLER}\s*{_KEPT}\b",
    )
    return any(re.search(p, sentence, re.IGNORECASE) for p in patterns)


_SENTENCE_END_RE = re.compile(r"(?<=[.!?;])\s+")


def _sentences(spec_md: str) -> list[str]:
    """The spec's prose as sentences, with a paragraph's wrapped lines joined
    and fenced code left out (a code block names declarations without saying
    anything about them)."""
    out: list[str] = []
    paragraph: list[str] = []
    in_code = False

    def close() -> None:
        if paragraph:
            text = " ".join(paragraph)
            out.extend(s.strip() for s in _SENTENCE_END_RE.split(text) if s.strip())
            paragraph.clear()

    for line in spec_md.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            close()
            continue
        if in_code:
            continue
        if not stripped or stripped.startswith(("#", "|", "- ", "* ")):
            close()
        if stripped:
            paragraph.append(stripped)
    close()
    return out


def _mentions(text: str, name: str) -> bool:
    return re.search(rf"(?<![\w.]){re.escape(name)}(?![\w])", text) is not None


def _standing(name: str, spec_md: str, sentences: list[str]) -> tuple[str, str]:
    if name == TOP_LEVEL_CODE:
        return "top_level", ""
    # `Foo.Bar` (a nested type's extension) is named when either spelling is.
    names = {name, name.rsplit(".", 1)[-1]}
    for sentence in sentences:
        if any(_fences(sentence, n) for n in names):
            return "fenced", sentence
    if any(_mentions(spec_md, n) for n in names):
        return "named", ""
    return "unnamed", ""


def file_rewrite(path: str, base: str, new: str, spec_md: str,
                 pack: Optional[LanguagePack] = None) -> Optional[FileRewrite]:
    """What a rewrite of *path* changed against its repository version, or
    None when the file's language cannot be split into declarations."""
    pack = pack or languages.pack_for_path(path)
    if pack is None or not pack.splits_declarations:
        return None
    before, after = _keyed(split_regions(pack, base)), _keyed(split_regions(pack, new))
    sentences = _sentences(spec_md)
    changed = []
    for key, region in before.items():
        other = after.get(key)
        if other is not None and other.body() == region.body():
            continue
        standing, quote = _standing(region.name, spec_md, sentences)
        changed.append(Changed(region.label, region.name, region.line,
                               other is None, standing, quote))
    return FileRewrite(path, len(before), tuple(changed))


def rewrites(base_files: "dict[str, str]", new_files: "dict[str, str]",
             spec_md: str) -> list[FileRewrite]:
    """One FileRewrite per rewritten file that has a repository version and
    changed a declaration the spec did not ask to change. Empty when every
    change falls on something the spec names without fencing it."""
    out = []
    for path, new in new_files.items():
        base = base_files.get(path)
        if base is None:
            continue
        found = file_rewrite(path, base, new, spec_md)
        if found is not None and found.outside:
            out.append(found)
    return out


def _listed(items: list[Changed]) -> str:
    return ", ".join(f"`{c.label}`" + (" (removed)" if c.removed else "")
                     + f" at line {c.line}" for c in items)


def render_block(found: list[FileRewrite]) -> str:
    """The gate's warning, or "" when there is nothing to warn about."""
    if not found:
        return ""
    total = sum(len(f.outside) for f in found)
    lines = [
        f"\n\n⚠ **SYNTHESIS REWROTE {total} DECLARATION(S) THE SPEC DID NOT "
        "ASK TO CHANGE** — synthesis emits whole files, so each was re-derived "
        "rather than edited. Line numbers are in the repository version; "
        "compare each against it before approving:\n"]
    for f in found:
        lines.append(f"\n- `{f.path}`: {len(f.changed)} of {f.declarations} "
                     "top-level declaration(s) differ from the repository version.")
        fenced = f.of("fenced")
        if fenced:
            lines.append(f"\n  - The spec says to leave these alone: {_listed(fenced)}.")
            for quote in dict.fromkeys(c.quote for c in fenced):
                lines.append(f"\n    > {quote}")
        unnamed = f.of("unnamed")
        if unnamed:
            lines.append(f"\n  - The spec never mentions these: {_listed(unnamed)}.")
        named = f.of("named")
        if named:
            lines.append("\n  - Named in the spec, so a change is expected: "
                         f"{_listed(named)}.")
        if f.of("top_level"):
            lines.append("\n  - Its imports and other top-level code changed too.")
    return "".join(lines) + "\n"


def event_payload(found: list[FileRewrite]) -> list[dict]:
    return [{"path": f.path, "declarations": f.declarations,
             "fenced": [c.label for c in f.of("fenced")],
             "unnamed": [c.label for c in f.of("unnamed")],
             "named": [c.label for c in f.of("named")],
             "top_level_changed": bool(f.of("top_level")),
             "removed": [c.label for c in f.changed if c.removed]}
            for f in found]
