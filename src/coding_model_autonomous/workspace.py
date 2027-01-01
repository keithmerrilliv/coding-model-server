"""Artifact ledger — the one door every artifact write goes through (DEV-642).

Phase 1 of the pipeline-kernel refactor. Before it, the daemon wrote
artifacts through sixteen ad-hoc calls, none of which knew who had produced
the file already there, what the repository version looked like, or what
the build check had certified. That is how run 17 shipped a 6-line reviewer
stub over a 419-line test suite (DEV-602), how run 21 offered a 61-line
daemon in place of 6,130 lines with green tests (DEV-636), and how run 21's
synthesis prompt carried 79 sandbox-overlay files as "attempt code"
(DEV-639).

``ArtifactLedger.write`` is now the only way a role's output reaches the
workspace. Every write records role, kind, retry, sha256, size and the design
digest it was written against, both in the artifacts table and in a sidecar
``ledger.json`` that survives retry cleanup and is copied into every
``retry_history`` snapshot — so the synthesis corpus can be built from what
each attempt actually wrote. Four guards run before the bytes land. Two judge
the PATH and apply to every artifact kind:

* **collision** — a role writing at a path another role produced (and whose
  content is still on disk) is handled by policy: ``rename`` (default) moves
  the write to a sibling path that keeps test discovery working, ``refuse``
  drops it. Synthesis and its repair round may supersede implementer output;
  that is what they exist for.
* **placeholder** — a path that is one of the prompt's own format examples
  (``path``, ``...``, ``another/file.py``, ``relative/path/to/file.ext``) is
  not a file; run 25's synthesis landed four of them as artifacts (DEV-646).

The remaining two read the content, and they read it as CODE — both count
declarations — so they run for ``ArtifactKind.CODE`` only (DEV-647):

* **emptying** — replacing a file that has declarations with one that has
  none is refused for every role (DEV-602 fix 3, DEV-573's stub class).
* **shrink** — when the repository version of a path is known (recorded
  whenever a role's existing-file fetch returned it), a write with fewer than
  ``SHRINK_REFUSE_RATIO`` of its lines AND declarations is refused (DEV-636).

Refusals and renames are returned as ``WriteOutcome`` values and persisted as
ledger entries, so the caller can put them on the gate and the event.
Diagnostics (test output, failure reports, build logs) go through ``note``:
traversal-protected, unguarded, unrecorded — they are not artifacts.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import stat as _stat
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Optional

from . import languages
from .models import ArtifactKind
from .plan_paths import is_placeholder

logger = logging.getLogger("orchestrator.workspace")


def is_git_control_path(rel_path: str) -> bool:
    """True when any component of *rel_path* names git's control directory.

    Delivery copies artifacts into a clone of the target repository, where a
    file under ``.git/`` is not content but configuration: ``.git/config``
    can name a command (``core.fsmonitor``, an alias, a hook path) that git
    then runs as the daemon user, outside the test sandbox. Artifact paths
    are chosen by a model, so the name is refused wherever a path is taken.

    Matched the way git itself matches it on the filesystems that fold names:
    case-insensitively, ignoring the trailing dots and spaces NTFS drops, and
    including NTFS's short name ``GIT~1`` — the checkout that receives the
    branch may be on one of those even though this host is not.

    Only the directory is control. ``.gitignore``, ``.gitattributes``,
    ``.gitmodules`` and ``.github/`` are ordinary tracked content: none of
    them can make git execute anything without configuration that lives in
    ``.git/config`` or the user's own config, and they reach the operator as
    a reviewable diff on the pipeline branch.
    """
    for part in rel_path.replace("\\", "/").split("/"):
        folded = part.rstrip(". ").lower()
        if folded in (".git", "git~1"):
            return True
    return False


def symlink_in_path(spec_dir: Path, rel_path: str) -> "str | None":
    """The first component of *rel_path* under *spec_dir* that is a symlink
    (as a spec-relative path), or None when every existing component is real.

    The test sandbox binds the workspace read-write, so code under test can
    replace an artifact — or a directory above it — with a link to anything
    the daemon can read. Whoever reads an artifact on the daemon's behalf
    (hashing, the reviewer prompt, delivery) asks this first and treats a
    link as a refusal, never as the file it points at.
    """
    current = spec_dir
    walked: list[str] = []
    for part in PurePosixPath(rel_path).parts:
        current = current / part
        walked.append(part)
        if os.path.islink(current):
            return "/".join(walked)
    return None


def read_bytes_nofollow(path: Path) -> bytes:
    """Read *path* refusing a symlink at the final component (OSError/ELOOP).

    The check in :func:`symlink_in_path` and the read are two system calls;
    O_NOFOLLOW makes the read itself refuse a link swapped in between them.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as fh:
        return fh.read()


