"""Why a test failed, from Xcode's report (DEV-1239)."""
import json
import subprocess

import pytest

from mac_runner import failures

ROOT = "/Users/admin/work"
MESSAGE = "Expectation failed: most <= FlashMeter.safeLimit\nmost → 9\nFlashMeter.safeLimit → 3: 9 flashes in a second"


def message(text=MESSAGE, path=f"{ROOT}/AppTests/FlashTests.swift", line=19):
    node = {"nodeType": "Failure Message", "name": text}
    if path:
        node["sourceLocation"] = {"filePath": path, "lineNumber": line}
    return node


def case(identifier, *children, result="Failed"):
    return {"nodeType": "Test Case", "name": "a display name", "nodeIdentifier": identifier,
            "result": result, "children": list(children)}


def report(*cases):
    """What xcresulttool gives: the cases sit below plan, bundle and suite."""
    tree = {"nodeType": "Test Suite", "name": "Flash", "children": list(cases)}
    for kind in ("Unit test bundle", "Test Plan"):
        tree = {"nodeType": kind, "name": kind, "children": [tree]}
    return json.dumps({"devices": [], "testNodes": [tree]})


# ── the report ──────────────────────────────────────────────────────────────


def test_a_failure_has_its_test_its_place_and_the_whole_message():
    assert failures.reasons(report(case("FlashTests/whole()", message())), ROOT) == (
        "[failed tests] what each expected, from Xcode's report\n"
        "- FlashTests/whole(), AppTests/FlashTests.swift:19\n"
        "  Expectation failed: most <= FlashMeter.safeLimit\n"
        "  most → 9\n"
        "  FlashMeter.safeLimit → 3: 9 flashes in a second")


def test_the_arguments_of_a_failed_case_are_named():
    arguments = {"nodeType": "Arguments", "name": ".window, [.temporal]", "children": [message("no")]}
    text = failures.reasons(report(case("FlashTests/whole(place:types:)", arguments)), ROOT)
    assert "- FlashTests/whole(place:types:) with .window, [.temporal], AppTests/FlashTests.swift:19\n  no" in text


def test_the_arguments_hold_for_their_own_messages_only():
    arguments = {"nodeType": "Arguments", "name": "1", "children": [message("inside")]}
    text = failures.reasons(report(case("A/x(n:)", arguments, message("beside"))), ROOT)
    assert "- A/x(n:) with 1, AppTests/FlashTests.swift:19\n  inside\n- A/x(n:), AppTests/FlashTests.swift:19\n  beside" in text


def test_every_message_of_every_failed_test_is_there():
    text = failures.reasons(report(case("A/one()", message("first"), message("second", line=20)),
                                   case("A/fine()", result="Passed"), case("B/two()", message("third"))), ROOT)
    assert [line.strip() for line in text.splitlines()[1:]] == [
        "- A/one(), AppTests/FlashTests.swift:19", "first", "- A/one(), AppTests/FlashTests.swift:20", "second",
        "- B/two(), AppTests/FlashTests.swift:19", "third"]


def test_a_failure_without_a_place_still_says_why():
    assert "- A/one()\n  it crashed" in failures.reasons(report(case("A/one()", message("it crashed", path=None))), ROOT)


def test_the_folder_may_be_the_same_one_under_private():
    text = failures.reasons(report(case("A/one()", message("no", path="/private/tmp/wt/T.swift"))), "/tmp/wt")
    assert "- A/one(), T.swift:19" in text


@pytest.mark.parametrize("given", ['{"testNodes": []}', "{}", report(case("A/fine()", result="Passed"))])
def test_no_failed_test_gives_nothing(given):
    assert failures.reasons(given, ROOT) == ""


def test_long_reports_are_cut_and_say_how_much_is_missing():
    text = failures.reasons(report(*[case(f"A/t{i}()", message("x" * 2000)) for i in range(40)]), ROOT)
    assert len(text) < failures.MAX_CHARS + 200 and "x" * (failures.MAX_PER_MESSAGE + 1) not in text
    shown = text.count("- A/t")
    assert 0 < shown < 40 and text.endswith(f"({40 - shown} more)")


@pytest.mark.parametrize("answer", [
    subprocess.CompletedProcess([], 1, "", "no such bundle"), subprocess.CompletedProcess([], 0, "not json", ""),
    subprocess.CompletedProcess([], 0, "[]", ""), subprocess.TimeoutExpired("xcrun", 60), OSError("no xcrun")])
def test_a_report_that_cannot_be_read_costs_nothing(answer):
    def run(command):
        if isinstance(answer, Exception):
            raise answer
        return answer
    assert failures.why(run, ROOT) == ""
