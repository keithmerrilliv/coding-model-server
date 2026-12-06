"""A plan-sourced base_ref never reaches git as an option (DEV-1004, SEC-9).

`git show <base_ref>:<path>` puts the ref and the path in one argument, so
`--` cannot fence it off; a base_ref of `--output=<file>` made git write a
file. The ref is refused at plan validation, at context assembly, and at
each git call site on both hosts.
"""
from __future__ import annotations

import subprocess

import pytest

from coding_model_autonomous import test_runner as tr
from coding_model_autonomous import test_strategy as ts
from coding_model_autonomous.context import assemble


def _repo(tmp_path):
    path = tmp_path / "proj"
    path.mkdir()
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    (path / "a.txt").write_text("hello\n")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.email=t@t", "-c",
                    "user.name=t", "commit", "-qm", "init"], check=True)
    return path


@pytest.mark.parametrize("ref", [
    "--output=/tmp/x", "-p", "main branch", "main\n", "ma\tin", "main\x00", ""])
def test_unsafe_refs_are_named(ref):
    assert tr.unsafe_ref_reason(ref)


@pytest.mark.parametrize("ref", ["HEAD", "main", "origin/main", "v1.2", "HEAD~1",
                                 "a" * 40, "feature/x-y_z"])
def test_ordinary_refs_pass(ref):
    assert tr.unsafe_ref_reason(ref) is None


def test_local_read_does_not_let_git_write_a_file(tmp_path):
    repo = _repo(tmp_path)
    target = tmp_path / "written"
    files, problems = tr._read_local_repo_files(
        repo, ["a.txt"], f"--output={target}")
    assert not target.exists()
    assert files == []
    assert problems and problems[0].startswith("a.txt:")


def test_local_read_still_reads_a_good_ref(tmp_path):
    repo = _repo(tmp_path)
    files, problems = tr._read_local_repo_files(repo, ["a.txt"], "HEAD")
    assert files == [("a.txt", "hello\n")] and problems == []


def test_fetch_refuses_per_path_not_as_an_outage(monkeypatch):
    def boom(*a, **k):  # the runner must not be contacted
        raise AssertionError("runner contacted with an unsafe ref")
    monkeypatch.setattr(tr._SESSION, "post", boom)
    files, problems = tr.fetch_repo_files("proj", ["a.swift", "b.swift"], "-x")
    assert files == []
    assert len(problems) == 2
    assert not tr.problems_indicate_runner_outage(problems, ["a.swift", "b.swift"])


def test_plan_validation_bounces_an_option_shaped_base_ref():
    plan = "test_strategy:\n  framework: pytest\n  base_ref: --output=/tmp/x\n"
    problems = ts.validate_test_strategy(plan, "")
    assert any("base_ref" in p for p in problems)
    ok = "test_strategy:\n  framework: pytest\n  base_ref: main\n"
    assert not any("base_ref" in p for p in ts.validate_test_strategy(ok, ""))


def test_context_assembly_does_not_fetch_with_an_unsafe_ref(tmp_path):
    calls = []

    def fetch(repo, paths, base_ref="HEAD", timeout=30):
        calls.append(base_ref)
        return [], []
    plan = {"test_strategy": {"repo": "proj", "base_ref": "--output=/tmp/x"},
            "phases": [{"name": "implement", "outputs": ["src/a.py"]}]}
    ctx, fetched = assemble(spec_id="s", spec_dir=tmp_path, plan=plan, spec_md="",
                            role="architect", fetch=fetch, now=1.0)
    assert calls == [] and fetched is False
    assert [o.path for o in ctx.omitted] == ["src/a.py"]
    assert "refused" in ctx.omitted[0].reason


# ── the Mac runner ──────────────────────────────────────────────────────────

HEADERS = {"X-Runner-Key": "test-key"}


def test_runner_read_files_refuses_an_option_shaped_ref(tmp_path, runner_client):
    repo = _repo(tmp_path)
    client = runner_client(repo)
    target = tmp_path / "written"
    resp = client.post("/v1/read_files", headers=HEADERS, json={
        "repo": "proj", "base_ref": f"--output={target}", "paths": ["a.txt"]})
    assert resp.status_code == 400
    assert not target.exists()


def test_runner_run_tests_refuses_an_option_shaped_ref(tmp_path, runner_client):
    repo = _repo(tmp_path)
    client = runner_client(repo)
    resp = client.post("/v1/run_tests", headers=HEADERS, json={
        "spec_id": "s1", "repo": "proj", "base_ref": "-x",
        "framework": "swift_test"})
    assert resp.status_code == 400


def test_runner_git_show_refuses_directly(tmp_path):
    from mac_runner import server
    repo = _repo(tmp_path)
    target = tmp_path / "written"
    proc = server._git_show(repo, f"--output={target}", "a.txt")
    assert proc.returncode != 0
    assert not target.exists()