# ── copies out of a directory sandboxed code could write (DEV-1003) ─────────
# spec_dir is bound read-write into the test sandbox, so after any test run it
# may hold symlinks that model-written code planted, pointing anywhere on the
# host. Host-side code that snapshots, cleans or overlays spec_dir must not
# follow them: a followed link turns "copy this attempt into retry_history"
# into "write ~/.bashrc" and "clear the overlay" into "delete the live repo".
# These copy links as nothing (skipped and reported), never through.

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def ensure_real_dir(path: Path) -> Path:
    """Make *path* a real directory: a symlink in its place is removed (the
    link, not its target) before the directory is created. Returns *path*."""
    if path.is_symlink():
        logger.warning("removed symlink %s -> %s planted where a directory "
                       "belongs (DEV-1003)", path, os.readlink(path))
        path.unlink()
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise OSError(f"{path} is not a real directory")
    return path


def copy_file_nofollow(src: Path, dst: Path) -> None:
    """Copy one regular file, refusing a symlink at either end (OSError).

    A symlink already at *dst* is removed first: writing through it would
    land wherever it points. Both opens carry O_NOFOLLOW so a link swapped in
    between the check and the open is refused, not followed."""
    if dst.is_symlink():
        dst.unlink()
    fd_in = os.open(src, os.O_RDONLY | _NOFOLLOW)
    try:
        st = os.fstat(fd_in)
        if not _stat.S_ISREG(st.st_mode):
            raise OSError(f"{src} is not a regular file")
        fd_out = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW,
                         st.st_mode & 0o777)
        try:
            while chunk := os.read(fd_in, 1 << 20):
                os.write(fd_out, chunk)
        finally:
            os.close(fd_out)
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)
    finally:
        os.close(fd_in)


def copy_tree_nofollow(src: Path, dst: Path,
                       skip: "Iterable[str]" = ()) -> list[str]:
    """Copy *src* into *dst* (merged into anything already there), copying
    regular files and real directories only. Symlinks and special files are
    skipped and returned, relative to *src*, so the caller can report them.
    Top-level names in *skip* are left out."""
    skipped: list[str] = []
    skip = set(skip)
    ensure_real_dir(dst)

    def walk(s: Path, d: Path, rel: str) -> None:
        with os.scandir(s) as it:
            entries = sorted(it, key=lambda e: e.name)
        for e in entries:
            if not rel and e.name in skip:
                continue
            r = f"{rel}{e.name}"
            if e.is_symlink():
                skipped.append(r)
            elif e.is_dir(follow_symlinks=False):
                target = d / e.name
                ensure_real_dir(target)
                walk(Path(e.path), target, r + "/")
            elif e.is_file(follow_symlinks=False):
                copy_file_nofollow(Path(e.path), d / e.name)
            else:
                skipped.append(r)

    if src.is_symlink():
        return ["."]
    walk(src, dst, "")
    return skipped


def scrub_escaping_symlinks(root: Path) -> list[str]:
    """Remove every symlink under *root* whose target resolves outside it, and
    return them (relative to *root*). Runs when a sandboxed process exits
    (DEV-1003), so host code that later writes or copies into *root* cannot be
    steered outside it. A link that stays inside *root*, such as npm's
    node_modules/.bin, can only reach files the sandbox could already write,
    and is kept. Directories are walked without following links."""
    removed: list[str] = []
    try:
        base = root.resolve(strict=True)
    except OSError:
        return removed
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in [*dirnames, *filenames]:
            p = Path(dirpath) / name
            if not p.is_symlink():
                continue
            target = Path(os.path.realpath(p))
            if target == base or base in target.parents:
                continue
            try:
                p.unlink()
            except OSError as exc:
                logger.warning("could not remove escaping symlink %s: %s", p, exc)
                continue
            removed.append(p.relative_to(root).as_posix())
    if removed:
        logger.warning("removed %d symlink(s) pointing outside %s after a "
                       "sandboxed run (DEV-1003): %s", len(removed), root,
                       ", ".join(removed[:8]) + (" …" if len(removed) > 8 else ""))
    return removed


def write_text_nofollow(path: Path, text: str) -> None:
    """Write *text* to *path*, removing a symlink in its place first and
    refusing (O_NOFOLLOW) one swapped in before the open (DEV-1003)."""
    if path.is_symlink():
        path.unlink()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)


