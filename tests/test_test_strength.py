"""A green attempt's code is broken on purpose, in a checkout of its own (DEV-1256)."""
import shutil
import subprocess

import pytest

from coding_model_autonomous import can_fail, settings, test_runner, test_strength
from coding_model_autonomous.messages import build_reviewer_message

CODE = "def size(a):\n    if a < 0:\n        return 0\n    return a + 1\n\n\ndef twice(a):\n    return a * 2\n"
GOOD = ("from a import size, twice\n\n\ndef test_size():\n    assert size(-1) == 0 and size(3) == 4\n\n\n"
        "def test_twice():\n    assert twice(4) == 8\n")
NEVER_FAILS = GOOD.replace("assert ", "")
needs_sandbox = pytest.mark.skipif(not test_runner._sandbox_available(), reason="needs bwrap")
needs_cmake = pytest.mark.skipif(not (shutil.which("cmake") and shutil.which("c++") and shutil.which("make")),
                                 reason="needs cmake, make and a C++ compiler")


def _spec(folder, files):
    for path, text in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(text)
    return folder


def _snapshot(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@needs_sandbox
def test_good_tests_notice_and_the_specs_folder_is_not_touched(tmp_path):
    spec = _spec(tmp_path / "spec_1", {"a.py": CODE, "tests/test_a.py": GOOD})
    before = _snapshot(spec)
    said = test_runner.try_to_break(spec, "pytest", 60)
    assert said == "[mistakes] 4 of 4 deliberate mistakes in the new code were noticed by the tests"
    assert _snapshot(spec) == before
    assert test_strength.failure(said) is None and test_strength.feedback(said) is None
    assert test_strength.share(said) == (4, 4)
    assert test_strength.gate_lines(said) == (
        "Deliberate mistakes: **4 of 4 deliberate mistakes in the new code were noticed by the tests**.\n")


@needs_sandbox
def test_tests_that_cannot_fail_send_the_attempt_back_with_what_they_let_pass(tmp_path):
    spec = _spec(tmp_path / "spec_1", {"a.py": CODE, "tests/test_a.py": NEVER_FAILS})
    said = test_runner.try_to_break(spec, "pytest", 60)
    assert test_strength.failure(said).startswith("[mistakes] failed: the tests noticed only 0 of 4 deliberate mistakes")
    told = test_strength.feedback("4 passed\n" + said)
    assert told.startswith("## The tests cannot fail as they should")
    assert "- a.py:2: `if a < 0:` -> `if a >= 0:`" in told and "Mend the tests" in told
    assert test_strength.share(said) == (0, 4) and test_strength.gate_lines(said) == ""


@needs_sandbox
def test_weak_tests_of_the_spec_are_told_to_the_person_and_send_nothing_back(tmp_path):
    spec = _spec(tmp_path / "spec_1", {"a.py": CODE, "tests/test_a.py": NEVER_FAILS})
    said = test_runner.try_to_break(spec, "pytest", 60, given={"tests/test_a.py": NEVER_FAILS})
    assert test_strength.failure(said) is None and test_strength.share(said) == (0, 4)
    assert test_strength.gate_lines(said).startswith(
        "Deliberate mistakes: **the tests the spec gives are weak: the tests noticed only 0 of 4")


@needs_sandbox
def test_of_a_repositorys_file_only_what_the_spec_changed_is_broken(tmp_path, monkeypatch):
    repository = _spec(tmp_path / "repository", {"a.py": CODE.split("\n\n\n")[0] + "\n"})
    for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
        subprocess.run(["git", *args], cwd=repository, check=True)
    subprocess.run(["git", "clone", "-q", "--bare", repository, tmp_path / "a.git"], check=True)
    monkeypatch.setattr(test_runner, "repository_source", lambda repo: str(tmp_path / "a.git"))
    spec = _spec(tmp_path / "spec_1", {"a.py": CODE, "tests/test_a.py": NEVER_FAILS})
    said = test_runner.try_to_break(spec, "pytest", 60, repo="a", base_ref="main")
    assert can_fail.not_noticed(said) == ["a.py:8: `return a * 2` -> `return a / 2`"]


@needs_sandbox
@needs_cmake
@pytest.mark.parametrize("counts, fails", [("++failures;", False), ("", True)])
def test_the_first_cpp_project_is_sent_back(tmp_path, counts, fails):
    """spec_6219334c: its check printed each error and counted none."""
    spec = _spec(tmp_path / "spec_1", {
        "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\nproject(p CXX)\nenable_testing()\n"
                          "add_executable(t tests/t.cpp src/a.cpp)\nadd_test(NAME t COMMAND t)\n",
        "src/a.cpp": "int size(int a) {\n  if (a < 0) return 0;\n  return a + 1;\n}\n"
                     "int twice(int a) {\n  return a * 2;\n}\nbool even(int a) {\n  return a % 2 == 0;\n}\n",
        "tests/t.cpp": "#include <cstdio>\nint size(int); int twice(int); bool even(int);\nint failures = 0;\n"
                       "void check(bool ok) { if (!ok) { std::puts(\"wrong\"); " + counts + " } }\n"
                       "int main() { check(size(-1) == 0); check(size(3) == 4); check(twice(4) == 8); check(even(2)); "
                       "check(!even(3)); return failures ? 1 : 0; }\n"})
    said = test_runner.try_to_break(spec, "ctest", 60)
    assert (test_strength.failure(said) is not None) is fails, said
    assert test_strength.share(said) == ((0, 4) if fails else (4, 4))


@pytest.mark.parametrize("framework, files", [
    ("pytest", {"a.py": CODE}),                                     # no tests of its own
    ("pytest", {"tests/test_a.py": GOOD}),                          # no code of its own
    ("swift_test", {"a.py": CODE, "tests/test_a.py": GOOD}),        # not run on this host
    ("pytest", {"notes.md": "a == b", "tests/test_a.py": GOOD}),    # nothing there are rules for
])
def test_what_cannot_be_judged_is_not_judged(tmp_path, framework, files):
    assert test_runner.try_to_break(_spec(tmp_path / "spec_1", files), framework, 60) == ""


def test_switched_off_and_a_fault_of_its_own_say_nothing(tmp_path, monkeypatch):
    spec = _spec(tmp_path / "spec_1", {"a.py": CODE, "tests/test_a.py": GOOD})
    assert test_runner.try_to_break(spec, "pytest", 0) == ""

    def broken(*_args, **_kwargs):
        raise OSError("no sandbox")
    monkeypatch.setattr(test_runner, "_run_confined", broken)
    assert test_runner.try_to_break(spec, "pytest", 60) == ""
    assert settings.BREAK_CODE_SECONDS == 60


def test_the_reviewer_gets_the_list_and_only_when_there_is_one():
    def prompt(missed):
        return build_reviewer_message("spec", "design", [("a.py", CODE), ("tests/test_a.py", GOOD)],
                                      missed_mistakes=missed)[1]["content"]
    told = prompt(["a.py:2: `if a < 0:` -> `if a >= 0:`"])
    assert "## Mistakes no test noticed" in told and "- a.py:2: `if a < 0:`" in told
    assert "notice the mistakes listed above that matter. If one is not exercised" in told
    assert prompt([]) == prompt(None) and "Mistakes no test" not in prompt(None)
