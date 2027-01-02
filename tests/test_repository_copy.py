"""A repository on GitHub is fetched to this host, and specs are tested against that copy (DEV-1260)."""
import subprocess

import pytest

from coding_model_autonomous import checkout, delivery, repository_copy, test_runner
from coding_model_autonomous.test_runner import problems_indicate_runner_outage

needs_sandbox = pytest.mark.skipif(not test_runner._sandbox_available(), reason="needs bwrap")


def _git(where, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=where, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """`far`, reached by an address like one on GitHub, and a clone to push from."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "a.py").write_text("def one():\n    return 1\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "first")
    _git(tmp_path, "clone", "-q", "--bare", "work", "far.git")
    _git(work, "remote", "add", "origin", str(tmp_path / "far.git"))
    monkeypatch.setenv("AUTONOMOUS_REPOSITORY_COPIES", str(tmp_path / "copies"))
    monkeypatch.setattr(delivery, "delivery_remotes", lambda: {"far": f"file://{tmp_path}/far.git"})
    monkeypatch.setattr(delivery, "_delivery_key", lambda repo: "")
    return work


def _push(work, text):
    (work / "a.py").write_text(text)
    _git(work, "commit", "-qam", "next")
    _git(work, "push", "-q", "origin", "main")
    return _git(work, "rev-parse", "HEAD")


def _later(tmp_path):
    """The copy is no longer fresh."""
    (tmp_path / "copies/far.git/fetched").write_text("1\n")


def _cut_off(tmp_path):
    (tmp_path / "far.git").rename(tmp_path / "gone.git")


@pytest.mark.parametrize("remote, far", [
    ("git@github.com:me/x.git", True), ("ssh://git@host/x.git", True), ("https://github.com/me/x.git", True),
    ("/srv/git/x.git", False), ("~/git/x.git", False), ("git/x.git", False), ("", False),
])
def test_what_is_an_address(remote, far):
    assert repository_copy.is_address(remote) is far


def test_the_first_read_makes_the_copy_and_a_later_one_sees_what_was_pushed(tmp_path, remote):
    state = {}
    files, problems = test_runner.fetch_repo_files("far", ["a.py", "new.py"], "main", framework="pytest", ref_state=state)
    assert files == [("a.py", "def one():\n    return 1\n")] and [p.split(":")[0] for p in problems] == ["new.py"]
    assert state["source"] == "delivery" and state["in_sync"] and "note" not in state

    sha = _push(remote, "def one():\n    return 2\n")
    assert checkout.resolve(checkout.source_of("far", fetch=True), "main") != sha      # fresh: not asked again
    _later(tmp_path)
    assert checkout.resolve(checkout.source_of("far"), "main") != sha                  # a test run does not fetch
    assert checkout.resolve(checkout.source_of("far", fetch=True), "main") == sha


def test_a_branch_rewritten_or_deleted_there_is_so_here(tmp_path, remote):
    _git(remote, "push", "-q", "origin", "main:topic")
    source = checkout.source_of("far", fetch=True)
    assert checkout.resolve(source, "topic")
    _git(remote, "push", "-q", "origin", ":topic")
    _git(remote, "commit", "-q", "--amend", "-m", "again")
    _git(remote, "push", "-q", "--force", "origin", "main")
    _later(tmp_path)
    source = checkout.source_of("far", fetch=True)
    assert checkout.resolve(source, "topic") is None
    assert checkout.resolve(source, "main") == _git(remote, "rev-parse", "HEAD")


@needs_sandbox
def test_out_of_reach_the_last_copy_is_used_and_it_says_so(tmp_path, remote):
    checkout.source_of("far", fetch=True)
    _later(tmp_path)
    _cut_off(tmp_path)
    state = {}
    files, _ = test_runner.fetch_repo_files("far", ["a.py"], "main", framework="pytest", ref_state=state)
    assert files and "could not be reached" in state["note"]
    spec = tmp_path / "spec_1"
    (spec / "tests").mkdir(parents=True)
    (spec / "tests/test_a.py").write_text("from a import one\n\n\ndef test_one():\n    assert one() == 1\n")
    passed, output = test_runner.run_tests(spec, framework="pytest", repo="far", base_ref="main")
    assert passed and "[repository copy] the remote could not be reached" in output

    (tmp_path / "gone.git").rename(tmp_path / "far.git")
    _later(tmp_path)
    assert repository_copy.note(checkout.source_of("far", fetch=True)) == ""


def test_without_a_copy_nothing_is_tested_and_the_spec_waits(tmp_path, remote):
    _cut_off(tmp_path)
    files, problems = test_runner.fetch_repo_files("far", ["a.py"], "main", framework="pytest")
    assert files == [] and problems_indicate_runner_outage(problems, ["a.py"])
    spec = tmp_path / "spec_1"
    (spec / "tests").mkdir(parents=True)
    (spec / "tests/test_a.py").write_text("def test_alone():\n    assert True\n")
    passed, output = test_runner.run_tests(spec, framework="pytest", repo="far", base_ref="main")
    assert not passed and "no tests were run" in output


def test_a_clone_cut_short_is_no_copy(tmp_path, remote, monkeypatch):
    half = tmp_path / "copies/far.git.new"
    half.mkdir(parents=True)
    (half / "HEAD").write_text("ref: refs/heads/main\n")
    source = checkout.source_of("far")
    assert checkout.resolve(source, "main") and not half.exists()


def test_a_key_that_cannot_be_read_is_named_and_nothing_else_is_tried(tmp_path, remote, monkeypatch):
    monkeypatch.setattr(delivery, "_delivery_key", lambda repo: str(tmp_path / "no-key"))
    copy = repository_copy.copy_of("far", delivery.delivery_remotes()["far"])
    assert not copy.exists and "no-key is not readable" in copy.problem


def test_a_repository_tested_on_a_mac_gets_no_copy(tmp_path, remote):
    assert test_runner.tested_repository("far", "swift_test") is None
    assert not (tmp_path / "copies").exists()
    assert test_runner.lives_elsewhere("far") and not test_runner.lives_elsewhere("unknown")
