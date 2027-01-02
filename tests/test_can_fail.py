"""Whether a spec's tests can fail: mistakes put in, tried and taken out again (DEV-1256)."""
import os
import subprocess
import sys

import pytest

from coding_model_autonomous import can_fail
from coding_model_autonomous.can_fail import Result, changed_lines, choose, count_line, not_noticed, report, try_out
from coding_model_autonomous.mistakes import Mistake

CODE = "def size(a):\n    if a < 0:\n        return 0\n    return a + 1\n"


def _mistake(path="src/a.py", line=1, source="broken\n"):
    return Mistake(path, line, f"before {line}", f"after {line}", source)


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text("as it was\n")
    return tmp_path


# Which mistakes

def test_a_new_file_may_be_broken_anywhere():
    assert changed_lines("a\nb\n", None) is None


def test_of_an_edited_file_only_the_new_lines():
    assert changed_lines("a\nB\nc\nd\n", "a\nb\nc\n") == {2, 4}
    assert changed_lines("a\n", "a\n") == set()


def test_mistakes_come_from_all_files_and_only_from_changed_lines():
    old = "x = 1\n" * 50
    chosen = choose({"src/a.py": (CODE, None), "src/b.py": (old + "y = 2\n", old), "notes.md": ("a == b", None)})
    assert sorted((m.path, m.line) for m in chosen) == [
        ("src/a.py", 2), ("src/a.py", 3), ("src/a.py", 4), ("src/b.py", 51)]


def test_a_run_cut_short_has_seen_every_part():
    files = {f"src/{name}.py": ("".join(f"x{n} = {n}\n" for n in range(1, 41)), None) for name in "abcd"}
    chosen = choose(files, most=8)
    assert len(chosen) == 8 and {m.path for m in chosen[:4]} == set(files)
    assert chosen == choose(files, most=8)


def test_a_long_file_gives_as_many_as_are_asked_for():
    long = "".join(f"x{n} = {n}\n" for n in range(1, 101))
    chosen = choose({"src/a.py": (long, None), "src/b.py": ("y = 1\n", None)}, most=60)
    assert len(chosen) == 60 and max(m.line for m in chosen if m.path == "src/a.py") > 95


def test_nothing_to_break():
    assert choose({}) == [] and choose({"a.md": ("text", None)}) == []


# Trying them

def test_each_mistake_is_in_place_while_the_tests_run_and_gone_afterwards(tree):
    seen = []
    answers = iter([False, True, None])

    def run():
        seen.append((tree / "src/a.py").read_text())
        return next(answers)
    result = try_out(tree, [_mistake(source="one\n"), _mistake(line=2, source="two\n"), _mistake(source="three\n")], run)
    assert seen == ["one\n", "two\n", "three\n"]
    assert (tree / "src/a.py").read_text() == "as it was\n"
    assert (result.noticed, [m.line for m in result.missed], result.unusable, result.left) == (1, [2], 1, 0)
    assert result.tried == 2


def test_the_file_is_put_back_when_the_run_breaks_off(tree):
    def run():
        raise RuntimeError("no sandbox")
    with pytest.raises(RuntimeError):
        try_out(tree, [_mistake()], run)
    assert (tree / "src/a.py").read_text() == "as it was\n"


def test_it_stops_when_the_time_is_used_up(tree):
    now = [0.0]

    def run():
        now[0] += 25
        return False
    result = try_out(tree, [_mistake()] * 9, run, seconds=60, clock=lambda: now[0])
    assert (result.noticed, result.left) == (3, 6)


def test_nothing_is_written_through_a_link_or_outside_the_tree(tree, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "secret.py").write_text("mine\n")
    os.symlink(outside / "secret.py", tree / "src/link.py")
    os.symlink(outside, tree / "folder")
    ran = []
    result = try_out(tree, [_mistake("src/link.py"), _mistake("folder/secret.py"), _mistake("src/gone.py"),
                            _mistake("../outside.py")], lambda: ran.append(1))
    assert (outside / "secret.py").read_text() == "mine\n"
    assert not ran and result.unusable == 4 and result.tried == 0
    assert not (tree / "src/gone.py").exists()


# What is said

def test_a_good_run_is_counted_and_what_was_missed_is_listed():
    said = report(Result(noticed=10, missed=[_mistake(line=9), _mistake(line=4)]))
    assert said == """\
[mistakes] 10 of 12 deliberate mistakes in the new code were noticed by the tests
[mistakes] not noticed: src/a.py:4: `before 4` -> `after 4`
[mistakes] not noticed: src/a.py:9: `before 9` -> `after 9`"""
    assert count_line("3 passed\n" + said) == "10 of 12 deliberate mistakes in the new code were noticed by the tests"
    assert not_noticed("3 passed\n" + said) == ["src/a.py:4: `before 4` -> `after 4`", "src/a.py:9: `before 9` -> `after 9`"]


@pytest.mark.parametrize("noticed, tried, fails", [
    (0, 4, True), (2, 12, True), (3, 12, True), (4, 12, False), (6, 12, False),
    (0, 3, False), (1, 4, True), (1, 3, False),
])
def test_fewer_than_a_third_is_a_failure_when_there_were_enough(noticed, tried, fails):
    said = report(Result(noticed=noticed, missed=[_mistake(line=n) for n in range(tried - noticed)]))
    assert said.startswith(can_fail.FAILED) is fails
    assert f"{noticed} of {tried} deliberate mistakes" in said
    assert bool(count_line(said)) is not fails
    assert len(not_noticed(said)) == min(tried - noticed, can_fail.MAX_LISTED)


def test_a_long_list_is_cut():
    said = report(Result(noticed=20, missed=[_mistake(line=n) for n in range(11)]))
    assert said.endswith("\n[mistakes] (3 more not noticed)") and len(not_noticed(said)) == 8


def test_nothing_tried_says_nothing():
    assert report(Result(unusable=3, left=2)) == "" == count_line("") and not_noticed("") == []


# All of it, with real tests

@pytest.mark.parametrize("check, noticed", [
    ("    assert size(-1) == 0 and size(3) == 4\n", 3),
    ("    size(-1) == 0 and size(3) == 4\n", 0),       # a check that never counts
])
def test_real_tests_notice_real_mistakes(tmp_path, check, noticed):
    (tmp_path / "a.py").write_text(CODE)
    (tmp_path / "test_a.py").write_text("from a import size\n\n\ndef test_size():\n" + check)

    def run():
        done = subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_a.py"],
                              cwd=tmp_path, capture_output=True)
        return done.returncode == 0
    assert run()
    result = try_out(tmp_path, choose({"a.py": (CODE, None)}), run)
    assert (result.noticed, result.tried) == (noticed, 3)
    assert (tmp_path / "a.py").read_text() == CODE
