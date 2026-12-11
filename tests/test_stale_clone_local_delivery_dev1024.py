"""DEV-1024: a clone is judged against the repository it delivers to.

`jira-flexible-calendar` delivers to a bare repository on the server, and its
`origin` is the client's GitHub, held back until the operator pushes. The
runner compared the clone with `origin`, so every read warned "STALE CLONE"
about a clone that was ahead.
"""
import logging
import subprocess
from unittest import mock

import pytest

from coding_model_autonomous import test_runner as tr


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args],
                          capture_output=True, text=True, check=True)


def _commit(path, name, body):
    (path / name).write_text(body)
    _git(path, "add", "-A")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", name)
    return _git(path, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """A work tree standing in for the runner's clone, and the bare repository
    it delivers to, holding the work tree's first commit."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "keith")
    first = _commit(work, "a.txt", "one\n")
    bare = tmp_path / "delivery.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    monkeypatch.setenv("AUTONOMOUS_DELIVERY_REMOTES", f"calendar={bare}")
    return work, bare, first


def _runner_says_stale(local):
    """What the runner reports when the clone is not its GitHub origin."""
    return {"ref": "keith", "local_sha": local, "remote": "origin",
            "remote_sha": "d" * 40, "in_sync": False,
            "note": "this clone's keith is NOT origin/keith"}


def _push(work, bare):
    _git(work, "push", "-q", str(bare), "keith")


def test_a_clone_equal_to_the_delivery_branch_is_in_sync(repos):
    _work, bare, first = repos
    state = tr._judged_against_local_delivery("calendar", "keith", _runner_says_stale(first))
    assert state["in_sync"] is True
    assert state["note"] is None
    assert state["remote"] == str(bare)
    assert state["remote_sha"] == first


def test_a_clone_behind_the_delivery_branch_is_stale(repos):
    work, bare, first = repos
    second = _commit(work, "b.txt", "two\n")
    _push(work, bare)
    state = tr._judged_against_local_delivery("calendar", "keith", _runner_says_stale(first))
    assert state["in_sync"] is False
    assert "BEHIND the delivery repository" in state["note"]
    assert first[:12] in state["note"] and second[:12] in state["note"]


def test_a_clone_with_commits_the_delivery_repository_lacks_is_current(repos):
    work, _bare, first = repos
    ahead = _commit(work, "b.txt", "two\n")          # never pushed to the bare repo
    state = tr._judged_against_local_delivery("calendar", "keith", _runner_says_stale(ahead))
    assert state["in_sync"] is True
    assert "does not hold" in state["note"]
    assert state["remote_sha"] == first


def test_a_clone_ahead_of_a_branch_the_delivery_repository_knows_is_current(repos):
    work, bare, first = repos
    ahead = _commit(work, "b.txt", "two\n")
    _git(work, "push", "-q", str(bare), "keith:refs/heads/elsewhere")
    state = tr._judged_against_local_delivery("calendar", "keith", _runner_says_stale(ahead))
    assert state["in_sync"] is True
    assert "ahead of the delivery repository" in state["note"]


def test_a_clone_that_diverged_from_the_delivery_branch_is_not_in_sync(repos):
    work, bare, first = repos
    _git(work, "checkout", "-q", "-b", "side", first)
    side = _commit(work, "side.txt", "side\n")
    _git(work, "push", "-q", str(bare), "side")       # the bare repo knows the commit
    _git(work, "checkout", "-q", "keith")
    _commit(work, "b.txt", "two\n")
    _push(work, bare)
    state = tr._judged_against_local_delivery("calendar", "keith", _runner_says_stale(side))
    assert state["in_sync"] is False
    assert "each moved without the other" in state["note"]


def test_a_repository_that_delivers_to_github_keeps_the_runner_s_answer(repos, monkeypatch):
    _work, _bare, first = repos
    monkeypatch.setenv("AUTONOMOUS_DELIVERY_REMOTES",
                       "calendar=git@github.com:someone/calendar.git")
    reported = _runner_says_stale(first)
    assert tr._judged_against_local_delivery("calendar", "keith", reported) == reported


def test_a_repository_with_no_delivery_remote_keeps_the_runner_s_answer(repos):
    _work, _bare, first = repos
    reported = _runner_says_stale(first)
    assert tr._judged_against_local_delivery("other-repo", "keith", reported) == reported


def test_a_branch_the_delivery_repository_does_not_have_keeps_the_runner_s_answer(repos):
    _work, _bare, first = repos
    reported = _runner_says_stale(first)
    assert tr._judged_against_local_delivery("calendar", "no-such-branch", reported) == reported


def test_git_failing_keeps_the_runner_s_answer(repos, monkeypatch):
    _work, _bare, first = repos
    monkeypatch.setattr(tr, "_git_in", mock.Mock(side_effect=OSError("no git")))
    reported = _runner_says_stale(first)
    assert tr._judged_against_local_delivery("calendar", "keith", reported) == reported


class _Resp:
    status_code = 200

    def __init__(self, body):
        self._b = body

    def json(self):
        return self._b


def _fetch(monkeypatch, state):
    monkeypatch.setattr(tr, "_SESSION", mock.Mock(post=mock.Mock(return_value=_Resp(
        {"files": [{"path": "a.txt", "content": "x"}], "ref_state": state}))))
    monkeypatch.setattr(tr, "_is_self_target_repo", lambda repo: False)
    filled: dict = {}
    tr.fetch_repo_files("calendar", ["a.txt"], "keith", ref_state=filled)
    return filled


def test_the_read_is_quiet_when_the_clone_is_ahead(repos, monkeypatch, caplog):
    work, _bare, _first = repos
    ahead = _commit(work, "b.txt", "two\n")
    with caplog.at_level(logging.WARNING):
        filled = _fetch(monkeypatch, _runner_says_stale(ahead))
    assert "STALE CLONE" not in caplog.text
    assert filled["in_sync"] is True


def test_the_read_still_warns_when_the_clone_is_behind(repos, monkeypatch, caplog):
    work, bare, first = repos
    _commit(work, "b.txt", "two\n")
    _push(work, bare)
    with caplog.at_level(logging.WARNING):
        filled = _fetch(monkeypatch, _runner_says_stale(first))
    assert "STALE CLONE serving repo=calendar" in caplog.text
    assert "BEHIND the delivery repository" in caplog.text
    assert filled["in_sync"] is False
