"""Language packs: what the pipeline knows about each language, behind one
interface (:class:`~.base.LanguagePack`).

This package is the one place that decides what language a file, a file set
or a design is in. Everything outside it asks here, then calls the pack's
hooks: standing prompt rules, operator-switched target rules, compiler fix
hints, prechecks, declared types, test counting, normalizers, and the design
rules a language opts into. The kernel and the daemon name no language, so
supporting a new one is a new pack in this package and nothing else.

Test-OUTPUT parsing is deliberately not here. It is keyed by test framework,
not language (one language has jest, vitest and node_test), and it lives in
``diagnostics``, a leaf module that owns those patterns.
"""
from __future__ import annotations

import os
import re
from typing import Optional

from .base import (  # noqa: F401  (re-exported: the interface's names)
    RULE_COMPLETENESS,
    RULE_EQUATABLE,
    RULE_SEAM_IMPORTS,
    RULE_TUPLE_CONFORMANCE,
    RULE_VALUE_MUTABILITY,
    LanguagePack,
    PrecheckResult,
)
from .c_family import CFamilyPack
from .javascript import JavaScriptPack
from .python import PythonPack
from .swift import SwiftPack

#: Every pack, keyed by name. Hooks that combine packs run in this order.
PACKS: dict[str, LanguagePack] = {
    p.name: p for p in (SwiftPack(), PythonPack(), JavaScriptPack(), CFamilyPack())
}

# (extension, language, pack), in precedence order for language_from_paths:
# Objective-C++ is the most specific claim a change surface can make, then
# Objective-C, then Swift. A language is the name retrieval and the plan use;
# a pack is the code that knows it, and one pack can serve several languages.
# None for the language means the extension decides none on its own: a `.h`
# could be C, C++ or Objective-C.
_EXTENSIONS: tuple[tuple[str, Optional[str], Optional[str]], ...] = (
    (".mm", "objective-c++", "c_family"),
    (".m", "objective-c", "c_family"),
    (".swift", "swift", "swift"),
    (".py", "python", "python"),
    (".ts", "typescript", "javascript"), (".tsx", "typescript", "javascript"),
    (".js", "javascript", "javascript"), (".jsx", "javascript", "javascript"),
    (".rs", "rust", None), (".go", "go", None), (".kt", "kotlin", None),
    (".java", "java", None),
    (".cpp", "c++", "c_family"), (".cc", "c++", "c_family"),
    (".cxx", "c++", "c_family"), (".c", "c", "c_family"),
    (".hpp", None, "c_family"), (".hh", None, "c_family"), (".h", None, "c_family"),
)
_PACK_OF_EXTENSION = {ext: pack for ext, _, pack in _EXTENSIONS if pack}

# An extension a pack owns, where it appears in prose (a design's File
# Structure). The trailing \b keeps `.m` from matching `.metal` or `.md`.
_PACK_EXTENSION_IN_TEXT_RE = re.compile(
    r"\.(" + "|".join(sorted((e[1:] for e in _PACK_OF_EXTENSION),
                             key=len, reverse=True)) + r")\b")

# DEV-781: one spelling per language, so the planner's choice of "objc",
# "Obj-C" or "Objective-C" cannot switch retrieval off. Unknown names pass
# through lowercased, and the retrieval gate says "language_not_covered".
_LANGUAGE_ALIASES = {
    "objc": "objective-c", "obj-c": "objective-c", "objectivec": "objective-c",
    "objective c": "objective-c", "objective-c": "objective-c",
    "objc++": "objective-c++", "obj-c++": "objective-c++",
    "objcpp": "objective-c++", "objective c++": "objective-c++",
    "objective-c++": "objective-c++", "objectivec++": "objective-c++",
    "py": "python", "swiftui": "swift",
}


def normalize_language(name: "str | None") -> "str | None":
    """Canonical lowercase language name, or None for empty input."""
    if name is None:
        return None
    key = str(name).strip().lower()
    if not key:
        return None
    return _LANGUAGE_ALIASES.get(key, key)


def _extension(path: str) -> str:
    return os.path.splitext(str(path))[1].lower()


def language_from_paths(paths: "list[str] | None") -> "str | None":
    """The language a set of file paths implies (DEV-781), or None.

    The change surface is the one deterministic signal for Objective-C++:
    a `.mm` file is Objective-C++ by definition, where the prose and the
    planner's guess are not. Used only when the plan does not say.
    """
    exts = {_extension(p) for p in (paths or [])}
    for ext, lang, _ in _EXTENSIONS:
        if lang and ext in exts:
            return lang
    return None


def pack_for_path(path: str) -> Optional[LanguagePack]:
    """The pack that owns a file, by its extension."""
    name = _PACK_OF_EXTENSION.get(_extension(path))
    return PACKS[name] if name else None


