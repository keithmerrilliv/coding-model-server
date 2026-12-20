"""DEV-1121: a plan with no top-level phases is refused before the plan gate opens.

On spec_b059bd43 (2026-12-20) the planner indented `phases:` under
`constraints:`. Every plan check passed, a plan_approval gate opened and was
approved, and `_bootstrap_tasks` aborted at once with "plan YAML has no phases".
The plan below is that plan, verbatim.
"""
from unittest import mock

import yaml

from coding_model_autonomous.models import GateType, SpecStatus
from coding_model_server.daemon import plan_phases as pp
from coding_model_server.daemon import planning

# var/tasks_db/specs/spec_b059bd43/plan.yaml, verbatim.
SPEC_B059BD43_PLAN = """\
title: "Colour correction for dive footage, measured per frame and capped by depth"
goal: |
  Transcribe the provided source and test files into the video-pipeline repository.
  The module measures each sampled frame's colour balance (grey-world idea), computes
  red gains towards blue capped by dive depth, smooths them over time, applies them to
  frames, and writes an ffmpeg sendcmd script for the colorlevels filter. Only numpy
  and stdlib imports allowed; no changes to pyproject.toml.
language: python
target_runtime: "Python 3.12+"
output_location:
  repo: "video-pipeline"
  directory: null
acceptance_criteria:
  - "measure averages only usable pixels (DARK..CLIPPED inclusive), reports their share, refuses non H×W×3 numeric arrays with ValueError"
  - "gains raises red only towards blue, never below 1, at most red_cap(depth); lit/dim/unmeasured frames return NEUTRAL (1,1,1)"
  - "smooth gives a centred moving average of per-frame gains shrinking at ends; clip_gains chains gains then smooth"
  - "apply scales a frame by gains, rounds and clips to uint8; sendcmd_script writes one colorlevels line per sample with rimax/gimax/bimax = 1/gain"
  - "bad input to measure, smooth, apply, sendcmd_script raises ValueError"
  - "all 42 tests in tests/test_dive_color.py pass under pytest --import-mode=importlib"
test_strategy:
  framework: pytest
  required: true
  notes: ""
  repo: video-pipeline
  base_ref: main
  protected_paths:
    - pyproject.toml
    - video_pipeline/library.py
    - video_pipeline/catalog.py
    - video_pipeline/dive_depth.py
    - video_pipeline/photo_meta.py
    - video_pipeline/photo_groups.py
    - tests/test_library.py
    - tests/test_dive_depth.py
constraints:
  dependencies_allowed: false
  phases:
    - name: design
      role: architect
      inputs: ["spec.md"]
      outputs: ["design.md"]
      success: "Architecture document noting the two files are transcribed verbatim from spec"
    - name: implement
      role: implementer
      inputs: ["spec.md", "design.md"]
      outputs: [">>video_pipeline/dive_color.py<<", ">>tests/test_dive_color.py<<"]
      success: "Both files written exactly as provided; ruff check clean on them"
      execution_target: server
    - name: test
      role: reviewer
      inputs: [">>video_pipeline/dive_color.py<<", ">>tests/test_dive_color.py<<"]
      outputs: ["test_report.md"]
      success: "All 42 pytest tests pass; acceptance criteria verified"
risks:
  - "Namespace package import: no __init__.py or conftest.py should be added; workspace must allow importing video_pipeline.dive_color directly"
  - "Float comparisons use pytest.approx and np.allclose; sendcmd text is exact to four decimals"
  - "Constants RED_PER_M, RED_MAX, LIT_RATIO pinned by test_defaults so any change is deliberate"
"""

GOOD = """\
title: demo
test_strategy:
  framework: pytest
  required: true
phases:
  - name: implement
    role: implementer
"""

SPEC_MD = "# demo\n\n## test_strategy\n\n    framework: pytest\n    required: true\n"


def _accept(db, yaml_text, spec_md=SPEC_MD):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    spec_dir = db.spec_dir(spec.id)
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "spec.md").write_text(spec_md)
    planning._accept_plan(db, db.get_spec(spec.id), spec_dir, mock.Mock(yaml_text=yaml_text))
    return db.get_spec(spec.id)


def _plan_gates(db, spec_id):
    return [g for g in db.list_gates_for_spec(spec_id)
            if g.gate_type is GateType.PLAN_APPROVAL]


# ── the check ────────────────────────────────────────────────────────────────

