"""A passing synthesis records what it tested (DEV-1004, BUG-5).

Synthesis wipes the workspace (tested_manifest.json included), writes the
merged files and tests them, but recorded nothing. Delivery then compared the
merged files against an EARLIER attempt's build-check hashes and refused:
an attempt passes its build check, is rejected in review, the retries run
out, synthesis passes, the human approves the release, and nothing ships.
"""
from __future__ import annotations

import hashlib
import shutil
from types import SimpleNamespace

import pytest

from coding_model_server.daemon import synthesis_stage
from coding_model_server.daemon import build_check
from coding_model_server.daemon import delivery_stage
from coding_model_server.daemon import core
from coding_model_autonomous import delivery as dv
from coding_model_autonomous.models import EventKind, GateType, SpecStatus
from coding_model_autonomous.retry_policy import _PRESERVE_ON_RETRY

PLAN = "test_strategy:\n  framework: pytest\n  repo: selftest\n"


@pytest.fixture
def env(db):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    db.update_spec_status(spec.id, SpecStatus.EXECUTING, normalized_yaml=PLAN)
    spec = db.get_spec(spec.id)
    spec_dir = db.spec_dir(spec.id)
    (spec_dir / "spec.md").write_text("# spec")
    impl = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="build")
    rev = db.create_task(spec_id=spec.id, agent="reviewer",
                         role="reviewer", title="test")
    return spec, impl, rev, spec_dir


def _earlier_attempt_passed_build_check(db, spec, impl, spec_dir):
    files, _ = core._write_role_files(db, spec, impl, spec_dir,
                                   [("pkg/impl.py", "v1")], role="implementer")
    payload = {"phase": "pre_gate_build_check", "passed": True, "retry": 0}
    build_check._record_tested_manifest(spec_dir, files, payload)
    db.record_event(EventKind.TEST_RAN, spec_id=spec.id, task_id=impl.id,
                    payload=payload)


def _fake_synthesis(db, spec, impl, spec_dir):
    """What _run_synthesis does to the workspace on a pass: wipe it, write
    the merged files through the ledger, test them."""
    def run(db_, spec_, task, sdir, framework, opts):
        for path in sdir.iterdir():
            if path.name in _PRESERVE_ON_RETRY or path.name == "retry_history":
                continue
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        core._write_role_files(db_, spec_, task, sdir,
                            [("pkg/impl.py", "v2"), ("pkg/extra.py", "e")],
                            role="synthesizer")
        return True, "2 passed in 0.1s"
    return run


def test_delivery_after_a_passing_synthesis_verifies_the_synthesized_files(
        db, env, monkeypatch):
    spec, impl, rev, spec_dir = env
    _earlier_attempt_passed_build_check(db, spec, impl, spec_dir)
    monkeypatch.setattr(synthesis_stage, "_synthesis_cannot_emit", lambda *a, **k: None)
    monkeypatch.setattr(synthesis_stage, "_run_synthesis", _fake_synthesis(db, spec, impl, spec_dir))

    assert synthesis_stage._synthesize_or_fail(db, spec, db.get_task(impl.id),
                                 db.get_task(rev.id), "rejected") is None
    assert db.list_gates_for_spec(spec.id, GateType.RELEASE_APPROVAL)

    on_disk = {rel: hashlib.sha256((spec_dir / rel).read_bytes()).hexdigest()
               for rel in ("pkg/impl.py", "pkg/extra.py")}
    assert delivery_stage._recorded_artifact_hashes(db, spec.id) == on_disk

    # The human approves the release; delivery runs against the real verifier.
    monkeypatch.setenv("AUTONOMOUS_DELIVERY_REMOTES",
                       "selftest=git@example.invalid:me/selftest.git")

    def fake_git(cwd, *args, timeout=120, key=""):
        if args and args[0] == "clone":
            (dv.Path(str(cwd)) / "repo").mkdir()
        return SimpleNamespace(returncode=1 if args and args[0] == "diff" else 0,
                               stderr="", stdout="")
    monkeypatch.setattr(dv, "_git", fake_git)
    seen = {}
    monkeypatch.setattr(delivery_stage, "_record_delivery_outcome",
                        lambda db_, spec_, result, paths, more="": seen.update(r=result))
    delivery_stage._deliver_completed_spec(db, db.get_spec(spec.id))
    assert "tested-manifest divergence" not in seen["r"].detail
    assert "2 file(s) verified" in seen["r"].detail


def test_a_failed_synthesis_records_nothing(db, env, monkeypatch):
    spec, impl, rev, spec_dir = env
    _earlier_attempt_passed_build_check(db, spec, impl, spec_dir)
    before = delivery_stage._recorded_artifact_hashes(db, spec.id)
    monkeypatch.setattr(synthesis_stage, "_synthesis_cannot_emit", lambda *a, **k: None)
    monkeypatch.setattr(synthesis_stage, "_run_synthesis", lambda *a, **k: (False, "1 failed"))
    assert synthesis_stage._synthesize_or_fail(db, spec, db.get_task(impl.id),
                                 db.get_task(rev.id), "rejected") is not None
    assert delivery_stage._recorded_artifact_hashes(db, spec.id) == before
