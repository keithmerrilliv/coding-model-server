"""Tests for Tested-Artifact Manifest Recording (DEV-602 split B).

Authored by run 21 (spec_04658e97) and hand-landed after the run failed on
unappliable edits; the never-raise test was rewritten from a vacuous
/root-based variant into a real write-failure case.
"""

import hashlib
import json
from pathlib import Path

from unittest import mock

import pytest

import coding_model_server.orchestrator_daemon as d
from coding_model_server.daemon import build_check
from coding_model_server.daemon import reviewer_stage
from coding_model_server.daemon import core
from coding_model_autonomous.models import EventKind, SpecStatus
from coding_model_server.daemon.build_check import _record_tested_manifest


class TestRecordTestedManifest:
    """Unit tests for _record_tested_manifest helper function."""

    def test_b1_creates_manifest_with_sha256_hashes(self, tmp_path: Path):
        """B1: After a passing check, tested_manifest.json exists with SHA-256 digests."""
        spec_dir = tmp_path
        
        # Create artifact files on disk
        file1_content = b"def hello(): pass\n"
        file2_content = b"class Foo:\n    bar = 42\n"
        
        (spec_dir / "file1.py").write_bytes(file1_content)
        (spec_dir / "subdir").mkdir()
        (spec_dir / "subdir" / "file2.py").write_bytes(file2_content)
        
        payload: dict[str, object] = {}
        files = [
            ("file1.py", "ignored content"),
            ("subdir/file2.py", "also ignored"),
        ]
        
        _record_tested_manifest(spec_dir, files, payload)
        
        manifest_path = spec_dir / "tested_manifest.json"
        assert manifest_path.exists(), "tested_manifest.json should be created"
        
        manifest_data = json.loads(manifest_path.read_text())
        
        expected_hash1 = hashlib.sha256(file1_content).hexdigest()
        expected_hash2 = hashlib.sha256(file2_content).hexdigest()
        
        assert manifest_data["file1.py"] == expected_hash1
        assert manifest_data["subdir/file2.py"] == expected_hash2

    def test_b2_payload_contains_artifact_hashes(self, tmp_path: Path):
        """B2: The event payload carries the same path-and-hash list under artifact_hashes."""
        spec_dir = tmp_path
        
        file_content = b"test code\n"
        (spec_dir / "code.py").write_bytes(file_content)
        
        payload: dict[str, object] = {"other_key": "value"}
        files = [("code.py", "content")]
        
        _record_tested_manifest(spec_dir, files, payload)
        
        assert "artifact_hashes" in payload
        hashes = payload["artifact_hashes"]
        
        assert isinstance(hashes, dict)
        assert "code.py" in hashes
        assert isinstance(hashes["code.py"], str)
        assert len(hashes["code.py"]) == 64  # SHA-256 hex digest length
        
        expected_hash = hashlib.sha256(file_content).hexdigest()
        assert hashes["code.py"] == expected_hash

    def test_empty_files_list_creates_empty_manifest(self, tmp_path: Path):
        """Helper handles empty files list gracefully."""
        spec_dir = tmp_path
        payload: dict[str, object] = {}
        
        _record_tested_manifest(spec_dir, [], payload)
        
        manifest_path = spec_dir / "tested_manifest.json"
        assert manifest_path.exists()
        manifest_data = json.loads(manifest_path.read_text())
        assert manifest_data == {}
        assert payload.get("artifact_hashes") == {}

    def test_missing_file_on_disk_is_skipped(self, tmp_path: Path):
        """Files listed but missing on disk are silently skipped in hashing."""
        spec_dir = tmp_path
        
        # Create only one of two referenced files
        (spec_dir / "exists.py").write_bytes(b"content\n")
        # exists.py is present; nonexistent.py is not
        
        payload: dict[str, object] = {}
        files = [
            ("exists.py", "content"),
            ("nonexistent.py", "missing content"),
        ]
        
        _record_tested_manifest(spec_dir, files, payload)
        
        manifest_path = spec_dir / "tested_manifest.json"
        manifest_data = json.loads(manifest_path.read_text())
        
        # Only the existing file should be hashed
        assert "exists.py" in manifest_data
        assert "nonexistent.py" not in manifest_data

    def test_never_raises_on_io_error(self, tmp_path: Path):
        """Helper never raises even when the manifest write fails.

        spec_dir is a FILE, so `spec_dir / "tested_manifest.json"` cannot be
        written (NotADirectoryError) — the helper must swallow and log it.
        """
        not_a_dir = tmp_path / "spec_dir_is_a_file"
        not_a_dir.write_text("occupied")

        payload: dict[str, object] = {}
        _record_tested_manifest(not_a_dir, [("test.txt", "data")], payload)

        # No exception escaped, and the failed pass added no hashes.
        assert "artifact_hashes" not in payload

    def test_hashes_actual_disk_bytes_not_memory_content(self, tmp_path: Path):
        """Hash is computed from disk bytes, ignoring content string parameter."""
        spec_dir = tmp_path
        
        actual_content = b"different than passed\n"
        (spec_dir / "file.py").write_bytes(actual_content)
        
        wrong_content_in_param = "this should be ignored"
        
        payload: dict[str, object] = {}
        files = [("file.py", wrong_content_in_param)]
        
        _record_tested_manifest(spec_dir, files, payload)
        
        manifest_data = json.loads((spec_dir / "tested_manifest.json").read_text())
        expected_hash = hashlib.sha256(actual_content).hexdigest()
        
        assert manifest_data["file.py"] == expected_hash


