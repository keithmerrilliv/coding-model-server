"""Bring a registered clone up to the remote before a ref is served (DEV-1084).

A registered clone is only as current as its last fetch, and nothing on this
Mac fetches on its own. A dispatch for `main` therefore built whatever `main`
the clone last saw: on 2026-12-18 it rebuilt `eaf521f` and reported a test the
pushed `32f3ecb` had fixed, and a sha pushed after the last fetch was refused
as an invalid reference. DEV-701 made a read *report* the drift; this removes
it at the point of use.

The rule: fetch the ref from the remote its branch tracks, then serve a commit
by sha. The sha, not the name, is what `git show` and `git worktree add` are
given, so the commit the response reports is exactly the commit that was read
or built.

* The clone's branch is behind the remote (or absent): serve the remote commit.
  The local branch is fast-forwarded only when no worktree has it checked out,
  so a working tree someone may be using is never moved under them.
* The clone is ahead of the remote: serve the clone. A repository whose
  delivery remote is on another host holds commits back from its `origin` on
  purpose (DEV-1024); the orchestrator judges that case.
* The two have diverged: there is no right answer here. A test run is refused
  with both commits named; a read is served from the clone and flagged, as
  before, because refusing context outright is the bigger outage (DEV-701).
* The fetch fails (no network, remote down): serve the clone, and say that
  staleness is unknown. Unknown is never reported as in sync.
* The ref is a commit sha: a commit never moves. Served as is when the clone has
  it, fetched first when it does not.
"""
from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger("mac_runner.refresh")

# A fetch per chunk of a context assembly would be several round trips for
# one answer; one per minute per ref is plenty for a dispatch path.
FETCH_TTL_S = 60.0
FETCH_TIMEOUT_S = 60

_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")

_CACHE: dict[tuple[str, str], tuple[float, "Served"]] = {}
# Two dispatches fetching the same clone at once race on FETCH_HEAD and on the
# ref update; serialise per clone.
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


@dataclass
class Served:
    """Which commit to serve for a ref, and how it relates to the remote.

    `sha` is None only when nothing usable was found; `refuse` is set when a
    test run must not proceed (diverged history, or a commit nobody has).
    """
    ref: str
    sha: Optional[str]
    remote: Optional[str] = None
    remote_sha: Optional[str] = None
    local_sha: Optional[str] = None
    in_sync: Optional[bool] = None
    note: Optional[str] = None
    refuse: Optional[str] = None


def _git(repo: Path, *args: str, timeout: int = 15) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, timeout=timeout,
                          check=False)


