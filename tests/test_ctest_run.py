"""C++ tests through CMake and CTest: what a run says, whichever way it ends (DEV-1254).

The outputs below are real ones of cmake 4.2, g++ 15 and GNU ld, shortened.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

from coding_model_autonomous import ctest_run
from coding_model_autonomous.ctest_run import Counts, counts, explain, run
from coding_model_autonomous.diagnostics import located_diagnostics

GREEN = """\
[100%] Built target doubles
Test project /tmp/tmp.eSpAH0GtAM
    Start 1: adds
1/2 Test #1: adds .............................   Passed    0.00 sec
    Start 2: doubles
2/2 Test #2: doubles ..........................   Passed    0.00 sec

100% tests passed, 0 tests failed out of 2

Total Test time (real) =   0.00 sec
"""

RED = """\
Test project /tmp/tmp.8Y1QPsnBmu
    Start 1: adds
1/4 Test #1: adds .............................***Failed    0.00 sec
tests/adds.cpp:3: add(1, 2) is not 3
  it is 4

    Start 2: doubles
2/4 Test #2: doubles ..........................   Passed    0.00 sec
    Start 3: reads the file
3/4 Test #3: reads the file ...................***Exception: SegFault  0.06 sec

    Start 4: waits
4/4 Test #4: waits ............................***Timeout  60.01 sec


25% tests passed, 3 tests failed out of 4

Total Test time (real) =  60.09 sec

The following tests FAILED:
\t  1 - adds (Failed)
\t  3 - reads the file (SEGFAULT)
\t  4 - waits (Timeout)

Errors while running CTest
"""

NOT_COMPILED = """\
[ 16%] Building CXX object CMakeFiles/probe.dir/src/probe.cpp.o
/w/src/probe.cpp: In function 'int add(int, int)':
/w/src/probe.cpp:2:36: error: 'c' was not declared in this scope
    2 | int add(int a, int b) { return a + c; }
      |                                    ^
gmake[2]: *** [CMakeFiles/probe.dir/build.make:79: CMakeFiles/probe.dir/src/probe.cpp.o] Error 1
/w/tests/adds.cpp:1:10: fatal error: missing.h: No such file or directory
    1 | #include "missing.h"
      |          ^~~~~~~~~~~