class TestIntegrationScenarios:
    """Integration-style tests simulating orchestrator behavior."""

    def test_success_branch_calls_helper(self, tmp_path: Path):
        """Simulate success path in _run_implementer calling the helper."""
        spec_dir = tmp_path
        
        # Setup artifacts that would come from ImplementerResult.files
        artifact_content = b"# verified code\nprint('hello')\n"
        (spec_dir / "verified_code.py").write_bytes(artifact_content)
        
        result_files = [
            ("verified_code.py", "# content string"),  # Content string is ignored for hashing
        ]
        
        # Simulate event payload construction
        payload: dict[str, object] = {
            "event_type": "pre_gate_build_check",
            "status": "passed",
        }
        
        # This is what happens on SUCCESS branch before db.record_event(TEST_RAN)
        _record_tested_manifest(spec_dir, result_files, payload)
        
        # Verify both side effects occurred
        assert (spec_dir / "tested_manifest.json").exists()
        assert "artifact_hashes" in payload
        assert len(payload["artifact_hashes"]) == 1


# ── the real pre-gate build check ────────────────────────────────────────────

SWIFT_BUILD_FAILURE = """\
Building for debugging...
/Users/youruser/.../worktrees/spec_x-1/Sources/A.swift:1:8: \
error: cannot find type 'B' in scope
error: fatalError
"""

# Compiles and passes, with a warning in the narrow blocking set (DEV-547).
BLOCKING_WARNING_BUILD = """\
Building for debugging...
/Users/youruser/Library/Caches/coding-model-runner/worktrees/spec_x-1/\
Sources/A.swift:3:20: warning: value 'idx' was defined but never used; \
consider replacing with boolean test [#no-usage]
Build complete! (3.00s)
Executed 3 tests, with 0 failures
"""

PRIOR = {"prior_pass.swift": "oldhash"}
FILES = [("Sources/A.swift", "struct A {}")]
STRATEGY = {"framework": "swift_test", "repo": "centipede"}


@pytest.fixture
def spec_task(db):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    db.update_spec_status(spec.id, SpecStatus.EXECUTING)
    task = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="build")
    spec_dir = db.spec_dir(spec.id)
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "spec.md").write_text("# demo\n")
    (spec_dir / "design.md").write_text("# design\n")
    (spec_dir / "Sources").mkdir()
    (spec_dir / "Sources" / "A.swift").write_text("struct A {}\n")
    (spec_dir / d.delivery.TESTED_MANIFEST).write_text(json.dumps(PRIOR))
    return db.get_spec(spec.id), db.get_task(task.id), spec_dir


def _manifest(spec_dir: Path) -> dict:
    return json.loads((spec_dir / d.delivery.TESTED_MANIFEST).read_text())


class TestPreGateBuildCheckManifest:
    """_pre_gate_build_check itself decides whether a manifest is written."""

    def _check(self, db, spec, task, spec_dir, *, passed, output):
        with mock.patch.object(core, "_load_plan",
                               return_value={"test_strategy": STRATEGY}), \
             mock.patch.object(reviewer_stage, "_run_tests_with_guard",
                               return_value=(passed, output)) as run:
            check = build_check._pre_gate_build_check(db, spec, task, spec_dir, FILES, None)
        assert run.called, "the check must actually have been dispatched"
        return check

    def test_a_failing_build_writes_no_manifest(self, db, spec_task):
        spec, task, spec_dir = spec_task
        check = self._check(db, spec, task, spec_dir,
                            passed=False, output=SWIFT_BUILD_FAILURE)

        assert check.reason is not None, "the build failure must be recognised"
        assert _manifest(spec_dir) == PRIOR
        events = db.list_events_by_kind(spec_id=spec.id, kind=EventKind.TEST_RAN)
        payloads = [json.loads(e.payload_json or "{}") for e in events]
        assert payloads and "artifact_hashes" not in payloads[-1]

    def test_a_failing_local_precheck_writes_no_manifest(self, db, spec_task):
        spec, task, spec_dir = spec_task
        with mock.patch.object(core, "_load_plan",
                               return_value={"test_strategy": STRATEGY}), \
             mock.patch.object(build_check, "_local_precheck",
                               return_value=("precheck failed", "report")), \
             mock.patch.object(reviewer_stage, "_run_tests_with_guard") as run:
            check = build_check._pre_gate_build_check(db, spec, task, spec_dir, FILES, None)

        assert check.passed is False and not run.called
        assert _manifest(spec_dir) == PRIOR

    def test_a_passing_build_replaces_the_manifest(self, db, spec_task):
        # The control for the two above: the same setup does write one.
        spec, task, spec_dir = spec_task
        self._check(db, spec, task, spec_dir, passed=True,
                    output="Build complete! (3.00s)\nExecuted 3 tests\n")

        assert set(_manifest(spec_dir)) == {"Sources/A.swift"}

    def test_blocking_warnings_reject_after_the_manifest_is_written(
            self, db, spec_task, monkeypatch):
        # Current behaviour, pinned rather than endorsed. The build passed, so
        # the check records a manifest; the blocking warning is acted on only
        # afterwards, by _run_implementer, which rejects the attempt. The
        # manifest therefore vouches for files the pipeline has just refused.
        # OPEN QUESTION (DEV-1004 item 7): should a blocking-warnings
        # rejection withhold or remove tested_manifest.json? The next
        # attempt's retry cleanup deletes it (it is not preserved on retry),
        # but until then it describes files the pipeline refused.
        monkeypatch.setattr(build_check, "BLOCK_ON_BUILD_WARNINGS", True)
        spec, task, spec_dir = spec_task
        check = self._check(db, spec, task, spec_dir,
                            passed=True, output=BLOCKING_WARNING_BUILD)

        assert check.reason is None and check.passed is True
        assert check.blocking_warnings, "the warning must be blocking"
        assert set(_manifest(spec_dir)) == {"Sources/A.swift"}