class TestPhasesProblems:
    def test_the_real_plan_has_no_top_level_phases(self):
        plan = yaml.safe_load(SPEC_B059BD43_PLAN)
        assert "phases" not in plan
        assert len(plan["constraints"]["phases"]) == 3

    def test_the_real_plan_is_refused_and_the_nesting_is_named(self):
        problems = pp.phases_problems(SPEC_B059BD43_PLAN)
        assert len(problems) == 1
        assert "no top-level `phases` key" in problems[0]
        assert "`constraints.phases`" in problems[0]
        assert "Move it to the top level" in problems[0]

    def test_a_plan_with_top_level_phases_passes(self):
        assert pp.phases_problems(GOOD) == []

    def test_moving_the_real_plans_phases_to_the_top_level_passes(self):
        plan = yaml.safe_load(SPEC_B059BD43_PLAN)
        plan["phases"] = plan["constraints"].pop("phases")
        assert pp.phases_problems(yaml.safe_dump(plan, sort_keys=False)) == []

    def test_missing_phases_without_nesting(self):
        problems = pp.phases_problems("title: demo\n")
        assert problems == ["the plan has no top-level `phases` key"]

    def test_empty_phases(self):
        assert pp.phases_problems("phases: []\n") == [
            "the plan's top-level `phases` is empty"]
        assert pp.phases_problems("phases:\n") == [
            "the plan's top-level `phases` is empty"]

    def test_phases_that_are_not_a_list(self):
        assert pp.phases_problems("phases: implement\n") == [
            "the plan's top-level `phases` is a str, not a list of phases"]
        assert pp.phases_problems("phases:\n  implement: {role: implementer}\n") == [
            "the plan's top-level `phases` is a dict, not a list of phases"]

    def test_empty_top_level_phases_still_names_a_nested_copy(self):
        text = "phases: []\nconstraints:\n  phases:\n    - name: implement\n"
        problems = pp.phases_problems(text)
        assert problems[0].startswith("the plan's top-level `phases` is empty")
        assert "`constraints.phases`" in problems[0]

    def test_a_plan_that_is_not_a_mapping(self):
        assert pp.phases_problems("- a\n- b\n") == [
            "the plan is not a mapping (got list), so it has no top-level `phases`"]

    def test_malformed_yaml_is_left_to_the_other_checks(self):
        assert pp.phases_problems("phases: [: :") == []


class TestNestedPhasesKeys:
    def test_finds_every_nested_key_to_the_depth_limit(self):
        plan = {"a": {"phases": []}, "b": {"c": {"phases": []}},
                "d": {"e": {"f": {"phases": []}}},
                "g": {"h": {"i": {"j": {"phases": []}}}}}
        assert pp.nested_phases_keys(plan) == ["a.phases", "b.c.phases", "d.e.f.phases"]

    def test_lists_and_scalars_are_not_searched(self):
        plan = {"risks": [{"phases": []}], "title": "phases"}
        assert pp.nested_phases_keys(plan) == []

    def test_the_top_level_key_is_not_reported_as_nested(self):
        assert pp.nested_phases_keys({"phases": [{"name": "x"}]}) == []


# ── the transition ───────────────────────────────────────────────────────────

class TestPlanGate:
    def test_the_real_plan_never_reaches_a_plan_gate(self, db):
        spec = _accept(db, SPEC_B059BD43_PLAN)
        assert _plan_gates(db, spec.id) == []
        assert spec.status is SpecStatus.PENDING_PLAN
        clar = db.list_gates_for_spec(spec.id, GateType.CLARIFICATION)
        assert len(clar) == 1
        notes = clar[0].reviewer_notes
        assert notes.startswith("## Plan rejection feedback")
        assert "top-level `phases`" in notes
        assert "`constraints.phases`" in notes
        # The remedy is this check's, not DEV-426's "move it under test_strategy".
        assert "structured keys under `test_strategy`" not in notes

    def test_a_plan_with_phases_opens_the_gate(self, db):
        spec = _accept(db, GOOD)
        assert len(_plan_gates(db, spec.id)) == 1
        assert spec.status is SpecStatus.PLAN_REVIEW

    def test_the_planner_gets_its_rounds_then_the_spec_fails(self, db):
        spec = db.create_spec(title="demo", source_md_path="spec.md")
        spec_dir = db.spec_dir(spec.id)
        spec_dir.mkdir(parents=True, exist_ok=True)
        (spec_dir / "spec.md").write_text(SPEC_MD)
        result = mock.Mock(yaml_text=SPEC_B059BD43_PLAN)

        for _ in range(planning.PLAN_VALIDATION_MAX_ROUNDS):
            planning._accept_plan(db, db.get_spec(spec.id), spec_dir, result)
            assert db.get_spec(spec.id).status is SpecStatus.PENDING_PLAN

        planning._accept_plan(db, db.get_spec(spec.id), spec_dir, result)
        assert db.get_spec(spec.id).status is SpecStatus.FAILED
        assert _plan_gates(db, spec.id) == []

    def test_no_plan_yaml_is_written_for_a_refused_plan(self, db):
        spec = _accept(db, SPEC_B059BD43_PLAN)
        assert not (db.spec_dir(spec.id) / "plan.yaml").exists()
