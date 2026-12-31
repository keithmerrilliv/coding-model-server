"""A badly written Criterion Seams section is written again on its own (DEV-1118)."""
import json
from unittest import mock

import pytest

from coding_model_autonomous import (
    EventKind, GateType, TaskStatus, _http, design_testability as T, settings)
from coding_model_server.daemon import architect_stage, core, planning
from coding_model_autonomous.context import SpecContext
from test_testability_check_always_runs import spec_task  # noqa: F401

GOOD = "| setup: `let w = World()` | act: `w.step()` | assert: `w.count == 1`"
HEAD = """# Architecture: demo

## File Structure
- Sources/World.swift: the world

## Data Models
```swift
struct World { var count: Int; mutating func step() }
```

## Acceptance Criteria Checklist
- [ ] C1: first
- [ ] C2: second

"""
ONE_MISSING = HEAD + f"## Criterion Seams\n- C1 {GOOD}\n"
SECTION = f"## Criterion Seams\n- C1 {GOOD}\n- C2 {GOOD}\n"


def reply(design):
    return f"<<<DESIGN>>>\n{design}\n<<<END>>>\n\n<<<COMPLEXITY>>>\nTier: low\nRecommended agent: implementer\nJustification: small\n<<<END_COMPLEXITY>>>\n"


def drive(db, spec_task, *answers):  # noqa: F811
    spec, task, spec_dir = spec_task
    calls = []

    def call(role, messages, **kw):
        calls.append(messages)
        answer = answers[len(calls) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    with mock.patch.object(_http, "call_agent", side_effect=call), \
         mock.patch.object(settings, "DESIGN_REVIEW_ENABLED", False), \
         mock.patch.object(planning, "_spec_context", return_value=SpecContext.empty("spec")), \
         mock.patch.object(core, "_approved_gate_conditions", return_value=None):
        architect_stage._run_architect(db, spec, task, spec_dir)
    gates = db.list_gates_for_spec(spec.id)
    events = [json.loads(e.payload_json or "{}") for e in
              db.list_events_by_kind(spec_id=spec.id, kind=EventKind.AGENT_RAN)]
    return calls, gates, db.get_task(task.id), (spec_dir / "design.md").read_text(), events


def test_only_the_section_is_asked_for_and_nothing_is_charged(db, spec_task):  # noqa: F811
    calls, gates, task, design, events = drive(db, spec_task, reply(ONE_MISSING), SECTION)

    assert len(calls) == 2
    assert "C2 has no seam" in calls[1][-1]["content"]
    assert calls[1][-2]["role"] == "assistant", "asked in the same conversation"
    assert design == HEAD + SECTION
    assert [g.gate_type for g in gates] == [GateType.DESIGN_APPROVAL]
    assert "unresolved finding" not in gates[0].prompt_md
    assert HEAD + SECTION in gates[0].prompt_md
    assert task.retry_count == 0
    [turn] = [e for e in events if e.get("role") == "seams_section"]
    assert (turn["findings_before"], turn["findings_after"], turn["kept"]) == (1, 0, True)


@pytest.mark.parametrize("answer", ["Looks fine to me.", RuntimeError("server gone")])
def test_no_better_answer_leaves_the_finding_on_the_gate(db, spec_task, answer):  # noqa: F811
    calls, gates, task, design, _ = drive(db, spec_task, reply(ONE_MISSING), answer)

    assert len(calls) == 2, "asked once and not again"
    assert design.strip() == ONE_MISSING.strip()
    assert "C2 has no seam" in gates[0].prompt_md
    assert task.retry_count == 0


def test_an_api_that_cannot_reach_a_criterion_needs_a_new_design(db, spec_task):  # noqa: F811
    answer = SECTION + "\nAPI GAP: C2: nothing returns the count\n"
    calls, gates, task, _, _ = drive(db, spec_task, reply(ONE_MISSING), answer)

    assert not gates
    assert task.status is TaskStatus.PENDING and task.retry_count == 1
    feedback = (spec_task[2] / "design_review_feedback.md").read_text()
    assert "nothing returns the count" in feedback


def test_a_finding_about_the_design_goes_the_old_way(db, spec_task):  # noqa: F811
    design = ONE_MISSING.replace(
        "struct World { ", "struct World: Equatable {\n    var pairs: [(Int, Int)]\n    ")
    calls, gates, task, _, _ = drive(db, spec_task, reply(design))

    assert len(calls) == 1 and not gates
    assert task.status is TaskStatus.PENDING and task.retry_count == 1


@pytest.mark.parametrize("answer", [
    SECTION, "```markdown\n" + SECTION + "```\n", SECTION + "<<<END>>>\n",
    "<<<DESIGN>>>\n" + HEAD + SECTION + "<<<END>>>\n"])
def test_the_section_is_found_however_it_is_wrapped(answer):
    assert T.seams_section(answer) == SECTION


def test_only_the_section_changes():
    after = "\n## Notes\nkeep this\n"
    assert T.with_seams_section(ONE_MISSING + after, SECTION) == HEAD + SECTION + after
    assert T.with_seams_section(HEAD, SECTION) == HEAD.rstrip() + "\n\n" + SECTION


@pytest.mark.parametrize("criteria, seams, missing", [
    (["C1a", "C1b", "C1c"], ["C1a", "C1b"], ["C1c"]),
    (["C1a", "C1b"], ["C1"], []),
    (["M1", "M2"], ["C1 (M1)", "C2 (M2)"], []),
    (["C1", "C2"], ["C1", "C1", "C1"], ["C2"]),
    (["C1", "C2"], ["first", "second"], None),
])
def test_labels_say_which_criterion_has_no_seam(criteria, seams, missing):
    made = [T.Seam(criterion=s, setup="`a()`", act="`b()`", assert_="`c()`") for s in seams]
    assert T._criteria_without_a_seam([f"{c}: text" for c in criteria], made) == missing


@pytest.mark.parametrize("path, says", [("src/pkg/a.py", "`src/` directory"), ("pkg/a.py", "repository root")])
def test_the_import_advice_fits_the_repository(path, says):
    md = (f"# D\n\n## File Structure\n- {path}: code\n\n## Acceptance Criteria Checklist\n- [ ] C1: x\n\n"
          "## Criterion Seams\n- C1 | setup: (none) | act: `work(1)` | assert: `work(1) == 2`\n")
    [f] = [f for f in T.check_design_testability(md) if f.kind == T.KIND_SEAM_NO_IMPORT]
    assert says in f.detail


def test_seams_without_list_markers_are_read():
    md = HEAD + f"## Criterion Seams\n\nC1 {GOOD}\n\n**C2:** {GOOD[2:]}\nC3: suite-level\n"
    assert [T._criterion_label(x.criterion) for x in T.parse_seams(md)][:2] == ["C1", "C2"]
    assert not any(x.missing() for x in T.parse_seams(md)[:2])
    assert len(T.parse_seams(md)) == 3
    assert T.parse_seams(HEAD + SECTION) == T.parse_seams(HEAD + SECTION.replace("- ", ""))