def _out(repo: Path, *args: str, timeout: int = 15) -> Optional[str]:
    try:
        proc = _git(repo, *args, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _commit_of(repo: Path, rev: str) -> Optional[str]:
    return _out(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")


def _is_ancestor(repo: Path, a: str, b: str) -> bool:
    try:
        return _git(repo, "merge-base", "--is-ancestor", a, b).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _fetch(repo: Path, remote: str, *what: str) -> tuple[bool, str]:
    """`git fetch` *what* from *remote*; (ok, git's message on failure)."""
    try:
        proc = _git(repo, "fetch", "--quiet", "--no-tags", "--", remote, *what,
                    timeout=FETCH_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    return proc.returncode == 0, proc.stderr.strip()


def _checked_out_branches(repo: Path) -> set[str]:
    out = _out(repo, "worktree", "list", "--porcelain") or ""
    return {line.split(" ", 1)[1].removeprefix("refs/heads/")
            for line in out.splitlines() if line.startswith("branch ")}


def _lock_for(repo: Path) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(str(repo), threading.Lock())


def _current_branch(repo: Path) -> Optional[str]:
    return _out(repo, "symbolic-ref", "--quiet", "--short", "HEAD")


def serve(repo: Path, ref: str, *, use_cache: bool = True) -> Served:
    """The commit to serve for *ref* in *repo*, fetched from its remote first.

    Never raises: every git failure becomes a note on the result.
    """
    key = (str(repo), ref)
    now = time.monotonic()
    if use_cache and (hit := _CACHE.get(key)) and now - hit[0] < FETCH_TTL_S:
        return hit[1]
    with _lock_for(repo):
        result = _serve(repo, ref)
    if result.sha:
        _CACHE[key] = (time.monotonic(), result)
    return result


def _serve(repo: Path, ref: str) -> Served:
    name = ref
    if ref == "HEAD":
        branch = _current_branch(repo)
        if branch is None:
            sha = _commit_of(repo, "HEAD")
            return Served(ref=ref, sha=sha, local_sha=sha, in_sync=sha is not None,
                          note="detached HEAD: served as the commit it names")
        name = branch

    if _SHA_RE.match(name):
        return _serve_commit(repo, name)

    remote = _out(repo, "config", "--get", f"branch.{name}.remote") or "origin"
    local = _commit_of(repo, f"refs/heads/{name}")
    ok, err = _fetch(repo, remote, name)
    remote_sha = _commit_of(repo, "FETCH_HEAD") if ok else None

    if remote_sha is None:
        fallback = local or _commit_of(repo, name)
        why = err or f"{remote} has no {name}"
        if fallback is None:
            return Served(ref=ref, sha=None, remote=remote,
                          refuse=f"{name} is neither in this clone nor on {remote}: {why}")
        return Served(ref=ref, sha=fallback, remote=remote, local_sha=fallback,
                      in_sync=None,
                      note=f"could not fetch {name} from {remote} ({why}); served "
                           f"this clone's {fallback[:12]}, staleness is UNKNOWN")

    if local is None or local == remote_sha:
        return Served(ref=ref, sha=remote_sha, remote=remote, remote_sha=remote_sha,
                      local_sha=local, in_sync=True,
                      note=None if local else f"{name} is not a local branch; "
                                              f"served {remote}/{name}")

    if _is_ancestor(repo, local, remote_sha):
        moved = _fast_forward(repo, name, local, remote_sha)
        return Served(ref=ref, sha=remote_sha, remote=remote, remote_sha=remote_sha,
                      local_sha=local, in_sync=True,
                      note=(f"this clone's {name} was behind {remote} at "
                            f"{local[:12]}; served {remote_sha[:12]}"
                            + ("" if moved else
                               " (the local branch is checked out and was left "
                               "where it is)")))

    if _is_ancestor(repo, remote_sha, local):
        return Served(ref=ref, sha=local, remote=remote, remote_sha=remote_sha,
                      local_sha=local, in_sync=False,
                      note=f"this clone's {name} ({local[:12]}) is ahead of "
                           f"{remote}/{name} ({remote_sha[:12]}); served the clone")

    return Served(ref=ref, sha=local, remote=remote, remote_sha=remote_sha,
                  local_sha=local, in_sync=False,
                  note=f"this clone's {name} ({local[:12]}) and {remote}/{name} "
                       f"({remote_sha[:12]}) have DIVERGED",
                  refuse=f"this clone's {name} ({local[:12]}) and {remote}/{name} "
                         f"({remote_sha[:12]}) have diverged; reconcile the clone "
                         f"at {repo} before testing against {name}")


def _serve_commit(repo: Path, sha_ref: str) -> Served:
    sha = _commit_of(repo, sha_ref)
    if sha is None:
        remote = "origin"
        # A server only hands out a commit by its full name; a short one can
        # only turn up in an ordinary fetch of the branches.
        if len(sha_ref) == 40:
            _fetch(repo, remote, sha_ref)
        sha = _commit_of(repo, sha_ref)
        if sha is None:
            _fetch(repo, remote)
            sha = _commit_of(repo, sha_ref)
        if sha is None:
            return Served(ref=sha_ref, sha=None, remote=remote,
                          refuse=f"commit {sha_ref} is neither in this clone nor "
                                 f"on {remote}")
        note = f"commit {sha_ref} was fetched from {remote}"
    else:
        note = None
    return Served(ref=sha_ref, sha=sha, local_sha=sha, in_sync=True, note=note)


def _fast_forward(repo: Path, branch: str, old: str, new: str) -> bool:
    """Move refs/heads/*branch* from *old* to *new* unless a worktree has it."""
    if branch in _checked_out_branches(repo):
        return False
    # The old value makes this a compare-and-swap: a ref someone else moved in
    # the meantime is left alone.
    return _out(repo, "update-ref", f"refs/heads/{branch}", new, old) is not None


def clear_cache() -> None:
    _CACHE.clear()