def artifact_path(spec_dir: Path, rel_path: str) -> Path:
    """Resolve a spec-relative artifact path, rejecting traversal and git's
    control directory (see :func:`is_git_control_path`).

    Strips leading ``/`` so models can't write absolute paths (Python's
    ``Path / "/abs"`` would discard the left operand). Then resolves
    symlinks and checks the result is still under ``spec_dir``.

    Uses Path.is_relative_to (not str.startswith): the latter would treat
    /work/abc-evil/x as nested under /work/abc, so a sibling-prefix dir
    escape would not be caught. is_relative_to compares path components.

    Every write goes through the ledger below; this is public so a caller
    that needs to *read* what is currently at a path — the pre-repair
    snapshot — resolves it the same way the write will.
    """
    # Strip leading slashes only — do NOT use lstrip("./") which eats
    # individual chars and would normalize "../../../x" into "x".
    while rel_path.startswith("/"):
        rel_path = rel_path[1:]
    spec_root = spec_dir.resolve()
    abs_path = (spec_dir / rel_path).resolve()
    if not abs_path.is_relative_to(spec_root):
        raise ValueError(f"Path traversal rejected: {rel_path}")
    # Both spellings: the path as asked for, and what it resolves to — a
    # directory link inside the workspace must not smuggle the name past.
    if is_git_control_path(rel_path) or is_git_control_path(
            abs_path.relative_to(spec_root).as_posix()):
        raise ValueError(f"git control path rejected: {rel_path}")
    return abs_path


# Keywords for declaration detection (line-start scan)
_DECLARATION_KEYWORDS = ("async def", "def", "class", "func", "struct", "@Test")


def _count_declarations(content: str) -> int:
    """Count code declarations in *content* using line-start keyword scan."""
    count = 0
    for line in content.splitlines():
        stripped = line.lstrip()
        if not stripped:
            continue
        for kw in sorted(_DECLARATION_KEYWORDS, key=len, reverse=True):
            if stripped.startswith(kw):
                # Ensure whole-word match (not followed by alphanumeric or underscore)
                end_idx = len(kw)
                if end_idx < len(stripped):
                    nxt = stripped[end_idx]
                    if nxt.isalnum() or nxt == "_":
                        continue
                count += 1
                break
    return count

LEDGER_FILE = "ledger.json"

# What the pipeline itself keeps at the top of a spec's folder: never an
# attempt's output, whatever reads the folder as one (DEV-639, DEV-987), and
# never written over a repository (DEV-1225).
RUN_RECORDS: frozenset[str] = frozenset({
    "spec.md", "plan.yaml", "design.md", "complexity.json", "context.json",
    LEDGER_FILE, "manifest.json", "tested_manifest.json", "delivery_base.json",
    "delivery_report.md", "review_report.md", "failure_report.md",
    "implementer_response.md", "test_output.txt", "build_check_output.txt",
    "build_failure.txt", "build_warnings.txt", "existing_test_failures.txt",
    "design_review.md", "design_review_feedback.md", "human_design_feedback.md",
    "reviewer_failed_response.txt",
})


class CollisionPolicy(str, Enum):
    RENAME = "rename"
    REFUSE = "refuse"


def _policy_from_env() -> CollisionPolicy:
    raw = os.getenv("AUTONOMOUS_COLLISION_POLICY", "rename").strip().lower()
    try:
        return CollisionPolicy(raw)
    except ValueError:
        logger.warning("AUTONOMOUS_COLLISION_POLICY=%r is not rename|refuse — "
                       "using rename", raw)
        return CollisionPolicy.RENAME


COLLISION_POLICY = _policy_from_env()
# A write is a shrink when its lines AND declarations are both below this
# fraction of the repository version's (DEV-636: 61 lines for 6,130).
SHRINK_REFUSE_RATIO = float(os.getenv("AUTONOMOUS_SHRINK_REFUSE_RATIO", "0.25"))
# Baselines smaller than this are never shrink-checked — a 12-line file
# rewritten as 3 lines is an edit, not a stub.
SHRINK_MIN_BASELINE_LINES = int(os.getenv("AUTONOMOUS_SHRINK_MIN_BASELINE_LINES", "40"))

# Roles whose output legitimately replaces another role's at the same path.
# Synthesis merges the implementer's attempts; the repair round patches the
# synthesis. Everything else at a foreign path is a collision.
_MAY_SUPERSEDE: dict[str, frozenset[str]] = {
    "synthesizer": frozenset({"implementer", "synthesizer", "synthesis_repair"}),
    "synthesis_repair": frozenset({"implementer", "synthesizer", "synthesis_repair"}),
}

ACTION_WRITTEN = "written"
ACTION_RENAMED = "renamed"
ACTION_RESTORED = "restored"
REFUSED_COLLISION = "refused_collision"
REFUSED_EMPTYING = "refused_emptying"
REFUSED_SHRINK = "refused_shrink"
REFUSED_PLACEHOLDER = "refused_placeholder"
REFUSED_GIT_CONTROL = "refused_git_control"
REFUSALS = (REFUSED_COLLISION, REFUSED_EMPTYING, REFUSED_SHRINK, REFUSED_PLACEHOLDER,
            REFUSED_GIT_CONTROL)
