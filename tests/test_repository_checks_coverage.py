"""Missing coverage beside tests/test_repository_checks.py (DEV-1234).

The given file exercises pytest and vitest end to end. These pin the
frameworks and wording it does not reach: node_test and jest in
diagnostics, the retry wording in repository_checks.feedback, problems()
on its edges, and base_beside restoring node_modules when its body raises.
"""
import subprocess

import pytest

from coding_model_autonomous import checkout, diagnostics
from coding_model_autonomous import repository_checks as rc

CHECK_LINE = "[check] failed: npm run lint"


def test_check_failed_is_a_build_failure_for_every_local_framework():
    output = f"summary\n{CHECK_LINE}\nsrc/b.ts: UNUSED"
    for framework in ("pytest", "python", "vitest", "jest", "node_test"):
        assert diagnostics.read(output, framework, passed=False).build_failure == CHECK_LINE


def test_existing_build_failure_patterns_still_match_after_checks_added():
    assert diagnostics.read("E   ImportError: no module\n", "pytest", passed=False).build_failure
    assert diagnostics.read("src/a.ts:3:7: error: TS2322: wrong\n", "vitest", passed=False).build_failure
    assert diagnostics.read("src/a.ts:3:7: error: TS2322: wrong\n", "jest", passed=False).build_failure


def test_feedback_says_why_and_tells_the_retry_what_to_do():
    told = rc.feedback(f"3 passed\n{CHECK_LINE}\nsrc/b.ts: UNUSED")
    assert told is not None
    assert "The tests pass." in told
    assert "nothing was reviewed yet" in told
    assert "change nothing else" in told
    assert "Do not switch the check off" in told
    assert f"```\n{CHECK_LINE}\nsrc/b.ts: UNUSED" in told
    assert told.endswith("```\n")
    assert rc.feedback("[check] passed: npm run lint") is None


@pytest.mark.parametrize("checks", [None, [], ["npm run lint"], ["python -m mypy src"]])
def test_problems_accepts_runnable_values(checks):
    assert rc.problems(checks) == []


@pytest.mark.parametrize("checks,word", [
    (("npm run lint",), "list"), ({"npm run lint"}, "list"), (["  "], "list"),
    ([None], "list"), (["lint 'x"], "lint 'x")])
def test_problems_refuses_unrunnable_values_with_one_named_problem(checks, word):
    found = rc.problems(checks)
    assert len(found) == 1 and word in found[0] and "check" in found[0]


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _bare_source(tmp_path):
    work = tmp_path / "work"
    (work / "src").mkdir(parents=True)
    (work / "README.md").write_text("demo\n")
    _git("init", "-q", "-b", "main", cwd=work)
    _git("add", ".", cwd=work)
    _git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "commit", "-q", "-m", "base", cwd=work)
    bare = tmp_path / "demo.git"
    _git("clone", "-q", "--bare", str(work), str(bare), cwd=tmp_path)
    sha = subprocess.run(["git", "--git-dir", str(bare), "rev-parse", "main"],
                         capture_output=True, text=True, check=True).stdout.strip()
    return str(bare), sha


def test_base_beside_restores_packages_when_the_body_raises(tmp_path):
    source, sha = _bare_source(tmp_path)
    with checkout.checked_out(source, sha, "tree") as tree:
        (tree / "node_modules").mkdir()
        (tree / "node_modules" / "marker").write_text("packages")
        with pytest.raises(RuntimeError):
            with checkout.base_beside(tree, source, sha, "checks") as base:
                assert (base / "node_modules" / "marker").is_file()
                assert not (tree / "node_modules").exists()
                raise RuntimeError("check failed")
        assert (tree / "node_modules" / "marker").is_file()


def test_base_beside_leaves_a_node_modules_symlink_in_place(tmp_path):
    source, sha = _bare_source(tmp_path)
    target = tmp_path / "elsewhere"
    target.mkdir()
    with checkout.checked_out(source, sha, "tree") as tree:
        (tree / "node_modules").symlink_to(target, target_is_directory=True)
        with checkout.base_beside(tree, source, sha, "checks") as base:
            assert (tree / "node_modules").is_symlink()
            assert not (base / "node_modules").exists()
        assert (tree / "node_modules").is_symlink()
