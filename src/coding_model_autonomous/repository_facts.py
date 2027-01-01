"""What the target repository already says about its own runtime (DEV-1236).

A spec that names no version makes the planner ask for one, and the spec then
waits for a person while the repository holds the answer in a file. This reads
the files that declare a runtime out of the repository's git directory and
hands the planner the values, so the planner's rule about versions can apply
to something real.

Standard library only. A file that cannot be read is as good as missing: the
planner is told nothing rather than something guessed.
"""
from __future__ import annotations

import json
import re
import subprocess
from typing import Optional

# What the planner is told when the repository names no runtime. Also the
# value the planner writes itself when there is no section to copy from, so
# the two spellings must stay the same string.
UNSAID = "as the repository has it"

# A value from a file goes into a prompt, and a file can hold anything, so the
# text is only believed when every character of it is one a version range is
# written with. A sentence aimed at the model fails here.
_SAFE_VALUE_RE = re.compile(r"^[A-Za-z0-9_.<>!=^~|*, \-]{1,40}$")

# A whole file holding only a version: `22`, `20.11.1`, `3.12`.
_VERSION_RE = re.compile(r"^\d+(\.\d+)*$")

# `requires-python` is read with a pattern and not with a TOML parser, which
# this repository's oldest supported interpreter does not have. Both kinds of
# quote are accepted, as both appear in real projects.
_REQUIRES_PYTHON_RE = re.compile(
    r"""^[ \t]*requires-python[ \t]*=[ \t]*(["'])(.+?)\1[ \t]*$""",
    re.MULTILINE)

# With or without a space after the colon; both spellings are in the wild.
_SWIFT_TOOLS_RE = re.compile(r"//[ \t]*swift-tools-version:[ \t]*(\d[\d.]{0,9})(?![\w.])")

# No version file is big. A repository that says otherwise is read as silent
# rather than pulled into the daemon's memory.
_MAX_BYTES = 2_000_000


def _ref_is_usable(ref: object) -> bool:
    """True when *ref* is a branch, tag or commit name worth passing to git.

    The ref comes from a plan a model wrote. Interpolated into
    `git show <ref>:<path>` a value starting with "-" is parsed as an option,
    and whitespace or control characters are never part of a ref name.
    """
    if not isinstance(ref, str) or not ref:
        return False
    if ref.startswith("-"):
        return False
    return not any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7f for c in ref)


def _read(source: str, ref: str, path: str) -> Optional[str]:
    """One file of *source* at *ref*, as text, or None.

    `--end-of-options` and a list argument, never a shell: the path is ours
    and the ref is checked, and a repository file is not a command line.
    """
    try:
        proc = subprocess.run(
            ["git", "--git-dir", source, "show", "--end-of-options",
             f"{ref}:{path}"],
            capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        return proc.stdout[:_MAX_BYTES].decode("utf-8")
    except UnicodeDecodeError:
        return None


def _version_only(text: str) -> Optional[str]:
    """The version a version file holds, without a leading `v`, or None."""
    version = text.strip()
    if version.startswith("v"):
        version = version[1:]
    return version if _VERSION_RE.match(version) else None


def _node(source: str, ref: str) -> Optional[str]:
    """What the repository says about Node, or None."""
    held = _read(source, ref, ".nvmrc")
    if held is not None:
        version = _version_only(held)
        if version is not None:
            return f"Node {version} (.nvmrc)"
    raw = _read(source, ref, "package.json")
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None  # a broken package.json says nothing
    if not isinstance(parsed, dict):
        return None
    engines = parsed.get("engines")
    if not isinstance(engines, dict):
        return None
    declared = engines.get("node")
    if not isinstance(declared, str) or not _SAFE_VALUE_RE.match(declared):
        return None
    return f"Node {declared} (package.json)"


def _python(source: str, ref: str) -> Optional[str]:
    """What the repository says about Python, or None."""
    held = _read(source, ref, ".python-version")
    if held is not None:
        version = _version_only(held)
        if version is not None:
            return f"Python {version} (.python-version)"
    raw = _read(source, ref, "pyproject.toml")
    if raw is None:
        return None
    match = _REQUIRES_PYTHON_RE.search(raw)
    if match is None:
        return None
    declared = match.group(2)
    if not _SAFE_VALUE_RE.match(declared):
        return None
    return f"Python {declared} (pyproject.toml)"


def _swift(source: str, ref: str) -> Optional[str]:
    """What the repository says about Swift, or None."""
    manifest = _read(source, ref, "Package.swift")
    if manifest is None:
        return None
    match = _SWIFT_TOOLS_RE.search(manifest)
    if match is None:
        return None
    return f"Swift tools {match.group(1)} (Package.swift)"


def runtime(source: Optional[str], ref: str) -> str:
    """Every runtime *source* declares at *ref*, or :data:`UNSAID`.

    *source* is a bare git directory on this host, or None when the repository
    is not here at all; *ref* is a branch, tag or commit. The found runtimes are
    named in one fixed order (Node, Python, Swift), joined by a comma and a
    space, each with the file it was read from so the planner can show its
    work. A repository that is not here, a ref that is not there, a file that
    does not read and a file that names nothing are all the same answer: the
    planner is told nothing and keeps its own rule.
    """
    if not source or not _ref_is_usable(ref):
        return UNSAID
    found = [text for text in (_node(source, ref), _python(source, ref),
                               _swift(source, ref)) if text]
    return ", ".join(found) if found else UNSAID
