"""DEV-1084 and DEV-1085: the Mac runner serves the commit the remote holds, says
which one it built, and refuses a tree it cannot rightly build.

Seen 2026-12-18: after ElectricSheep main was pushed to 32f3ecb, a dispatch for
`main` rebuilt the clone's stale eaf521f and reported a test the push had fixed,
and a dispatch for `32f3ecb` was refused as an invalid reference. The response
named no commit, so nothing said the wrong tree had been tested.

Real git throughout (a bare remote, a seed that pushes to it, the registered
clone); only the build command is faked.
"""
import json
import subprocess
import types

import pytest

from coding_model_autonomous import outcome, test_runner
from mac_runner import lfs, refresh, server
from mac_runner.workspace import RepoStateError, worktree


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args],
                          capture_output=True, text=True, check=False)


def _commit(path, name, body):
    (path / name).parent.mkdir(parents=True, exist_ok=True)
    (path / name).write_text(body)
    _git(path, "add", "-A")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", name)
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def _push(seed, origin, branch="main"):
    assert _git(seed, "push", "-q", str(origin), branch).returncode == 0


@pytest.fixture(autouse=True)
def _fresh_cache():
    refresh.clear_cache()
    server._REMOTE_CACHE.clear()
    yield
    refresh.clear_cache()


@pytest.fixture
def upstream(tmp_path):
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _commit(seed, "a.txt", "one\n")
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], check=True)
    _git(seed, "remote", "add", "origin", str(origin))
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    return origin, seed, clone


# ── refresh.serve ────────────────────────────────────────────────────────────

def test_a_clone_behind_its_remote_serves_the_remote_commit(upstream):
    origin, seed, clone = upstream
    old = _git(clone, "rev-parse", "HEAD").stdout.strip()
    new = _commit(seed, "a.txt", "two\n")
    _push(seed, origin)

    got = refresh.serve(clone, "main")
    assert got.sha == new
    assert got.local_sha == old
    assert got.in_sync is True
    assert got.refuse is None
    # main is checked out in the clone: the working tree is never moved.
    assert _git(clone, "rev-parse", "main").stdout.strip() == old
    assert "left where it is" in got.note


def test_a_branch_nobody_has_checked_out_is_fast_forwarded(upstream):
    origin, seed, clone = upstream
    _git(seed, "checkout", "-q", "-b", "feature")
    _commit(seed, "f.txt", "f1\n")
    _push(seed, origin, "feature")
    _git(clone, "fetch", "-q", "origin", "feature:feature")
    new = _commit(seed, "f.txt", "f2\n")
    _push(seed, origin, "feature")

    got = refresh.serve(clone, "feature")
    assert got.sha == new
    assert _git(clone, "rev-parse", "feature").stdout.strip() == new


def test_a_pushed_commit_the_clone_never_fetched_is_fetched(upstream):
    origin, seed, clone = upstream
    new = _commit(seed, "a.txt", "two\n")
    _push(seed, origin)

    full = refresh.serve(clone, new)
    assert full.sha == new and full.refuse is None
    assert "fetched" in full.note


def test_a_short_sha_the_clone_never_fetched_is_found_by_a_branch_fetch(upstream):
    origin, seed, clone = upstream
    new = _commit(seed, "a.txt", "two\n")
    _push(seed, origin)

    got = refresh.serve(clone, new[:7])
    assert got.sha == new


def test_a_commit_nobody_has_is_refused(upstream):
    _, _, clone = upstream
    got = refresh.serve(clone, "deadbeef" * 5)
    assert got.sha is None
    assert "neither in this clone nor on origin" in got.refuse


def test_a_clone_ahead_of_its_remote_serves_itself(upstream):
    # DEV-1024: a repository that delivers elsewhere holds commits back from
    # its origin on purpose. The clone is the newer tree.
    _, _, clone = upstream
    mine = _commit(clone, "local.txt", "held back\n")
    got = refresh.serve(clone, "main")
    assert got.sha == mine
    assert got.in_sync is False
    assert got.refuse is None
    assert "ahead" in got.note


def test_diverged_history_is_refused_with_both_commits(upstream):
    origin, seed, clone = upstream
    mine = _commit(clone, "local.txt", "mine\n")
    theirs = _commit(seed, "a.txt", "theirs\n")
    _push(seed, origin)

    got = refresh.serve(clone, "main")
    assert got.refuse and mine[:12] in got.refuse and theirs[:12] in got.refuse
    assert got.in_sync is False


def test_an_unreachable_remote_serves_the_clone_and_says_staleness_is_unknown(upstream):
    _, _, clone = upstream
    _git(clone, "remote", "set-url", "origin", "/nonexistent/remote.git")
    here = _git(clone, "rev-parse", "HEAD").stdout.strip()

    got = refresh.serve(clone, "main")
    assert got.sha == here
    assert got.in_sync is None
    assert "UNKNOWN" in got.note
    assert got.refuse is None