_LANDED = (ACTION_WRITTEN, ACTION_RENAMED, ACTION_RESTORED)

# Placeholder path detection constants and predicate.
_PLACEHOLDER_NAMES = frozenset({"path", "file", "filename", "filepath"})
_PLACEHOLDER_PREFIXES = ("path/to/", "another/file", "relative/path", "your/file")


def is_placeholder_path(rel_path: str) -> bool:
    """Return True if rel_path matches a prompt-format placeholder pattern.

    Rules 6-7 added per DEV-655 (DEV-656)."""
    p = rel_path.strip()
    # Rule 1: empty string
    if not p:
        return True
    # Rule 2: all-dots with >=3 characters (e.g., '...')
    if len(p) >= 3 and all(c == '.' for c in p):
        return True
    # Compute low: lowercase, strip leading '/', then strip './' prefix
    low = p.lower().lstrip('/')
    while low.startswith('./'):
        low = low[2:]
    # Rule 3: starts with any known placeholder prefix
    for pref in _PLACEHOLDER_PREFIXES:
        if low.startswith(pref):
            return True
    # Compute base: segment after last '/' (or whole low if no '/')
    base = low.rsplit('/', 1)[-1]
    # Rule 4: bare placeholder name (no '.', in _PLACEHOLDER_NAMES)
    if '.' not in base and base in _PLACEHOLDER_NAMES:
        return True
    # Rule 5: ends with '.ext'
    if base.endswith('.ext'):
        return True
    # Rule 6: format placeholder — contains '{' or '}'
    if '{' in p or '}' in p:
        return True
    # Rule 7: glob metacharacter — contains '*', '?', or '['
    if '*' in p or '?' in p or '[' in p:
        return True
    # Rule 8: the plan's own markers — `<source files>`, `TBD`, `n/a`, `none`
    # (DEV-601). One vocabulary for "something goes here" (DEV-838); the
    # ledger adds its write-only rules above, since a glob is a fine plan
    # input but never a file.
    return is_placeholder(p)


def _with_trailing_newline(content: str) -> str:
    """Ensure content ends with a newline, unless it's empty."""
    if not content or content.endswith('\n'):
        return content
    return content + '\n'


