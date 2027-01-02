"""The interface every language pack implements.

Every hook has a neutral default, so a pack overrides only what its language
needs. A hook that returns nothing leaves every prompt and every file set
byte-identical to a pipeline without the pack: that is how a spec in one
language pays nothing for another language's rules.
"""
from __future__ import annotations

from typing import Optional, Protocol

# Design rules (design_testability) a language opts into. A rule runs on a
# design only when EVERY language the design allocates files in opts in, so a
# rule built on one language's conventions never judges another's files.
RULE_EQUATABLE = "equatable"                  # comparisons need Equatable types
RULE_TUPLE_CONFORMANCE = "tuple_conformance"  # tuples conform to no protocol
RULE_COMPLETENESS = "completeness"            # one type per eponymous file
RULE_SEAM_IMPORTS = "seam_imports"            # seams import the code under test
RULE_VALUE_MUTABILITY = "value_mutability"    # a value type's `mutating` contract


class PrecheckResult(Protocol):
    """What a pack's prechecks return; the daemon reads nothing else."""
    violations: list

    def failed(self) -> bool: ...
    def summary(self) -> str: ...
    def report(self) -> str: ...
    def event_payload(self) -> list[dict]: ...


class LanguagePack:
    """One language's knowledge, behind the hooks the pipeline calls."""

    #: The pack's name, as ``languages.PACKS`` keys it.
    name: str = ""
    #: The test frameworks that build and test this language's code.
    frameworks: frozenset[str] = frozenset()
    #: Frameworks of another language that build and run this one's tests too,
    #: as Xcode runs Objective-C tests beside Swift ones.
    also_tested_by: frozenset[str] = frozenset()
    #: The design rules this language opts into (the ``RULE_*`` names).
    design_rules: frozenset[str] = frozenset()
    #: True when every file of a target shares one namespace, so two
    #: attempts' same-named files cannot both be kept in the workspace.
    shares_target_namespace: bool = False
    #: Basenames of files this language's tooling writes and no person edits:
    #: dependency lockfiles. They declare nothing source code can reference,
    #: so a prompt names them and withholds their text
    #: (``languages.is_machine_generated``). Generated SOURCE does not belong
    #: here — a protobuf or codegen output declares types that are in scope,
    #: and hiding it is how a role re-declares one.
    generated_files: frozenset[str] = frozenset()
    #: The same, for files recognised by how their name ends (``.min.js``).
    generated_suffixes: tuple[str, ...] = ()

    def standing_rules(self, paths: list[str]) -> str:
        """A prompt section for a file set that includes this language."""
        return ""

    def target_rules(self, test_strategy: dict) -> str:
        """A prompt section the operator's test_strategy switches on."""
        return ""

    def fix_hint(self, message: str) -> Optional[str]:
        """The one edit a compiler diagnostic *message* asks for."""
        return None

    def run_prechecks(self, files: list[tuple[str, str]],
                      context_files: list[tuple[str, str]],
                      test_strategy: dict) -> Optional[PrecheckResult]:
        """Errors decidable without a toolchain, or None for no checks."""
        return None

    def uncompiled_test_files(self, build_output: str, framework: str,
                              artifact_paths: list[str],
                              cited_paths: list[str]) -> list[str]:
        """The attempt's test files a failed build never reached, so that
        nothing in *build_output* says whether they compile. *cited_paths*
        are the files the build's located diagnostics name. Empty when the
        build got to them, or when this language cannot tell."""
        return []

    def declared_types(self, content: str) -> set[str]:
        """Type names a source file declares at file scope."""
        return set()

    def provided_symbols(self, source: str) -> tuple[frozenset[str], tuple[str, ...]]:
        """What a source file's own imports provide: exact names, and name
        prefixes of APIs too large to list. A call to one is not a missing
        repository symbol."""
        return frozenset(), ()

    # Whether count_tests is implemented. A pack that cannot count reports
    # nothing, rather than a zero it did not measure (DEV-1021, DEV-630).
    counts_tests = False

    def count_tests(self, source: str, path: str = "") -> int:
        """Test declarations in *source*, the text of the file at *path*."""
        return 0

    # Whether declaration_header is implemented. A pack that cannot tell one
    # top-level declaration from the next reports no rewritten declarations,
    # rather than calling a whole file one changed region.
    splits_declarations = False
    #: How a column-0 line starts when it is a comment, attribute or
    #: decorator that belongs to the declaration directly below it.
    declaration_lead_prefixes: tuple[str, ...] = ()

    def declaration_header(self, line: str) -> Optional[tuple[str, str]]:
        """``(kind, name)`` when *line*, which starts at column 0, opens a
        file-scope declaration; None for any other line (an import, a
        statement, a preprocessor line)."""
        return None

    def normalize(self, path: str, content: str,
                  base: Optional[str] = None) -> tuple[str, Optional[str]]:
        """A deterministic boilerplate fix: ``(content, note)``, where a None
        note means the file was left unchanged. *base* is the repository's
        version of the file, or None when it is new or was never fetched; a
        fix that would otherwise rewrite what the repository already had
        reads it."""
        return content, None