def test_serving_is_cached_so_a_chunked_read_fetches_once(upstream, monkeypatch):
    _, _, clone = upstream
    calls = []
    real = refresh._fetch
    monkeypatch.setattr(refresh, "_fetch",
                        lambda *a: calls.append(a) or real(*a))
    refresh.serve(clone, "main")
    refresh.serve(clone, "main")
    assert len(calls) == 1


# ── the endpoint ─────────────────────────────────────────────────────────────

@pytest.fixture
def client(tmp_path, upstream, runner_client):
    _, _, clone = upstream
    return runner_client(clone, WORKTREE_ROOT=tmp_path / "wt",
                         DERIVED_DATA=tmp_path / "dd", SANDBOX=False, VM=False)


def _fake_build(monkeypatch, seen):
    def run(cmd, **kwargs):
        seen["cwd"] = kwargs.get("cwd")
        if seen["cwd"]:
            seen["a.txt"] = (__import__("pathlib").Path(seen["cwd"]) / "a.txt").read_text()
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
    monkeypatch.setattr(server, "subprocess",
                        types.SimpleNamespace(run=run,
                                              TimeoutExpired=subprocess.TimeoutExpired))


def test_run_tests_builds_the_pushed_commit_and_names_it(client, upstream, monkeypatch):
    origin, seed, clone = upstream
    old = _git(clone, "rev-parse", "HEAD").stdout.strip()
    new = _commit(seed, "a.txt", "two\n")
    _push(seed, origin)
    seen: dict = {}
    _fake_build(monkeypatch, seen)

    body = client.post("/v1/run_tests", headers={"X-Runner-Key": "test-key"},
                       json={"spec_id": "s1", "repo": "proj", "base_ref": "main",
                             "framework": "swift_test"}).json()
    assert body["passed"] is True
    assert seen["a.txt"] == "two\n", "the worktree must hold the remote's commit"
    assert body["ref_state"]["local_sha"] == new
    assert body["ref_state"]["clone_sha"] == old


def test_run_tests_refuses_diverged_history_under_the_repo_marker(client, upstream,
                                                                  monkeypatch):
    origin, seed, clone = upstream
    _commit(clone, "local.txt", "mine\n")
    _commit(seed, "a.txt", "theirs\n")
    _push(seed, origin)
    seen: dict = {}
    _fake_build(monkeypatch, seen)

    body = client.post("/v1/run_tests", headers={"X-Runner-Key": "test-key"},
                       json={"spec_id": "s1", "repo": "proj", "base_ref": "main",
                             "framework": "swift_test"}).json()
    assert body["passed"] is False
    assert body["output"].startswith(server.RUNNER_REPO)
    assert "diverged" in body["output"]
    assert "cwd" not in seen, "nothing may build on a refused tree"
    # ...and the orchestrator reads it as no verdict, not as the attempt's fault.
    failure = outcome.classify_test_run(body["output"], role="implementer",
                                        passed=False, build_reason=None,
                                        unreachable=False)
    assert failure.cls is outcome.FailureClass.SANDBOX_PROVISIONING
    assert failure.extra.get("runner_repo") is True


# ── DEV-1085: LFS pointers ───────────────────────────────────────────────────

POINTER = ("version https://git-lfs.github.com/spec/v1\n"
           "oid sha256:" + "0" * 64 + "\nsize 143030401\n")


