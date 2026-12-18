"""Git LFS on the runner (DEV-1085).

ElectricSheep keeps its bundled model (143 MB) in LFS. A checkout made without
the smudge filter holds a ~130-byte pointer in its place: the app builds, the
model fails to load, and the failure reads as the code's. So a worktree whose
LFS files are still pointers is refused before anything builds on it.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Optional

POINTER_HEADER = b"version https://git-lfs.github.com/spec/v1"


def _git(repo: Path, *args: str, stdin: Optional[bytes] = None,
         timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], input=stdin,
                          capture_output=True, timeout=timeout, check=False)


def uses_lfs(tree: Path) -> bool:
    """Does any tracked .gitattributes route a path through the LFS filter?"""
    listed = _git(tree, "ls-files", "-z", "--", ".gitattributes", "*/.gitattributes")
    if listed.returncode != 0:
        return False
    for rel in filter(None, listed.stdout.decode("utf-8", "replace").split("\0")):
        try:
            if "filter=lfs" in (tree / rel).read_text(encoding="utf-8", errors="replace"):
                return True
        except OSError:
            continue
    return False


def pointer_files(tree: Path) -> list[str]:
    """Tracked LFS paths in *tree* whose content is still an LFS pointer."""
    if not uses_lfs(tree):
        return []
    listed = _git(tree, "ls-files", "-z")
    if listed.returncode != 0 or not listed.stdout:
        return []
    attrs = _git(tree, "check-attr", "-z", "--stdin", "filter", stdin=listed.stdout)
    if attrs.returncode != 0:
        return []
    # -z output is path NUL attribute NUL value NUL, repeated.
    fields = attrs.stdout.decode("utf-8", "replace").split("\0")
    found = []
    for i in range(0, len(fields) - 2, 3):
        path, value = fields[i], fields[i + 2]
        if value != "lfs":
            continue
        try:
            with open(tree / path, "rb") as fh:
                head = fh.read(len(POINTER_HEADER))
        except OSError:
            continue
        if head == POINTER_HEADER:
            found.append(path)
    return found


def status() -> dict:
    """Where git-lfs is and which version, as this process's PATH finds it."""
    path = shutil.which("git-lfs")
    if path is None:
        return {"path": None, "version": None}
    try:
        proc = subprocess.run([path, "version"], capture_output=True, text=True,
                              timeout=10, check=False)
        version = proc.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        version = None
    return {"path": path, "version": version}