compilation terminated.
gmake: *** [Makefile:101: all] Error 2
[ctest] the project does not build
"""

NOT_LINKED = """\
[ 83%] Linking CXX executable adds
/usr/bin/x86_64-linux-gnu-ld.bfd: CMakeFiles/adds.dir/tests/adds.cpp.o: in function `main':
/w/tests/adds.cpp:3:(.text+0x13): undefined reference to `add(int, int)'
/usr/bin/x86_64-linux-gnu-ld.bfd: /w/tests/adds.cpp:4:(.text+0x27): undefined reference to `add(int, int)'
collect2: error: ld returned 1 exit status
[ 90%] Linking CXX executable doubles
/usr/bin/x86_64-linux-gnu-ld.bfd: CMakeFiles/doubles.dir/tests/doubles.cpp.o: in function `add(int, int)':
/w/tests/doubles.cpp:2: multiple definition of `add(int, int)'; CMakeFiles/doubles.dir/src/probe.cpp.o:/w/src/probe.cpp:2: first defined here
collect2: error: ld returned 1 exit status
[100%] Linking CXX executable empty
/usr/bin/x86_64-linux-gnu-ld.bfd: /usr/lib/gcc/x86_64-linux-gnu/15/../../../x86_64-linux-gnu/Scrt1.o: in function `_start':
(.text+0x1b): undefined reference to `main'
collect2: error: ld returned 1 exit status
[ctest] the project does not build
"""

NOT_CONFIGURED = """\
-- Configuring done (0.1s)
CMake Error at CMakeLists.txt:5 (add_library):
  Cannot find source file:

    src/missing.cpp


CMake Error at core/CMakeLists.txt:9 (add_library):
  No SOURCES given to target: probe


CMake Generate step failed.  Build files cannot be regenerated correctly.
[ctest] the project could not be configured
"""

NO_TESTS = """\
[100%] Built target doubles
Test project /tmp/tmp.2t7WH3yCm9

No tests were found!!!
Errors while running CTest
"""


# How many tests ran

def test_a_green_run_is_counted():
    assert counts(GREEN) == Counts(passed=2, failed=0)


def test_a_red_run_is_counted():
    assert counts(RED) == Counts(passed=1, failed=3)


@pytest.mark.parametrize("output", ["", NOT_COMPILED, NOT_CONFIGURED, NO_TESTS,
                                    "100% tests passed, 0 tests failed out of 0\n"])
def test_nothing_ran_so_nothing_is_counted(output):
    assert counts(output) is None


def test_the_last_summary_counts_because_a_test_may_print_one_itself():
    assert counts("100% tests passed, 0 tests failed out of 9\n" + RED) == Counts(passed=1, failed=3)


# Why a run is red

def test_a_green_run_has_nothing_to_explain():
    assert explain(GREEN) == ""


def test_each_failed_test_says_how_it_ended_and_what_it_printed():
    assert explain(RED) == """\
[failed tests] 3 of 4
- adds: Failed
  tests/adds.cpp:3: add(1, 2) is not 3
    it is 4
- reads the file: Exception: SegFault
- waits: Timeout"""


def test_from_ten_tests_on_ctest_pads_its_lines():
    said = explain("""\
      Start  1: adds
 1/10 Test  #1: adds .............................***Failed    0.00 sec
1 + 2 is not 3

      Start  2: doubles
 2/10 Test  #2: doubles ..........................   Passed    0.00 sec
      Start 10: waits
10/10 Test #10: waits ............................***Timeout  60.01 sec

80% tests passed, 2 tests failed out of 10
""")
    assert said == "[failed tests] 2 of 10\n- adds: Failed\n  1 + 2 is not 3\n- waits: Timeout"


def test_a_long_test_output_is_cut():
    said = explain(RED.replace("  it is 4\n", "x" * 5000 + "\n"))
    assert "x ...\n- reads the file" in said
    assert len(said) < ctest_run.MAX_PER_TEST + 300


def test_many_long_failures_are_counted_and_not_all_shown():
    one = "1/9 Test #1: adds ......***Failed    0.00 sec\n" + "y" * 1900 + "\n    Start 2: next\n"
    said = explain(one * 9 + "0% tests passed, 9 tests failed out of 9\n")
    assert said.startswith("[failed tests] 9 of 9\n- adds: Failed\n")
    assert said.count("- adds: Failed") == 3 and said.endswith("\n(6 more)")


def test_a_compile_error_and_a_missing_header_have_their_place():
    assert explain(NOT_COMPILED) == """\
[ctest] the project does not build:
/w/src/probe.cpp:2:36: error: 'c' was not declared in this scope
/w/tests/adds.cpp:1:10: error: missing.h: No such file or directory"""


def test_the_linkers_errors_have_their_place_where_it_is_known():
    assert explain(NOT_LINKED) == """\
[ctest] the project does not build:
/w/tests/adds.cpp:3:1: error: undefined reference to 'add(int, int)'
/w/tests/adds.cpp:4:1: error: undefined reference to 'add(int, int)'
/w/tests/doubles.cpp:2:1: error: multiple definition of 'add(int, int)'
error: undefined reference to 'main'"""


def test_an_error_of_cmake_is_one_line_with_its_place():
    assert explain(NOT_CONFIGURED) == """\
[ctest] the project could not be configured:
CMakeLists.txt:5:1: error: Cannot find source file: src/missing.cpp
core/CMakeLists.txt:9:1: error: No SOURCES given to target: probe"""


def test_an_error_of_cmake_without_a_place_is_kept():
    said = explain("CMake Error: The source directory \"/w\" does not appear to contain CMakeLists.txt.\n"
                   "Specify --help for usage.\n[ctest] the project could not be configured\n")
    assert said.splitlines()[1] == 'error: The source directory "/w" does not appear to contain CMakeLists.txt.'


def test_the_same_error_is_listed_once_and_a_long_list_is_cut():
    error = "/w/a.cpp:{}:1: error: no\n"
    said = explain(error.format(1) * 3 + "".join(error.format(n) for n in range(1, 26))
                   + "[ctest] the project does not build\n")
    assert said.count("/w/a.cpp:1:1:") == 1
    assert said.endswith("/w/a.cpp:20:1: error: no\n(5 more)")


@pytest.mark.parametrize("output", [NOT_COMPILED, NOT_LINKED, NOT_CONFIGURED])
def test_every_placed_error_is_one_the_pipeline_can_read(output):
    placed = [line for line in explain(output).splitlines()[1:] if not line.startswith("error: ")]
    assert placed and len(located_diagnostics("\n".join(placed), [])) == len(placed)


def test_a_project_that_registers_no_test_is_told_how():
    assert explain(NO_TESTS) == ctest_run.NO_TESTS


@pytest.mark.parametrize("output", ["", "Command timed out after 300s",
                                    "[ctest] the project does not build\n"])
def test_what_the_output_does_not_say_is_not_made_up(output):
    assert explain(output) == ""


# A run

def _answers(passed, output):
    """A confined run that notes how it was called."""
    calls = []

    def confined(command, root, timeout):
        calls.append((command, root, timeout))
        return passed, output
    return confined, calls


def test_a_green_run_passes_with_its_output_as_it_is(tmp_path):
    confined, calls = _answers(True, GREEN)
    assert run(tmp_path, 300, confined) == (True, GREEN)
    assert calls == [(ctest_run.COMMAND, tmp_path, 300)]


def test_a_red_run_ends_with_its_reasons(tmp_path):
    passed, output = run(tmp_path, 300, _answers(False, RED)[0])
    assert not passed
    assert output.startswith(RED.rstrip()) and output.endswith("\n\n" + explain(RED))


@pytest.mark.parametrize("output", ["", NO_TESTS, "100% tests passed, 0 tests failed out of 0\n"])
def test_an_exit_of_zero_without_a_test_is_no_pass(tmp_path, output):
    assert run(tmp_path, 300, _answers(True, output)[0])[0] is False


# The real programs

CMAKE_LISTS = """\
cmake_minimum_required(VERSION 3.20)
project(probe CXX)
enable_testing()
add_executable(adds tests/adds.cpp src/probe.cpp)
add_test(NAME adds COMMAND adds)
"""


def _project(root: Path, returns: str) -> None:
    (root / "src").mkdir()
    (root / "tests").mkdir()
    (root / "CMakeLists.txt").write_text(CMAKE_LISTS)
    (root / "src/probe.cpp").write_text(f"int add(int a, int b) {{ return {returns}; }}\n")
    (root / "tests/adds.cpp").write_text(
        '#include <cstdio>\nint add(int, int);\n'
        'int main() { if (add(1, 2) == 3) return 0; std::puts("1 + 2 is not 3"); return 1; }\n')


def _here(command, root, timeout):
    done = subprocess.run(command, cwd=root, timeout=timeout, capture_output=True, text=True)
    return done.returncode == 0, done.stdout + done.stderr


@pytest.mark.skipif(not (shutil.which("cmake") and shutil.which("c++") and shutil.which("make")),
                    reason="needs cmake, make and a C++ compiler")
@pytest.mark.parametrize("returns, passes, last", [
    ("a + b", True, None),
    ("a - b", False, "  1 + 2 is not 3"),
    ("a + c", False, "src/probe.cpp:1:36: error: "),
])
def test_a_real_project_is_built_and_tested_and_left_as_it_was(tmp_path, returns, passes, last):
    _project(tmp_path, returns)
    before = sorted(tmp_path.rglob("*"))
    passed, output = run(tmp_path, 60, _here)
    assert passed is passes, output
    assert last is None or last in output.splitlines()[-1]
    assert sorted(tmp_path.rglob("*")) == before
