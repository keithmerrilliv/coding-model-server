"""DEV-1046: an attempt whose build fails in its own files gets one more turn.

In the 2026-12-09 golden-set re-baseline 82 Xcode replays and 30 Swift package
replays failed at the build, mostly on errors the compiler states plainly. Each
was charged a retry: a whole regeneration, by a rotated model that never saw
the failing code. The compile-fix turn shows the cited file back to the agent
that wrote it, with the compiler's words, and builds the attempt once more
before anything is charged.
"""
from __future__ import annotations

from coding_model_autonomous import EventKind, GateType, settings

from seam_fakes import PytestPass, Reply, TestOutcome
from seam_harness import (
    DAEMON_PATH, DAEMON_STUB_IMPLEMENTED, TEST_FILE, TEST_PATH,
    approve_design, drive, events, file_blocks, implementer_reply,
    make_executing_spec, rejected_gates, wait_at, workspace_files,
)

FIXED_TEST_FILE = TEST_FILE + "\n# the call the compiler rejected is fixed\n"


def BuildFailureIn(path: str, message: str = "invalid syntax") -> TestOutcome:
    """A build failure with one located diagnostic in *path*."""
    return TestOutcome(False, (
        "============================= test session starts ==============================\n"
        "collecting ... collected 0 items / 1 error\n\n"
        "==================================== ERRORS ====================================\n"
        f"_______________ ERROR collecting {path} _______________\n"
        f"{path}:3:1: error: {message}\n"
        f"E   SyntaxError: {message}\n"
        "=========================== short test summary info ============================\n"
        f"ERROR {path}\n"
        "=============================== 1 error in 0.10s ===============================\n"),
        "build_failure")


def _impl_ready(db):
    spec = make_executing_spec(db)
    approve_design(db, spec)
    return spec


def _turns(db, spec_id):
    return events(db, spec_id, EventKind.AGENT_RAN, anomaly="compile_fix_turn")


class TestTheTurn:
    def test_a_located_build_error_is_fixed_in_the_same_attempt(self, db, model, runner):
        spec = _impl_ready(db)
        model.script("implementer", Reply(implementer_reply()))
        model.script("per_file", Reply(file_blocks({TEST_PATH: FIXED_TEST_FILE})))
        runner.then(BuildFailureIn(TEST_PATH), PytestPass())

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert out.task("implementer").retry_count == 0
        assert rejected_gates(db, spec.id) == []
        assert events(db, spec.id, EventKind.FAILURE_CLASSIFIED) == []
        turn = _turns(db, spec.id)
        assert turn[0]["asked"] == [TEST_PATH] and turn[0]["supplied"] == [TEST_PATH]
        assert turn[0]["diagnostics"] == 1
        assert workspace_files(db, spec.id)[TEST_PATH].rstrip() == FIXED_TEST_FILE.rstrip()
        assert workspace_files(db, spec.id)[DAEMON_PATH].rstrip() == DAEMON_STUB_IMPLEMENTED.rstrip()
        assert len(runner.test_calls) == 2
        builds = [e for e in events(db, spec.id, EventKind.TEST_RAN)
                  if e.get("phase") == "pre_gate_build_check"]
        assert [bool(b.get("after_compile_fix")) for b in builds] == [False, True]
        assert [b["passed"] for b in builds] == [False, True]

    def test_the_model_is_shown_its_own_file_and_the_compiler_s_words(self, db, model, runner):
        spec = _impl_ready(db)
        model.script("implementer", Reply(implementer_reply()))
        model.script("per_file", Reply(file_blocks({TEST_PATH: FIXED_TEST_FILE})))
        runner.then(BuildFailureIn(TEST_PATH, "expected ':'"), PytestPass())

        drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        prompt = "\n".join(m["content"] for m in model.calls_for("per_file")[0].messages)
        assert "Compile-fix turn" in prompt
        assert "YOU wrote a moment ago" in prompt
        assert f"{TEST_PATH}:3" in prompt and "expected ':'" in prompt
        assert TEST_FILE.splitlines()[0] in prompt

    def test_a_turn_that_returns_nothing_is_charged_as_before(self, db, model, runner):
        spec = _impl_ready(db)
        model.always("implementer", Reply(implementer_reply()))
        runner.then(BuildFailureIn(TEST_PATH), PytestPass())

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.task("implementer").retry_count == 1
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert [(e["cls"], e["disposition"]) for e in ev] == [("build_failure", "charge")]
        assert _turns(db, spec.id)[0]["supplied"] == []
        assert len(runner.test_calls) == 2          # the failed build, then the retry's

    def test_a_fix_that_still_does_not_build_is_charged_once(self, db, model, runner):
        spec = _impl_ready(db)
        model.always("implementer", Reply(implementer_reply()))
        model.script("per_file", Reply(file_blocks({TEST_PATH: FIXED_TEST_FILE})))
        runner.then(BuildFailureIn(TEST_PATH, "first error"),
                    BuildFailureIn(TEST_PATH, "second error"), PytestPass())

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.task("implementer").retry_count == 1
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert [(e["cls"], e["disposition"]) for e in ev] == [("build_failure", "charge")]
        # One turn per attempt: the second failure is not answered by another.
        assert len(_turns(db, spec.id)) == 1
        assert len(model.calls_for("per_file")) == 1
        # The retry is told about the build it actually failed last.
        notes = rejected_gates(db, spec.id)[0].reviewer_notes
        assert "second error" in notes and "first error" not in notes

    def test_an_unchanged_file_is_not_built_again(self, db, model, runner):
        spec = _impl_ready(db)
        model.always("implementer", Reply(implementer_reply()))
        model.script("per_file", Reply(file_blocks({TEST_PATH: TEST_FILE})))
        runner.then(BuildFailureIn(TEST_PATH), PytestPass())

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.task("implementer").retry_count == 1
        assert _turns(db, spec.id)[0]["supplied"] == []
        assert len(runner.test_calls) == 2

    def test_an_error_in_no_file_of_the_attempt_gets_no_turn(self, db, model, runner):
        spec = _impl_ready(db)
        model.always("implementer", Reply(implementer_reply()))
        runner.then(BuildFailureIn("src/elsewhere/other.py"), PytestPass())

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.task("implementer").retry_count == 1
        assert model.calls_for("per_file") == []
        assert _turns(db, spec.id)[0]["skipped"] == "no cited file"

    def test_zero_turns_it_off(self, db, model, runner, monkeypatch):
        monkeypatch.setattr(settings, "COMPILE_FIX_FILES", 0)
        spec = _impl_ready(db)
        model.always("implementer", Reply(implementer_reply()))
        runner.then(BuildFailureIn(TEST_PATH), PytestPass())

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.task("implementer").retry_count == 1
        assert model.calls_for("per_file") == []
        assert _turns(db, spec.id) == []
