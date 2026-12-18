"""Local static pre-dispatch checks for generated Python.

Two checks. The second, at the end of the module, is the handful of linter
findings that are errors in any Python: a file that does not parse, an
undefined name, a format call short an argument (``lint_errors``).

The first is a **stand-in import**. A generated file wraps an import of the
repository's own code in ``try`` and, in the ``except``, defines the imported
name itself::

    try:
        from .models import ArtifactKind
    except ImportError:
        class ArtifactKind(str):
            CODE = "code"

The repository module is always there, so the handler is dead code in every
real run, and in a test sandbox that is short the module it silently swaps the
real type for a stub: the tests then pass against the stub. Neither the tests
nor a reviewer reading the file reliably see it, and a parser does.

Same stance as the Swift pre-checks: a miss falls through to the tests that
would have run anyway, a false positive rejects working code, so the bar for
firing is high. An optional third-party dependency (``rich``, ``readline``)
is not repository code and is never flagged, an ``except`` that imports the
name from somewhere else is a fallback path and not a stand-in, and so is one
that sets the name to a literal (``None`` for the caller to test, a default
number for a setting).
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import PurePosixPath

KIND_STANDIN_IMPORT = "standin_import"
KIND_LINT_ERROR = "lint_error"

# Ruff rules that name a defect whatever the project's style: syntax errors
# (E9), undefined names (F821 to F823), and string-format calls whose
# arguments do not match their placeholders (F50x, F52x). Style rules, and
# unused imports with them, are the target repository's business.
LINT_RULES = "E9,F821,F822,F823,F50,F52"
LINT_TIMEOUT_S = 20

# Directory names that hold packages without being one, so `import src` or
# `import tests` is not what makes an absolute import a repository import.
_CONTAINER_DIRS = frozenset({"src", "lib", "tests", "test", "scripts", ""})
# What an `except` must catch for the handler to run when the import fails.
_IMPORT_FAILURES = frozenset({"ImportError", "ModuleNotFoundError", "Exception",
                              "BaseException"})


@dataclass(frozen=True)
class Violation:
    """A statically-detected defect, shaped like a compiler diagnostic so the
    build-failure routing reads it as it reads a real one."""
    kind: str
    message: str
    path: str
    line: int

    def error_line(self) -> str:
        return f"{self.path}:{self.line}:1: error: {self.message}"


@dataclass
class PythonPrecheckResult:
    violations: list[Violation] = field(default_factory=list)

    def failed(self) -> bool:
        return bool(self.violations)

    def summary(self) -> str:
        return self.violations[0].message[:200] if self.violations else ""

    def report(self) -> str:
        return "".join(v.error_line() + "\n" for v in self.violations)

    def event_payload(self) -> list[dict]:
        return [{"kind": v.kind, "path": v.path, "line": v.line,
                 "message": v.message, "related": []}
                for v in self.violations]


def repository_packages(paths: list[str]) -> frozenset[str]:
    """Top-level names an absolute import can use to reach the file set: every
    directory on a Python file's path, and each file's own module name."""
    names: set[str] = set()
    for path in paths:
        p = PurePosixPath(path)
        if p.suffix != ".py":
            continue
        names.update(p.parts[:-1])
        names.add(p.stem)
    return frozenset(names - _CONTAINER_DIRS)


def _repository_imports(body: list[ast.stmt],
                        packages: frozenset[str]) -> dict[str, str]:
    """``{bound name: the import as written}`` for the repository imports
    directly in *body*."""
    bound: dict[str, str] = {}
    for stmt in body:
        if isinstance(stmt, ast.ImportFrom):
            top = (stmt.module or "").split(".")[0]
            if stmt.level == 0 and top not in packages:
                continue
            source = "." * stmt.level + (stmt.module or "")
            for alias in stmt.names:
                if alias.name != "*":
                    bound[alias.asname or alias.name] = (
                        f"from {source} import {alias.name}")
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name.split(".")[0] in packages:
                    bound[alias.asname or alias.name.split(".")[0]] = (
                        f"import {alias.name}")
    return bound


def _catches_import_failure(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    types = (handler.type.elts if isinstance(handler.type, ast.Tuple)
             else [handler.type])
    return any(isinstance(t, ast.Name) and t.id in _IMPORT_FAILURES
               for t in types)


def _is_plain_value(value: "ast.expr | None") -> bool:
    """A literal: ``None`` marks the name missing for the caller to test, and
    a number or string is a default for a setting. Neither stands in for
    code, which is what a `def`, a `class` or another object would do."""
    return value is None or isinstance(value, ast.Constant)


def _standins(handler: ast.ExceptHandler,
              imported: dict[str, str]) -> list[tuple[str, int]]:
    """``(name, line)`` for each imported name the handler defines itself."""
    out: list[tuple[str, int]] = []
    for stmt in handler.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if stmt.name in imported:
                out.append((stmt.name, stmt.lineno))
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            if _is_plain_value(stmt.value):
                continue
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id in imported:
                    out.append((target.id, stmt.lineno))
    return out


def standin_imports(files: list[tuple[str, str]],
                    packages: frozenset[str]) -> list[Violation]:
    violations: list[Violation] = []
    for path, content in files:
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(content)
        except (SyntaxError, ValueError):
            continue  # the test run reports a file that does not parse
        for node in ast.walk(tree):
            if not isinstance(node, ast.Try):
                continue
            imported = _repository_imports(node.body, packages)
            if not imported:
                continue
            for handler in node.handlers:
                if not _catches_import_failure(handler):
                    continue
                for name, line in _standins(handler, imported):
                    violations.append(Violation(
                        kind=KIND_STANDIN_IMPORT, path=path, line=line,
                        message=(
                            f"`{name}` is defined here as a stand-in for the "
                            f"repository import `{imported[name]}`. That "
                            f"module is part of this repository and always "
                            f"importable: import it unconditionally and "
                            f"delete the try/except and the stand-in")))
    return violations


def _ruff(path: str, content: str) -> list[dict]:
    """Ruff's findings for one file under ``LINT_RULES``, ignoring any
    project configuration. Empty when ruff is not installed, times out or
    prints something unreadable: the test run still follows."""
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "ruff", "check", "--isolated", "--no-cache",
             "--select", LINT_RULES, "--output-format", "json",
             "--stdin-filename", path, "-"],
            input=content, capture_output=True, text=True, timeout=LINT_TIMEOUT_S)
        found = json.loads(proc.stdout or "[]")
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    return found if isinstance(found, list) else []


def lint_errors(files: list[tuple[str, str]]) -> list[Violation]:
    """A test run finds these only when a test happens to import the file and
    reach the line: an attempt with no test for a module that does not parse
    collected nothing and went to a person (spec_59545b83 retry 2)."""
    violations: list[Violation] = []
    for path, content in files:
        if not path.endswith(".py"):
            continue
        syntax_reported = False
        for d in _ruff(path, content):
            code = str(d.get("code") or "invalid-syntax")
            if code == "invalid-syntax":
                # One broken token cascades into many findings; the first is
                # where the file stops being Python.
                if syntax_reported:
                    continue
                syntax_reported = True
                message = f"the file does not parse: {d.get('message', '')}"
            else:
                message = f"{d.get('message', '')} ({code})"
            violations.append(Violation(
                kind=KIND_LINT_ERROR, message=message, path=path,
                line=int((d.get("location") or {}).get("row") or 1)))
    return violations


def run_python_prechecks(
        generated_files: list[tuple[str, str]],
        context_files: list[tuple[str, str]]) -> PythonPrecheckResult:
    packages = repository_packages(
        [p for p, _ in generated_files] + [p for p, _ in context_files])
    return PythonPrecheckResult(
        lint_errors(generated_files) + standin_imports(generated_files, packages))