@pytest.fixture
def no_lfs_filter(monkeypatch):
    """A git that has no LFS filter configured, as on a host without git-lfs."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def test_a_worktree_with_an_lfs_pointer_is_refused_naming_the_file(upstream, tmp_path,
                                                                   no_lfs_filter):
    _, _, clone = upstream
    # No filter driver is configured, so git stores and checks out the pointer
    # text as is: exactly what a checkout without git-lfs leaves behind.
    _commit(clone, ".gitattributes",
            "Models/**/*.safetensors filter=lfs diff=lfs merge=lfs -text\n")
    _commit(clone, "Models/m/model.safetensors", POINTER)
    with pytest.raises(RepoStateError, match="Models/m/model.safetensors"):
        with worktree(clone, "HEAD", "s1", tmp_path / "wt", []):
            pass


def test_real_content_under_an_lfs_pattern_passes(upstream, tmp_path, no_lfs_filter):
    _, _, clone = upstream
    _commit(clone, ".gitattributes", "*.bin filter=lfs -text\n")
    _commit(clone, "weights.bin", "not a pointer\n")
    with worktree(clone, "HEAD", "s1", tmp_path / "wt", []) as wt:
        assert lfs.pointer_files(wt) == []


def test_an_lfs_object_nobody_can_download_is_a_repository_fault(upstream, tmp_path):
    _, _, clone = upstream
    if lfs.status()["path"] is None:
        pytest.skip("needs git-lfs on PATH")
    _commit(clone, ".gitattributes", "*.bin filter=lfs -text\n")
    # Committed with the filter bypassed, so the tree holds a pointer to an
    # object that exists nowhere; checking it out with git-lfs present fails.
    (clone / "w.bin").write_text(POINTER)
    _git(clone, "-c", "filter.lfs.clean=cat", "-c", "filter.lfs.process=",
         "-c", "filter.lfs.required=false", "add", "w.bin")
    _git(clone, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "w")
    with pytest.raises(RepoStateError, match="Git LFS"):
        with worktree(clone, "HEAD", "s1", tmp_path / "wt", []):
            pass


def test_a_repo_without_lfs_is_not_scanned(upstream):
    _, _, clone = upstream
    assert lfs.uses_lfs(clone) is False
    assert lfs.pointer_files(clone) == []


# ── the orchestrator ─────────────────────────────────────────────────────────

def _context(spec_dir, **ref_state):
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "context.json").write_text(json.dumps(
        {"repo": "proj", "base_ref": "main", "ref_state": ref_state}))


SHA = "a" * 40


def test_a_dispatch_is_pinned_to_the_commit_its_context_was_read_at(tmp_path):
    _context(tmp_path / "spec_x", source="runner", local_sha=SHA, in_sync=True)
    assert test_runner.pinned_base_ref(tmp_path / "spec_x", "proj", "main") == SHA


@pytest.mark.parametrize("state", [
    {"source": "delivery", "local_sha": SHA, "in_sync": True},   # read elsewhere
    {"source": "runner", "local_sha": SHA, "in_sync": False},    # ahead or diverged
    {"source": "runner", "local_sha": "?", "in_sync": True},     # no commit
    {"source": "runner", "local_sha": SHA[:12], "in_sync": True},
])
def test_no_pin_when_the_context_names_no_runner_commit(tmp_path, state):
    _context(tmp_path / "spec_x", **state)
    assert test_runner.pinned_base_ref(tmp_path / "spec_x", "proj", "main") is None


def test_no_pin_for_another_repo_or_ref_or_without_a_context(tmp_path):
    _context(tmp_path / "spec_x", source="runner", local_sha=SHA, in_sync=True)
    assert test_runner.pinned_base_ref(tmp_path / "spec_x", "other", "main") is None
    assert test_runner.pinned_base_ref(tmp_path / "spec_x", "proj", "dev") is None
    assert test_runner.pinned_base_ref(tmp_path / "nothing", "proj", "main") is None


def test_the_runner_ref_header_round_trips():
    ref = test_runner.RunnerRef("main", SHA, None, True)
    got = test_runner.parse_runner_ref("noise\n" + ref.header() + "\nmore")
    assert got == ref
    assert got.payload() == {"runner_ref": "main", "runner_sha": SHA,
                             "runner_in_sync": None, "runner_pinned": True}
    assert test_runner.parse_runner_ref("no header here") is None


class _Resp:
    status_code = 200

    def __init__(self, body):
        self._b = body

    def json(self):
        return self._b


def test_dispatch_sends_the_pinned_sha_and_heads_the_output_with_the_commit_built(
        tmp_path, monkeypatch):
    spec_dir = tmp_path / "spec_x"
    _context(spec_dir, source="runner", local_sha=SHA, in_sync=True)
    sent = {}

    def dispatch(url, payload, headers, timeout):
        sent.update(payload)
        return _Resp({"passed": True, "output": "Test Suite passed",
                      "ref_state": {"ref": SHA, "local_sha": SHA, "in_sync": True}})

    monkeypatch.setattr(test_runner, "MAC_RUNNER_API_KEY", "k")
    monkeypatch.setattr(test_runner, "_dispatch_with_retry", dispatch)
    monkeypatch.setattr(test_runner, "_log_runner_version", lambda *a: None)
    monkeypatch.setattr(test_runner, "_collect_patch_files", lambda d: ([], None))

    passed, output = test_runner._run_mac_runner_tests(
        spec_dir, "swift_test", 60, repo="proj", base_ref="main")
    assert passed is True
    assert sent["base_ref"] == SHA
    got = test_runner.parse_runner_ref(output)
    assert got == test_runner.RunnerRef("main", SHA, True, True)


def test_an_older_runner_s_output_is_left_as_it_was(tmp_path, monkeypatch):
    # No ref_state, no header: the event then has no runner_sha, which reads
    # as "not recorded", never as a commit.
    monkeypatch.setattr(test_runner, "MAC_RUNNER_API_KEY", "k")
    monkeypatch.setattr(test_runner, "_dispatch_with_retry",
                        lambda *a: _Resp({"passed": False, "output": "x"}))
    monkeypatch.setattr(test_runner, "_log_runner_version", lambda *a: None)
    monkeypatch.setattr(test_runner, "_collect_patch_files", lambda d: ([], None))
    _, output = test_runner._run_mac_runner_tests(
        tmp_path / "spec_y", "swift_test", 60, repo="proj", base_ref="main")
    assert output == "x"
    assert test_runner.parse_runner_ref(output) is None
