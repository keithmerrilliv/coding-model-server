"""DEV-819: a charged build failure keys on its first located diagnostic.

`classify_test_run` attached the diagnostic (cf08e51), but the failure the
implementer stage actually charges is built by hand and carried none, so the
invariant key stayed `build_failure||<file>`: two unrelated errors in one file
looked like the same failure and ended the rotation early. The Swift driver's
`error: path:L:C message` form located nothing at all.
"""
from __future__ import annotations

from coding_model_autonomous import EventKind, GateType
from coding_model_autonomous import diagnostics as D

from seam_fakes import PytestPass, Reply, TestOutcome
from seam_harness import (
    TEST_PATH, approve_design, drive, events, implementer_reply,
    make_executing_spec, wait_at,
)

DRIVER = ("error: /Users/x/worktrees/spec_3ec48e60-9b5ccf14/Tests/LLabGeneratorTests/"
          "USDGeometryWriterTests.swift:68:104 extraneous whitespace after '.' is not permitted\n"
          "error: /Users/x/worktrees/spec_3ec48e60-9b5ccf14/Tests/LLabGeneratorTests/"
          "USDGeometryWriterTests.swift:70:65 expected member name following '.'\n"
          "error: fatalError\n")


def test_the_driver_form_is_located():
    found = D.located_diagnostics(
        DRIVER, ["Tests/LLabGeneratorTests/USDGeometryWriterTests.swift"])
    assert [(d.line, d.message) for d in found] == [
        (68, "extraneous whitespace after '.' is not permitted"),
        (70, "expected member name following '.'")]
    assert {d.artifact for d in found} == {
        "Tests/LLabGeneratorTests/USDGeometryWriterTests.swift"}


def test_a_driver_located_error_is_not_an_unattributed_one():
    assert D.unattributed_errors(DRIVER) == ["fatalError"]


def test_a_bare_error_that_only_mentions_a_number_is_still_bare():
    out = "error: Process exited with unexpected signal code 5\n"
    assert D.located_diagnostics(out) == []
    assert D.unattributed_errors(out) == ["Process exited with unexpected signal code 5"]


def _failure_in(path: str, message: str) -> TestOutcome:
    return TestOutcome(False, (
        "collecting ... collected 0 items / 1 error\n"
        f"{path}:3:1: error: {message}\n"
        f"E   SyntaxError: {message}\n"
        "=============================== 1 error in 0.10s ===============================\n"),
        "build_failure")


def test_two_different_errors_in_one_file_get_different_keys(db, model, runner):
    spec = make_executing_spec(db)
    approve_design(db, spec)
    model.always("implementer", Reply(implementer_reply()))
    runner.then(_failure_in(TEST_PATH, "expected ':'"),
                _failure_in(TEST_PATH, "unexpected indent"), PytestPass())

    out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

    assert out.task("implementer").retry_count == 2
    keys = [e["coarse_key"] for e in events(db, spec.id, EventKind.FAILURE_CLASSIFIED)]
    assert len(keys) == 2 and keys[0] != keys[1]
    assert keys[0].endswith("|expected ':'") and TEST_PATH in keys[0]
