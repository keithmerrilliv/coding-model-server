"""DEV-1058: angle brackets in a plan's phase paths.

spec_e078e6df's planner wrote its outputs as `>Sources/.../InitialsEntry.swift<`.
The resolver called both "new files", the gate policy approved the plan, and the
planned-output check then asked the implementer for files under those names.
"""
import yaml

from coding_model_server.daemon import planning
from coding_model_autonomous.plan_paths import (
    apply_corrections, carries_template_marker, resolve_plan_paths, unquote_path,
)

SOURCE = "Sources/CentipedeCore/InitialsEntry.swift"
TESTS = "Tests/CentipedeCoreTests/InitialsEntryTests.swift"
PROTECTED = ["Package.swift", "Sources/CentipedeCore/Game.swift"]


def _plan(outputs, inputs=("spec.md", "design.md")):
    return {"phases": [
        {"name": "implement", "inputs": list(inputs), "outputs": list(outputs)},
        {"name": "test", "inputs": list(outputs), "outputs": ["test_report.md"]},
    ]}


def _nothing_exists(_path):
    return False


class TestInvertedWrapper:
    def test_the_wrapper_comes_off(self):
        assert unquote_path(f">{SOURCE}<") == SOURCE

    def test_a_bare_path_is_unchanged(self):
        assert unquote_path(SOURCE) == SOURCE

    def test_a_wrapped_new_file_is_corrected_to_the_bare_path(self):
        plan = _plan([f">{SOURCE}<", f">{TESTS}<"])
        report = resolve_plan_paths(plan, _nothing_exists, PROTECTED)
        assert report.corrections == {f">{SOURCE}<": SOURCE, f">{TESTS}<": TESTS}
        assert report.placeholders == []

    def test_the_plan_the_gate_sees_carries_the_bare_paths(self):
        plan = _plan([f">{SOURCE}<", f">{TESTS}<"])
        report = resolve_plan_paths(plan, _nothing_exists, PROTECTED)
        fixed = apply_corrections(plan, report.corrections)
        assert fixed["phases"][0]["outputs"] == [SOURCE, TESTS]
        assert fixed["phases"][1]["inputs"] == [SOURCE, TESTS]

    def test_a_wrapped_existing_file_resolves_to_it(self):
        plan = _plan([">Sources/CentipedeCore/Game.swift<"])
        report = resolve_plan_paths(
            plan, lambda p: p == "Sources/CentipedeCore/Game.swift", PROTECTED)
        assert report.corrections == {
            ">Sources/CentipedeCore/Game.swift<": "Sources/CentipedeCore/Game.swift"}


class TestHalfFilledTemplateSlot:
    """Five archived plans carry one: spec_25d04998, spec_4f01a833 (two) and
    spec_e257f925 (two)."""

    def test_an_embedded_slot_is_a_placeholder_not_a_new_file(self):
        path = "ElectricSheepTests/<new test file>.swift"
        report = resolve_plan_paths(_plan([path]), _nothing_exists, PROTECTED)
        assert report.placeholders == [path]
        assert report.new_paths == []
        assert report.corrections == {}

    def test_a_lone_bracket_is_refused_too(self):
        for path in ("Sources/Foo.swift<", ">Sources/Foo.swift", "Sources/<Foo.swift"):
            report = resolve_plan_paths(_plan([path]), _nothing_exists, PROTECTED)
            assert report.placeholders == [path], path

    def test_ordinary_paths_carry_no_marker(self):
        # The archive's real shapes: a space in a directory name, and a glob.
        for path in (SOURCE, "LLab Shared/Generator/USDGeometryWriter.h",
                     "Sources/CentipedeCore/*.swift"):
            assert not carries_template_marker(path), path
            report = resolve_plan_paths(_plan([path]), _nothing_exists, PROTECTED)
            assert report.placeholders == [], path


class TestDaemonWiring:
    def test_a_half_filled_slot_is_a_plan_problem_with_no_repo(self):
        plan = _plan(["Tests/<new test file>.swift"])
        _text, problems = planning._resolve_plan_phase_paths(
            None, type("S", (), {"id": "spec_t"})(), "md", yaml.safe_dump(plan))
        assert len(problems) == 1
        assert "<new test file>" in problems[0]

    def test_a_wrapped_path_is_unwrapped_with_no_repo(self):
        """spec_6219334c: a new project's plan, every path as `>CMakeLists.txt<`."""
        plan = _plan([">CMakeLists.txt<", "`src/a.cpp`", "tests/a.cpp"])
        text, problems = planning._resolve_plan_phase_paths(
            None, type("S", (), {"id": "spec_t"})(), "md", yaml.safe_dump(plan))
        assert problems == []
        phases = yaml.safe_load(text)["phases"]
        assert phases[0]["outputs"] == phases[1]["inputs"] == ["CMakeLists.txt", "src/a.cpp", "tests/a.cpp"]

    def test_a_plan_with_plain_paths_and_no_repo_is_left_as_it_is(self):
        text = "phases:\n- {name: implement, outputs: [src/a.cpp]}   # as written\n"
        assert planning._resolve_plan_phase_paths(
            None, type("S", (), {"id": "spec_t"})(), "md", text) == (text, [])
