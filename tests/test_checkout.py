"""A spec's tests run in a real checkout of its repository (DEV-1225).

Most tests here hand in a runner without a sandbox: what is tested is the
checkout and the reading of its results. The last ones use the real sandbox.
"""
import os
import subprocess
from pathlib import Path

import pytest

from coding_model_autonomous import checkout as co
from coding_model_autonomous import test_runner as tr

REPO = {
    "pyproject.toml": '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
    "pkg/__init__.py": "",
    "pkg/neighbour.py": "ANSWER = 42\n",
    "pkg/edited.py": "def double(x):\n    return 2 * x\n",
    "tests/conftest.py": "import pytest\n\n@pytest.fixture\ndef seven():\n    return 7\n",
    "tests/test_edited.py": "from pkg.edited import double\n\ndef test_double():\n    assert double(2) == 4\n",
    "scripts/tool.sh": "#!/bin/sh\necho base\n",
    "docs/guide.md": "base\n",
}


def _git(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _write(root: Path, files: dict):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


class Demo:
    """A repository with a local delivery remote, and a spec's folder for it."""

    def __init__(self, tmp_path: Path):
        self.work, self.bare = tmp_path / "work", tmp_path / "demo.git"
        self.ws = tmp_path / "specs" / "spec_t"
        self.ws.mkdir(parents=True)
        self.work.mkdir()
        _git("init", "-q", "-b", "main", cwd=self.work)
        _write(self.work, REPO)
        (self.work / "scripts/tool.sh").chmod(0o755)
        _git("clone", "-q", "--bare", str(self.work), str(self.bare), cwd=tmp_path)
        self.commit({})

    def commit(self, files: dict) -> str:
        _write(self.work, files)
        _git("add", "-A", cwd=self.work)
        _git("commit", "-q", "--allow-empty", "-m", "c", cwd=self.work)
        _git("push", "-q", str(self.bare), "main", cwd=self.work)
        return _git("rev-parse", "HEAD", cwd=self.work)

    def spec(self, files: dict):
        _write(self.ws, files)

    def run(self, ref="main", protected=None, runner=None):
        return co.run_python_tests(self.ws, "demo", str(self.bare), ref, protected, 60,
                                   runner or plain)


def plain(cmd, tree, timeout, env):
    """A run without the sandbox."""
    p = subprocess.run(cmd, cwd=tree, env={**os.environ, **env}, capture_output=True,
                       text=True, timeout=timeout)
    return p.returncode == 0, p.stdout + p.stderr


@pytest.fixture
def demo(tmp_path, monkeypatch):
    made = Demo(tmp_path)
    monkeypatch.setenv("AUTONOMOUS_DELIVERY_REMOTES",
                       f"demo={made.bare}, far=git@github.com:me/far.git")
    monkeypatch.setattr(co, "_base_results", {})
    monkeypatch.setattr(co, "_WORKERS", 1)
    return made


@pytest.fixture
def tree(demo):
    """The repository checked out, for tests that write a spec over it."""
    with co.checked_out(str(demo.bare), co.resolve(str(demo.bare), "main"), "t") as path:
        yield path


# ── the checkout ─────────────────────────────────────────────────────────────


def test_every_kind_of_file_the_spec_wrote_is_there_and_nothing_is_missing(demo, tree):
    """What the assembled folder left out, one by one: a new script, document,
    data file, and a git folder."""
    new = {"scripts/new.sh": "x", "docs/NEW.md": "x", "tests/data/case.json": "{}",
           "web/src/page.ts": "x", "pkg/new.py": "X = 1\n", "pkg/edited.py": "changed\n"}
    demo.spec(new)
    written = co.write_over(demo.ws, tree)
    assert sorted(written.files) == sorted(new)
    for rel, text in {**REPO, **new}.items():
        assert (tree / rel).read_text() == text
    assert os.access(tree / "scripts/tool.sh", os.X_OK)
    changed = _git("status", "--porcelain", "-uall", cwd=tree).splitlines()
    assert sorted(line.split()[-1] for line in changed) == sorted(new)
    assert _git("rev-list", "--count", "HEAD", cwd=tree) == "1"


def test_the_pipelines_own_records_are_not_written_over_the_repository(demo, tree):
    demo.spec({"design.md": "d", "plan.yaml": "p", "context.json": "{}",
               "retry_history/retry_0/pkg/edited.py": "old", "_contained/x.py": "x",
               "docs/design.md": "the spec's own document"})
    assert co.write_over(demo.ws, tree).files == ["docs/design.md"]
    assert not (tree / "design.md").exists() and not (tree / "retry_history").exists()


def test_a_protected_file_keeps_the_repositorys_version(demo, tree):
    demo.spec({"docs/guide.md": "changed", "pkg/edited.py": "changed"})
    written = co.write_over(demo.ws, tree, ["./docs/guide.md"])
    assert (tree / "docs/guide.md").read_text() == "base\n"
    assert written.kept_base == ["docs/guide.md"] and written.files == ["pkg/edited.py"]


def test_a_protected_file_may_begin_with_a_dot(demo):
    assert co.repository_paths([".env.example", "./docs/a.md", " /b ", "", None]) == {
        ".env.example", "docs/a.md", "b"}
    kept, dropped = tr._drop_protected([{"path": ".env.example"}, {"path": "a"}], [".env.example"])
    assert dropped == [".env.example"] and kept == [{"path": "a"}]


def test_no_link_is_followed_on_either_side(demo, tmp_path):
    secret = tmp_path / "secret"
    _write(secret, {"key": "secret"})
    (demo.ws / "pkg").mkdir()
    (demo.ws / "pkg/leak.py").symlink_to(secret / "key")
    (demo.ws / "linked").symlink_to(secret)
    demo.spec({"docs/guide.md": "changed"})
    with co.checked_out(str(demo.bare), co.resolve(str(demo.bare), "main"), "t") as tree:
        (tree / "docs/guide.md").unlink()
        (tree / "docs").rmdir()
        (tree / "docs").symlink_to(secret)           # a folder that leads outside
        written = co.write_over(demo.ws, tree)
        assert written.links == ["linked", "pkg/leak.py"]
        assert not (tree / "pkg/leak.py").exists()
        assert (tree / "docs/guide.md").read_text() == "changed"
    assert sorted(p.name for p in secret.iterdir()) == ["key"]


def test_the_commit_asked_for_is_checked_out_and_an_unknown_one_is_named(demo):
    first = co.resolve(str(demo.bare), "main")
    demo.commit({"docs/guide.md": "second\n"})
    with co.checked_out(str(demo.bare), first, "t") as tree:
        assert (tree / "docs/guide.md").read_text() == "base\n"
    assert co.resolve(str(demo.bare), "no-such") is None
    assert co.resolve(str(demo.bare), "--all") is None
    passed, output = demo.run(ref="no-such")
    assert not passed and "no commit 'no-such'" in output


def test_a_working_copys_git_folder_is_a_source_too(demo):
    with co.checked_out(str(demo.work / ".git"), "HEAD", "t") as tree:
        assert tree.name == "work" and (tree / "docs/guide.md").is_file()


@pytest.mark.parametrize("repo", [None, "", "unknown", "far"])
def test_a_repository_elsewhere_has_no_source_here(demo, repo):
    assert co.source_of(repo) is None


# ── what runs, and what counts ───────────────────────────────────────────────


def test_a_change_beside_untouched_neighbours_passes(demo):
    """spec_8a39b144: correct work, failed because its neighbour was missing."""
    demo.spec({"pkg/edited.py": "from pkg.neighbour import ANSWER\n\ndef double(x):\n    return 2 * x\n",
               "tests/test_new.py": "from pkg.edited import ANSWER\n\ndef test_it(seven):\n"
                                    "    assert ANSWER == 6 * seven\n"})
    passed, output = demo.run()
    assert passed, output
    seen = co.parse_results(output)
    assert (seen.new_passed, seen.existing_passed) == (1, 1)
    assert not seen.new_failed_ids and not seen.existing_failed_ids


def test_a_broken_test_of_the_repository_is_named(demo):
    demo.spec({"pkg/edited.py": "def double(x):\n    return 3 * x\n",
               "tests/test_new.py": "def test_it():\n    assert True\n"})
    passed, output = demo.run()
    seen = co.parse_results(output)
    assert not passed
    assert seen.existing_failed_ids == ["tests/test_edited.py::test_double"]
    assert seen.new_passed == 1 and not seen.new_failed_ids


def test_what_fails_without_any_change_is_left_out_and_named(demo):
    """A library this machine lacks, a test that needs a network: not the spec's."""
    demo.commit({"tests/test_needs.py": "import no_such_library\n\ndef test_a():\n    pass\n",
                 "tests/test_net.py": "import pytest\n\n@pytest.mark.parametrize('h', ['a b'])\n"
                                      "def test_net(h):\n    assert False\n\ndef test_fine():\n    pass\n"})
    demo.spec({"tests/test_new.py": "def test_it():\n    pass\n"})
    passed, output = demo.run()
    assert passed, output
    assert "left out, 2 that fail here without any change" in output
    assert "tests/test_needs.py" in output and "tests/test_net.py::test_net[a b]" in output
    assert co.parse_results(output).existing_passed == 2       # test_double and test_fine


def test_a_folder_whose_conftest_cannot_be_loaded_is_left_out(demo):
    demo.commit({"tests/extra/conftest.py": "import no_such_library\n",
                 "tests/extra/test_more.py": "def test_more():\n    pass\n"})
    demo.spec({"tests/test_new.py": "def test_it():\n    pass\n"})
    passed, output = demo.run()
    assert passed, output
    assert "fail here without any change: tests/extra]" in output
    assert co.parse_results(output).existing_passed == 1


def test_a_line_of_a_log_is_no_failing_test():
    assert co.failures("ERROR    daemon:planning.py:675 spec x failed\nERROR something broke\n"
                       "ERROR tests/a - ImportError\nFAILED tests/t.py::test_x[a b] - E\n") == [
        "tests/a", "tests/t.py::test_x[a b]"]


def test_a_change_that_keeps_a_test_file_from_loading_is_named(demo):
    demo.spec({"pkg/edited.py": "def triple(x):\n    return 3 * x\n",
               "tests/test_new.py": "def test_it():\n    pass\n"})
    passed, output = demo.run()
    assert not passed and co.SECOND_TRY_MARKER not in output
    assert co.parse_results(output).existing_failed_ids == ["tests/test_edited.py"]


def test_the_base_is_tried_once_per_commit(demo):
    calls = []

    def counting(cmd, tree, timeout, env):
        calls.append(tree)
        return plain(cmd, tree, timeout, env)

    demo.spec({"tests/test_new.py": "def test_it():\n    pass\n"})
    demo.run(runner=counting)
    assert len(calls) == 3                                       # base, suite, the spec's
    demo.run(runner=counting)
    assert len(calls) == 5
    demo.commit({"docs/guide.md": "second\n"})
    demo.run(runner=counting)
    assert len(calls) == 8


def test_a_test_that_passes_the_second_time_is_no_regression(demo, tmp_path):
    flag = tmp_path / "flag"
    demo.commit({"tests/test_flaky.py": "from pathlib import Path\n\ndef test_flaky():\n"
                                        f"    f = Path({str(flag)!r})\n"
                                        "    if f.exists():\n        f.unlink()\n        assert False\n"})
    demo.spec({"tests/test_new.py": "def test_it():\n    pass\n"})
    demo.run()
    flag.write_text("")
    passed, output = demo.run()
    assert passed, output
    assert co.SECOND_TRY_MARKER in output
    assert co.parse_results(output).existing_failed_ids == []


def test_a_test_that_fails_once_on_the_base_is_not_left_out(demo, tmp_path):
    flag = tmp_path / "flag"
    demo.commit({"tests/test_flaky.py": "from pathlib import Path\n\ndef test_flaky():\n"
                                        f"    f = Path({str(flag)!r})\n"
                                        "    if f.exists():\n        f.unlink()\n        assert False\n"})
    demo.spec({"tests/test_new.py": "def test_it():\n    pass\n"})
    flag.write_text("")
    passed, output = demo.run()
    assert passed and "left out" not in output
    assert co.parse_results(output).existing_passed == 2


def test_a_base_run_that_broke_is_tried_again_the_next_time(demo):
    def broken(cmd, tree, timeout, env):
        return False, "bwrap: setting up uid map: Permission denied"

    demo.spec({"tests/test_new.py": "def test_it():\n    pass\n"})
    assert not demo.run(runner=broken)[0]
    passed, output = demo.run()
    assert passed and co.parse_results(output).existing_passed == 1


def test_a_suite_that_does_not_finish_on_the_base_is_not_held_against_the_spec(demo):
    def hanging(cmd, tree, timeout, env):
        if "--ignore" in cmd or "--deselect" in cmd or cmd[-1] == "--continue-on-collection-errors":
            return False, "tests timed out after 300s"
        return plain(cmd, tree, timeout, env)

    demo.spec({"tests/test_new.py": "def test_it():\n    pass\n"})
    passed, output = demo.run(runner=hanging)
    assert passed and "does not finish here even without a change" in output


def test_a_failing_test_of_the_spec_fails_and_comes_last(demo):
    demo.spec({"tests/test_new.py": "def test_it():\n    assert 1 == 2\n"})
    passed, output = demo.run()
    assert not passed
    assert co.parse_results(output).new_failed_ids == ["tests/test_new.py::test_it"]
    assert output.rstrip().splitlines()[-1].strip("= ").startswith("1 failed")


def test_a_changed_test_file_runs_in_the_specs_version_only(demo):
    demo.spec({"pkg/edited.py": "def double(x):\n    return 3 * x\n",
               "tests/test_edited.py": "from pkg.edited import double\n\ndef test_triple():\n"
                                       "    assert double(2) == 6\n"})
    passed, output = demo.run()
    assert passed, output
    assert co.parse_results(output).new_passed == 1


def test_a_package_under_src_imports_and_its_source_is_no_test(demo):
    demo.commit({"src/app/__init__.py": "", "src/app/test_kit.py": "def helper():\n    return 1\n"})
    demo.spec({"src/app/test_kit.py": "def helper():\n    return 2\n",
               "tests/test_new.py": "from app.test_kit import helper\n\ndef test_it():\n    assert helper() == 2\n"})
    passed, output = demo.run()
    assert passed, output


def test_a_new_script_finds_its_neighbours(demo):
    """spec_ed57c907: a script that imports the one beside it by its bare name."""
    demo.commit({"scripts/helper.py": "VALUE = 3\n"})
    demo.spec({"scripts/report.py": "import sys\nfrom pathlib import Path\n\n"
                                    "sys.path.insert(0, str(Path(__file__).parent))\nfrom helper import VALUE\n",
               "tests/test_new.py": "import runpy\n\ndef test_it():\n"
                                    "    assert runpy.run_path('scripts/report.py')['VALUE'] == 3\n"})
    passed, output = demo.run()
    assert passed, output


def test_a_run_elsewhere_has_no_split():
    assert co.parse_results("tests/test_a.py::t PASSED\n1 passed in 0.01s\n") is None
    assert co.parse_results("") is None


def test_no_tests_at_all_is_not_a_pass(demo):
    demo.commit({"tests/test_edited.py": ""})
    demo.spec({"pkg/edited.py": "x = 1\n"})
    passed, output = demo.run()
    assert not passed and "no tests ran" in output


def test_paths_are_the_repositorys(demo):
    demo.spec({"tests/test_new.py": "def test_it():\n    raise ValueError(__file__)\n"})
    _, output = demo.run()
    assert "\nE   ValueError: tests/test_new.py\n" in output and "\nrootdir: .\n" in output


# ── nothing stays, and git never runs after the tests ────────────────────────


def test_the_checkout_is_gone_afterwards_and_the_specs_folder_untouched(demo):
    trees = []

    def remembering(cmd, tree, timeout, env):
        trees.append(tree)
        return plain(cmd, tree, timeout, env)

    demo.spec({"pkg/new.py": "X = 1\n", "tests/test_new.py":
               "from pathlib import Path\n\ndef test_it():\n"
               "    Path('pkg/new.py').write_text('changed by a test')\n"})
    before = sorted(p.relative_to(demo.ws) for p in demo.ws.rglob("*"))
    passed, output = demo.run(runner=remembering)
    assert passed, output
    assert trees and not any(t.exists() for t in trees)
    assert sorted(p.relative_to(demo.ws) for p in demo.ws.rglob("*")) == before
    assert (demo.ws / "pkg/new.py").read_text() == "X = 1\n"


def test_git_never_runs_in_a_checkout_that_tests_have_written_to(demo, monkeypatch):
    """A test can leave a hook or a setting in `.git` that the next git command
    there would run with the daemon's rights."""
    used, after = set(), []
    real = subprocess.run

    def watching(args, *a, **kw):
        if args and args[0] == "git" and str(kw.get("cwd")) in used:
            after.append(args)
        return real(args, *a, **kw)

    def tests(cmd, tree, timeout, env):
        used.add(str(tree))
        return True, "1 passed in 0.01s"

    monkeypatch.setattr(subprocess, "run", watching)
    demo.spec({"tests/test_new.py": "def test_it():\n    pass\n"})
    demo.run(runner=tests)
    assert len(used) == 2 and after == []


# ── the way in ───────────────────────────────────────────────────────────────


def test_python_runs_and_reads_use_the_same_repository(demo):
    assert tr.tested_repository("demo", "pytest") == str(demo.bare)
    assert tr.tested_repository("demo", "swift_test") is None
    state: dict = {}
    files, problems = tr.fetch_repo_files("demo", ["pkg/neighbour.py"], "main", framework="pytest",
                                          ref_state=state)
    assert files == [("pkg/neighbour.py", REPO["pkg/neighbour.py"])] and not problems
    assert state["source"] == "delivery" and state["local_sha"] == co.resolve(str(demo.bare), "main")


def test_the_run_stays_on_the_commit_the_models_were_shown(demo, monkeypatch):
    import json
    shown = co.resolve(str(demo.bare), "main")
    demo.spec({"tests/test_new.py": "def test_it():\n    pass\n", "context.json": json.dumps(
        {"repo": "demo", "base_ref": "main",
         "ref_state": {"source": "delivery", "in_sync": True, "local_sha": shown}})})
    demo.commit({"docs/guide.md": "second\n"})
    monkeypatch.setattr(tr, "_run_confined", lambda cmd, tree, limit, what, extra_env:
                        plain(cmd, tree, limit, extra_env))
    passed, output = tr.run_tests(demo.ws, "pytest", repo="demo", base_ref="main")
    assert passed, output
    assert co.parse_header(output) == {"checkout_ref": shown, "checkout_sha": shown}
    seen = co.parse_results(output)
    assert (seen.new_passed, seen.existing_passed) == (1, 1)
    assert seen.payload() == {"new_tests": {"passed": 1, "failed": 0},
                              "existing_tests": {"passed": 1, "failed": 0}, "existing_failed": []}


@pytest.mark.slow
@pytest.mark.skipif(not tr._sandbox_available(), reason="bwrap sandbox unavailable")
def test_the_sandbox_shows_the_checkout_and_nothing_of_the_spec(demo, monkeypatch):
    monkeypatch.setattr(co, "_WORKERS", 2)
    demo.spec({"design.md": "the design", "tests/test_new.py":
               "import subprocess\nfrom pathlib import Path\n\ndef test_it():\n"
               f"    assert not Path({str(demo.ws)!r}).exists()\n"
               f"    assert not Path({str(demo.bare)!r}).exists()\n"
               "    assert subprocess.run(['git', 'log', '--oneline'], capture_output=True).returncode == 0\n"})
    passed, output = tr.run_tests(demo.ws, "pytest", repo="demo", base_ref="main")
    assert passed, output
    assert co.parse_results(output).existing_passed == 1
