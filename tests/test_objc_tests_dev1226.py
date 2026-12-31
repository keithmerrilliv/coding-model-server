"""Objective-C tests count as tests (DEV-1226)."""
from coding_model_autonomous import languages
from coding_model_autonomous.messages import TEST_PATH_RE, _files_with_tests
from coding_model_autonomous.test_runner import (
    count_test_declarations,
    declaration_delta,
)
from coding_model_server.daemon.reviewer_stage import _workspace_has_test_files

# The shape of LLab's first tests inside its app (spec_e0c99a4f).
PATH = "LLabMacTests/GeometryExportTests.m"
SOURCE = """\
#import <XCTest/XCTest.h>

@interface GeometryExportTests : XCTestCase
- (void)testDeclaredHereOnly;
@end

@implementation GeometryExportTests

- (NSURL *)testFolder { return nil; }
- (void)helper { }
// - (void)testThatIsCommentedOut {

- (void)testTheAppWritesItsGrownPlants
{
}

- (void)testTheFileMenuOffersTheExport {
}

- (void)testWith:(int)number {
}
@end
"""


def test_two_methods_are_tests_and_the_rest_is_not():
    assert languages.pack_for_path(PATH).count_tests(SOURCE) == 2


def test_an_xcode_project_counts_each_file_by_its_own_language():
    swift = "final class T: XCTestCase { func testA() {} }"
    after = {PATH: SOURCE, "AppTests/T.swift": swift, "App/Renderer.mm": "int main() {}"}
    assert declaration_delta({}, after, "xcodebuild_test") == {
        PATH: 2, "AppTests/T.swift": 1}


def test_without_a_path_the_framework_decides_as_before():
    assert count_test_declarations(SOURCE, "xcodebuild_test") == 0
    assert count_test_declarations("def test_a(): pass", "pytest", "tests/test_a.py") == 1


def test_another_frameworks_run_does_not_count_them():
    assert languages.count_tests_in(PATH, SOURCE, "pytest") == 0
    assert languages.count_tests_in(PATH, SOURCE, None) == 0


def test_the_workspace_has_tests_and_the_reviewer_is_not_asked_for_them():
    assert _workspace_has_test_files([(PATH, SOURCE)], [])
    assert _files_with_tests([(PATH, SOURCE)]) == [PATH]
    assert TEST_PATH_RE.search("AppTests/BridgeTests.mm")
    assert not _workspace_has_test_files([("LLab macOS/GameViewController.m", "")], [])
