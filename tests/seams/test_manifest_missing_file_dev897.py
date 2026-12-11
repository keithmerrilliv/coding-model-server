"""DEV-897: in manifest mode a declared file that was never produced is a
verdict, not a warning on the code-review gate.

spec_0c2093f3: one per-file call was truncated, the daemon logged "MISSING ...
unrecoverable", and the attempt reached a human with the file absent. Only
single-call mode (DEV-645) charged a missing planned file.
"""
from __future__ import annotations

from coding_model_autonomous import EventKind, GateType, settings

from seam_fakes import Reply, Truncated
from seam_harness import (
    DAEMON_PATH, DAEMON_STUB_IMPLEMENTED, TEST_FILE, TEST_PATH,
    approve_design, drive, events, file_blocks, make_executing_spec, wait_at,
)

MANIFEST = Reply(
    f"<<<MANIFEST>>>\n{DAEMON_PATH} | the daemon slice | _fetch_existing_files_for_spec\n"
    f"{TEST_PATH} | tests for R1-R4 |\n<<<END_MANIFEST>>>\n")
BOTH = (Reply(file_blocks({DAEMON_PATH: DAEMON_STUB_IMPLEMENTED})),
        Reply(file_blocks({TEST_PATH: TEST_FILE})))


def _ready(db, monkeypatch):
    monkeypatch.setattr(settings, "MANIFEST_FILE_THRESHOLD", 1)
    monkeypatch.setattr(settings, "PER_FILE_PARSE_RETRIES", 0)   # one reply per file
    spec = make_executing_spec(db)
    approve_design(db, spec)
    return spec


def _classified(db, spec_id):
    return [(e["cls"], e["disposition"])
            for e in events(db, spec_id, EventKind.FAILURE_CLASSIFIED)]


def test_a_file_the_per_file_call_did_not_produce_is_charged(db, model, runner, monkeypatch):
    spec = _ready(db, monkeypatch)
    model.always("manifest", MANIFEST)
    model.script("per_file",
                 Reply(file_blocks({DAEMON_PATH: DAEMON_STUB_IMPLEMENTED})),
                 Reply("I could not write the tests."),     # attempt 0: no test file
                 *BOTH)                                      # attempt 1: complete

    out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

    assert out.reason == "waiting"
    assert out.task("implementer").retry_count == 1
    assert _classified(db, spec.id) == [("missing_output", "charge")]
    assert "MANIFEST FILES MISSING" not in out.waiting_on[0].prompt_md
    assert len(runner.test_calls) == 1        # no build was spent on the short attempt


def test_a_truncated_per_file_call_is_a_no_verdict(db, model, runner, monkeypatch):
    spec = _ready(db, monkeypatch)
    model.always("manifest", MANIFEST)
    model.script("per_file",
                 Reply(file_blocks({DAEMON_PATH: DAEMON_STUB_IMPLEMENTED})),
                 Truncated("<<<FILE: " + TEST_PATH + ">>>\nimport logging\n"),
                 *BOTH)

    out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

    assert out.reason == "waiting"
    assert out.task("implementer").retry_count == 0          # not charged
    assert _classified(db, spec.id) == [("truncated", "rotate")]
    assert len(runner.test_calls) == 1
