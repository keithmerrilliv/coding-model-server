"""`framework: ctest` through the pipeline: dispatch, sandbox, checkout and verdict (DEV-1254)."""
import shutil
import subprocess

import pytest

from coding_model_autonomous import ctest_run, diagnostics, languages, test_runner
from coding_model_server.daemon import reviewer_stage

pytestmark = pytest.mark.skipif(
    not (shutil.which("cmake") and shutil.which("c++") and shutil.which("make")),
    reason="needs cmake, make and a C++ compiler")
needs_sandbox = pytest.mark.skipif(not test_runner._sandbox_available(), reason="needs bwrap")

LISTS = """\
cmake_minimum_required(VERSION 3.20)
project(probe CXX)
enable_testing()
add_executable(adds tests/adds.cpp src/probe.cpp)
add_test(NAME adds COMMAND adds)
"""
TEST = ('#include <cstdio>\nint add(int, int);\n'
        'int main() { if (add(1, 2) == 3) return 0; std::puts("1 + 2 is not 3"); return 1; }\n')


def _write(root, files):
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)


def _source(returns):
    return f"int add(int a, int b) {{ return {returns}; }}\n"


@needs_sandbox
def test_a_green_project_passes_and_leaves_no_build_folder(tmp_path):
    _write(tmp_path, {"CMakeLists.txt": LISTS, "tests/adds.cpp": TEST, "src/probe.cpp": _source("a + b")})
    before = sorted(tmp_path.rglob("*"))
    passed, output = test_runner.run_tests(tmp_path, framework="ctest")
    assert passed, output
    assert sorted(tmp_path.rglob("*")) == before
    assert diagnostics.validate_test_output_structure(output, "ctest") == (True, "")
    summary = diagnostics.summarize_test_output(output)
    assert (summary.verdict, summary.n_passed, summary.n_failed) == ("TEST RUN PASSED", 1, 0)


@needs_sandbox
def test_a_failed_test_is_no_build_failure_and_says_what_it_printed(tmp_path):
    _write(tmp_path, {"CMakeLists.txt": LISTS, "tests/adds.cpp": TEST, "src/probe.cpp": _source("a - b")})
    passed, output = test_runner.run_tests(tmp_path, framework="ctest")
    assert not passed
    assert diagnostics.detect_build_failure(output, "ctest", passed) is None
    assert diagnostics.pass_rate(output) == 0.0
    assert reviewer_stage._extract_actionable_test_output(output, "ctest") == (
        "[failed tests] 1 of 1\n- adds: Failed\n  1 + 2 is not 3")


@needs_sandbox
def test_an_error_of_the_optimised_build_alone_is_a_build_failure(tmp_path):
    source = "#ifdef __OPTIMIZE__\nint unused(int a) { return b; }\n#endif\n" + _source("a + b")
    _write(tmp_path, {"CMakeLists.txt": LISTS, "tests/adds.cpp": TEST, "src/probe.cpp": source})
    passed, output = test_runner.run_tests(tmp_path, framework="ctest")
    assert not passed
    reason = diagnostics.detect_build_failure(output, "ctest", passed)
    assert reason is not None and "src/probe.cpp:2:28: error: " in reason
    # No test ran, so nothing in the output may count as a test run.
    assert diagnostics.summarize_test_output(output).verdict is None
    assert not diagnostics.observed_a_test_run(output, "ctest")


@needs_sandbox
def test_a_test_that_fails_only_with_optimisation_is_counted_and_says_so(tmp_path):
    source = "#ifdef __OPTIMIZE__\n" + _source("a - b") + "#else\n" + _source("a + b") + "#endif\n"
    _write(tmp_path, {"CMakeLists.txt": LISTS, "tests/adds.cpp": TEST, "src/probe.cpp": source})
    passed, output = test_runner.run_tests(tmp_path, framework="ctest")
    assert not passed
    assert diagnostics.detect_build_failure(output, "ctest", passed) is None
    summary = diagnostics.summarize_test_output(output)
    assert (summary.verdict, summary.n_passed, summary.n_failed) == ("TEST RUN FAILED", 0, 1)
    assert reviewer_stage._extract_actionable_test_output(output, "ctest") == (
        "[failed tests] 1 of 1, only when built with optimisation (Release)\n- adds: Failed\n  1 + 2 is not 3")


