"""Git-worktree-per-spec lifecycle for the mac runner."""
from __future__ import annotations

import contextlib
import logging
import os
import re
import subprocess
import uuid
from pathlib import Path
from typing import Iterator

from . import lfs

# spec_id feeds the worktree path; anything outside this set could traverse
# out of WORKTREE_ROOT — and the cleanup rm -rf would follow it (DEV-145).
_SPEC_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

logger = logging.getLogger("mac_runner.workspace")


class WorkspaceError(RuntimeError):
    pass


class RepoStateError(WorkspaceError):
    """The registered clone, not the patch, cannot give a usable tree.

    Reported under its own marker so the orchestrator does not charge an
    implementer attempt for the runner's repository (DEV-1084, DEV-1085)."""


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=check,
    )


# A rewrite this much smaller than the file it replaces is a reconstruction,
# not an edit (DEV-492). The implementer is never given existing file contents,
# so a file it was told to "modify" comes back invented from the spec alone —
# on spec_f47132ab a 163+ line ContentView.swift came back as 45 lines.
_SHRINK_RATIO = float(os.getenv("RUNNER_OVERWRITE_SHRINK_RATIO", "0.5"))


def _write_patch_files(worktree_path: Path, patch_files: list[dict],
                       overwrites: "list[dict] | None" = None) -> None:
    """Write the LLM's files over the worktree.

    When *overwrites* is given it collects one record per patch file that
    replaced existing content, with the before/after sizes. This is the only
    point in the system where both versions exist: the worktree still holds
    base_ref, and we are about to write over it. The orchestrator cannot make
    this comparison — it has never seen the original, which is the whole of
    DEV-492.
    """
    worktree_abs = worktree_path.resolve()
    for item in patch_files:
        rel = item["path"]
        content = item["content"]
        # resolve() follows symlinks, so a symlink inside the worktree that
        # points outside of it will be caught by the prefix check below.
        dest = (worktree_path / rel).resolve()
        if dest != worktree_abs and not str(dest).startswith(str(worktree_abs) + "/"):
            raise WorkspaceError(f"patch path escapes worktree: {rel}")
        if overwrites is not None and dest.is_file():
            try:
                old = dest.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                old = None
            if old is not None and old.strip():
                old_n, new_n = len(old), len(content)
                overwrites.append({
                    "path": rel,
                    "old_chars": old_n,
                    "new_chars": new_n,
                    "old_lines": old.count("\n") + 1,
                    "new_lines": content.count("\n") + 1,
                    # Reported rather than enforced: the runner does not know
                    # whether the spec intended a rewrite. The orchestrator and
                    # the human reviewer decide.
                    "suspected_reconstruction": new_n < old_n * _SHRINK_RATIO,
                })
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")


@contextlib.contextmanager
def worktree(
    repo: Path,
    base_ref: str,
    spec_id: str,
    root: Path,
    patch_files: list[dict],
    overwrites: "list[dict] | None" = None,
) -> Iterator[Path]:
    """Create a git worktree, apply patch files, yield its path, clean up on exit.

    --force is used on removal to discard any uncommitted files left by the
    test run (e.g. xcodebuild caches, .pytest_cache, generated fixtures).
    """
    if not _SPEC_ID_RE.match(spec_id):
        # `root / "../../etc-<uuid>"` resolves OUTSIDE the worktree root:
        # git would create a checkout there and the exit cleanup would
        # rm -rf it (DEV-145). Patch writing is jailed; the root wasn't.
        raise WorkspaceError(
            f"invalid spec_id {spec_id!r}: must match [A-Za-z0-9_-]+"
        )
    git_marker = repo / ".git"
    if not git_marker.exists():
        raise WorkspaceError(f"not a git repo: {repo}")
    root.mkdir(parents=True, exist_ok=True)

    # unique sub-path so concurrent runs on the same spec don't collide
    unique = f"{spec_id}-{uuid.uuid4().hex[:8]}"
    path = root / unique
    logger.info("creating worktree %s from %s@%s", path, repo, base_ref)
    try:
        # "--" before the operands: base_ref is request-controlled, and as a
        # trailing positional a value starting with "-" would be parsed by
        # git as a flag (option confusion — no shell is involved, so not
        # command injection) (DEV-171).
        _git(repo, "worktree", "add", "--detach", "--", str(path), base_ref)
    except subprocess.CalledProcessError as e:
        err = e.stderr.strip()
        # An LFS object the clone cannot download fails the checkout itself:
        # the repository's state, not the patch (DEV-1085).
        if "smudge filter lfs failed" in err or "git-lfs" in err:
            raise RepoStateError(f"git worktree add failed on Git LFS content: {err}") from e
        raise WorkspaceError(f"git worktree add failed: {err}") from e

    try:
        # Before the patch, so only the repository's own files are judged.
        if pointers := lfs.pointer_files(path):
            raise RepoStateError(
                f"{len(pointers)} Git LFS file(s) were checked out as pointers, "
                f"not content (is git-lfs on the runner's PATH, and are the "
                f"objects fetched?): " + ", ".join(pointers[:10]))
        _write_patch_files(path, patch_files, overwrites=overwrites)
        yield path
    finally:
        logger.info("removing worktree %s", path)
        _git(repo, "worktree", "remove", "--force", str(path), check=False)
        # defensive rm -rf in case `worktree remove` couldn't clean up (e.g.
        # file permission weirdness from xcodebuild)
        if path.exists():
            subprocess.run(["rm", "-rf", str(path)], check=False)
