"""A jest/vitest run that names a repo sees the whole repository (DEV-1019).

The workspace holds only the files the implementer wrote. The run happens in
`.repo_overlay/node_tree`: the repository at base_ref from its local
delivery remote, with every workspace file written over it.
"""
import subprocess

import pytest

from coding_model_autonomous import test_runner as tr

BASE_FILES = {
    "package.json": '{"name": "demo"}\n',
    "src/a.ts": "export const a = 1;\n",
    "src/b.ts": "export const b = 2;\n",
    "src/a.test.ts": "// base test\n",
    "config/locked.json": '{"base": true}\n',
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
    monkeypatch.setenv("AUTONOMOUS_DELIVERY_REMOTES",
                       f"demo={bare}, remote=git@github.com:me/remote.git")
    return bare


@pytest.fixture
def ws(tmp_path):
    spec_dir = tmp_path / "specs" / "spec_t"
    (spec_dir / "src").mkdir(parents=True)
    (spec_dir / "src" / "a.ts").write_text("export const a = 42;\n")
    (spec_dir / "design.md").write_text("# design\n")
    return spec_dir


def test_the_tree_is_the_repo_with_the_workspace_written_over_it(bare, ws):
    tree, header = tr._materialize_node_repo_tree(ws, "demo", "trunk")
    assert tree == ws / tr._REPO_OVERLAY_DIR / tr._NODE_TREE_DIR
    assert (tree / "src" / "a.ts").read_text() == "export const a = 42;\n"   # workspace wins
    assert (tree / "src" / "b.ts").read_text() == BASE_FILES["src/b.ts"]     # unchanged module present
    assert (tree / "package.json").read_text() == BASE_FILES["package.json"]
    assert "demo at trunk (" in header and "workspace file(s)" in header


def test_a_protected_path_keeps_the_base_content(bare, ws):
    (ws / "config").mkdir()
    (ws / "config" / "locked.json").write_text('{"base": false}\n')
    tree, header = tr._materialize_node_repo_tree(ws, "demo", "trunk", ["config/locked.json"])
    assert (tree / "config" / "locked.json").read_text() == BASE_FILES["config/locked.json"]
    assert "protected, kept at trunk: config/locked.json" in header


def test_a_symlink_in_the_workspace_is_not_copied(bare, ws, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("secret\n")
    (ws / "src" / "leak.ts").symlink_to(outside)
    tree, header = tr._materialize_node_repo_tree(ws, "demo", "trunk")
    assert not (tree / "src" / "leak.ts").exists()
    assert "src/leak.ts" in header


def test_the_tree_is_rebuilt_each_run(bare, ws):
    tree, _ = tr._materialize_node_repo_tree(ws, "demo", "trunk")
    (ws / "src" / "extra.ts").write_text("export const x = 0;\n")
    tr._materialize_node_repo_tree(ws, "demo", "trunk")
    assert (tree / "src" / "extra.ts").is_file()
    (ws / "src" / "extra.ts").unlink()
    tr._materialize_node_repo_tree(ws, "demo", "trunk")
    assert not (tree / "src" / "extra.ts").exists()     # a deleted workspace file does not linger


def test_bookkeeping_dirs_are_not_written_over_the_tree(bare, ws):
    (ws / "retry_history" / "retry_1" / "src").mkdir(parents=True)
    (ws / "retry_history" / "retry_1" / "src" / "a.ts").write_text("old\n")
    (ws / "node_modules" / "x").mkdir(parents=True)
    tree, _ = tr._materialize_node_repo_tree(ws, "demo", "trunk")
    assert not (tree / "retry_history").exists()
    assert not (tree / "node_modules").exists()
    assert not (tree / tr._REPO_OVERLAY_DIR).exists()


@pytest.mark.parametrize("repo,ref", [(None, "trunk"), ("unregistered", "trunk"),
                                      ("remote", "trunk"), ("demo", "no-such-ref")])
def test_without_a_local_source_the_run_keeps_the_workspace(bare, ws, repo, ref):
    assert tr._materialize_node_repo_tree(ws, repo, ref) == (None, "")


def test_the_tree_never_reaches_a_patch_or_delivery_walk(bare, ws):
    tr._materialize_node_repo_tree(ws, "demo", "trunk")
    files, err = tr._collect_patch_files(ws)
    assert err is None
    assert all(not f["path"].startswith(tr._REPO_OVERLAY_DIR) for f in files)


def test_a_vitest_run_installs_and_runs_in_the_tree(bare, ws, monkeypatch):
    seen = {}

    def provision(run_dir):
        seen["install"] = run_dir
        return True, ""

    def confined(cmd, run_dir, timeout, **kwargs):
        seen["run"] = (cmd, run_dir)
        return True, "Test Files  1 passed (1)"

    monkeypatch.setattr(tr, "_provision_node_modules", provision)
    monkeypatch.setattr(tr, "_run_confined", confined)
    passed, out = tr._run_local_tests(ws, "vitest", 60, repo="demo", base_ref="trunk")
    tree = ws / tr._REPO_OVERLAY_DIR / tr._NODE_TREE_DIR
    assert passed
    assert seen["install"] == tree and seen["run"][1] == tree
    assert seen["run"][0][:2] == ["node_modules/.bin/vitest", "run"]
    assert out.startswith("[repo tree: demo at trunk (")


def test_run_tests_passes_base_ref_and_protected_paths_through(bare, ws, monkeypatch):
    seen = {}
    monkeypatch.setattr(tr, "_run_local_tests",
                        lambda spec_dir, fw, timeout, **kw: (seen.update(kw), (True, "ok"))[1])
    tr.run_tests(ws, "vitest", repo="demo", base_ref="trunk",
                 protected_paths=["config/locked.json"])
    assert seen == {"repo": "demo", "base_ref": "trunk",
                    "protected_paths": ["config/locked.json"]}
