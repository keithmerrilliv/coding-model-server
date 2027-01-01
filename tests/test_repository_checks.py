"""A repository's own checks run beside a spec's tests, and one the spec breaks
sends the code back like a build that failed (DEV-1234)."""
import subprocess
import sys

import pytest
import yaml

from coding_model_autonomous import diagnostics
from coding_model_autonomous import repository_checks as rc
from coding_model_autonomous import test_runner as tr
from coding_model_autonomous import test_strategy as ts
from coding_model_server.daemon import implementer_stage

GREEN = {"vitest": " Test Files  1 passed (1)\n      Tests  3 passed (3)\n",
         "pytest": "==== 3 passed in 0.10s ====\n"}
RED = {"vitest": " Test Files  1 failed (1)\n      Tests  1 failed | 2 passed (3)\n",
       "pytest": "==== 1 failed, 2 passed in 0.10s ====\n"}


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


@pytest.fixture
def run(monkeypatch):
    """Runs a spec's tests with checks. The stand-in lint refuses a tree in
    which any file holds the word UNUSED, and names that file."""
    class Runs:
        green = True
        framework = "pytest"

        def __call__(self, folder, *checks, framework="pytest"):
            self.framework, self.checked = framework, []
            return tr.run_tests(folder, framework=framework, repo="demo", base_ref="main",
                                checks=list(checks) or None)

    runs = Runs()

    def provision(tree):
        (tree / "node_modules").mkdir()
        return True, ""

    def confined(cmd, tree, timeout, *, what, **kwargs):
        assert not kwargs.get("share_net")
        if what != "check":
            return runs.green, (GREEN if runs.green else RED)[runs.framework]
        runs.checked.append(cmd)
        runs.packages = (tree / "node_modules").is_dir()
        bad = sorted(p.relative_to(tree).as_posix() for p in tree.rglob("*")
                     if p.is_file() and ".git" not in p.parts and "UNUSED" in p.read_text())
        return not bad, "".join(f"{p}: UNUSED is never used\n" for p in bad)

    monkeypatch.setattr(tr, "_provision_node_modules", provision)
    monkeypatch.setattr(tr, "_run_confined", confined)
    return runs


BASE = {"README.md": "demo\n", "src/a.py": "A = 1\n"}
FRAMEWORKS = pytest.mark.parametrize("framework", ["pytest", "vitest"])


# ── running them ────────────────────────────────────────────────────────────


@FRAMEWORKS
def test_a_check_the_spec_breaks_fails_a_green_run(repository, spec, run, framework):
    repository(BASE)
    ok, output = run(spec({"src/b.py": "UNUSED = 1\n"}), "npm run lint", framework=framework)
    assert not ok
    assert "[check] failed: npm run lint\nsrc/b.py: UNUSED is never used" in output
    assert "3 passed" in output


@FRAMEWORKS
def test_it_goes_back_like_a_build_that_failed(repository, spec, run, framework):
    repository(BASE)
    ok, output = run(spec({"src/b.py": "UNUSED = 1\n"}), "npm run lint", framework=framework)
    assert diagnostics.read(output, framework, passed=ok).build_failure == "[check] failed: npm run lint"


@FRAMEWORKS
def test_checks_that_pass_are_named(repository, spec, run, framework):
    repository(BASE)
    ok, output = run(spec({"src/b.py": "B = 1\n"}), "npm run lint", "npm run types", framework=framework)
    assert ok
    assert output.endswith("[check] passed: npm run lint\n[check] passed: npm run types")


@FRAMEWORKS
def test_a_check_that_fails_without_the_spec_too_does_not_count(repository, spec, run, framework):
    repository({**BASE, "src/old.py": "UNUSED = 1\n"})
    ok, output = run(spec({"src/b.py": "B = 1\n"}), "npm run lint", framework=framework)
    assert ok
    assert "[check] not counted: npm run lint" in output
    assert "[check] failed" not in output


@FRAMEWORKS
def test_red_tests_are_enough_to_send_back(repository, spec, run, framework):
    repository(BASE)
    run.green = False
    ok, output = run(spec({"src/b.py": "UNUSED = 1\n"}), "npm run lint", framework=framework)
    assert not ok
    assert run.checked == [] and "[check]" not in output


@FRAMEWORKS
def test_without_checks_nothing_is_said(repository, spec, run, framework):
    repository(BASE)
    ok, output = run(spec({"src/b.py": "UNUSED = 1\n"}), framework=framework)
    assert ok and "[check]" not in output


