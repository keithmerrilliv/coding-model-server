"""This host's own copy of a repository that lives on GitHub (DEV-1260).

Python, JavaScript and C++ tests run on this host, in a checkout made from a git
directory. For a repository whose delivery remote is an address and not a folder,
that directory is a copy the pipeline keeps itself: cloned once, and fetched
before a spec reads files from it. So main is pushed to one place, and the
finished branch arrives there.

The copy follows the remote and nothing else. Nobody works in it, and it may be
deleted at any time: the next spec makes it again.

When the remote cannot be reached, the copy is used as it is and the reason is
handed on. Without a copy there is nothing to test against, and that is said
too: a spec must never be tested with its own files only because a fetch failed.
"""
from __future__ import annotations

import fcntl
import logging
import os
import re
import shutil
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

logger = logging.getLogger("orchestrator.test_runner")

CLONE_SECONDS = 600
FETCH_SECONDS = 60
# A spec reads files and runs tests many times within minutes. What is this
# young is current enough, and a role's whole prompt comes from one state.
FRESH_SECONDS = 60


@dataclass(frozen=True)
class Copy:
    """Where the copy is, and why it could not be brought up to date, if so."""
    path: Path
    problem: str = ""       # also kept in the copy, for a run that only reads it

    @property
    def exists(self) -> bool:
        return (self.path / "HEAD").is_file()


def is_address(remote: str) -> bool:
    """A remote that is reached over the network: `git@host:…`, `ssh://…`, `https://…`."""
    return ":" in remote.split("/", 1)[0]


def folder() -> Path:
    """Beside the pipeline's database, where the service may write."""
    from .db import DEFAULT_WORKSPACE_ROOT
    return Path(os.getenv("AUTONOMOUS_REPOSITORY_COPIES")
                or Path(DEFAULT_WORKSPACE_ROOT).parent.parent / "repositories")


def copy_of(repo: str, remote: str, *, fetch: bool = True) -> Copy:
    """The copy of *repo*, brought up to date first unless it is fresh.

    With *fetch* False an existing copy is taken as it is: a test run is pinned
    to the commit its spec was shown, and has no use for a newer one.
    """
    path = folder() / (re.sub(r"[^A-Za-z0-9._-]", "_", repo) + ".git")
    here = Copy(path)
    if here.exists and (not fetch or _age(path) < FRESH_SECONDS):
        return here
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _alone(path):
            if here.exists and _age(path) < FRESH_SECONDS:
                return here         # another thread or service was faster
            problem = _bring(repo, remote, path)
    except (OSError, subprocess.SubprocessError) as exc:
        problem = f"{type(exc).__name__}: {str(exc)[:200]}"
    if problem:
        logger.warning("repository copy: %s could not be fetched from %s (%s); %s", repo, remote, problem,
                       "using the last copy" if here.exists else "and there is no copy")
        if here.exists:
            (path / "problem").write_text(problem[:300])
    return Copy(path, problem)


def _bring(repo: str, remote: str, path: Path) -> str:
    """Clone or fetch. What went wrong, or ""."""
    from . import delivery      # no cycle: delivery imports neither this nor checkout
    key = delivery._delivery_key(repo)
    refused = delivery._check_delivery_credentials(key)
    if refused:
        return refused
    if (path / "HEAD").is_file():
        done = delivery._git(path, "--git-dir", str(path), "fetch", "--quiet", "--prune", "--force", remote,
                             "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*",
                             timeout=FETCH_SECONDS, key=key)
    else:
        # Into a folder of its own first: a clone cut short must not look like a copy.
        new = path.with_name(path.name + ".new")
        if new.exists():
            shutil.rmtree(new)
        done = delivery._git(path.parent, "clone", "--quiet", "--bare", remote, str(new),
                             timeout=CLONE_SECONDS, key=key)
        if done.returncode == 0:
            new.rename(path)
    if done.returncode != 0:
        return delivery._err_tail(done) or "git failed"
    (path / "fetched").write_text(f"{time.time():.0f}\n")
    (path / "problem").unlink(missing_ok=True)
    logger.info("repository copy: %s is current", repo)
    return ""


def _age(path: Path) -> float:
    try:
        return max(0.0, time.time() - float((path / "fetched").read_text()))
    except (OSError, ValueError):
        return float("inf")


@contextmanager
def _alone(path: Path) -> Iterator[None]:
    """One at a time, across the threads and services of this host."""
    with open(path.with_name(path.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def note(source: Optional[str]) -> str:
    """For whoever reads a run made from *source*: that it stands on an older state
    of the remote, or "" when it does not or is no copy at all."""
    if source is None or not (problem := Path(source) / "problem").is_file():
        return ""
    return (f"[repository copy] the remote could not be reached, so this stands on what was fetched "
            f"{_age(Path(source)) / 3600:.1f} hours ago: {problem.read_text(errors='replace')}")