def sha256_text(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()


def _line_count(content: str) -> int:
    return len(content.splitlines())


def design_digest_of(spec_dir: Path) -> str:
    """sha1[:12] of design.md — the same digest retry_policy stamps on
    snapshots, so ledger entries and DEV-553's staleness check agree."""
    design = spec_dir / "design.md"
    if not design.is_file():
        return ""
    try:
        return hashlib.sha1(design.read_bytes()).hexdigest()[:12]
    except OSError:
        return ""


@dataclass
class Entry:
    """One write (landed or refused), as persisted in ledger.json."""
    path: str                 # where it landed, or the requested path when refused
    role: str
    kind: str
    action: str
    sha256: str
    lines: int
    decls: int
    retry: int = 0
    task_id: Optional[str] = None
    design_digest: str = ""
    requested: Optional[str] = None   # original path when renamed/refused
    prior_role: Optional[str] = None
    detail: str = ""
    at: str = ""

    @property
    def landed(self) -> bool:
        return self.action in _LANDED


@dataclass
class Baseline:
    """The repository version of a path at base_ref, as a role fetched it."""
    path: str
    sha256: str
    lines: int
    decls: int


@dataclass
class WriteOutcome:
    requested: str
    path: Optional[str]       # None when refused
    action: str
    role: str
    prior_role: Optional[str] = None
    detail: str = ""
    sha256: Optional[str] = None
    # A refused write whose bytes equal the version already there (DEV-738).
    identical: bool = False

    @property
    def ok(self) -> bool:
        return self.path is not None

    @property
    def refused(self) -> bool:
        return self.action in REFUSALS

    def describe(self) -> str:
        if self.action == ACTION_RENAMED:
            return (f"`{self.requested}` was produced by the {self.prior_role}; "
                    f"the {self.role}'s version was written as `{self.path}` "
                    f"instead (collision policy: rename)")
        if self.action == REFUSED_PLACEHOLDER:
            return (f"`{self.requested}` is not a file path — REFUSED "
                    f"({self.detail})")
        if self.action == REFUSED_GIT_CONTROL:
            return (f"`{self.requested}` is inside git's control directory — "
                    f"REFUSED ({self.detail})")
        if self.action == REFUSED_COLLISION:
            # The reason is the useful half and there are now three of them
            # (the refuse policy, an occupied containment path, and DEV-738's
            # identical discard); the bare policy name is the fallback.
            return (f"`{self.requested}` was produced by the {self.prior_role}; "
                    f"the {self.role}'s version was REFUSED "
                    f"({self.detail or 'collision policy: refuse'})")
        if self.action == REFUSED_EMPTYING:
            return (f"`{self.requested}`: the {self.role}'s version has no "
                    f"declarations where the current file has some — REFUSED "
                    f"({self.detail})")
        if self.action == REFUSED_SHRINK:
            return (f"`{self.requested}`: the {self.role}'s version is a fraction "
                    f"of the repository file — REFUSED ({self.detail})")
        return f"`{self.path}` written by the {self.role}"


# Where a contained artifact goes when a sibling rename would be compiled.
# Nothing under this prefix is a source directory of any target, so the copy
# is preserved for inspection and participates in no build.
CONTAINED_DIR = "_contained"


def shares_namespace_per_target(rel_path: str) -> bool:
    """True when a sibling copy of *rel_path* would redeclare its contents.

    Files of a language whose build target is one namespace cannot coexist
    in the same directory no matter what they are called (DEV-738). A sibling
    rename is containment only where the copy is independently loadable; for
    these it is a guaranteed redeclaration. The language pack says which
    languages those are (``shares_target_namespace``).
    """
    pack = languages.pack_for_path(rel_path)
    return bool(pack and pack.shares_target_namespace)


def renamed_path(rel_path: str, role: str) -> str:
    """Containment path for a colliding write.

    A sibling rename where the copy is independently loadable:
    ``tests/test_x.py`` → ``tests/test_reviewer_x.py`` (pytest collects
    ``test_*.py`` only, so the reviewer's version still runs under its own
    module name).

    DEV-738: it used to do the same for Swift, on the reasoning that "Swift
    does not care what the file is called, only which target dir it is in".
    The first half is true and the second is the bug — renaming the FILE does
    not rename the TYPE inside it. Run 43's reviewer re-emitted the
    implementer's ``AudioscapeStateTests.swift`` and the rename put a second
    ``final class AudioscapeStateTests`` in the same target, which is
    ``invalid redeclaration`` and cost an attempt that had already compiled,
    passed 47 tests and been approved at the human gate. Worse, the directory
    was a ``PBXFileSystemSynchronizedRootGroup``, where every file is compiled
    and there is no membership list to leave the copy out of. So for those
    languages the copy goes under ``_contained/`` instead, which no target
    compiles.
    """
    p = PurePosixPath(rel_path)
    name = p.name
    if name.startswith("test_"):
        new = f"test_{role}_{name[len('test_'):]}"
    else:
        new = f"{role}_{name}"
    sibling = p.with_name(new)
    if shares_namespace_per_target(rel_path):
        return str(PurePosixPath(CONTAINED_DIR) / role / p)
    return str(sibling)


class ArtifactLedger:
    """Per-spec record of every artifact write, and the guards on the door."""

    def __init__(self, db: Any, spec_id: str, spec_dir: Path, *,
                 policy: "CollisionPolicy | None" = None) -> None:
        self.db = db
        self.spec_id = spec_id
        self.spec_dir = Path(spec_dir)
        self.policy = policy or COLLISION_POLICY
        self.entries: list[Entry] = []
        self.baselines: dict[str, Baseline] = {}
        self.outcomes: list[WriteOutcome] = []   # this instance's writes, in order
        self._load()

    @classmethod
    def open(cls, db: Any, spec: Any, spec_dir: "Path | None" = None,
             **kw: Any) -> "ArtifactLedger":
        return cls(db, spec.id, spec_dir or db.spec_dir(spec.id), **kw)

    # ── persistence ──────────────────────────────────────────────────────────

    @property
    def path(self) -> Path:
        return self.spec_dir / LEDGER_FILE

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text())
            self.entries = [Entry(**e) for e in data.get("entries", [])]
            self.baselines = {p: Baseline(**b) for p, b in
                              (data.get("baselines") or {}).items()}
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("spec %s: %s unreadable (%s) — starting an empty "
                           "ledger; prior writes will not be seen as producers",
                           self.spec_id, LEDGER_FILE, exc)
            self.entries, self.baselines = [], {}

    def _save(self) -> None:
        payload = {"entries": [asdict(e) for e in self.entries],
                   "baselines": {p: asdict(b) for p, b in self.baselines.items()}}
        try:
            self.spec_dir.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(payload, indent=1))
        except OSError as exc:
            logger.error("spec %s: could not persist %s: %s",
                         self.spec_id, LEDGER_FILE, exc)

    # ── baselines (the repository version) ───────────────────────────────────

    def record_baseline(self, files: Iterable[tuple[str, str]]) -> int:
        """Remember what the repository holds at these paths (from a fetch)."""
        n = 0
        for rel_path, content in files:
            if not isinstance(content, str):
                continue
            self.baselines[rel_path] = Baseline(
                rel_path, sha256_text(content), _line_count(content),
                _count_declarations(content))
            n += 1
        if n:
            self._save()
        return n

    def baseline(self, rel_path: str) -> "Baseline | None":
        return self.baselines.get(rel_path)

    # ── producers ────────────────────────────────────────────────────────────

    def _disk_sha(self, rel_path: str) -> "str | None":
        try:
            p = artifact_path(self.spec_dir, rel_path)
        except ValueError:
            return None
        if not p.is_file():
            return None
        try:
            return hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            return None

    def producer(self, rel_path: str) -> "Entry | None":
        """The entry whose bytes are currently at *rel_path*, if any.

        A file that was wiped by retry cleanup, or changed by something the
        ledger never saw, has no producer — nobody's work is at stake there.
        """
        on_disk = self._disk_sha(rel_path)
        if on_disk is None:
            return None
        for e in reversed(self.entries):
            if e.path == rel_path and e.landed:
                return e if e.sha256 == on_disk else None
        return None

    # ── the door ─────────────────────────────────────────────────────────────

    def write(self, rel_path: str, content: str, *, role: str,
              kind: ArtifactKind = ArtifactKind.CODE,
              task_id: "str | None" = None, retry: int = 0) -> WriteOutcome:
        """Write one artifact, subject to the guards. Never raises on a guard;
        a traversal path raises ValueError like artifact_path always did."""
        # Apply trailing newline normalization as the first step.
        content = _with_trailing_newline(content)

        target = rel_path
        prior = self.producer(rel_path)
        prior_role = prior.role if prior else None
        outcome: "WriteOutcome | None" = None

        # 0. placeholder — the prompt's own format examples, never a real file.
        if is_placeholder_path(rel_path):
            outcome = WriteOutcome(
                rel_path, None, REFUSED_PLACEHOLDER, role,
                prior_role, detail="a placeholder from the prompt's "
                                   "format examples, not a file")

        # 0b. git's control directory — refused here, as a recorded outcome
        # the role is told about, so artifact_path's ValueError below stays
        # the backstop rather than the thing that ends the pass.
        if outcome is None and is_git_control_path(rel_path):
            outcome = WriteOutcome(
                rel_path, None, REFUSED_GIT_CONTROL, role, prior_role,
                detail="`.git/` holds repository configuration, never a "
                       "deliverable file")

        # 1. collision — someone else's work is at this path.
        if outcome is None and prior is not None and prior.role != role \
                and prior.role not in _MAY_SUPERSEDE.get(role, frozenset()):
            if prior.sha256 == sha256_text(content):
                # DEV-738: the two versions are the same bytes, so there is
                # nothing to contain — the later role agreed with the earlier
                # one exactly. Containing it anyway manufactures a second copy
                # of every declaration in it, which is what broke run 43: the
                # reviewer re-emitted the implementer's test file unchanged and
                # the copy failed the build the original had just passed.
                outcome = WriteOutcome(
                    rel_path, None, REFUSED_COLLISION, role, prior_role,
                    detail=(f"byte-identical to the {prior.role}'s version — "
                            f"discarded rather than contained"),
                    identical=True)
            elif self.policy is CollisionPolicy.RENAME:
                candidate = renamed_path(rel_path, role)
                other = self.producer(candidate)
                if other is not None and other.role != role:
                    outcome = WriteOutcome(rel_path, None, REFUSED_COLLISION, role,
                                           prior_role, detail=(
                                               f"rename target `{candidate}` is "
                                               f"also held by the {other.role}"))
                else:
                    target = candidate
            else:
                outcome = WriteOutcome(rel_path, None, REFUSED_COLLISION, role,
                                       prior_role)

        # Guards 2 and 3 read CONTENT, and they read it as code: both count
        # declarations. A design document's score is an accident of how many
        # signatures the architect chose to quote that round, so on run 26 an
        # 81-line design REVISION scored 0 against the 61-line original's 1 and
        # was refused — the design-review loop spent a dispatch and changed
        # nothing, and the gate opened over the document the reviewer had just
        # failed (DEV-647). The guards exist to stop a stub replacing real
        # code; they apply to code (`note` was already exempt, and the path
        # guards above still apply to everything).
        code = kind is ArtifactKind.CODE

        # 2. emptying — declarations replaced by none (any role, any producer).
        if outcome is None and code:
            existing = self._read(target)
            if existing is not None:
                old_decls = _count_declarations(existing)
                new_decls = _count_declarations(content)
                if old_decls > 0 and new_decls == 0:
                    outcome = WriteOutcome(
                        rel_path, None, REFUSED_EMPTYING, role, prior_role,
                        detail=f"had {old_decls} declaration(s), new has 0")

        # 3. shrink — a fraction of the repository version (DEV-636).
        if outcome is None and code:
            base = self.baselines.get(target)
            if base is not None and base.lines >= SHRINK_MIN_BASELINE_LINES:
                new_lines = _line_count(content)
                new_decls = _count_declarations(content)
                small_lines = new_lines < base.lines * SHRINK_REFUSE_RATIO
                small_decls = (base.decls == 0
                               or new_decls < base.decls * SHRINK_REFUSE_RATIO)
                if small_lines and small_decls:
                    outcome = WriteOutcome(
                        rel_path, None, REFUSED_SHRINK, role, prior_role,
                        detail=(f"{new_lines} line(s) / {new_decls} declaration(s) "
                                f"against {base.lines} / {base.decls} in the "
                                f"repository version"))

        digest = sha256_text(content)
        if outcome is None:
            abs_path = artifact_path(self.spec_dir, target)
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            abs_path.write_text(content)
            action = ACTION_RENAMED if target != rel_path else ACTION_WRITTEN
            outcome = WriteOutcome(rel_path, target, action, role, prior_role,
                                   sha256=digest)
            if action == ACTION_RENAMED:
                logger.warning(
                    "spec %s: collision at %s (produced by the %s) — the %s's "
                    "version written as %s (policy: rename)", self.spec_id,
                    rel_path, prior_role, role, target)
            self._row(target, kind, role, task_id, digest)
        else:
            logger.warning("spec %s: write refused — %s", self.spec_id,
                           outcome.describe())

        self.entries.append(Entry(
            path=outcome.path or rel_path, role=role, kind=kind.value,
            action=outcome.action, sha256=digest, lines=_line_count(content),
            decls=_count_declarations(content), retry=retry, task_id=task_id,
            design_digest=design_digest_of(self.spec_dir),
            requested=rel_path if outcome.action != ACTION_WRITTEN else None,
            prior_role=prior_role, detail=outcome.detail,
            at=datetime.now(timezone.utc).isoformat()))
        self.outcomes.append(outcome)
        self._save()
        return outcome

    def restore(self, rel_path: str, content: str, *, role: str,
                kind: ArtifactKind = ArtifactKind.CODE,
                task_id: "str | None" = None, retry: int = 0) -> WriteOutcome:
        """Put back bytes the ledger already vouched for (snapshot restore,
        repair rollback). No guards: the content was a landed write."""
        # Apply trailing newline normalization as the first step.
        content = _with_trailing_newline(content)

        abs_path = artifact_path(self.spec_dir, rel_path)
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_text(content)
        digest = sha256_text(content)
        self._row(rel_path, kind, role, task_id, digest)
        self.entries.append(Entry(
            path=rel_path, role=role, kind=kind.value, action=ACTION_RESTORED,
            sha256=digest, lines=_line_count(content),
            decls=_count_declarations(content), retry=retry, task_id=task_id,
            design_digest=design_digest_of(self.spec_dir),
            at=datetime.now(timezone.utc).isoformat()))
        outcome = WriteOutcome(rel_path, rel_path, ACTION_RESTORED, role,
                               sha256=digest)
        self.outcomes.append(outcome)
        self._save()
        return outcome

    def note(self, rel_path: str, content: str) -> "Path | None":
        """Write a diagnostic (test output, reports, build logs): traversal-
        protected, no guards, no ledger entry, no artifact row."""
        try:
            abs_path = artifact_path(self.spec_dir, rel_path)
        except ValueError as exc:
            logger.warning("spec %s: diagnostic path %r rejected: %s",
                           self.spec_id, rel_path, exc)
            return None
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_text(content)
        return abs_path

    # ── reads ────────────────────────────────────────────────────────────────

    def _read(self, rel_path: str) -> "str | None":
        try:
            p = artifact_path(self.spec_dir, rel_path)
        except ValueError:
            return None
        if not p.is_file():
            return None
        try:
            return p.read_text()
        except (OSError, UnicodeDecodeError):
            return None

    def _row(self, rel_path: str, kind: ArtifactKind, role: str,
             task_id: "str | None", digest: str) -> None:
        if self.db is None:
            return
        try:
            self.db.create_artifact(spec_id=self.spec_id, task_id=task_id,
                                    kind=kind, path=rel_path, sha256=digest,
                                    role=role)
        except TypeError:  # a Database without the role column (tests' fakes)
            self.db.create_artifact(spec_id=self.spec_id, task_id=task_id,
                                    kind=kind, path=rel_path, sha256=digest)

    def hashes(self, paths: Iterable[str]) -> dict[str, str]:
        """sha256 of the bytes ON DISK for each path present (the tested
        manifest's contract: what the check verified, not what was intended)."""
        out: dict[str, str] = {}
        for rel in paths:
            h = self._disk_sha(rel)
            if h is not None:
                out[rel] = h
        return out

    def landed_paths(self, *, roles: "Iterable[str] | None" = None) -> list[str]:
        """Paths whose latest landed entry is still on disk, oldest first."""
        wanted = set(roles) if roles else None
        seen: dict[str, None] = {}
        for e in self.entries:
            if not e.landed:
                continue
            if wanted is not None and e.role not in wanted:
                continue
            if self.producer(e.path) is not None:
                seen[e.path] = None
        return list(seen)

    def recent(self, *, roles: "Iterable[str] | None" = None,
               retry: "int | None" = None,
               actions: "Iterable[str] | None" = None) -> list[Entry]:
        wanted_roles = set(roles) if roles else None
        wanted_actions = set(actions) if actions else None
        out = []
        for e in self.entries:
            if wanted_roles is not None and e.role not in wanted_roles:
                continue
            if retry is not None and e.retry != retry:
                continue
            if wanted_actions is not None and e.action not in wanted_actions:
                continue
            out.append(e)
        return out

    # ── gate text ────────────────────────────────────────────────────────────

    @staticmethod
    def outcomes_block(outcomes: Iterable[WriteOutcome], heading: str) -> str:
        """Markdown for a gate prompt: every rename and refusal, one line each.
        Empty when nothing was renamed or refused, and for a refused copy of
        what was already there: it changed nothing, and a warning that is
        nearly always harmless stops being read (DEV-1119). The event keeps it."""
        lines = [o.describe() for o in outcomes
                 if o.action in (ACTION_RENAMED, *REFUSALS) and not o.identical]
        if not lines:
            return ""
        return ("\n\n⚠ **" + heading + "** (DEV-642 artifact ledger):\n\n"
                + "\n".join(f"- {ln}" for ln in lines) + "\n")

    @staticmethod
    def changed_nothing(outcomes: Iterable[WriteOutcome]) -> bool:
        """True when no write was renamed, and none refused except as a
        byte-identical copy of the version already there. Such a refusal
        left the workspace exactly as the earlier role wrote it."""
        return all(o.identical for o in outcomes
                   if o.action in (ACTION_RENAMED, *REFUSALS))

    def contents(self, paths: Iterable[str]) -> "dict[str, str]":
        """What the workspace holds at each of *paths*; unreadable or missing
        ones are left out."""
        out = {}
        for rel in dict.fromkeys(paths):
            content = self._read(rel)
            if content is not None:
                out[rel] = content
        return out

    def size_block(self, paths: Iterable[str], heading: str) -> str:
        """Per-file line counts against the repository version (DEV-636):
        61 vs 6,130 must read as a red flag on the gate."""
        rows = []
        for rel in dict.fromkeys(paths):  # artifact rows repeat across retries
            content = self._read(rel)
            if content is None:
                continue
            base = self.baselines.get(rel)
            new_lines = _line_count(content)
            if base is None:
                rows.append(f"- `{rel}`: {new_lines} line(s) (new file, or "
                            f"repository version never fetched)")
            else:
                flag = ""
                if base.lines and new_lines < base.lines * SHRINK_REFUSE_RATIO:
                    flag = "  ⚠ **far smaller than the repository file**"
                rows.append(f"- `{rel}`: {new_lines} line(s) vs {base.lines} in "
                            f"the repository version{flag}")
        if not rows:
            return ""
        return f"\n\n**{heading}**\n\n" + "\n".join(rows) + "\n"


