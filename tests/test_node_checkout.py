"""A jest, vitest or node:test run that names a repository on this host sees the
whole repository (DEV-1019), in the same checkout as a Python run (DEV-1225;
what goes into a checkout is tested in test_checkout.py).
"""
import json
import subprocess

import pytest

from coding_model_autonomous import checkout as co
from coding_model_autonomous import test_runner as tr

BASE_FILES = {
    "package.json": '{"name": "demo"}\n',
    "src/a.ts": "export const a = 1;\n",
    "src/b.ts": "export const b = 2;\n",
    "config/locked.json": '{"base": true}\n',
    "web/tests/old.test.mjs": "// the repository's\n",
    "other/far.test.js": "// another part's\n",
}


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def bare(tmp_path, monkeypatch):
    """A bare repo with one commit on `trunk`, registered as repo `demo`."""
    work = tmp_path / "work"
    work.mkdir()
    _git("init", "-q", "-b", "trunk", cwd=work)
    for rel, text in BASE_FILES.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_text(text)
    _git("add", ".", cwd=work)
    _git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "commit", "-q", "-m", "base", cwd=work)
    bare = tmp_path / "demo.git"
    _git("clone", "-q", "--bare", str(work), str(bare), cwd=tmp_path)
    monkeypatch.setenv("AUTONOMOUS_DELIVERY_REMOTES", f"demo={bare}")
    return bare


@pytest.fixture
def ws(tmp_path):
    spec_dir = tmp_path / "specs" / "spec_t"
    (spec_dir / "src").mkdir(parents=True)
    (spec_dir / "src" / "a.ts").write_text("export const a = 42;\n")
    (spec_dir / "design.md").write_text("# design\n")
    return spec_dir


@pytest.fixture
def runs(monkeypatch):
    """What was installed and run, with the files as they were at that moment."""
    seen = {}

    def provision(run_dir):
        seen["install"] = run_dir
        return True, ""

    def confined(cmd, run_dir, timeout, **kwargs):
        seen.update(cmd=cmd, dir=run_dir, kwargs=kwargs, files={
            p.relative_to(run_dir).as_posix(): p.read_text()
            for p in run_dir.rglob("*") if p.is_file() and ".git" not in p.parts})
        return True, f"{run_dir}/src/a.ts\n Test Files  1 passed (1)"

    monkeypatch.setattr(tr, "_provision_node_modules", provision)
    monkeypatch.setattr(tr, "_run_confined", confined)
    return seen


def test_a_vitest_run_installs_and_runs_in_the_checkout(bare, ws, runs):
    passed, out = tr.run_tests(ws, "vitest", repo="demo", base_ref="trunk")
    assert passed
    assert runs["install"] == runs["dir"] and not runs["dir"].exists()
    assert ws not in runs["dir"].parents
    assert runs["cmd"][:2] == ["node_modules/.bin/vitest", "run"]
    assert runs["files"] == {**BASE_FILES, "src/a.ts": "export const a = 42;\n"}
    assert co.parse_header(out)["checkout_ref"] == "trunk" and "\nsrc/a.ts\n" in out
    assert co.parse_results(out) is None        # one suite: nothing to tell apart


def test_a_protected_path_keeps_the_base_content(bare, ws, runs):
    (ws / "config").mkdir()
    (ws / "config" / "locked.json").write_text('{"base": false}\n')
    _, out = tr.run_tests(ws, "vitest", repo="demo", base_ref="trunk",
                          protected_paths=["config/locked.json"])
    assert runs["files"]["config/locked.json"] == BASE_FILES["config/locked.json"]
    assert "the repository's version kept: config/locked.json" in out


def test_a_node_test_run_takes_the_specs_tests_and_those_beside_them(bare, ws, runs):
    (ws / "web" / "tests").mkdir(parents=True)
    (ws / "web" / "tests" / "new.test.mjs").write_text("// the spec's\n")
    tr.run_tests(ws, "node_test", repo="demo", base_ref="trunk")
    assert "install" not in runs
    assert runs["cmd"][-2:] == ["web/tests/new.test.mjs", "web/tests/old.test.mjs"]


def test_an_unknown_base_is_named_and_nothing_runs(bare, ws, runs):
    passed, out = tr.run_tests(ws, "vitest", repo="demo", base_ref="no-such")
    assert not passed and "no commit 'no-such'" in out and not runs


@pytest.mark.parametrize("repo", [None, "unregistered"])
def test_without_a_repository_here_the_specs_folder_is_tested(bare, ws, runs, repo):
    _, out = tr.run_tests(ws, "vitest", repo=repo, base_ref="trunk")
    assert runs["dir"] == ws and co.parse_header(out) is None


def test_the_run_stays_on_the_commit_the_models_were_shown(bare, ws, runs, tmp_path):
    sha = co.resolve(str(bare), "trunk")
    (ws / "context.json").write_text(json.dumps({
        "repo": "demo", "base_ref": "trunk",
        "ref_state": {"source": "delivery", "in_sync": True, "local_sha": sha}}))
    work = tmp_path / "work"
    (work / "src" / "b.ts").write_text("moved on\n")
    _git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-am", "two", cwd=work)
    _git("push", "-q", str(bare), "trunk", cwd=work)
    tr.run_tests(ws, "vitest", repo="demo", base_ref="trunk")
    assert runs["files"]["src/b.ts"] == BASE_FILES["src/b.ts"]