def packs_for_paths(paths: "list[str] | None") -> list[LanguagePack]:
    """The packs a file set touches, in registry order."""
    names = {_PACK_OF_EXTENSION.get(_extension(p)) for p in (paths or [])}
    return [p for n, p in PACKS.items() if n in names]


def packs_in_text(text: str) -> list[LanguagePack]:
    """The packs whose file extensions a piece of prose mentions."""
    names = {_PACK_OF_EXTENSION["." + m.lower()]
             for m in _PACK_EXTENSION_IN_TEXT_RE.findall(text or "")}
    return [p for n, p in PACKS.items() if n in names]


def rule_applies(text: str, rule: str) -> bool:
    """True when the files *text* allocates are all in languages that opt
    into *rule*. A design that names no known language gets no
    language-specific rule: silence is the safe side of a design check."""
    packs = packs_in_text(text)
    return bool(packs) and all(rule in p.design_rules for p in packs)


def path_opts_in(path: str, rule: str) -> bool:
    """True when the language of the file at *path* opts into *rule*."""
    pack = pack_for_path(path)
    return bool(pack and rule in pack.design_rules)


def pack_for_framework(framework: "str | None") -> Optional[LanguagePack]:
    """The pack whose code a test framework builds and tests."""
    fw = str(framework or "").lower()
    return next((p for p in PACKS.values() if fw in p.frameworks), None)


def count_tests_in(path: str, source: str, framework: "str | None") -> int:
    """Test declarations in one file that *framework* would run: by the rules
    of the file's own language where the framework runs that one too, and by
    those of the framework's language otherwise."""
    fw = str(framework or "").lower()
    own = pack_for_path(path)
    pack = own if own and fw in own.also_tested_by else pack_for_framework(fw)
    return pack.count_tests(source, path) if pack else 0


def render_rules(paths: "list[str]") -> str:
    """Every standing rules section the file set's languages carry, or ""
    so a prompt without them stays byte-identical."""
    return "".join(p.standing_rules(paths) for p in packs_for_paths(paths))


def render_target_rules(test_strategy: "dict | None") -> str:
    """Every rules section the operator's test_strategy switches on."""
    ts = test_strategy if isinstance(test_strategy, dict) else {}
    return "".join(p.target_rules(ts) for p in PACKS.values())


def fix_hint(message: str) -> Optional[str]:
    """The one edit a compiler diagnostic asks for, from whichever pack
    recognises it, or None."""
    for p in PACKS.values():
        hint = p.fix_hint(message)
        if hint:
            return hint
    return None


def declared_types(path: str, content: str) -> set[str]:
    """Type names *content* declares at file scope, per its language."""
    pack = pack_for_path(path)
    return pack.declared_types(content) if pack else set()


def provided_symbols(path: str, source: str) -> tuple[frozenset[str], tuple[str, ...]]:
    """What the file's own imports provide, per its language: exact names
    and name prefixes."""
    pack = pack_for_path(path)
    return pack.provided_symbols(source) if pack else (frozenset(), ())


# Lockfiles of ecosystems that have no pack. Like the packless rows of
# _EXTENSIONS, the names are known here because a repository in any language
# can carry them; a pack that arrives for one of these takes its row with it.
_PACKLESS_GENERATED_FILES = frozenset({
    "Cargo.lock",                 # Rust
    "go.sum",                     # Go (go.mod is hand-written and stays shown)
    "Gemfile.lock",               # Ruby
    "composer.lock",              # PHP
    "gradle.lockfile",            # JVM
    "packages.lock.json",         # .NET
    "pubspec.lock",               # Dart
    "mix.lock",                   # Elixir
    "flake.lock",                 # Nix
})


def is_machine_generated(path: str) -> bool:
    """True for a lockfile or build output: a file tooling writes, no person
    edits, and no source file can reference anything in.

    Decided by NAME alone, and by every pack rather than the one that owns
    the extension: a Swift project's web client still has a package-lock.json,
    and `.json` or `.lock` belongs to no language. The match is on the exact
    basename, so `locks/Cargo.lock.md` or a `package-lock.json.ts` is not one.
    """
    base = os.path.basename(path.replace("\\", "/"))
    if base in _PACKLESS_GENERATED_FILES:
        return True
    lowered = base.lower()
    return any(base in p.generated_files
               or lowered.endswith(p.generated_suffixes)
               for p in PACKS.values())


def normalize_file(path: str, content: str,
                   base: Optional[str] = None) -> tuple[str, list[str]]:
    """Every pack's deterministic fix applied to one file: the new content
    and a note per change. *base* is the repository's version of the file."""
    notes: list[str] = []
    for p in PACKS.values():
        content, note = p.normalize(path, content, base)
        if note:
            notes.append(note)
    return content, notes