# ── corpus helpers (used by retry_policy without a Database) ────────────────

def read_entries(root: Path) -> "list[Entry] | None":
    """Entries of the ledger.json under *root* (a live workspace or a
    retry_history snapshot), or None when there is no readable ledger."""
    p = Path(root) / LEDGER_FILE
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text())
        return [Entry(**e) for e in data.get("entries", [])]
    except (OSError, ValueError, TypeError):
        return None


ATTEMPT_ROLES = frozenset({"implementer", "synthesizer", "synthesis_repair"})


def attempt_files_from_ledger(root: Path, entries: list[Entry],
                              retry: "int | None") -> "dict[str, str] | None":
    """The files one attempt wrote, read from *root*, selected by the ledger.

    Landed CODE entries by an attempt role, for *retry* when given (a
    snapshot's index) and falling back to every retry when none match — a
    snapshot taken before the ledger existed has entries but no retry stamp
    that agrees. Only files still on disk under *root* count. Returns None
    when the ledger names nothing, so the caller can fall back to a walk.
    """
    def pick(want_retry: "int | None") -> dict[str, str]:
        files: dict[str, str] = {}
        for e in entries:
            if not e.landed or e.role not in ATTEMPT_ROLES:
                continue
            if e.kind != ArtifactKind.CODE.value:
                continue
            if want_retry is not None and e.retry != want_retry:
                continue
            fp = Path(root) / e.path
            if not fp.is_file():
                continue
            try:
                files[e.path] = fp.read_text(errors="replace")
            except OSError:
                continue
        return files

    files = pick(retry)
    if not files and retry is not None:
        files = pick(None)
    return files or None
