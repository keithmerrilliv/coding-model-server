"""DEV-1046: a retry is told when the failed build never compiled its tests.

xcodebuild compiles the app target first and cancels testing when it fails, so
the errors a retry is given are only the app target's. spec_3521ed7e retry 1
was told about one error while its test file held five calls to a function
that does not exist.
"""
from coding_model_autonomous import languages
from coding_model_server.daemon import implementer_stage

APP = "ElectricSheep/AudioManager.swift"
TESTS = "ElectricSheepTests/AudioManagerTests.swift"
XCODE_HEAD = "Command line invocation:\n    /usr/bin/xcodebuild test -scheme ElectricSheep\n"
APP_ERROR = (f"/Users/x/wt/{APP}:42:9: error: call can throw but is not marked with 'try'\n"
             "** TEST FAILED **\n")
TEST_ERROR = f"/Users/x/wt/{TESTS}:7:5: error: cannot find 'assertFalse' in scope\n"
TEST_COMPILED = (f"SwiftCompile normal arm64 /Users/x/wt/{TESTS} "
                 "(in target 'ElectricSheepTests' from project 'ElectricSheep')\n")


def _unchecked(output, framework="xcodebuild_test", files=(APP, TESTS), cited=(APP,)):
    return languages.pack_for_framework(framework).uncompiled_test_files(
        output, framework, list(files), list(cited))


def test_a_build_that_stopped_in_the_app_target_leaves_the_tests_unchecked():
    assert _unchecked(XCODE_HEAD + APP_ERROR) == [TESTS]


def test_a_located_error_in_a_test_file_means_the_tests_were_compiled():
    assert _unchecked(XCODE_HEAD + APP_ERROR + TEST_ERROR, cited=(APP, TESTS)) == []


def test_a_test_source_that_reached_the_compiler_is_not_unchecked():
    assert _unchecked(XCODE_HEAD + TEST_COMPILED + APP_ERROR) == []


def test_an_attempt_with_no_test_file_has_nothing_unchecked():
    assert _unchecked(XCODE_HEAD + APP_ERROR, files=(APP,)) == []


def test_swiftpm_output_cannot_tell_so_it_reports_none():
    assert _unchecked(APP_ERROR, framework="swift_test",
                      files=("Sources/Core/A.swift", "Tests/CoreTests/ATests.swift"),
                      cited=("Sources/Core/A.swift",)) == []


def test_other_languages_report_none():
    assert languages.pack_for_framework("pytest").uncompiled_test_files(
        "E   SyntaxError", "pytest", ["src/a.py", "tests/test_a.py"], []) == []


def test_the_retry_note_names_the_unchecked_files():
    note = implementer_stage._build_failure_feedback(
        XCODE_HEAD + APP_ERROR, "build failed", "xcodebuild_test", [APP, TESTS])
    assert "TEST FILES NOT COMPILED" in note
    assert f"`{TESTS}`" in note
    # Above the diagnostic list it qualifies, below the headline.
    assert note.index("TEST FILES NOT COMPILED") < note.rindex(f"{APP}:42")


def test_the_retry_note_is_unchanged_when_the_tests_were_compiled():
    note = implementer_stage._build_failure_feedback(
        XCODE_HEAD + TEST_COMPILED + APP_ERROR, "build failed", "xcodebuild_test", [APP, TESTS])
    assert "TEST FILES NOT COMPILED" not in note