def test_the_repository_alone_is_looked_at_only_for_a_failed_check(repository, spec, run):
    repository(BASE)
    run(spec({"src/b.py": "B = 1\n"}), "one", "two")
    assert run.checked == [["one"], ["two"]]
    run(spec({"src/b.py": "UNUSED = 1\n"}), "one")
    assert run.checked == [["one"], ["one"]]


def test_the_repository_alone_has_the_packages_too(repository, spec, run):
    repository(BASE)
    run(spec({"src/b.py": "UNUSED = 1\n"}), "npm run lint", framework="vitest")
    assert len(run.checked) == 2 and run.packages


def test_a_command_is_split_and_no_shell_reads_it(repository, spec, run):
    repository(BASE)
    run(spec({"src/b.py": "B = 1\n"}), "npm run lint -- 'src/a b' ; rm -rf .", "python -m ruff check")
    assert run.checked == [["npm", "run", "lint", "--", "src/a b", ";", "rm", "-rf", "."],
                           [sys.executable, "-m", "ruff", "check"]]


def test_a_long_output_keeps_its_end(repository, tmp_path):
    repository(BASE)
    source = tmp_path / "demo.git"
    sha = subprocess.run(["git", "--git-dir", str(source), "rev-parse", "main"],
                         capture_output=True, text=True, check=True).stdout.strip()
    tree = tmp_path / "tree"
    tree.mkdir()
    ok, said = rc.run_checks(tree, str(source), sha, ["lint"],
                             lambda cmd, where: (where != tree, "x" * 9000 + "\nthe last line"))
    assert not ok
    assert said.endswith("the last line") and len(said) < 4200


# ── what the model is told ──────────────────────────────────────────────────


def test_the_model_gets_the_checks_own_words():
    output = f"{GREEN['vitest']}\n[check] passed: npm run types\n[check] failed: npm run lint\nsrc/b.ts\n  3:7 error UNUSED"
    told = implementer_stage._build_failure_feedback(output, "[check] failed: npm run lint", "vitest", ["src/b.ts"])
    assert told.startswith("## A check of the repository failed")
    assert "[check] failed: npm run lint\nsrc/b.ts\n  3:7 error UNUSED" in told
    assert "does not compile" not in told


def test_a_build_that_failed_is_told_as_before():
    assert rc.feedback("src/a.ts:3:7: error: TS2322: wrong") is None
    told = implementer_stage._build_failure_feedback(
        "src/a.ts:3:7: error: TS2322: wrong", "src/a.ts:3:7: error: TS2322: wrong", "vitest", ["src/a.ts"])
    assert told.startswith("## The code does not compile")


# ── where they come from ────────────────────────────────────────────────────


def _spec_md(strategy):
    return f"# Demo\n\n## test_strategy\n\n```yaml\n{yaml.safe_dump(strategy)}```\n"


def _plan(strategy):
    return yaml.safe_dump({"title": "demo", "test_strategy": strategy})


STRATEGY = {"repo": "demo", "framework": "vitest"}


def test_the_specs_checks_win_over_the_plans():
    spec_md = _spec_md({**STRATEGY, "checks": ["npm run lint"]})
    for planned in (STRATEGY, {**STRATEGY, "checks": ["npm run fmt"]}):
        fixed = yaml.safe_load(ts.overlay_operator_test_strategy(_plan(planned), spec_md, "spec_t"))
        assert fixed["test_strategy"]["checks"] == ["npm run lint"]


def test_a_check_only_the_plan_names_is_dropped():
    fixed = ts.overlay_operator_test_strategy(
        _plan({**STRATEGY, "checks": ["npm run fmt"]}), _spec_md(STRATEGY), "spec_t")
    assert not yaml.safe_load(fixed)["test_strategy"]["checks"]


@pytest.mark.parametrize("checks, word", [
    ("npm run lint", "list"), ([], ""), ([""], "list"), ([3], "list"), (["npm 'run"], "npm 'run")])
def test_checks_that_cannot_run_are_refused_at_the_plan(checks, word):
    strategy = {**STRATEGY, "checks": checks}
    found = [p for p in ts.validate_test_strategy(_plan(strategy), _spec_md(strategy)) if "check" in p]
    assert (len(found) == 1 and word in found[0]) if word else found == []


def test_a_mac_framework_has_none():
    strategy = {"repo": "demo", "framework": "swift_test", "checks": ["swiftlint"]}
    found = ts.validate_test_strategy(_plan(strategy), _spec_md(strategy))
    assert any("`checks`" in p and "swift_test" in p for p in found)
