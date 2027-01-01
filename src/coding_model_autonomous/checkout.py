"""Where a spec's tests run on this host: a real checkout (DEV-1225).

The repository at the commit the spec is judged against, as a git repository of
one commit, with the files the spec wrote over it: what the Mac runner does with
a worktree. Tests run from its root with the repository's own configuration, as
they would for a person. A folder assembled from parts instead fails correct
work on whatever part is missing, and ten such parts were added one by one
before this.

Three properties hold it together:

* **One source.** The checkout, the files the models are shown and the base a
  delivery is judged against all come from the repository's local delivery
  remote, so they cannot drift apart (DEV-1066, DEV-1223).
* **Outside the spec's folder, for one run.** The sandbox sees the checkout and
  nothing else of the spec, and a test cannot change the files that are
  delivered.
* **No git here after the tests.** Model-written code can write into `.git`,
  where a hook or a setting would run with the daemon's rights. Git runs in the
  checkout only while it is built, and the checkout is deleted after the run.
"""
from __future__ import annotations

import importlib.util
import io
import json
import logging
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

from .workspace import CONTAINED_DIR, RUN_RECORDS, copy_file_nofollow, ensure_real_dir

logger = logging.getLogger("orchestrator.test_runner")

# (command, directory, timeout, extra environment) -> (passed, output)
Run = Callable[[list[str], Path, int, dict[str, str]], tuple[bool, str]]

CHECKOUT_MARKER = "[checkout]"
EXISTING_MARKER = "[the repository's own tests]"
SECOND_TRY_MARKER = "[second try]"
OWN_MARKER = "[the spec's tests]"

# At the top of a spec's folder and no part of its work.
_NOT_THE_SPECS = RUN_RECORDS | {"retry_history", ".repo_overlay", CONTAINED_DIR, "node_modules"}
_LITTER = frozenset({"__pycache__", ".pytest_cache", ".DS_Store"})

TEST_FILE_RE = re.compile(r"(?:^|/)(?:test_[^/]*|[^/]*_test)\.py$")

