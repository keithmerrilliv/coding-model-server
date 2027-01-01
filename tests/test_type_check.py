"""The repository's TypeScript compiler runs beside jest and vitest, and a new
error fails the run like a build that failed (DEV-1231).

The compiler here is a stand-in that reports what its tree holds: every
`.ts` file with the word WRONG in it has an error on that line.
"""
import subprocess

import pytest

from coding_model_autonomous import diagnostics
from coding_model_autonomous import test_runner as tr
from coding_model_autonomous import type_check as tc

GREEN = " Test Files  1 passed (1)\n      Tests  3 passed (3)\n"
RED = " Test Files  1 failed (1)\n      Tests  1 failed | 2 passed (3)\n"


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repository(tmp_path, monkeypatch):
    """Registers a repository `demo` with the files given."""
    def make(files):
        work = tmp_path / "work"
        for rel, text in files.items():
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_text(text)
        _git("init", "-q", "-b", "main", cwd=work)
        _git("add", ".", cwd=work)
        _git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "commit", "-q", "-m", "base", cwd=work)
        bare = tmp_path / "demo.git"
        _git("clone", "-q", "--bare", str(work), str(bare), cwd=tmp_path)
        monkeypatch.setenv("AUTONOMOUS_DELIVERY_REMOTES", f"demo={bare}")
    return make


@pytest.fixture
def spec(tmp_path):
    def make(files):
        folder = tmp_path / "specs" / "spec_t"
        for rel, text in files.items():
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_text(text)
        return folder
    return make


def _tsc(tree):
    """(exited zero, output) of the stand-in compiler."""
    lines = []
    for path in sorted(tree.rglob("*.ts")):
        rel = path.relative_to(tree)
        if rel.parts[0] == "node_modules":
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if "WRONG" in line:
                lines += [f"{rel}({number},7): error TS2322: Type of {line.split()[1]} is wrong.",
                          "  Type 'string' is not assignable to type 'number'."]
    return not lines, "\n".join(lines)


@pytest.fixture
def run(monkeypatch):
    """Runs the spec's tests; `calls` is what ran, in order, and `tests` and
    `tsc` say what the two come back with."""
    class Runs:
        calls: list = []
        tests = (True, GREEN)
        tsc = staticmethod(_tsc)

        def __call__(self, folder, framework="vitest"):
            self.calls = []
            return tr.run_tests(folder, framework=framework, repo="demo", base_ref="main")

    runs = Runs()

    def provision(tree):
        runs.calls.append("install")
        if runs.installs_compiler:
            (tree / tc.COMPILER).parent.mkdir(parents=True)
            (tree / tc.COMPILER).write_text("")
        return True, ""

    def confined(cmd, tree, timeout, **kwargs):
        assert not kwargs.get("share_net")
        if cmd[0] != tc.COMPILER:
            runs.calls.append("tests")
            return runs.tests
        assert cmd[1:] == ["--noEmit", "--pretty", "false"]
        assert (tree / tc.COMPILER).exists()
        runs.calls.append("types")
        return runs.tsc(tree)

    runs.installs_compiler = True
    monkeypatch.setattr(tr, "_provision_node_modules", provision)
    monkeypatch.setattr(tr, "_run_confined", confined)
    return runs


BASE = {"package.json": "{}\n", "tsconfig.json": "{}\n", "src/a.ts": "const a = 1\n"}


def test_an_error_the_spec_adds_fails_a_green_run(repository, spec, run):
    repository(BASE)
    ok, output = run(spec({"src/new.ts": "const fine = 1\nconst bad = WRONG\n"}))
    assert not ok
    assert "src/new.ts:2:7: error: TS2322: Type of bad is wrong." in output
    assert "Type 'string' is not assignable to type 'number'." in output
    # The tests ran too, and what they say is still there.
    assert "Tests  3 passed (3)" in output


def test_it_is_read_as_a_build_that_failed(repository, spec, run):
    repository(BASE)
    folder = spec({"src/new.ts": "const bad = WRONG\n"})
    for framework in ("vitest", "jest"):
        ok, output = run(folder, framework)
        reason = diagnostics.read(output, framework, passed=ok).build_failure
        assert reason == "src/new.ts:1:7: error: TS2322: Type of bad is wrong."


