"""DEV-846: the build check also compiles for the spec's `compile_destination`.

Electric Sheep tests on macOS, which never compiles `#if os(visionOS)` code, the
app's primary platform. spec_fdde0836's retry 0 passed the macOS build check with
253 tests while its visionOS-only `ImmersiveRenderLoop.swift` could not compile
(a stored property never initialised, an initializer missing the argument its
caller passed). These tests drive `_pre_gate_build_check` with real runner output
from that night: the rejected attempt compiled for visionOS, the reference
compiled clean, and the runner refusing because the VM slot was taken.
"""

import json
from pathlib import Path
from unittest import mock

import pytest

from coding_model_autonomous import test_runner
from coding_model_autonomous.models import EventKind, SpecStatus
from coding_model_autonomous.test_strategy import OPERATOR_STRATEGY_KEYS
from coding_model_server.daemon import build_check, core, reviewer_stage

FIXTURES = Path(__file__).parent / "fixtures"
CLEAN = (FIXTURES / "dev846_visionos_clean_compile.txt").read_text()
BROKEN = (FIXTURES / "dev846_visionos_compile_error.txt").read_text()
VM_BUSY = (FIXTURES / "dev846_vm_slot_busy.txt").read_text()

VISIONOS = "platform=visionOS Simulator,name=Apple Vision Pro"
MACOS_PASS = ("Test case 'ImmersiveSpaceLifetimeTests/openingSetsImmersive()' passed "
              "on 'My Mac - ElectricSheep (1698)' (0.001 seconds)\n"
              "** TEST SUCCEEDED **\n")
FILES = [("ElectricSheep/ImmersiveRenderLoop.swift", "// visionOS only\n")]
STRATEGY = {"framework": "xcodebuild_test", "repo": "electric-sheep",
            "scheme": "ElectricSheep", "destination": "platform=macOS",
            "filter": "ElectricSheepTests"}


@pytest.fixture
def spec_task(db):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    db.update_spec_status(spec.id, SpecStatus.EXECUTING)
    task = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="build")
    spec_dir = db.spec_dir(spec.id)
    (spec_dir / "ElectricSheep").mkdir(parents=True, exist_ok=True)
    (spec_dir / "spec.md").write_text("# demo\n")
    (spec_dir / "ElectricSheep" / "ImmersiveRenderLoop.swift").write_text("// visionOS only\n")
    return db.get_spec(spec.id), db.get_task(task.id), spec_dir


def _check(db, spec, task, spec_dir, strategy, outputs):
    """Run the build check with the runner answering `outputs` in order."""
    # A build failure reads the repository's versions of the files; nothing
    # here may reach the live runner.
    with mock.patch.object(core, "_load_plan", return_value={"test_strategy": strategy}), \
         mock.patch.object(test_runner, "fetch_repo_files", return_value=([], [])), \
         mock.patch.object(reviewer_stage, "_run_tests_with_guard",
                           side_effect=outputs) as run:
        check = build_check._pre_gate_build_check(db, spec, task, spec_dir, FILES, None)
    return check, run


def _leg_events(db, spec):
    events = db.list_events_by_kind(spec_id=spec.id, kind=EventKind.TEST_RAN)
    payloads = [json.loads(e.payload_json or "{}") for e in events]
    return [p for p in payloads if p.get("phase") == "compile_leg"]


def test_a_visionos_compile_error_fails_a_build_that_passed_on_macos(db, spec_task):
    spec, task, spec_dir = spec_task
    check, run = _check(db, spec, task, spec_dir,
                        {**STRATEGY, "compile_destination": VISIONOS},
                        [(True, MACOS_PASS), (False, BROKEN)])

    assert run.call_count == 2
    leg_strategy = run.call_args_list[1].args[3]
    assert leg_strategy["destination"] == VISIONOS
    assert "compile_destination" not in leg_strategy
    assert check.passed is False
    assert check.reason and check.reason.startswith(f"[{VISIONOS}]")
    assert "ImmersiveRenderLoop.swift" in check.reason or "ElectricSheepApp.swift" in check.reason
    assert check.output.startswith("Compile leg (")
    assert _leg_events(db, spec) == [{"phase": "compile_leg", "destination": VISIONOS,
                                      "build_failed": True, "built": False, "retry": 0}]


def test_a_clean_visionos_compile_keeps_the_pass_though_the_app_cannot_launch(db, spec_task):
    spec, task, spec_dir = spec_task
    check, run = _check(db, spec, task, spec_dir,
                        {**STRATEGY, "compile_destination": VISIONOS},
                        [(True, MACOS_PASS), (False, CLEAN)])

    assert run.call_count == 2
    assert check.passed is True and check.reason is None
    assert f"[compile leg] {VISIONOS}: compiled with no errors." in check.output
    assert _leg_events(db, spec)[0]["built"] is True


def test_a_leg_with_no_verdict_leaves_the_macos_pass_and_says_so(db, spec_task):
    spec, task, spec_dir = spec_task
    check, _ = _check(db, spec, task, spec_dir,
                      {**STRATEGY, "compile_destination": VISIONOS},
                      [(True, MACOS_PASS), (False, VM_BUSY)])

    assert check.passed is True and check.reason is None
    assert "did NOT run to a verdict" in check.output
    assert _leg_events(db, spec)[0] == {"phase": "compile_leg", "destination": VISIONOS,
                                        "build_failed": False, "built": False, "retry": 0}


def test_no_compile_destination_dispatches_once(db, spec_task):
    spec, task, spec_dir = spec_task
    check, run = _check(db, spec, task, spec_dir, STRATEGY, [(True, MACOS_PASS)])
    assert run.call_count == 1 and check.passed is True
    assert _leg_events(db, spec) == []


def test_a_red_macos_build_is_not_compiled_again(db, spec_task):
    spec, task, spec_dir = spec_task
    check, run = _check(db, spec, task, spec_dir,
                        {**STRATEGY, "compile_destination": VISIONOS},
                        [(False, BROKEN)])
    assert run.call_count == 1 and check.passed is False
    assert _leg_events(db, spec) == []


def test_several_destinations_stop_at_the_first_that_fails(db, spec_task):
    spec, task, spec_dir = spec_task
    other = "generic/platform=iOS"
    check, run = _check(db, spec, task, spec_dir,
                        {**STRATEGY, "compile_destination": [VISIONOS, other]},
                        [(True, MACOS_PASS), (False, BROKEN)])
    assert run.call_count == 2 and check.passed is False
    assert [e["destination"] for e in _leg_events(db, spec)] == [VISIONOS]


def test_compile_destination_is_an_operator_key():
    """The planner rewrites test_strategy; a dropped key would disarm the leg."""
    assert "compile_destination" in OPERATOR_STRATEGY_KEYS


@pytest.mark.parametrize("value, expected", [
    (None, []), ("", []), (VISIONOS, [VISIONOS]),
    ([VISIONOS, "generic/platform=iOS"], [VISIONOS, "generic/platform=iOS"]),
    ([VISIONOS, ""], [VISIONOS]),
])
def test_compile_destinations_reads_a_string_or_a_list(value, expected):
    assert build_check.compile_destinations({"compile_destination": value}) == expected