# The repository's whole suite, beside the time the spec's own tests get.
SUITE_TIMEOUT = 300
# More failures than this are no flake, and trying them one by one takes long.
_SECOND_TRY_MAX = 30
_WORKERS = max(1, min(6, (os.cpu_count() or 4) // 4))


# ── building ────────────────────────────────────────────────────────────────


def source_of(repo: Optional[str]) -> Optional[str]:
    """The repository's git directory on this host, if its delivery remote is
    one. None for a remote that is a URL: reading it would need the network."""
    from .delivery import delivery_remotes   # no cycle: delivery imports only models/workspace
    remote = delivery_remotes().get(repo or "")
    if not remote or ":" in remote.split("/", 1)[0]:
        return None
    path = Path(os.path.expanduser(remote))
    return str(path) if path.is_dir() else None


def resolve(source: str, ref: Optional[str]) -> Optional[str]:
    """The commit *ref* names in *source*, or None."""
    found = subprocess.run(
        ["git", "--git-dir", source, "rev-parse", "--verify", "--quiet",
         "--end-of-options", f"{ref or 'HEAD'}^{{commit}}"],
        capture_output=True, text=True, timeout=30)
    return found.stdout.strip() or None


@contextmanager
def checked_out(source: str, sha: str, name: str) -> Iterator[Path]:
    """*source* at *sha* in a folder of its own, deleted afterwards."""
    archive = subprocess.run(["git", "--git-dir", source, "archive", "--format=tar", sha],
                             capture_output=True, check=True, timeout=120).stdout
    with tempfile.TemporaryDirectory(prefix=f"checkout-{name}-",
                                     ignore_cleanup_errors=True) as tmp:
        where = Path(source).resolve()       # `demo.git`, or `demo/.git`
        tree = Path(tmp).resolve() / (where.name.removesuffix(".git") or where.parent.name)
        tree.mkdir()
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(path=tree, filter="data")
        # Nobody's settings, templates or hooks: the same commit everywhere.
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp,
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        for args in (["init", "-q", "--template=", "-b", "main"], ["add", "-f", "-A"],
                     ["-c", "user.name=base", "-c", "user.email=base@localhost",
                      "commit", "-q", "--allow-empty", "-m", sha]):
            subprocess.run(["git", *args], cwd=tree, env=env, check=True,
                           capture_output=True, timeout=120)
        yield tree


def _move_packages(frm: Path, to: Path) -> bool:
    """Move `node_modules` from one folder into another; True when it moved.

    The base run reads the same installed packages the tests ran with, which is
    the whole reason for moving them instead of installing a second time.
    """
    src, dst = frm / "node_modules", to / "node_modules"
    if not src.is_dir():
        return False
    try:
        os.replace(src, dst)
    except OSError as exc:
        # A different filesystem, or something in the way: the base run then
        # reads no packages, which says nothing about the spec either way.
        logger.warning("%s node_modules could not be moved: %s", CHECKOUT_MARKER, exc)
        return False
    return True


@contextmanager
def base_beside(tree: Path, source: str, sha: str, name: str) -> Iterator[Path]:
    """*source* at *sha* in a folder of its own, without *tree*'s spec files.

    A check that fails in *tree* is tried here once: a repository that already
    refused that code is not the spec's doing. Git never runs in *tree*, which
    the tests have written to.
    """
    packages = tree / "node_modules"
    moved = packages.is_dir() and not packages.is_symlink()
    with checked_out(source, sha, name) as base:
        if moved:
            moved = _move_packages(tree, base)
        try:
            yield base
        finally:
            # Back for whatever runs next in *tree*, however this went.
            if moved:
                _move_packages(base, tree)


@dataclass
class Written:
    """What of the spec's files went into the checkout."""
    files: list[str] = field(default_factory=list)
    kept_base: list[str] = field(default_factory=list)   # protected by the spec
    links: list[str] = field(default_factory=list)       # never followed

    @property
    def tests(self) -> list[str]:
        return [f for f in self.files if TEST_FILE_RE.search(f) and not f.startswith("src/")]


def repository_paths(paths: Optional[Iterable[str]]) -> set[str]:
    """*paths* as the repository writes them: `./docs/a.md` is `docs/a.md`, and
    `.env.example` keeps its dot."""
    return {p.strip().removeprefix("./").lstrip("/") for p in (paths or []) if p and p.strip()}


def write_over(spec_dir: Path, tree: Path, protected_paths=None) -> Written:
    """Write the spec's files over *tree*. A file the spec may not touch keeps
    the repository's version, as on the Mac runner."""
    protected = repository_paths(protected_paths)
    out = Written()
    for dirpath, dirnames, filenames in os.walk(spec_dir):
        here = Path(dirpath)
        rel_dir = here.relative_to(spec_dir)
        skip = _LITTER | _NOT_THE_SPECS if rel_dir == Path(".") else _LITTER
        dirnames[:] = sorted(d for d in dirnames if d not in skip)
        for name in [d for d in dirnames if (here / d).is_symlink()]:
            out.links.append((rel_dir / name).as_posix())
            dirnames.remove(name)
        for name in sorted(filenames):
            rel = (rel_dir / name).as_posix()
            if name in skip:
                continue
            if rel in protected:
                out.kept_base.append(rel)
                continue
            src = here / name
            if src.is_symlink() or not src.is_file():
                out.links.append(rel)
                continue
            # A folder of the repository may be a link out of the checkout.
            parent = tree
            for part in rel_dir.parts:
                parent = ensure_real_dir(parent / part)
            copy_file_nofollow(src, parent / name)
            out.files.append(rel)
    return out


@dataclass
class ForSpec:
    """A checkout with a spec's files over it, or the reason there is none."""
    header: str
    sha: str = ""
    tree: Optional[Path] = None
    written: Written = field(default_factory=Written)

    def readable(self, output: str) -> str:
        """Paths as the repository has them, which is how every reader knows them."""
        return output.replace(f"{self.tree}/", "").replace(str(self.tree), ".")


@contextmanager
def for_spec(spec_dir: Path, repo: str, source: str, ref: Optional[str],
             protected_paths=None) -> Iterator[ForSpec]:
    sha = resolve(source, ref)
    if sha is None:
        yield ForSpec(f"{CHECKOUT_MARKER} {repo} has no commit {ref or 'HEAD'!r} in {source}: "
                      "no tests were run")
        return
    with checked_out(source, sha, spec_dir.name) as tree:
        written = write_over(spec_dir, tree, protected_paths)
        yield ForSpec(header(repo, ref, sha, written), sha, tree, written)


# ── the tests of a Python project ───────────────────────────────────────────


@dataclass(frozen=True)
class BaseResult:
    """What fails on the unchanged repository here, for want of a library, a
    network or anything else. A spec has to answer for none of it."""
    tests: tuple[str, ...] = ()       # failing tests
    files: tuple[str, ...] = ()       # files and folders that cannot be loaded
    finished: bool = True

    def lines(self) -> list[str]:
        """What a reader of the output has to know of it."""
        out = []
        if not self.finished:
            out.append("[the repository's own suite does not finish here even without a "
                       "change: not run]")
        unfit = [*self.files, *self.tests]
        if unfit:
            out.append(f"[left out, {len(unfit)} that fail here without any change: "
                       f"{', '.join(unfit[:8])}{', …' if len(unfit) > 8 else ''}]")
        return out


_base_results: dict[tuple[str, str], BaseResult] = {}
_base_locks: dict[tuple[str, str], threading.Lock] = {}

_FAILED_RE = re.compile(
    r"^(?:FAILED|ERROR) (?P<id>\S+?\.py(?:::[^\s\[]+(?:\[.*?\](?= - |$))?)?"
    r"|[^\s:]+/[^\s:]+)(?: - .*)?$", re.M)
_SUMMARY_RE = re.compile(r"^=* ?(?P<text>.*\b(?:passed|failed|errors?|no tests ran)\b.*) in [\d.]+s\b.*$", re.M)


def failures(output: str) -> list[str]:
    """The failing tests of a run, and the files and folders that could not be
    loaded: a folder when it is its conftest.py that fails."""
    return list(dict.fromkeys(m.group("id") for m in _FAILED_RE.finditer(output)))


def environment(tree: Path) -> dict[str, str]:
    """A package under `src/` and one beside it both import, installed or not."""
    roots = [tree / "src", tree] if (tree / "src").is_dir() else [tree]
    return {"PYTHONPATH": os.pathsep.join(map(str, roots))}


def _pytest(*args: str) -> list[str]:
    # A test that runs for a minute says where it is: one that never ends is
    # not named by a parallel run.
    return [sys.executable, "-m", "pytest", "--tb=short", "-p", "no:cacheprovider",
            "-o", "faulthandler_timeout=60", *args]


# Names what failed and why, and goes on past a file that cannot be loaded.
_BRIEF = ("-q", "-rfE", "--continue-on-collection-errors")


def _second_try(tests: list[str]) -> list[str]:
    return _pytest(*_BRIEF, *tests)


def _suite(skip: BaseResult, without: list[str]) -> list[str]:
    """The repository's whole suite as it configures it, less what fails on the
    base and the files the spec wrote, which run by themselves. (`--deselect`
    goes by the beginning of a name: `test_a` takes `test_ab` with it.)"""
    cmd = _pytest(*_BRIEF)
    if _WORKERS > 1 and importlib.util.find_spec("xdist"):
        cmd += ["-n", str(_WORKERS), "--dist", "loadfile"]
    for path in dict.fromkeys([*skip.files, *without]):
        cmd += ["--ignore", path]
    for test in skip.tests:
        if test.split("::", 1)[0] not in without:
            cmd += ["--deselect", test]
    return cmd


def base_result(source: str, sha: str, run: Run) -> BaseResult:
    """Run the suite on the unchanged commit and remember what fails, twice for
    a single test: one that only fails now and then is not left out.

    Kept for as long as this process lives; a commit never changes. A run that
    ended for another reason than its time says nothing and is not kept."""
    with _base_locks.setdefault((source, sha), threading.Lock()):
        known = _base_results.get((source, sha))
        if known is None:
            with checked_out(source, sha, "base") as tree:
                env = environment(tree)
                _, output = run(_suite(BaseResult(), []), tree, SUITE_TIMEOUT, env)
                failed = failures(output)
                tests = [f for f in failed if "::" in f]
                if tests and len(tests) <= _SECOND_TRY_MAX:
                    _, again = run(_second_try(tests), tree, SUITE_TIMEOUT, env)
                    tests = failures(again)
            known = BaseResult(
                tests=tuple(tests), files=tuple(f for f in failed if "::" not in f),
                finished=bool(_SUMMARY_RE.search(output)))
            if known.finished or "timed out after" in output:
                _base_results[(source, sha)] = known
            logger.info("base of %s at %s: %d test(s) and %d file(s) fail here without any "
                        "change%s", source, sha[:12], len(known.tests), len(known.files),
                        "" if known.finished else "; the suite did not finish")
        return known


def run_python_tests(spec_dir: Path, repo: str, source: str, base_ref: Optional[str],
                     protected_paths, timeout: int, run: Run,
                     then: Optional[Callable[[Path, str], tuple[bool, str]]] = None,
                     ) -> tuple[bool, str]:
    """The spec's own tests and the repository's whole suite, in a checkout.

    The spec's tests run by themselves, one after the other and named as they
    start, and last, because what a model is shown of a long output is its end.
    A test of the repository counts as broken when it passes on the base and
    fails twice on the attempt.
    """
    with for_spec(spec_dir, repo, source, base_ref, protected_paths) as made:
        if made.tree is None:
            return False, made.header
        base = base_result(source, made.sha, run)
        tree, own, env = made.tree, made.written.tests, environment(made.tree)
        parts = [made.header, *base.lines()]

        suite_ok, suite_ran = True, False
        if base.finished:
            ok, output = run(_suite(base, own), tree, max(timeout, SUITE_TIMEOUT), env)
            suite_ran = "no tests ran" not in output
            parts += [EXISTING_MARKER, output]
            failed = failures(output)
            if not ok and suite_ran:
                suite_ok = False
                # A file that cannot be loaded will not load the second time.
                if failed and len(failed) <= _SECOND_TRY_MAX and all("::" in f for f in failed):
                    suite_ok, again = run(_second_try(failed), tree,
                                          max(timeout, SUITE_TIMEOUT), env)
                    parts += [f"{SECOND_TRY_MARKER} of {len(failed)}, one after the other", again]

        own_ok = bool(own) or suite_ran
        if own:
            own_ok, output = run(_pytest("-v", *own), tree, timeout, env)
            parts += [f"{OWN_MARKER} {json.dumps(own)}", output]
        elif not suite_ran:
            parts.append("no tests ran: the spec wrote none and the repository has none")
        if suite_ok and own_ok and then is not None:
            # The repository's own checks are run once the tests are green. A
            # red suite already sends the code back, and judging a tree nobody
            # would deliver says nothing about the attempt.
            ok, said = then(made.tree, made.sha)
            if said:
                parts.append(said)
            return ok, made.readable("\n".join(parts))
        return suite_ok and own_ok, made.readable("\n".join(parts))


# ── saying what ran, and reading it back ────────────────────────────────────


def header(repo: str, ref: Optional[str], sha: str, written: Written) -> str:
    lines = [f"{CHECKOUT_MARKER} repo={repo} ref={ref or 'HEAD'} sha={sha} written={len(written.files)}"]
    if written.kept_base:
        lines.append(f"[protected, the repository's version kept: {', '.join(written.kept_base)}]")
    if written.links:
        lines.append(f"[not copied, links or special files: {', '.join(written.links)}]")
    return "\n".join(lines)


_HEADER_RE = re.compile(re.escape(CHECKOUT_MARKER)
                        + r" repo=(?P<repo>\S+) ref=(?P<ref>\S+) sha=(?P<sha>[0-9a-f]{40}) written=\d+")


def parse_header(output: str) -> Optional[dict]:
    """What a run in a checkout was built from, for the event; None for any other run."""
    m = _HEADER_RE.search(output or "")
    return {"checkout_ref": m["ref"], "checkout_sha": m["sha"]} if m else None


@dataclass
class Results:
    """A run's results, the spec's tests apart from the repository's own."""
    new_passed: int = 0
    new_failed_ids: list[str] = field(default_factory=list)
    existing_passed: int = 0
    existing_failed_ids: list[str] = field(default_factory=list)

    @property
    def new_total(self) -> int:
        return self.new_passed + len(self.new_failed_ids)

    @property
    def existing_total(self) -> int:
        return self.existing_passed + len(self.existing_failed_ids)

    def payload(self) -> dict:
        return {"new_tests": {"passed": self.new_passed, "failed": len(self.new_failed_ids)},
                "existing_tests": {"passed": self.existing_passed,
                                   "failed": len(self.existing_failed_ids)},
                "existing_failed": self.existing_failed_ids[:20]}


def _passed(section: str) -> int:
    return sum(int(n) for m in _SUMMARY_RE.finditer(section)
               for n in re.findall(r"(\d+) passed", m["text"]))


def _parts(output: str) -> tuple[str, str, str]:
    """The repository's suite, its second try and the spec's tests."""
    before, _, own = output.partition(f"\n{OWN_MARKER}")
    suite, _, again = before.partition(f"\n{EXISTING_MARKER}")[2].partition(f"\n{SECOND_TRY_MARKER}")
    return suite, again, own


def existing_output(output: str) -> str:
    """What the repository's own tests printed, the second try if there was one."""
    suite, again, _ = _parts(output)
    return again or suite


def parse_results(output: str) -> Optional[Results]:
    """None for a run whose tests were not told apart: outside a checkout, or
    a JavaScript suite, which runs as one."""
    if EXISTING_MARKER not in (output or "") and OWN_MARKER not in (output or ""):
        return None
    suite, again, own = _parts(output)
    return Results(new_passed=_passed(own), new_failed_ids=failures(own),
                   existing_passed=_passed(suite) + _passed(again),
                   existing_failed_ids=failures(again or suite))