def test_without_an_error_the_tests_decide(repository, spec, run):
    repository(BASE)
    folder = spec({"src/new.ts": "const fine = 1\n"})
    ok, output = run(folder)
    assert ok
    assert output.rstrip().endswith("[type check] no errors")
    run.tests = (False, RED)
    ok, output = run(folder)
    assert not ok
    assert diagnostics.read(output, "vitest", passed=ok).build_failure is None


def test_an_error_of_the_repository_is_not_the_specs(repository, spec, run):
    repository({**BASE, "src/old.ts": "const old = WRONG\n"})
    ok, output = run(spec({"src/new.ts": "const fine = 1\n"}))
    assert ok
    assert "[type check] 1 error(s), all of them in the repository without this spec's files" in output
    assert run.calls == ["install", "types", "types", "tests"]


def test_an_old_error_that_moved_is_still_old(repository, spec, run):
    repository({**BASE, "src/old.ts": "const old = WRONG\n"})
    ok, output = run(spec({"src/old.ts": "// one more line\nconst old = WRONG\n"}))
    assert ok, output


def test_only_the_new_one_of_two_errors_is_named(repository, spec, run):
    repository({**BASE, "src/old.ts": "const old = WRONG\n"})
    ok, output = run(spec({"src/old.ts": "const old = WRONG\nconst more = WRONG\n"}))
    assert not ok
    assert "1 new error(s)" in output
    assert "Type of more is wrong." in output
    assert "Type of old is wrong." not in output


def test_the_same_error_a_second_time_is_new(repository, spec, run):
    repository({**BASE, "src/old.ts": "const old = WRONG\n"})
    ok, output = run(spec({"src/old.ts": "const old = WRONG\nconst old = WRONG\n"}))
    assert not ok
    assert "1 new error(s)" in output


def test_a_long_list_is_cut_and_counted(repository, spec, run):
    repository(BASE)
    ok, output = run(spec({"src/new.ts": "".join(f"const x{n} = WRONG\n" for n in range(25))}))
    assert not ok
    assert "25 new error(s)" in output
    assert output.count(": error: TS2322: ") == 20
    assert "... and 5 more" in output


@pytest.mark.parametrize("said", ["", "Killed", "error TS5083: Cannot read file 'x.json'."])
def test_a_check_that_cannot_be_judged_fails_nobody(repository, spec, run, said):
    repository(BASE)
    run.tsc = lambda tree: (False, said)
    ok, output = run(spec({"src/new.ts": "const fine = 1\n"}))
    assert ok
    assert "[type check] could not be judged" in output
    assert said in output


def test_neither_does_a_repository_that_cannot_be_judged(repository, spec, run):
    repository(BASE)
    run.tsc = lambda tree: _tsc(tree) if (tree / "src/new.ts").exists() else (False, "Killed")
    ok, output = run(spec({"src/new.ts": "const bad = WRONG\n"}))
    assert ok
    assert "[type check] the repository alone could not be judged" in output


def test_types_come_before_the_tests(repository, spec, run):
    """A test may write a file the compiler would read."""
    repository(BASE)
    run(spec({"src/new.ts": "const fine = 1\n"}))
    assert run.calls == ["install", "types", "tests"]


def test_it_needs_settings_and_a_compiler(repository, spec, run):
    repository({name: text for name, text in BASE.items() if name != "tsconfig.json"})
    folder = spec({"src/new.ts": "const bad = WRONG\n"})
    ok, output = run(folder)
    assert ok and "[type check]" not in output
    (folder / "tsconfig.json").write_text("{}\n")
    run.installs_compiler = False
    ok, output = run(folder)
    assert ok and "[type check]" not in output


def test_node_test_installs_nothing_and_checks_nothing(repository, spec, run):
    repository(BASE)
    run.tests = (True, "# tests 1\n# pass 1\n# fail 0\n")
    ok, output = run(spec({"src/new.ts": "const bad = WRONG\n"}), "node_test")
    assert ok and run.calls == ["tests"]
