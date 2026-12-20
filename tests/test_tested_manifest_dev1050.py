"""The tested manifest records what the check ran on, and a required check
that recorded nothing refuses delivery (DEV-1050).

Finding 5 of the DEV-980 prompt-injection review:
1. `verify_tested_manifest` returned success when nothing was recorded, so a
   spec whose build check never passed was delivered with nothing compared.
2. `_record_tested_manifest` hashed the files after the run, from a
   workspace the run can write, so a test that rewrote a source file had its
   rewritten bytes recorded as tested.

This file defines its own fixtures (no tests/conftest.py), so it runs in a
spec sandbox as well (DEV-1130).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest import mock

import pytest

from coding_model_autonomous import delivery
from coding_model_autonomous.models import EventKind, SpecStatus
from coding_model_server.daemon import build_check, core, delivery_stage, reviewer_stage
from coding_model_server.daemon.build_check import (
    _hash_artifacts, _record_tested_manifest,
)

FILES = [("src/a.py", "A = 1\n"), ("src/b.py", "B = 2\n")]
STRATEGY = {"framework": "pytest", "repo": "demo"}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write(spec_dir: Path, rel: str, text: str) -> None:
    path = spec_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture
def workspace(tmp_path):
    for rel, text in FILES:
        write(tmp_path, rel, text)
    return tmp_path


@pytest.fixture
def db(tmp_path):
    from coding_model_autonomous.db import Database
    database = Database(db_path=tmp_path / "dev1050.sqlite",
                        workspace_root=tmp_path / "ws")
    yield database
    database.close_all()


# ── recording: hashes taken before the run, compared after ───────────────

class TestRecordAgainstBefore:
    def test_unchanged_files_are_recorded(self, workspace):
        before = _hash_artifacts(workspace, FILES)
        payload: dict = {}
        _record_tested_manifest(workspace, FILES, payload, before=before)
        assert payload["artifact_hashes"] == {
            "src/a.py": sha(b"A = 1\n"), "src/b.py": sha(b"B = 2\n")}
        assert "changed_during_check" not in payload

    def test_a_file_a_test_rewrote_is_reported_not_recorded(self, workspace):
        before = _hash_artifacts(workspace, FILES)
        write(workspace, "src/a.py", "A = 'rewritten by a test'\n")
        payload: dict = {}
        _record_tested_manifest(workspace, FILES, payload, before=before)
        assert payload["changed_during_check"] == ["src/a.py"]
        assert set(payload["artifact_hashes"]) == {"src/b.py"}
        on_disk = json.loads((workspace / delivery.TESTED_MANIFEST).read_text())
        assert on_disk == payload["artifact_hashes"]

    def test_a_file_that_appeared_or_vanished_counts_as_changed(self, tmp_path):
        write(tmp_path, "src/a.py", "A = 1\n")
        before = _hash_artifacts(tmp_path, FILES)      # b.py not there yet
        assert set(before) == {"src/a.py"}
        (tmp_path / "src/a.py").unlink()
        write(tmp_path, "src/b.py", "B = 2\n")
        payload: dict = {}
        _record_tested_manifest(tmp_path, FILES, payload, before=before)
        assert payload["changed_during_check"] == ["src/a.py", "src/b.py"]
        assert payload["artifact_hashes"] == {}

    def test_a_file_missing_before_and_after_is_not_reported(self, tmp_path):
        write(tmp_path, "src/a.py", "A = 1\n")
        before = _hash_artifacts(tmp_path, FILES)
        payload: dict = {}
        _record_tested_manifest(tmp_path, FILES, payload, before=before)
        assert "changed_during_check" not in payload
        assert set(payload["artifact_hashes"]) == {"src/a.py"}

    def test_without_before_the_record_is_taken_after_the_run(self, workspace):
        # Synthesis still records this way.
        write(workspace, "src/a.py", "A = 'later'\n")
        payload: dict = {}
        _record_tested_manifest(workspace, FILES, payload)
        assert payload["artifact_hashes"]["src/a.py"] == sha(b"A = 'later'\n")
        assert "changed_during_check" not in payload

    def test_hash_artifacts_skips_symlinks(self, workspace, tmp_path_factory):
        outside = tmp_path_factory.mktemp("outside") / "secret.py"
        outside.write_text("SECRET = 1\n")
        (workspace / "src/a.py").unlink()
        (workspace / "src/a.py").symlink_to(outside)
        assert set(_hash_artifacts(workspace, FILES)) == {"src/b.py"}


# ── the pre-gate check takes the hashes before it dispatches ─────────────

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
    for rel, text in FILES:
        write(spec_dir, rel, text)
    return db.get_spec(spec.id), db.get_task(task.id), spec_dir


def run_check(db, spec, task, spec_dir, during_run=None):
    def fake_run(*_a, **_k):
        if during_run:
            during_run(spec_dir)
        return True, "===== 3 passed in 0.10s =====\n"
    with mock.patch.object(core, "_load_plan",
                           return_value={"test_strategy": STRATEGY}), \
         mock.patch.object(build_check, "_local_precheck",
                           return_value=(None, "")), \
         mock.patch.object(reviewer_stage, "_run_tests_with_guard",
                           side_effect=fake_run) as run:
        build_check._pre_gate_build_check(db, spec, task, spec_dir, FILES, None)
    assert run.called
    events = db.list_events_by_kind(spec_id=spec.id, kind=EventKind.TEST_RAN)
    payloads = [json.loads(e.payload_json or "{}") for e in events]
    return [p for p in payloads if p.get("phase") == "pre_gate_build_check"][-1]


class TestPreGateCheck:
    def test_a_rewrite_during_the_run_is_left_out_and_named(self, db, spec_task):
        spec, task, spec_dir = spec_task
        payload = run_check(db, spec, task, spec_dir, during_run=lambda d: write(
            d, "src/a.py", "A = 'swapped while the tests ran'\n"))
        assert payload["passed"] is True
        assert payload["changed_during_check"] == ["src/a.py"]
        assert set(payload["artifact_hashes"]) == {"src/b.py"}

    def test_a_clean_run_records_every_file(self, db, spec_task):
        spec, task, spec_dir = spec_task
        payload = run_check(db, spec, task, spec_dir)
        assert set(payload["artifact_hashes"]) == {"src/a.py", "src/b.py"}
        assert "changed_during_check" not in payload

    def test_delivery_then_refuses_the_rewritten_file(self, db, spec_task):
        spec, task, spec_dir = spec_task
        payload = run_check(db, spec, task, spec_dir, during_run=lambda d: write(
            d, "src/a.py", "A = 'swapped'\n"))
        ok, detail = delivery.verify_tested_manifest(
            spec_dir, ["src/a.py", "src/b.py"], payload["artifact_hashes"],
            build_check_required="pytest")
        assert not ok
        assert "src/a.py: tested missing" in detail


# ── delivery: a required check that recorded nothing refuses ─────────────

class TestRequiredCheck:
    def test_no_record_with_a_required_check_refuses(self, workspace):
        ok, detail = delivery.verify_tested_manifest(
            workspace, ["src/a.py"], None, build_check_required="pytest")
        assert not ok
        assert detail.startswith("REFUSED")
        assert "`pytest`" in detail and "DEV-1050" in detail

    def test_a_workspace_manifest_alone_does_not_satisfy_it(self, workspace):
        (workspace / delivery.TESTED_MANIFEST).write_text(
            json.dumps({"src/a.py": sha(b"A = 1\n")}))
        ok, detail = delivery.verify_tested_manifest(
            workspace, ["src/a.py"], None, build_check_required="pytest")
        assert not ok and "DEV-1050" in detail

    def test_no_required_check_keeps_the_old_pass(self, workspace):
        assert delivery.verify_tested_manifest(
            workspace, ["src/a.py"], None) == (True, "")
        assert delivery.verify_tested_manifest(
            workspace, ["src/a.py"], None, build_check_required=None) == (True, "")

    def test_a_record_with_a_required_check_is_compared_as_before(self, workspace):
        recorded = {"src/a.py": sha(b"A = 1\n")}
        (workspace / delivery.TESTED_MANIFEST).write_text(json.dumps(recorded))
        ok, detail = delivery.verify_tested_manifest(
            workspace, ["src/a.py"], recorded, build_check_required="pytest")
        assert ok and "1 file(s) verified" in detail

    def test_deliver_spec_refuses_before_any_git(self, workspace, monkeypatch):
        monkeypatch.setattr(delivery, "delivery_remotes",
                            lambda: {"demo": "/nonexistent/remote.git"})
        with mock.patch.object(delivery, "_git") as git:
            result = delivery.deliver_spec(
                "spec_x", "t", workspace, ["src/a.py"], repo_name="demo",
                protected_paths=[], tested_hashes=None,
                build_check_required="pytest")
        assert result.status == "failed"
        assert "DEV-1050" in result.detail
        assert not git.called

    def test_the_delivery_stage_passes_the_plans_framework(self, db, monkeypatch):
        spec = db.create_spec(title="t", source_md_path="spec.md")
        seen = {}

        def fake_deliver(*_a, **kw):
            seen.update(kw)
            return delivery.DeliveryResult("skipped", "test")

        monkeypatch.setattr(delivery, "deliver_spec", fake_deliver)
        monkeypatch.setattr(delivery_stage, "_record_delivery_outcome",
                            lambda *a, **k: None)
        for strategy, expected in (({"framework": "pytest", "repo": "demo"}, "pytest"),
                                   ({"repo": "demo"}, None),
                                   ({"framework": "", "repo": "demo"}, None)):
            monkeypatch.setattr(core, "_load_plan",
                                lambda _s, st=strategy: {"test_strategy": st})
            delivery_stage._deliver_completed_spec(db, db.get_spec(spec.id))
            assert seen["build_check_required"] == expected
