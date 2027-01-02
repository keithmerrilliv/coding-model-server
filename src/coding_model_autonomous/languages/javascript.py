"""The JavaScript and TypeScript pack: exact-pinned package.json ranges."""
from __future__ import annotations

import json
import os
import re
from typing import Optional

from .base import LanguagePack


# ── Deterministic boilerplate normalization (#3) ─────────────────────────────
#
# Some boilerplate the reviewer checks is fully deterministic — there is exactly
# one correct form — so it should not ride on stochastic generation. The reviewer
# rejects unpinned dependencies (`^`, `~`, `>=` ranges) on sight, and that is the
# single most common, most mechanical FAIL. We pin them ourselves after
# generation rather than hoping every implementer model gets it right every time.

def pin_version(spec: str) -> str:
    """Pin a single dependency version spec to an exact version.

    `^1.2.3` / `~1.2.3` / `>=1.2.3` → `1.2.3`. Leaves already-exact versions,
    and non-semver specs (URLs, `workspace:*`, `*`, git refs) untouched.
    """
    s = spec.strip()
    if s[:1] in "^~><=":
        stripped = s.lstrip("^~><= ")
        if stripped[:1].isdigit():  # only pin when a concrete version remains
            return stripped
    return s


_DEPENDENCY_GROUPS = ("dependencies", "devDependencies",
                      "peerDependencies", "optionalDependencies")


def _repository_ranges(base: Optional[str]) -> dict[str, dict[str, str]]:
    """The dependency specs of the repository's own package.json, by group;
    empty when there is none or it does not parse."""
    try:
        data = json.loads(base) if base else None
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: {n: v for n, v in deps.items() if isinstance(v, str)}
            for key in _DEPENDENCY_GROUPS
            if isinstance(deps := data.get(key), dict)}


def _pin_package_json(content: str,
                      base: Optional[str] = None) -> tuple[str, int, int]:
    """Exact-pin the dependency ranges an attempt introduced:
    ``(content, pinned, kept)``.

    Pinning exists so a new project's installs are reproducible. A range the
    repository's package.json already carries is that repository's policy, and
    an attempt that strips it ships a change nobody asked for. So with *base*
    (the repository version), a dependency whose version is the repository's
    keeps the repository's spelling, even when the model wrote it pinned,
    because the implementer's rules tell it to pin and it cannot know which
    entries were there first. An entry the attempt added, or moved to a
    different version, is the attempt's own and is pinned. ``kept`` counts
    the specs put back to the repository's spelling.
    """
    try:
        data = json.loads(content)
    except ValueError:
        return content, 0, 0  # not valid JSON — leave it for the reviewer to flag
    if not isinstance(data, dict):
        return content, 0, 0
    theirs = _repository_ranges(base)
    pinned = kept = 0
    for key in _DEPENDENCY_GROUPS:
        deps = data.get(key)
        if not isinstance(deps, dict):
            continue
        for name, ver in list(deps.items()):
            if not isinstance(ver, str):
                continue
            existing = theirs.get(key, {}).get(name)
            if existing is not None and pin_version(existing) == pin_version(ver):
                if ver != existing:
                    deps[name] = existing
                    kept += 1
                continue
            exact = pin_version(ver)
            if exact != ver:
                deps[name] = exact
                pinned += 1
    if not pinned and not kept:
        return content, 0, 0
    return json.dumps(data, indent=2) + "\n", pinned, kept


# A jest/vitest/node:test case: `it("…", …)` or `test("…", …)`, including the
# `.only` / `.skip` / `.todo` / `.concurrent` / `.each(table)` variants, at the
# start of a line. The first argument must be a string literal, so a helper
# named `it` called with anything else does not count (DEV-1021).
_JS_TEST_RE = re.compile(
    r"""^[ \t]*(?:it|test)(?:\.(?:only|skip|todo|concurrent|failing))*"""
    r"""(?:\.each\s*(?:\([^\n]*?\)|`[^`]*`))?\s*\(\s*["'`]""",
    re.MULTILINE)


# ESLint's RuleTester registers one test per case object in the `valid` and
# `invalid` lists handed to `.run(...)`; the file itself calls `it` nowhere.
# Every case object carries a `code` property, so that is what is counted. A
# valid case written as a bare string is missed: an undercount, never a zero
# for a file full of tests.
_RULE_TESTER_RE = re.compile(r"\bRuleTester\b")
_RULE_TESTER_CASE_RE = re.compile(r"""^[ \t]*(?:\{[ \t]*)?code[ \t]*:""", re.MULTILINE)


def count_js_tests(source: str) -> int:
    """Test cases declared in a JavaScript/TypeScript test file."""
    count = len(_JS_TEST_RE.findall(source))
    if _RULE_TESTER_RE.search(source):
        count += len(_RULE_TESTER_CASE_RE.findall(source))
    return count


# A file-scope declaration in JavaScript or TypeScript. `export default`
# followed by an anonymous function or class is named "default"; `export
# default <expression>`, `export { … }` and `import` are statements.
_DECLARATION_HEADER_RE = re.compile(
    r"(?:export[ \t]+)?(?P<default>default[ \t]+)?(?:declare[ \t]+)?"
    r"(?:abstract[ \t]+)?(?:async[ \t]+)?"
    r"(?P<kw>function\*?|class|interface|type|enum|namespace|module|const|let|var)"
    r"(?:[ \t]+(?P<name>[A-Za-z_$][\w$]*))?")


class JavaScriptPack(LanguagePack):
    name = "javascript"
    frameworks = frozenset({"jest", "vitest", "node_test"})
    counts_tests = True

    splits_declarations = True
    declaration_lead_prefixes = ("//", "/*", "@")

    def declaration_header(self, line: str) -> Optional[tuple[str, str]]:
        m = _DECLARATION_HEADER_RE.match(line)
        if m is None:
            return None
        kind = m.group("kw").rstrip("*")
        if m.group("name"):
            return kind, m.group("name")
        # Only a default export may be anonymous; `const` with no name is a
        # destructuring statement.
        if m.group("default") and kind in ("function", "class"):
            return kind, "default"
        return None

    def count_tests(self, source: str, path: str = "") -> int:
        return count_js_tests(source)

    # A package-lock.json is routinely the largest file in a repository: one
    # of 252,037 characters, served as protected context, was by itself more
    # than every implementer window but the largest could hold. package.json
    # is NOT here — it is hand-written and names the scripts and dependencies
    # the code relies on.
    generated_files = frozenset({
        "package-lock.json", "npm-shrinkwrap.json", "yarn.lock",
        "pnpm-lock.yaml", "bun.lock", "bun.lockb", "deno.lock",
    })
    # Minified bundles and source maps: build output, one unreadable line each.
    # Source maps are matched with the extension they map, not as a bare
    # `.map` — a game's `level1.map` is data a person wrote.
    generated_suffixes = (".min.js", ".min.mjs", ".min.cjs", ".min.css",
                          ".js.map", ".mjs.map", ".cjs.map", ".css.map")

    def normalize(self, path: str, content: str,
                  base: Optional[str] = None) -> tuple[str, Optional[str]]:
        if os.path.basename(path) != "package.json":
            return content, None
        new_content, pinned, kept = _pin_package_json(content, base)
        if not pinned and not kept:
            return content, None
        did = []
        if pinned:
            did.append(f"pinned {pinned} dependency range(s) to exact versions")
        if kept:
            did.append(f"kept {kept} dependency spec(s) as the repository "
                       f"has them")
        return new_content, f"{path}: {'; '.join(did)}"