@needs_sandbox
def test_the_specs_files_are_built_in_a_checkout_of_their_repository(tmp_path, monkeypatch):
    """The spec brings one file; the rest is the repository's."""
    repository, spec = tmp_path / "repository", tmp_path / "spec_1"
    _write(repository, {"CMakeLists.txt": LISTS, "tests/adds.cpp": TEST, "src/probe.cpp": _source("a + b")})
    for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
        subprocess.run(["git", *args], cwd=repository, check=True)
    mirror = tmp_path / "probe.git"
    subprocess.run(["git", "clone", "-q", "--bare", repository, mirror], check=True)
    monkeypatch.setattr(test_runner, "repository_source", lambda repo: str(mirror))
    _write(spec, {"src/probe.cpp": _source("a + c")})
    passed, output = test_runner.run_tests(spec, framework="ctest", repo="probe", base_ref="main")
    assert not passed
    reason = diagnostics.detect_build_failure(output, "ctest", passed)
    assert reason is not None and reason.startswith("src/probe.cpp:1:36: error: ")
    assert [d.artifact for d in diagnostics.located_diagnostics(output, ["src/probe.cpp"])] == ["src/probe.cpp"]


@pytest.mark.parametrize("output, reason", [
    ("[ctest] the project does not build\n\n[ctest] the project does not build:\nerror: undefined reference to 'main'",
     "error: undefined reference to 'main'"),
    ("collect2: error: ld returned 1 exit status\n[ctest] the project does not build",
     "[ctest] the project does not build"),
    ("No tests were found!!!\n\n[ctest] no test ran: the project registers each test program with add_test",
     "[ctest] no test ran: the project registers each test program with add_test"),
    ("error: the config is wrong\n0% tests passed, 1 tests failed out of 1", None),
])
def test_what_counts_as_a_build_failure(output, reason):
    assert diagnostics.detect_build_failure(output, "ctest", False) == reason


@pytest.mark.parametrize("said", [ctest_run.NOT_CONFIGURED, ctest_run.NOT_BUILT,
                                  ctest_run.NOT_BUILT_OPTIMISED, ctest_run.NO_TESTS])
def test_what_the_run_says_is_what_the_verdict_reads(said):
    """diagnostics imports nothing of the project, so it has these words a second time."""
    assert diagnostics.detect_build_failure(said, "ctest", False) == said


@pytest.mark.parametrize("name", ["cmake", "catch2", "doctest", "googletest", "gtest"])
def test_a_plan_may_name_the_library_its_tests_use(tmp_path, monkeypatch, name):
    ran = []
    monkeypatch.setattr(test_runner, "_run_local_tests",
                        lambda spec_dir, framework, timeout, **_: ran.append((framework, timeout)) or (True, ""))
    test_runner.run_tests(tmp_path, framework=name)
    assert ran == [("ctest", test_runner.DEFAULT_TIMEOUTS["ctest"])]


@pytest.mark.parametrize("path, source, tests", [
    ("tests/adds.cpp", TEST, 1),
    ("src/main.cpp", TEST, 0),          # an app's own main()
    ("tests/adds.cpp", 'TEST_CASE("a") {}\nTEST_CASE("b") {}\nint main() {}\n', 2),
    ("tests/adds.cpp", "TEST(Adds, Two) {}\nTEST_F(Adds, Three) {}\n", 2),
    ("tests/helper.cpp", "int add(int a, int b) { return a + b; }\n", 0),
])
def test_tests_are_counted_in_the_source(path, source, tests):
    assert test_runner.count_test_declarations(source, "ctest", path) == tests


def test_the_pack_of_ctest_is_the_c_family():
    pack = languages.pack_for_framework("ctest")
    assert pack is not None and pack.name == "c_family"


def test_only_a_ctest_spec_is_told_how_cpp_tests_fail():
    assert "must be able to fail" in languages.render_target_rules({"framework": "ctest"})
    for other in ({"framework": "pytest"}, {"framework": "xcodebuild_test"}, {}, None):
        assert "CTest" not in languages.render_target_rules(other)
