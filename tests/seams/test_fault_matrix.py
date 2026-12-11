"""One test per fault the live runs have produced (DEV-634).

Each case injects exactly one fault at a seam and asserts what the daemon
does about it. Plain tests pin today's handling — the fixes DEV-538, 581,
620, 622, 624, 637 and 638 shipped.

The tier opened with three ``xfail(strict=True)`` marks standing for work the
DEV-628 epic still owed; all three were lifted with their fixes (two by
DEV-629, one by DEV-642) and none remain. That is the convention if you add
one: write the test against the INTENDED outcome, name its ticket in the
reason, and keep it strict so it fails the day the fix lands and the mark has
to come off with it.
"""
from __future__ import annotations

import pytest

import coding_model_server.orchestrator_daemon as d
from coding_model_server.daemon import code_generation
from coding_model_server.daemon import budgeting
from coding_model_autonomous import settings
from coding_model_autonomous import (
    EventKind, GateType, SpecStatus, TaskStatus,
)
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous import test_runner

from seam_fakes import (
    CollectionError, Down, Empty, Hang, Inconclusive, MissingChoices,
    PytestPass, Refuse, Reply, Truncated, UnclosedThink, Unreachable,
)
from seam_harness import (
    BAD_EDITS, DAEMON_PATH, DAEMON_STUB, DAEMON_STUB_IMPLEMENTED, DESIGN_MD,
    GOOD_EDITS, PLAN_YAML,
    SPEC_MD,
    TEST_FILE, TEST_PATH,
    approve_all, approve_design, architect_reply, design_review_reply, drive, file_blocks,
    events, implementer_edit_reply, implementer_reply,
    make_executing_spec, make_pending_plan_spec, planner_reply, rejected_gates,
    reviewer_reply, scripted, wait_at, workspace_files,
)
from coding_model_autonomous import context as _context


def _impl_ready(db, model, runner):
    spec = make_executing_spec(db)
    approve_design(db, spec)
    return spec


def _impl_task(db, spec_id):
    return db.list_tasks_for_spec_by_role(spec_id, "implementer")[0]


# ── the edit ladder ──────────────────────────────────────────────────────────

class TestUnappliableEdits:
    def test_rotates_without_a_human_gate(self, db, model, runner, edit_mode):
        """DEV-581/637: a SEARCH that does not match writes nothing, records
        the complete anchor, and hands the next attempt to the next agent."""
        spec = _impl_ready(db, model, runner)
        model.script("implementer",
                     Reply(implementer_edit_reply(BAD_EDITS, {TEST_PATH: TEST_FILE})),
                     Reply(implementer_edit_reply(GOOD_EDITS, {TEST_PATH: TEST_FILE})))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert out.task("implementer").retry_count == 1
        assert [c.model for c in model.calls_for("implementer")] == [
            "implementer", "deep_implementer"]
        rej = rejected_gates(db, spec.id)
        assert len(rej) == 1 and "DEV-581" in rej[0].prompt_md
        assert "not found" in rej[0].reviewer_notes.lower() \
            or "no match" in rej[0].reviewer_notes.lower()
        anomaly = events(db, spec.id, EventKind.AGENT_RAN, anomaly="unappliable_edits")
        assert len(anomaly) == 1
        full = anomaly[0]["errors_full"][0]
        assert full["path"] == DAEMON_PATH and full["search"] == BAD_EDITS[DAEMON_PATH][0][0]
        # Nothing was written by attempt 0; attempt 1's apply is what's on disk.
        assert 'role="implementer"' in workspace_files(db, spec.id)[DAEMON_PATH]
        hist = db.spec_dir(spec.id) / "retry_history" / "retry_0"
        assert "apply_errors: 1" in (hist / "implementer_response.md").read_text()
        # The retry prompt carries the diagnostic.
        assert "SEARCH" in model.calls_for("implementer")[1].messages[-1]["content"]
        # The whole-file follow-up was asked first and supplied nothing, which
        # is why the attempt was charged.
        fallback = events(db, spec.id, EventKind.AGENT_RAN, anomaly="edit_fallback")
        assert fallback[0]["asked"] == [DAEMON_PATH] and fallback[0]["supplied"] == []
        assert fallback[0]["reasons"] == {"not_found": 1}
        assert len(model.calls_for("per_file")) == 1

    def test_a_file_whose_edits_miss_is_asked_for_whole_and_the_attempt_goes_on(
            self, db, model, runner, edit_mode):
        """One file's anchors missing does not discard the attempt: that file
        is asked for whole in one follow-up call, and the union of it and what
        did resolve goes to the build check uncharged."""
        spec = _impl_ready(db, model, runner)
        model.script("implementer",
                     Reply(implementer_edit_reply(BAD_EDITS, {TEST_PATH: TEST_FILE})))
        model.script("per_file", Reply(file_blocks({DAEMON_PATH: DAEMON_STUB_IMPLEMENTED})))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert out.task("implementer").retry_count == 0
        assert rejected_gates(db, spec.id) == []
        assert len(model.calls_for("implementer")) == 1
        assert len(model.calls_for("per_file")) == 1
        fallback = events(db, spec.id, EventKind.AGENT_RAN, anomaly="edit_fallback")
        assert fallback[0]["supplied"] == [DAEMON_PATH]
        files = workspace_files(db, spec.id)
        assert files[DAEMON_PATH] == DAEMON_STUB_IMPLEMENTED
        assert files[TEST_PATH] == TEST_FILE
        assert len(runner.test_calls) == 1      # the build check ran on the union
        # The follow-up was shown the file as the repository has it, and was
        # asked for it whole, not as edit blocks.
        prompt = model.calls_for("per_file")[0].messages[-1]["content"]
        assert "ALREADY EXISTS" in prompt and "Reproduce every declaration" in prompt

    def test_exhaustion_hands_to_synthesis(self, db, model, runner, edit_mode,
                                           monkeypatch):
        """Six unappliable attempts walk the rotation, then synthesis merges
        them and the result goes to a release gate, never a silent FAIL.

        DEV-631 off for this case: identical failures from every agent are
        exactly what it now cuts short, and what this pins is the FULL walk
        and the escape hatch at the end of it. The cut-short path is the
        sibling case below.
        """
        monkeypatch.setattr(_outcome, "INVARIANT_AGENTS", 0)
        spec = _impl_ready(db, model, runner)
        model.always("implementer",
                     Reply(implementer_edit_reply(BAD_EDITS, {TEST_PATH: TEST_FILE})))
        model.script("synthesis", Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.RELEASE_APPROVAL), runner=runner)

        assert out.reason == "waiting"
        gate = out.waiting_on[0]
        assert gate.gate_type == GateType.RELEASE_APPROVAL
        assert "Synthesized after 5 failed retries" in gate.prompt_md
        assert [c.model for c in model.calls_for("implementer")] == [
            "implementer", "deep_implementer", "ornith",
            "fast_implementer", "implementer", "deep_implementer"]
        assert [c.model for c in model.calls_for("synthesis")] == ["synthesizer"]
        assert out.task("implementer").status == TaskStatus.DONE
        assert len(rejected_gates(db, spec.id)) == 5

    def test_an_invariant_failure_reaches_synthesis_without_spending_the_rotation(
            self, db, model, runner, edit_mode):
        """DEV-631. The same failure from two different agents establishes that
        the rotation's one lever does not reach it. The remaining four
        generations would re-prove that at full price, so the escape hatch is
        handed the work immediately instead.

        Deliberately synthesis and NOT a park: DEV-433's merge is the
        pipeline's own answer to "the rotation could not do it", it needs no
        human, and DEV-649 already refuses it when it provably cannot emit its
        answer. The spec still reaches a release gate."""
        spec = _impl_ready(db, model, runner)
        model.always("implementer",
                     Reply(implementer_edit_reply(BAD_EDITS, {TEST_PATH: TEST_FILE})))
        model.script("synthesis", Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.RELEASE_APPROVAL), runner=runner)

        assert out.reason == "waiting"
        assert out.waiting_on[0].gate_type == GateType.RELEASE_APPROVAL
        # two agents, not six — the rotation stopped as soon as the second
        # model produced the same coarse_key as the first.
        assert [c.model for c in model.calls_for("implementer")] == [
            "implementer", "deep_implementer"]
        assert [c.model for c in model.calls_for("synthesis")] == ["synthesizer"]
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED,
                    disposition="synthesize")
        assert "invariant across 2 agents" in ev[0]["disposition_detail"]
        assert ev[0]["coarse_key"].startswith("unappliable_edits|")


class TestRotation:
    def test_anchor_is_stable_with_complexity_json(self, db, model, runner, monkeypatch):
        spec = _impl_ready(db, model, runner)
        model.always("implementer", Reply("not a file block"))
        model.script("synthesis", Reply(implementer_reply()))

        # DEV-631 off: an identical parse failure from every agent is the
        # invariant case it cuts short at two, and what is under test here is
        # the rotation's anchoring across the FULL walk. Note the interaction
        # for real runs — with the check on, a rotation only reaches its later
        # picks when the failures genuinely differ.
        monkeypatch.setattr(_outcome, "INVARIANT_AGENTS", 0)
        drive(db, spec.id, model, wait_at(GateType.RELEASE_APPROVAL), runner=runner)

        assert [c.model for c in model.calls_for("implementer")] == [
            "implementer", "deep_implementer", "ornith",
            "fast_implementer", "implementer", "deep_implementer"]

    def test_anchor_holds_without_complexity_json(self, db, model, runner, monkeypatch):
        """DEV-640: without complexity.json the pick used to anchor on
        task.agent, which the previous pick overwrote — the chain re-based
        every retry and retries 3 and 4 both landed on fast_implementer. The
        anchor is the role's configured default now, so the walk is the
        same clean one the complexity.json case always had."""
        spec = make_executing_spec(db)
        approve_design(db, spec, complexity=False)
        model.always("implementer", Reply("not a file block"))
        model.script("synthesis", Reply(implementer_reply()))

        monkeypatch.setattr(_outcome, "INVARIANT_AGENTS", 0)  # see the sibling
        drive(db, spec.id, model, wait_at(GateType.RELEASE_APPROVAL), runner=runner)

        assert [c.model for c in model.calls_for("implementer")] == [
            "implementer", "deep_implementer", "ornith",
            "fast_implementer", "implementer", "deep_implementer"]


# ── model-server faults ──────────────────────────────────────────────────────

class TestModelServerFaults:
    def test_parse_failure_rotates(self, db, model, runner):
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply("Here is the code:\n```python\nprint(1)\n```"),
                     Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting" and out.task("implementer").retry_count == 1
        rej = rejected_gates(db, spec.id)
        assert rej[0].prompt_md == "## Automated parse-failure retry"
        assert "unparseable" in rej[0].reviewer_notes
        ran = events(db, spec.id, EventKind.AGENT_RAN, role="implementer")
        assert ran[0]["result_kind"] == "ParseError"
        hist = db.spec_dir(spec.id) / "retry_history" / "retry_0"
        assert "- parse_error:" in (hist / "implementer_response.md").read_text()

    def test_413_rotates_without_charging(self, db, model, runner):
        """DEV-624 / DEV-629: a refused request judged nothing. A 413 means
        this agent's window cannot hold the prompt — the next dispatch goes
        to the next agent, and the budget is untouched."""
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Refuse(413), Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting" and out.status == SpecStatus.EXECUTING
        assert out.task("implementer").retry_count == 0
        assert rejected_gates(db, spec.id) == []
        assert [c.model for c in model.calls_for("implementer")] == [
            "implementer", "deep_implementer"]
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert [(e["cls"], e["outcome"], e["disposition"]) for e in ev] == [
            ("http_refusal", "no_verdict", "rotate")]
        assert ev[0]["status"] == 413 and ev[0]["retry"] == 0

    def test_502_requeues_the_same_agent(self, db, model, runner):
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Refuse(502), Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting" and out.task("implementer").retry_count == 0
        assert [c.model for c in model.calls_for("implementer")] == [
            "implementer", "implementer"]
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert [(e["cls"], e["disposition"]) for e in ev] == [("http_refusal", "requeue")]

    @pytest.mark.parametrize("fault", [Down(), Hang()])
    def test_transport_failure_parks_without_a_retry(self, db, model, runner, fault):
        spec = _impl_ready(db, model, runner)
        model.script("implementer", fault, Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting" and out.status == SpecStatus.EXECUTING
        assert out.task("implementer").retry_count == 0
        assert rejected_gates(db, spec.id) == []
        assert [c.model for c in model.calls_for("implementer")] == [
            "implementer", "implementer"]

    def test_planner_transport_failure_stays_pending(self, db, model, runner):
        spec = make_pending_plan_spec(db)
        model.script("planner", Down(), Reply(planner_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.PLAN_APPROVAL), runner=runner)

        assert out.status == SpecStatus.PLAN_REVIEW
        ran = events(db, spec.id, EventKind.PLANNER_RAN)
        assert "transient_error" in ran[0] and ran[0]["transient_error"].startswith("ConnectionError")

    def test_empty_architect_output_parks_behind_an_infrastructure_gate(self, db, model, runner):
        """DEV-616/617 shape under DEV-629: empty completions are no verdict.
        The architect is requeued without charge until the cap, then a human
        is asked whether the model is back; approving re-runs it."""
        spec = make_executing_spec(db)
        model.always("architect", Empty())

        out = drive(db, spec.id, model, wait_at(GateType.CLARIFICATION), runner=runner)

        assert out.reason == "waiting" and out.status == SpecStatus.EXECUTING
        arch = out.task("architect")
        assert arch.retry_count == 0 and arch.status == TaskStatus.BLOCKED_ON_REVIEW
        gate = out.waiting_on[0]
        assert gate.gate_type == GateType.CLARIFICATION and gate.task_id == arch.id
        assert "Infrastructure gate: empty_completion ×6" in gate.prompt_md
        # 6 architect runs × 3 parse attempts each, none charged.
        assert len(model.calls_for("architect")) == 18
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED, role="architect")
        assert [e["disposition"] for e in ev] == ["rotate"] * 5 + ["park"]
        assert all(e["outcome"] == "no_verdict" for e in ev)

        # The model is back: approving the gate re-runs the architect.
        model.scripts.clear(); model.defaults.clear()
        model.script("architect", Reply(architect_reply()))
        model.script("design_review", Reply(design_review_reply("PASS")))
        out2 = drive(db, spec.id, model, scripted(
            {GateType.CLARIFICATION: [("approved", "server restarted")]},
            default=wait_at(GateType.DESIGN_APPROVAL)), runner=runner)
        assert out2.reason == "waiting"
        assert out2.waiting_on[0].gate_type == GateType.DESIGN_APPROVAL
        assert out2.task("architect").retry_count == 0

    def test_unclosed_think_reads_as_parse_failure(self, db, model, runner):
        spec = make_executing_spec(db)
        model.script("architect", UnclosedThink(), Reply(architect_reply()))
        model.script("design_review", Reply(design_review_reply("PASS")))

        out = drive(db, spec.id, model, wait_at(GateType.DESIGN_APPROVAL), runner=runner)

        assert out.reason == "waiting"
        ran = events(db, spec.id, EventKind.AGENT_RAN, role="architect")
        assert [r["result_kind"] for r in ran] == ["ParseError", "ArchitectResult"]
        assert (db.spec_dir(spec.id) / "architect_failed_response_attempt1.txt").is_file()

    def test_truncated_implementer_is_recorded_and_still_gated(self, db, model, runner):
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Truncated(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        trunc = events(db, spec.id, EventKind.OUTPUT_TRUNCATED)
        assert len(trunc) == 1 and trunc[0]["role"] == "implementer"
        assert trunc[0]["agent"] == "implementer" and trunc[0]["max_tokens"] == 16000

    def test_truncated_reviewer_reruns_without_charging_anyone(self, db, model, runner):
        """DEV-629: a length-cut review judged nothing — it used to cost the
        implementer a retry as a soft FAIL after one re-run."""
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()))
        model.script("reviewer", Truncated("<<<REVIEW>>>\n## partial"),
                     Truncated("<<<REVIEW>>>\n## partial again"),
                     Reply(reviewer_reply("PASS")))

        out = drive(db, spec.id, model, approve_all, runner=runner)

        assert out.status == SpecStatus.DONE
        assert len(model.calls_for("reviewer")) == 3
        assert out.task("implementer").retry_count == 0
        assert out.task("reviewer").retry_count == 0
        assert rejected_gates(db, spec.id) == []
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED, role="reviewer")
        assert [(e["cls"], e["disposition"]) for e in ev] == [
            ("truncated", "rotate"), ("truncated", "rotate")]

    def test_reviewer_prose_is_a_verdict_rerun_then_soft_fail(self, db, model, runner):
        """Real reviewer output that does not parse: one reviewer re-run on
        the reviewer's own budget, then the implementer pays (unchanged)."""
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()), Reply(implementer_reply()))
        model.script("reviewer", Reply("Looks fine to me."), Reply("Still prose."),
                     Reply(reviewer_reply("PASS")))

        out = drive(db, spec.id, model, approve_all, runner=runner)

        assert out.status == SpecStatus.DONE
        assert out.task("implementer").retry_count == 1
        rej = rejected_gates(db, spec.id)
        assert "could not produce a parseable review" in rej[0].reviewer_notes
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert [(e["role"], e["cls"], e["disposition"]) for e in ev] == [
            ("reviewer", "parse_failure", "charge"),
            ("reviewer", "tests_failed", "charge")]

    def test_design_review_fail_forces_one_revision(self, db, model, runner):
        spec = make_executing_spec(db)
        model.always("architect", Reply(architect_reply()))
        model.script("design_review", Reply(design_review_reply("FAIL", "Missing seam for AC2.")))

        out = drive(db, spec.id, model, wait_at(GateType.DESIGN_APPROVAL), runner=runner)

        assert out.reason == "waiting"
        assert len(model.calls_for("architect")) == 2
        assert len(model.calls_for("design_review")) == 1
        assert "Missing seam for AC2." in model.calls_for("architect")[1].messages[-1]["content"]
        assert out.task("architect").retry_count == 1

    def test_missing_choices_is_no_verdict(self, db, model, runner):
        """DEV-629: a 200 whose body has no choices is a server fault of the
        same class as a 502 — requeued, never terminal."""
        spec = _impl_ready(db, model, runner)
        model.script("implementer", MissingChoices(), Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting" and out.status == SpecStatus.EXECUTING
        assert out.task("implementer").retry_count == 0
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert [(e["cls"], e["disposition"]) for e in ev] == [("server_malformed", "requeue")]

    def test_daemon_fault_is_no_verdict_and_caps(self, db, model, runner, monkeypatch):
        """An exception the daemon itself raises inside a runner is not a
        judgement on the code: requeue, then park behind a gate at the cap."""
        spec = _impl_ready(db, model, runner)
        def boom(*a, **k):
            raise KeyError("a daemon bug")
        monkeypatch.setattr(code_generation, "_generate_implementation", boom)

        out = drive(db, spec.id, model, wait_at(GateType.CLARIFICATION), runner=runner)

        assert out.reason == "waiting" and out.status == SpecStatus.EXECUTING
        assert out.task("implementer").retry_count == 0
        assert "Infrastructure gate: unknown_exception ×6" in out.waiting_on[0].prompt_md
        assert model.calls == []


# ── runner and sandbox faults ────────────────────────────────────────────────

class TestRunnerFaults:
    def test_dead_runner_at_existing_fetch_parks(self, db, model, runner):
        """DEV-620: no model call, no retry burned, resumes when it answers."""
        spec = _impl_ready(db, model, runner)
        runner.fetch_mode = lambda n: "down" if n <= 4 else "ok"
        model.script("implementer", Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert out.task("implementer").retry_count == 0
        # DEV-652: the park is a classified no-verdict now, not a private
        # TEST_RAN row. existing_fetch is uncapped (_CAPS), so every outage
        # requeues and none parks behind a gate.
        parks = events(db, spec.id, EventKind.FAILURE_CLASSIFIED,
                       cls="runner_outage", role="implementer")
        assert [p["disposition"] for p in parks] == ["requeue"] * 4
        assert all(p["phase"] == "existing_fetch" for p in parks)
        assert all(p["outcome"] == "no_verdict" for p in parks)
        assert len(model.calls_for("implementer")) == 1

    def test_dead_runner_at_design_fetch_parks_architect(self, db, model, runner):
        spec = make_executing_spec(db)
        runner.fetch_mode = lambda n: "down" if n <= 2 else "ok"
        model.script("architect", Reply(architect_reply()))
        model.script("design_review", Reply(design_review_reply("PASS")))

        out = drive(db, spec.id, model, wait_at(GateType.DESIGN_APPROVAL), runner=runner)

        assert out.reason == "waiting"
        # DEV-652: the ROLE on the Failure is what separates a design-time
        # fetch from an implement-time one — the phase is "existing_fetch"
        # for both, which is the key _CAPS actually holds.
        parks = events(db, spec.id, EventKind.FAILURE_CLASSIFIED,
                       cls="runner_outage", role="architect")
        assert [p["disposition"] for p in parks] == ["requeue"] * 2
        assert all(p["phase"] == "existing_fetch" for p in parks)
        assert out.task("architect").retry_count == 0

    def test_runner_raising_at_fetch_degrades_soft(self, db, model, runner):
        """A ConnectionError out of the fetch is swallowed: the implementer
        works blind with a warning (the pre-DEV-620 degradation is still the
        behaviour for an exception, as opposed to a problem list)."""
        spec = _impl_ready(db, model, runner)
        runner.fetch_mode = "raise"
        model.script("implementer", Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert events(db, spec.id, EventKind.FAILURE_CLASSIFIED,
                      cls="runner_outage") == []
        prompt = model.calls[0].messages[-1]["content"]
        assert "fixture stand-in for the daemon" not in prompt  # no existing file shown

    def test_unreachable_build_check_requeues_then_escalates(self, db, model, runner):
        """DEV-538/622: three requeues without burning a retry; the fourth
        parks behind a gate that says the build is unverified. Under DEV-652
        that gate is dispose's infrastructure gate, so the wait is there —
        approving it is what resumes the run, as for every other no-verdict
        class."""
        spec = _impl_ready(db, model, runner)
        model.always("implementer", Reply(implementer_reply()))
        runner.then(Unreachable(), Unreachable(), Unreachable(), Unreachable())

        out = drive(db, spec.id, model, wait_at(GateType.CLARIFICATION), runner=runner)

        assert out.reason == "waiting"
        assert out.task("implementer").retry_count == 0
        # DEV-652: _CAPS caps (runner_outage, build_check) at 3 — the same
        # bound the deleted _MAX_UNREACHABLE_REQUEUES held — so three
        # requeues and then a park.
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED,
                    cls="runner_outage", phase="build_check")
        assert [e["disposition"] for e in ev] == ["requeue"] * 3 + ["park"]
        assert [e["consecutive"] for e in ev] == [1, 2, 3, 4]
        assert len(model.calls_for("implementer")) == 4
        # and the escalation is an INFRASTRUCTURE gate, not a request to
        # review code nobody compiled. DEV-538 wanted "a gate that says the
        # runner is unreachable"; sharing dispose's park is how every other
        # no-verdict class already says it (DEV-616/617).
        gate = out.waiting_on[0]
        assert gate.gate_type == GateType.CLARIFICATION
        assert "Infrastructure gate: runner_outage ×4" in gate.prompt_md

    def test_unreachable_build_check_recovers(self, db, model, runner):
        spec = _impl_ready(db, model, runner)
        model.always("implementer", Reply(implementer_reply()))
        runner.then(Unreachable(), Unreachable(), PytestPass())

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting" and out.task("implementer").retry_count == 0
        # DEV-652: the check's own TEST_RAN row is all that is left — the
        # requeue's parallel row is gone, replaced by a classified event.
        checks = events(db, spec.id, EventKind.TEST_RAN, phase="pre_gate_build_check")
        assert [c["passed"] for c in checks] == [False, False, True]
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED,
                    cls="runner_outage", phase="build_check")
        assert [e["disposition"] for e in ev] == ["requeue"] * 2
        assert (db.spec_dir(spec.id) / "tested_manifest.json").is_file()

    def test_an_echoed_file_modes_section_lands_no_junk_file(self, db, model, runner, edit_mode):
        """DEV-655: the implementer restates the File-modes instruction next
        to its real output. Before the fix the echo parsed as a write and a
        4-byte file holding `...` reached the workspace (runs 28, 29)."""
        from coding_model_autonomous.executor import _render_file_modes
        spec = _impl_ready(db, model, runner)
        echo = _render_file_modes([DAEMON_PATH], [TEST_PATH])
        model.script("implementer", Reply(implementer_reply() + "\n\n" + echo))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        files = workspace_files(db, spec.id)
        assert TEST_PATH in files and files[TEST_PATH].strip() != "..."
        assert not any(p.strip(".…") == "" or "{p}" in p for p in files)

    def test_a_suspected_reconstruction_is_named_at_the_gate(self, db, model, runner):
        """DEV-536 (folded into DEV-630): the runner's overwrite detector was
        produced and never consumed. It heads the build output now, so it is
        on the code-review gate a human reads and on the TEST_RAN row."""
        from seam_fakes import TestOutcome
        marker = test_runner.RECONSTRUCTION_MARKER
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()))
        runner.then(TestOutcome(False, (
            f"{marker} 1 existing file(s) were REPLACED by a much smaller "
            "version. A file the implementer never read, re-emitted from "
            "imagination (DEV-492): an edit does not shrink a file like this.\n"
            f"  - {DAEMON_PATH}: 163 -> 45 lines\n\n"
            "collected 2 items\n\n2 failed in 0.20s\n"), "reconstruction"))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert marker in out.waiting_on[0].prompt_md
        assert "163 -> 45 lines" in out.waiting_on[0].prompt_md
        checks = events(db, spec.id, EventKind.TEST_RAN, phase="pre_gate_build_check")
        assert checks and checks[-1]["suspected_reconstruction"] is True

    def test_inconclusive_output_is_not_a_pass(self, db, model, runner):
        """Exit 0 with no summary line: the structural guard refuses PASS and
        the gate says so instead of claiming a green build."""
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()))
        runner.then(Inconclusive())

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        check = events(db, spec.id, EventKind.TEST_RAN, phase="pre_gate_build_check")[0]
        assert check["passed"] is False and check["build_failed"] is False
        assert not (db.spec_dir(spec.id) / "tested_manifest.json").exists()
        assert "passed" not in out.waiting_on[0].prompt_md.split("\n")[3].lower()

    def test_missing_repo_package_is_sandbox_provisioning(self, db, model, runner):
        """DEV-626 shape under DEV-629: the sandbox cannot import the target
        repo's own package. Nothing about the code was judged — requeue, no
        charge, no rotation."""
        spec = _impl_ready(db, model, runner)
        model.always("implementer", Reply(implementer_reply()))
        runner.then(CollectionError("coding_model_server"), PytestPass())

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert out.task("implementer").retry_count == 0
        assert rejected_gates(db, spec.id) == []
        assert [c.model for c in model.calls_for("implementer")] == [
            "implementer", "implementer"]
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert [(e["cls"], e["disposition"]) for e in ev] == [
            ("sandbox_provisioning", "requeue")]
        assert ev[0]["module"] == "coding_model_server"

    def test_wrong_import_root_is_still_a_build_failure(self, db, model, runner):
        """Run 24's mistake (DEV-644) is the implementer's, not the sandbox's:
        a verdict, charged and rotated."""
        spec = _impl_ready(db, model, runner)
        model.always("implementer", Reply(implementer_reply()))
        runner.then(CollectionError("src.coding_model_autonomous.executor"), PytestPass())

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert out.task("implementer").retry_count == 1
        rej = rejected_gates(db, spec.id)
        assert "DEV-429" in rej[0].prompt_md and "ModuleNotFoundError" in rej[0].reviewer_notes
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert [(e["cls"], e["outcome"], e["disposition"]) for e in ev] == [
            ("build_failure", "verdict", "charge")]
        assert (db.spec_dir(spec.id) / "retry_history" / "retry_0" / "build_failure.txt").is_file()


# ── planner-side and spec-shape faults ───────────────────────────────────────

SWIFT_SPEC = """# Centipede: field forcing

## Summary
Add a forcing strategy.

## test_strategy

```yaml
framework: swift_test
required: true
```
"""

SWIFT_PLAN_NO_REPO = """\
title: Centipede forcing
test_strategy:
  framework: swift_test
  required: true
phases:
  - name: design
    role: architect
  - name: implement
    role: implementer
  - name: test
    role: reviewer
"""


class TestPlannerFaults:
    def test_missing_repo_key_is_bounced_then_accepted(self, db, model, runner):
        """DEV-426: the framework's required keys are checked before review."""
        spec = make_pending_plan_spec(db, spec_md=SWIFT_SPEC)
        fixed = SWIFT_PLAN_NO_REPO.replace("  framework: swift_test",
                                           "  repo: centipede\n  framework: swift_test")
        model.script("planner", Reply(planner_reply(SWIFT_PLAN_NO_REPO)),
                     Reply(planner_reply(fixed)))

        out = drive(db, spec.id, model, wait_at(GateType.PLAN_APPROVAL), runner=runner)

        assert out.reason == "waiting" and out.status == SpecStatus.PLAN_REVIEW
        clar = out.gates_of(GateType.CLARIFICATION)
        assert len(clar) == 1 and clar[0].prompt_md.startswith("## Plan validation failure")
        assert "`repo` is required" in clar[0].reviewer_notes
        assert "`repo` is required" in model.calls[1].messages[-1]["content"]

    def test_missing_repo_key_fails_after_two_rounds(self, db, model, runner):
        spec = make_pending_plan_spec(db, spec_md=SWIFT_SPEC)
        model.always("planner", Reply(planner_reply(SWIFT_PLAN_NO_REPO)))

        out = drive(db, spec.id, model, approve_all, runner=runner)

        assert out.status == SpecStatus.FAILED
        assert len(model.calls_for("planner")) == 3
        assert len(out.gates_of(GateType.CLARIFICATION)) == 2

    def test_planner_parse_failure_rerolls_then_fails(self, db, model, runner):
        spec = make_pending_plan_spec(db)
        model.always("planner", Reply("I think the plan should have three phases."))

        out = drive(db, spec.id, model, approve_all, runner=runner)

        assert out.status == SpecStatus.FAILED
        assert len(model.calls_for("planner")) == 2
        ran = events(db, spec.id, EventKind.PLANNER_RAN)
        assert any("error" in r for r in ran)


NO_TABLE_SPEC = SPEC_MD.split("| Path | Action |")[0] + "\n(no change-surface table)\n"
NO_OUTPUTS_PLAN = PLAN_YAML.replace("    outputs:\n", "    outputs_omitted:\n")


class TestSpecShapeFaults:
    def test_zero_candidates_skip_the_fetch_and_disarm_edit_mode(self, db, model, runner, edit_mode):
        """No table rows and no plan outputs: nothing to fetch, so the
        implementer is prompted for whole files and its whole-file rewrite of
        an existing path is written as-is (DEV-492's hazard, still open when
        the spec names nothing)."""
        spec = make_executing_spec(db, spec_md=NO_TABLE_SPEC, plan_yaml=NO_OUTPUTS_PLAN)
        approve_design(db, spec)
        model.script("implementer", Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        fetched = [paths for repo, paths, _ in runner.fetch_calls if DAEMON_PATH in paths]
        assert fetched == []
        prompt = model.calls[0].messages[-1]["content"]
        assert "## File modes" not in prompt
        # The parser strips the trailing newline; the ledger restores it
        # (DEV-641, written by run 24).
        from seam_harness import DAEMON_STUB_IMPLEMENTED
        assert workspace_files(db, spec.id)[DAEMON_PATH] == DAEMON_STUB_IMPLEMENTED

    def test_reviewer_same_path_write_is_renamed(self, db, model, runner):
        """DEV-602 / DEV-642: the reviewer's file at the implementer's path
        lands at a sibling path; the certified artifact and its manifest
        hash are untouched, both suites run, and the gate says so."""
        import hashlib
        import json
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()))
        model.script("reviewer", Reply(reviewer_reply(
            "PASS", tests={TEST_PATH: TEST_FILE + "\n# reviewer rewrote this\n"})))

        out = drive(db, spec.id, model, wait_at(GateType.RELEASE_APPROVAL), runner=runner)

        assert out.reason == "waiting"
        files = workspace_files(db, spec.id)
        assert files[TEST_PATH] == TEST_FILE
        renamed = "tests/test_reviewer_existing_fetch_role_log.py"
        assert "reviewer rewrote this" in files[renamed]
        manifest = json.loads(files["tested_manifest.json"])
        assert manifest[TEST_PATH] == hashlib.sha256(files[TEST_PATH].encode()).hexdigest()
        gate = out.waiting_on[0]
        assert "REVIEWER WRITES REDIRECTED" in gate.prompt_md and renamed in gate.prompt_md
        anomaly = events(db, spec.id, EventKind.AGENT_RAN, anomaly="artifact_ledger")
        assert anomaly[0]["renamed"] == [{"path": TEST_PATH, "written_as": renamed,
                                          "prior_role": "implementer"}]
        rows = {a.path: a.role for a in db.list_artifacts(spec.id)}
        assert rows[TEST_PATH] == "implementer" and rows[renamed] == "reviewer"

    def test_reviewer_same_path_write_is_refused_under_refuse_policy(
            self, db, model, runner, monkeypatch):
        from coding_model_autonomous import workspace
        monkeypatch.setattr(workspace, "COLLISION_POLICY", workspace.CollisionPolicy.REFUSE)
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()))
        model.script("reviewer", Reply(reviewer_reply(
            "PASS", tests={TEST_PATH: TEST_FILE + "\n# reviewer rewrote this\n"})))

        out = drive(db, spec.id, model, wait_at(GateType.RELEASE_APPROVAL), runner=runner)

        assert out.reason == "waiting"
        files = workspace_files(db, spec.id)
        assert files[TEST_PATH] == TEST_FILE
        assert not any("reviewer rewrote this" in c for c in files.values())
        assert "REFUSED (collision policy: refuse)" in out.waiting_on[0].prompt_md


BIG_DAEMON = "".join(f"def helper_{i}(x):\n    return x + {i}\n\n\n" for i in range(50))
STUB_DAEMON = "def _record_tested_manifest(spec_dir, files, payload):\n    return None\n"


class TestSynthesisLedger:
    def test_synthesis_stub_over_repo_file_is_refused(self, db, model, runner, edit_mode):
        """DEV-636: run 21 v4's 61-line daemon in place of 6,130 lines, after
        five unappliable attempts. The baseline the implementer fetch recorded
        outlives every wiped attempt, so the synthesis write is refused and the
        release gate names it. (A parse-failure exhaustion has no synthesis
        escape hatch today — that inconsistency is DEV-629's.)"""
        runner.repo_files[DAEMON_PATH] = BIG_DAEMON
        spec = _impl_ready(db, model, runner)
        model.always("implementer",
                     Reply(implementer_edit_reply(BAD_EDITS, {TEST_PATH: TEST_FILE})))
        model.script("synthesis", Reply(file_blocks({DAEMON_PATH: STUB_DAEMON,
                                                     TEST_PATH: TEST_FILE})))

        out = drive(db, spec.id, model, wait_at(GateType.RELEASE_APPROVAL), runner=runner)

        assert out.reason == "waiting"
        files = workspace_files(db, spec.id)
        assert DAEMON_PATH not in files and TEST_PATH in files
        gate = out.waiting_on[0]
        assert "SYNTHESIS WRITES REFUSED" in gate.prompt_md
        assert "refused_shrink" in gate.prompt_md and "against 200 / 50" in gate.prompt_md
        anomaly = events(db, spec.id, EventKind.AGENT_RAN, anomaly="artifact_ledger")
        assert anomaly[-1]["role"] == "synthesizer"
        assert anomaly[-1]["refused"][0]["action"] == "refused_shrink"

    def test_a_dead_server_during_the_repair_is_not_a_test_failure(
            self, db, model, runner):
        """DEV-651: the repair round is the LAST model call of the run, and
        its ``except`` returned ``False, test_output`` — the signature of
        "the tests failed" — so a dead server was charged to the implementer
        as a verdict and ended the spec. The merge call 140 lines up has
        asked the DEV-629 question since it landed; the repair was never
        brought along. A no-verdict requeues and the escape hatch tries
        again."""
        from seam_fakes import PytestFail
        spec = _impl_ready(db, model, runner)
        model.always("implementer", Reply("not a file block"))
        model.script("synthesis", Reply(implementer_reply()), Down(),
                     Reply(implementer_reply()))
        # The merge's own run fails at a REPAIRABLE rate — 9 of 10 pass, over
        # the near-miss threshold — so it enters the repair round, where the
        # dead server is waiting. The second merge's run is clean.
        runner.then(PytestFail(1, 9))
        runner.default_test = PytestPass(10)

        out = drive(db, spec.id, model, wait_at(GateType.RELEASE_APPROVAL),
                    runner=runner)

        # The spec survived the outage and reached its release gate.
        assert out.reason == "waiting" and out.status is not SpecStatus.FAILED
        assert out.waiting_on[0].gate_type == GateType.RELEASE_APPROVAL
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED,
                    role="synthesis_repair")
        assert [(e["cls"], e["outcome"], e["disposition"]) for e in ev] == [
            ("transport", "no_verdict", "requeue")]
        # and the outage was never filed as a verdict on the code: the old
        # `return False, test_output` reached the caller as "the synthesized
        # merge does not pass its tests" and ended the spec there.
        assert events(db, spec.id, EventKind.FAILURE_CLASSIFIED,
                      cls="synthesis_failed") == []

    def test_synthesis_corpus_is_only_the_attempts(self, db, model, runner):
        """DEV-639: a sandbox overlay and a pytest cache left in the workspace
        are snapshotted with the attempt but never reach the merge prompt."""
        from seam_fakes import PytestFail, PytestPass
        spec = _impl_ready(db, model, runner)
        spec_dir = db.spec_dir(spec.id)
        overlay_marker = "OVERLAY_MARKER_SHOULD_NOT_BE_IN_PROMPT"

        def plant_then_reply(messages):
            (spec_dir / ".repo_overlay" / "src").mkdir(parents=True, exist_ok=True)
            (spec_dir / ".repo_overlay" / "src" / "x.py").write_text(f"{overlay_marker} = 1\n")
            (spec_dir / ".pytest_cache" / "v").mkdir(parents=True, exist_ok=True)
            (spec_dir / ".pytest_cache" / "v" / "cache").write_text("{}")
            return Reply(implementer_reply())

        model.always("implementer", plant_then_reply)
        model.always("reviewer", Reply(reviewer_reply("FAIL", review="still red")))
        model.script("synthesis", Reply(implementer_reply()))
        runner.default_test = PytestFail()
        # 6 attempts × (build check + reviewer + DEV-563 base run) fail; then
        # synthesis' own run passes.
        runner.tests.extend([PytestFail()] * 18 + [PytestPass()])

        out = drive(db, spec.id, model, approve_all, runner=runner, max_ticks=120)

        synth = model.calls_for("synthesis")
        assert len(synth) == 1, out.reason
        prompt = synth[0].messages[-1]["content"]
        assert overlay_marker not in prompt and ".pytest_cache" not in prompt
        assert "fixture stand-in for the daemon" in prompt  # the attempts' real file
        snaps = sorted((spec_dir / "retry_history").glob("retry_*"))
        assert snaps and (snaps[0] / ".repo_overlay" / "src" / "x.py").is_file()


# ── daemon lifecycle ─────────────────────────────────────────────────────────

class TestCrashRecovery:
    def test_running_task_is_reset_and_capped(self, db, model, runner):
        """DEV-193/558: a task left RUNNING by a crash is reset up to
        MAX_RETRIES times on recovery's own count, then the spec fails."""
        spec = _impl_ready(db, model, runner)
        impl = db.list_tasks_for_spec_by_role(spec.id, "implementer")[0]
        for n in range(1, 7):
            db.update_task_status(impl.id, TaskStatus.RUNNING)
            d.tick(db)
            fresh = db.get_task(impl.id)
            if n <= 5:
                assert fresh.status == TaskStatus.PENDING, n
                assert fresh.retry_count == n
            else:
                assert fresh.status == TaskStatus.FAILED
        assert db.get_spec(spec.id).status == SpecStatus.FAILED
        recov = events(db, spec.id, EventKind.AGENT_RAN, role="crash_recovery")
        assert [r["recovery"] for r in recov] == [1, 2, 3, 4, 5]
        assert model.calls == []


# ── the context stage (DEV-632) ──────────────────────────────────────────────

class TestContextStage:
    def test_one_fetch_serves_the_whole_run(self, db, model, runner):
        """Plan probe, architect, implementer and the post-implement
        normalization all select from ONE runner round-trip (there were at
        least seven per run before the stage), and the run records what the
        fetch held and omitted."""
        spec = make_pending_plan_spec(db)
        model.script("planner", Reply(planner_reply()))
        model.script("architect", Reply(architect_reply()))
        model.script("design_review", Reply(design_review_reply("PASS")))
        model.script("implementer", Reply(implementer_reply()))
        model.script("reviewer", Reply(reviewer_reply("PASS")))

        out = drive(db, spec.id, model, approve_all, runner=runner)

        assert out.status == SpecStatus.DONE
        assert len(runner.fetch_calls) == 1
        _, paths, _ = runner.fetch_calls[0]
        assert DAEMON_PATH in paths and TEST_PATH in paths
        assert "src/coding_model_autonomous/" in paths  # the protected set rides along
        # Both model roles saw the file the plan modifies.
        for role in ("architect", "implementer"):
            prompt = model.calls_for(role)[0].messages[-1]["content"]
            assert "fixture stand-in for the daemon" in prompt
        assert "context.json" in workspace_files(db, spec.id)
        recorded = events(db, spec.id, EventKind.CONTEXT_ASSEMBLED)
        assert len(recorded) == 1  # DEV-669: its own kind, one row per fetch
        assert not events(db, spec.id, EventKind.AGENT_RAN, role="context")
        # DEV-601 resolves the plan's phase paths before the DEV-492 probe
        # runs, and seeds the prefixed corrections into the same candidate set,
        # so IT is now the first toucher and the probe reuses its fetch. The
        # invariant this test exists for is the two asserts above — one fetch,
        # one record — and both still hold; only the label moved.
        assert recorded[0]["trigger"] == "plan paths"
        assert recorded[0]["unknown"] == []
        assert recorded[0]["editable"] == [DAEMON_PATH]
        assert any(o.startswith(f"{TEST_PATH} (editable)") for o in recorded[0]["omitted"])

    def test_the_context_survives_the_retry_wipe(self, db, model, runner):
        """A rotated attempt selects from the same fetch: context.json is
        preserved through the retry cleanup like the ledger."""
        from seam_harness import scripted
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()), Reply(implementer_reply()))
        model.script("reviewer", Reply(reviewer_reply("PASS")))

        out = drive(db, spec.id, model,
                    scripted({GateType.CODE_REVIEW: [("rejected", "again")]}),
                    runner=runner)

        assert out.status == SpecStatus.DONE
        assert out.task("implementer").retry_count == 1
        assert len(runner.fetch_calls) == 1
        for call in model.calls_for("implementer"):
            assert "fixture stand-in for the daemon" in call.messages[-1]["content"]

    def test_refresh_outage_keeps_the_last_good_fetch(self, db, model, runner, monkeypatch, edit_mode):
        """DEV-544: the runner going away between the architect and the
        implementer no longer strips either section — the implementer works
        from the architect's fetch, is told so, and is not parked."""
        from coding_model_autonomous import context as c
        monkeypatch.setattr(c, "REFRESH_SECONDS", 0)  # re-verify at every role
        spec = make_executing_spec(db)
        runner.fetch_mode = lambda n: "ok" if n == 1 else "down"
        model.script("architect", Reply(architect_reply()))
        model.script("design_review", Reply(design_review_reply("PASS")))
        model.script("implementer", Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert len(runner.fetch_calls) >= 2
        assert events(db, spec.id, EventKind.FAILURE_CLASSIFIED,
                      cls="runner_outage") == []
        prompt = model.calls_for("implementer")[0].messages[-1]["content"]
        assert "fixture stand-in for the daemon" in prompt
        assert "## File modes" in prompt  # edit mode stayed armed


# ── the aggregate prompt budget (DEV-633) ────────────────────────────────────

class TestPromptBudget:
    """Run 20 raised AUTONOMOUS_EXISTING_FILES_MAX_CHARS for one big
    modification target; run 21's prompt went past 1 MB into a 413 because
    nothing summed the sections against the window they were headed for."""

    def _oversized_repo(self, runner, chars: int):
        runner.repo_files[DAEMON_PATH] = DAEMON_STUB + "\n# " + "x" * chars
        return runner

    def test_a_prompt_too_big_for_the_pick_escalates_before_it_sheds(
            self, db, model, runner, monkeypatch):
        """300K chars of editable file is ~100K tokens: over implementer's
        64K window, inside deep_implementer's 256K. A bigger window is always
        better than less context, so the dispatch moves and nothing is cut."""
        monkeypatch.setattr(settings, "EXISTING_FILES_MAX_CHARS", 400_000)
        self._oversized_repo(runner, 300_000)
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()))
        model.script("reviewer", Reply(reviewer_reply("PASS")))

        out = drive(db, spec.id, model, approve_all, runner=runner)

        assert out.status == SpecStatus.DONE
        call = model.calls_for("implementer")[0]
        assert call.model == "deep_implementer"
        assert "Not shown" not in call.messages[-1]["content"]

    def test_an_editable_file_no_window_holds_is_refused_naming_it(
            self, db, model, runner, monkeypatch):
        """900K chars is ~300K tokens — past the largest window even alone.
        This used to be trimmed with a "Not shown" line and the implementer
        edited blind; run 37's architect did the same and shipped a design
        missing a required edit. The file is the modification set, so the
        prompt is refused before any call, parks as a no-verdict, and the
        record names the file (DEV-927)."""
        monkeypatch.setattr(settings, "EXISTING_FILES_MAX_CHARS", 1_000_000)
        self._oversized_repo(runner, 900_000)
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()))
        model.script("reviewer", Reply(reviewer_reply("PASS")))

        out = drive(db, spec.id, model, approve_all, runner=runner)

        assert out.status is not SpecStatus.DONE
        assert out.status is not SpecStatus.FAILED
        assert model.calls_for("implementer") == []
        classified = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert classified and classified[0]["cls"] == "prompt_too_large"
        assert classified[0]["outcome"] == "no_verdict"
        detail = " ".join(str(v) for v in classified[0].values())
        assert DAEMON_PATH in detail and "must edit" in detail

    def test_a_prompt_nothing_can_hold_parks_without_a_model_call(
            self, db, model, runner):
        """The fixed part alone — spec, design, instructions — overflows every
        window, and none of it is droppable. DEV-624 dispatched anyway "for a
        definitive answer"; that is a guaranteed 413 and, under DEV-629, five
        no-verdict round-trips to learn what the sum already knew. Refuse
        before the call: nothing spent, nothing judged, nobody charged."""
        spec = make_executing_spec(db, spec_md=SPEC_MD + "\n\n" + "z" * 3_000_000)
        approve_design(db, spec)
        model.script("implementer", Reply(implementer_reply()))

        out = drive(db, spec.id, model, approve_all, runner=runner)

        assert out.status is not SpecStatus.FAILED
        assert model.calls_for("implementer") == []
        assert out.task("implementer").retry_count == 0
        classified = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert classified
        assert classified[0]["cls"] == "prompt_too_large"
        assert classified[0]["outcome"] == "no_verdict"

    def test_a_file_bigger_than_its_knob_still_reaches_the_model(
            self, db, model, runner):
        """DEV-648: the knob is a preference, not a ceiling. The one file the
        plan modifies is well past AUTONOMOUS_EXISTING_FILES_MAX_CHARS and
        comfortably inside the window — run 28 showed it to NOBODY, and both
        the architect and the implementer worked blind against the only file
        they were meant to change."""
        self._oversized_repo(runner, 150_000)   # > the 60_000 knob
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()))
        model.script("reviewer", Reply(reviewer_reply("PASS")))

        out = drive(db, spec.id, model, approve_all, runner=runner)

        assert out.status == SpecStatus.DONE
        prompt = model.calls_for("implementer")[0].messages[-1]["content"]
        assert "x" * 150_000 in prompt          # the whole file, not a stub
        assert "Not shown" not in prompt

    def test_synthesis_is_not_dispatched_when_it_cannot_emit_its_answer(
            self, db, model, runner):
        """DEV-649: synthesis has no edit mode, so an existing planned output
        costs its full size on the way OUT. Run 28 asked for a 145,825-char
        file inside a 32,000-token budget — every possible answer was a stub,
        and the shrink guard refused two of them 77 minutes later."""
        from seam_fakes import PytestFail
        self._oversized_repo(runner, 150_000)
        spec = _impl_ready(db, model, runner)
        model.always("implementer", Reply("not a file block"))
        runner.default_test = PytestFail()

        drive(db, spec.id, model, wait_at(GateType.RELEASE_APPROVAL),
              runner=runner, max_ticks=120)

        assert model.calls_for("synthesis") == []    # never dispatched
        assert db.get_spec(spec.id).status is SpecStatus.FAILED
        over = events(db, spec.id, EventKind.AGENT_RAN,
                      anomaly="synthesis_emission_over_budget")
        assert over and over[0]["needed_tokens"] > over[0]["allowed_tokens"]
        assert DAEMON_PATH in over[0]["paths"]

    def test_the_synthesis_corpus_sheds_by_the_sum_not_by_a_413(
            self, db, model, runner, monkeypatch):
        """DEV-572: the merge prompt grows linearly with the attempt count and
        the server refused an oversized body with a 413 — after six failed
        attempts, the worst possible place to lose the run. The budget sheds
        the corpus before the call; the 413 loop stays only as a backstop."""
        from seam_fakes import PytestFail, PytestPass
        # Each attempt carries ~200K chars of file, so six of them are ~1.2M —
        # well past deep_reviewer's 256K-token window.
        fat = {DAEMON_PATH: DAEMON_STUB + "\n# " + "y" * 200_000}
        spec = _impl_ready(db, model, runner)
        model.always("implementer", Reply(implementer_reply(fat)))
        model.always("reviewer", Reply(reviewer_reply("FAIL", review="still red")))
        model.script("synthesis", Reply(implementer_reply()))
        runner.default_test = PytestFail()
        runner.tests.extend([PytestFail()] * 18 + [PytestPass()])

        out = drive(db, spec.id, model, approve_all, runner=runner, max_ticks=120)

        synth = model.calls_for("synthesis")
        assert len(synth) == 1, out.reason      # one call, not a shed loop
        call = synth[0]
        est = len(call.messages[-1]["content"]) // 3
        assert est + call.max_tokens <= budgeting._agent_ctx_limit(call.model)
        # Shed, not emptied: the merge still has something to merge.
        assert "y" * 200_000 in call.messages[-1]["content"]

    def test_one_knob_cannot_raise_another_section(self, db, model, runner, monkeypatch):
        """DEV-627's regression as a whole-run assertion: the operator raises
        the editable knob for a big modification target, and the protected
        section does NOT inherit the room — the window is the ceiling both
        sections share."""
        monkeypatch.setattr(settings, "EXISTING_FILES_MAX_CHARS", 1_000_000)
        monkeypatch.setattr(settings, "PROTECTED_FILES_MAX_CHARS", 1_000_000)
        runner.repo_files["Scaffold/Field.swift"] = "// " + "p" * 400_000
        self._oversized_repo(runner, 400_000)
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()))
        model.script("reviewer", Reply(reviewer_reply("PASS")))

        out = drive(db, spec.id, model, approve_all, runner=runner)

        assert out.status == SpecStatus.DONE
        call = model.calls_for("implementer")[0]
        est = len(call.messages[-1]["content"]) // 3
        assert est + call.max_tokens <= budgeting._agent_ctx_limit(call.model)


# ── planned implement outputs (DEV-645) ──────────────────────────────────────

class TestPlannedOutputs:
    """The plan's implement phase declares two outputs. Manifest mode has
    verified its own declared set since DEV-106; single-call mode verified
    nothing, so an attempt that dropped a file was scored downstream as
    whatever the missing file happened to break — behaviour failures on run
    25, and on run 26 nothing at all."""

    def test_a_missing_planned_output_is_charged_not_gated(
            self, db, model, runner):
        """Run 25's shape: only the test file. The attempt is a verdict — the
        budget is charged and the rotation advances — and the human never sees
        a gate for it."""
        spec = _impl_ready(db, model, runner)
        model.always("implementer", Reply(implementer_reply({TEST_PATH: TEST_FILE})))
        model.script("synthesis", Reply(implementer_reply()))

        drive(db, spec.id, model, wait_at(GateType.RELEASE_APPROVAL), runner=runner)

        assert _impl_task(db, spec.id).retry_count >= 1
        notes = [g.reviewer_notes or "" for g in rejected_gates(db, spec.id)]
        assert notes and DAEMON_PATH in notes[0]
        assert "missing" in notes[0].lower()
        anomaly = events(db, spec.id, EventKind.AGENT_RAN,
                         anomaly="missing_planned_outputs")
        assert anomaly and anomaly[0]["missing"] == [DAEMON_PATH]

    def test_a_skipped_planned_file_is_asked_for_in_the_same_attempt(
            self, db, model, runner):
        """A complete response that left out a file no attempt has produced
        gets one follow-up call for that file; when it arrives the build check
        runs on the union and nothing is charged."""
        spec = _impl_ready(db, model, runner)
        model.script("implementer",
                     Reply(implementer_reply({DAEMON_PATH: DAEMON_STUB_IMPLEMENTED})))
        model.script("per_file", Reply(file_blocks({TEST_PATH: TEST_FILE})))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert out.task("implementer").retry_count == 0
        assert rejected_gates(db, spec.id) == []
        asked = events(db, spec.id, EventKind.AGENT_RAN, anomaly="missing_output_follow_up")
        assert asked[0]["asked"] == [TEST_PATH] and asked[0]["supplied"] == [TEST_PATH]
        assert workspace_files(db, spec.id)[TEST_PATH] == TEST_FILE
        assert len(runner.test_calls) == 1
        assert TEST_PATH in out.waiting_on[0].prompt_md

    def test_a_follow_up_that_also_omits_the_file_is_charged_once(
            self, db, model, runner):
        spec = _impl_ready(db, model, runner)
        model.script("implementer",
                     Reply(implementer_reply({DAEMON_PATH: DAEMON_STUB_IMPLEMENTED})),
                     Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.task("implementer").retry_count == 1
        assert len(model.calls_for("per_file")) == 1
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert [(e["cls"], e["disposition"]) for e in ev] == [("missing_output", "charge")]
        assert ev[0]["sub_causes"] == {TEST_PATH: "never_emitted"}
        assert ev[0]["follow_up"] == {"asked": [TEST_PATH], "supplied": []}

    def test_no_build_check_is_dispatched_for_an_incomplete_attempt(
            self, db, model, runner):
        """The verdict is decided before the build check, so the dispatch is
        not spent on a workspace that is missing a file the plan promised —
        on a Swift spec that is a ~300s Mac round-trip."""
        spec = _impl_ready(db, model, runner)
        model.always("implementer", Reply(implementer_reply({TEST_PATH: TEST_FILE})))
        model.script("synthesis", Reply(implementer_reply()))

        drive(db, spec.id, model, wait_at(GateType.RELEASE_APPROVAL), runner=runner)

        # Every run_tests call up to synthesis belongs to a complete attempt;
        # the incomplete ones dispatched none.
        assert len(runner.test_calls) < len(model.calls_for("implementer"))

    def test_the_feedback_says_which_form_each_missing_file_needs(
            self, db, model, runner, edit_mode):
        """DEV-638's lesson applied to the feedback: an existing file needs
        edit blocks, a new one needs a whole-file block. Run 21 spent five
        rotations aiming SEARCH/REPLACE at files that did not exist."""
        spec = _impl_ready(db, model, runner)
        model.always("implementer", Reply(file_blocks({TEST_PATH: TEST_FILE})))
        model.script("synthesis", Reply(implementer_reply()))

        drive(db, spec.id, model, wait_at(GateType.RELEASE_APPROVAL), runner=runner)

        notes = rejected_gates(db, spec.id)[0].reviewer_notes or ""
        # The daemon path exists at base_ref (the runner serves it), so it is
        # an edit target, not a whole-file emit.
        assert f"### {DAEMON_PATH}" in notes
        assert "SEARCH/REPLACE" in notes
        assert "no changes needed" in notes

    def test_a_complete_attempt_is_untouched(self, db, model, runner):
        """The other half of the contract: both planned files present means
        the check is silent and the run proceeds exactly as before."""
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()))
        model.script("reviewer", Reply(reviewer_reply("PASS")))

        out = drive(db, spec.id, model, approve_all, runner=runner)

        assert out.status == SpecStatus.DONE
        assert events(db, spec.id, EventKind.AGENT_RAN,
                      anomaly="missing_planned_outputs") == []
        assert runner.test_calls  # the build check did run


# ── the design-review revision loop (DEV-647) ────────────────────────────────

class TestDesignRevision:
    """Run 26: the reviewer FAILed the design, the architect produced an
    81-line revision, and the ledger's emptying guard refused it because the
    first design had quoted a `def` signature and the revision had not. One
    WARNING later the daemon said "architect done" and opened the gate over
    the document the reviewer had just failed."""

    # The shape that bit: the first design quotes a signature, the revision is
    # prose. Both are perfectly good designs; only their declaration counts
    # differ, which is an accident of authoring style. (The bare fixture
    # design scores 0, so the guard could never fire on it — the quoted
    # signature below is what makes this the run-26 sequence.)
    WITH_CODE = DESIGN_MD + (
        "\n## API\n\n```python\n"
        "def is_placeholder_path(rel_path: str) -> bool: ...\n```\n")
    PROSE_ONLY = ("# Architecture (revised)\n\n## Overview\n\n"
                  + "The revision the reviewer asked for, in prose.\n" * 30
                  + "\n## File Structure\n\n"
                  + f"- {DAEMON_PATH}\n- {TEST_PATH}\n")

    def test_the_revision_reaches_the_gate(self, db, model, runner):
        spec = make_executing_spec(db)
        model.script("architect",
                     Reply(architect_reply(self.WITH_CODE)),
                     Reply(architect_reply(self.PROSE_ONLY)))
        model.script("design_review", Reply(design_review_reply("FAIL", "redo it")))

        out = drive(db, spec.id, model, wait_at(GateType.DESIGN_APPROVAL), runner=runner)

        assert out.waiting_on[0].gate_type == GateType.DESIGN_APPROVAL
        # The document a human is about to approve is the REVISION, not the
        # one the reviewer failed.
        design = workspace_files(db, spec.id)["design.md"]
        assert "revised" in design
        assert design.startswith("# Architecture (revised)")
        assert not events(db, spec.id, EventKind.AGENT_RAN,
                          anomaly="design_write_refused")

    def test_the_revision_charge_reaches_the_classifier_stream(
            self, db, model, runner):
        """DEV-652: a design-review FAIL sends the architect back and charges
        it. The routing is this loop's own and stays its own; the charge now
        lands in the stream every other charge lands in."""
        spec = make_executing_spec(db)
        model.script("architect",
                     Reply(architect_reply(self.WITH_CODE)),
                     Reply(architect_reply(self.PROSE_ONLY)))
        model.script("design_review", Reply(design_review_reply("FAIL", "redo it")))

        out = drive(db, spec.id, model, wait_at(GateType.DESIGN_APPROVAL),
                    runner=runner)

        assert out.waiting_on[0].gate_type == GateType.DESIGN_APPROVAL
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED, role="architect")
        assert [(e["cls"], e["disposition"], e["phase"]) for e in ev] == [
            ("review_rejected", "charge", "design_review")]
        assert ev[0]["retry"] == out.task("architect").retry_count == 1

    def test_a_refused_design_write_stops_the_run_instead_of_gating(
            self, db, model, runner, monkeypatch):
        """The content guards no longer reach a DESIGN artifact, so this is
        defence in depth: if some later guard does refuse a design, the run
        must not proceed over the bytes still on disk."""
        from coding_model_autonomous import workspace as ws
        spec = make_executing_spec(db)
        model.always("architect", Reply(architect_reply()))
        model.script("design_review", Reply(design_review_reply("PASS")))
        monkeypatch.setattr(ws, "is_placeholder_path", lambda p: p == "design.md")

        out = drive(db, spec.id, model, wait_at(GateType.DESIGN_APPROVAL),
                    runner=runner, max_ticks=40)

        assert out.reason != "waiting" or not [
            g for g in out.waiting_on if g.gate_type == GateType.DESIGN_APPROVAL]
        refused = events(db, spec.id, EventKind.AGENT_RAN,
                         anomaly="design_write_refused")
        assert refused and refused[0]["action"] == "refused_placeholder"
        assert db.get_spec(spec.id).status is not SpecStatus.DONE


# ── DEV-630, second pass: absence and ignorance at every boundary ────────────

# The fixture spec's change-surface table with its paths written as bare
# cells and a descriptive second column — a table neither tier can read.
_UNREAD_TABLE_SPEC = "\n".join(
    f"| {DAEMON_PATH} | Gains a role parameter and three reworded log lines |"
    if line.startswith(f"| `{DAEMON_PATH}`") else
    f"| {TEST_PATH} | Covers R1 through R4 |"
    if line.startswith(f"| `{TEST_PATH}`") else line
    for line in SPEC_MD.splitlines()) + "\n"


class TestUnknownIsNotAbsent:
    """The plan's phase-4 proof: an unrecognised table and a manifest build
    arm the guards, and a path the runner could not read is never NEW."""

    def test_an_unrecognised_table_arms_the_plan_guard_by_name(self, db, model, runner, caplog):
        """Run 19's shape (DEV-621): the table is there and no path reads
        from it. The guard used to stand down silently; it now says so."""
        import logging
        assert "| Covers R1 through R4 |" in _UNREAD_TABLE_SPEC  # the rows are still there
        assert _context.change_surface(_UNREAD_TABLE_SPEC).kind == "unrecognised"
        spec = make_pending_plan_spec(db, spec_md=_UNREAD_TABLE_SPEC)
        model.script("planner", Reply(planner_reply()))

        with caplog.at_level(logging.WARNING):
            out = drive(db, spec.id, model, wait_at(GateType.PLAN_APPROVAL), runner=runner)

        assert out.status == SpecStatus.PLAN_REVIEW  # a warning, not a bounce
        armed = [r.getMessage() for r in caplog.records
                 if "DEV-492 repo-key check" in r.getMessage()]
        assert len(armed) == 1 and "NOT armed" in armed[0] and "3 row(s)" in armed[0]  # header counts, as the unit tests pin

    def test_a_manifest_build_reads_the_existing_file(self, db, model, runner, monkeypatch):
        """DEV-604 at the seam tier: the manifest's entries are dataclasses,
        and the per-file call for an existing path is shown that file."""
        monkeypatch.setattr(settings, "MANIFEST_FILE_THRESHOLD", 1)
        spec = _impl_ready(db, model, runner)
        model.script("manifest", Reply(
            f"<<<MANIFEST>>>\n{DAEMON_PATH} | the daemon slice | _fetch_existing_files_for_spec\n"
            f"{TEST_PATH} | tests for R1-R4 |\n<<<END_MANIFEST>>>\n"))
        model.script("per_file",
                     Reply(file_blocks({DAEMON_PATH: DAEMON_STUB_IMPLEMENTED})),
                     Reply(file_blocks({TEST_PATH: TEST_FILE})))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert any(DAEMON_PATH in paths for _, paths, _ in runner.fetch_calls)
        calls = model.calls_for("per_file")
        assert len(calls) == 2
        daemon_call = "\n".join(m["content"] for m in calls[0].messages)
        test_call = "\n".join(m["content"] for m in calls[1].messages)
        assert f"Current content of {DAEMON_PATH} — this file ALREADY EXISTS" in daemon_call
        assert "def _fetch_existing_files_for_spec(spec, spec_md, extra_paths=()):" in daemon_call
        assert "ALREADY EXISTS" not in test_call
        files = workspace_files(db, spec.id)
        assert set(files) >= {DAEMON_PATH, TEST_PATH}

    def test_an_unreadable_planned_path_is_not_told_it_is_new(self, db, model, runner, edit_mode, caplog):
        """The runner answers for the test path with a read error, not
        'does not exist'. Before: NEW — EMIT WHOLE. Now: neither row."""
        import logging
        runner.repo_files[TEST_PATH] = "# an older version exists\n"
        runner.unreadable.add(TEST_PATH)
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_edit_reply(GOOD_EDITS, {TEST_PATH: TEST_FILE})))

        with caplog.at_level(logging.WARNING):
            out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        prompt = "\n".join(m["content"] for m in model.calls_for("implementer")[0].messages)
        from coding_model_autonomous.executor import _render_file_modes
        assert _render_file_modes([DAEMON_PATH], []) in prompt         # the edit row
        assert _render_file_modes([DAEMON_PATH], [TEST_PATH]) not in prompt  # no NEW row
        assert TEST_PATH in prompt  # named as not shown, with the runner's reason
        armed = [r.getMessage() for r in caplog.records if "DEV-638 file-mode guidance" in r.getMessage()]
        assert armed and f"NOT armed for {TEST_PATH}" in armed[0]

    def test_missing_output_feedback_never_calls_an_unread_file_new(self, db, model, runner, edit_mode):
        """DEV-645's feedback read the same set. A retry aimed at a file the
        pipeline could not read is told so, not told to invent it."""
        runner.repo_files[TEST_PATH] = "# an older version exists\n"
        runner.unreadable.add(TEST_PATH)
        spec = _impl_ready(db, model, runner)
        model.script("implementer",
                     Reply(implementer_edit_reply(GOOD_EDITS, {})),                # test file missing
                     Reply(implementer_edit_reply(GOOD_EDITS, {TEST_PATH: TEST_FILE})))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert out.task("implementer").retry_count == 1
        retry_prompt = "\n".join(m["content"] for m in model.calls_for("implementer")[1].messages)
        assert f"`{TEST_PATH}` — could NOT be read from the repository" in retry_prompt
        assert f"`{TEST_PATH}` — is a NEW file" not in retry_prompt


# ── DEV-631 / DEV-530: every dispatch is planned before it is made ───────────

class TestAttemptPlans:
    def test_every_implementer_attempt_is_planned_with_its_rationale(self, db, model, runner, edit_mode):
        """One ATTEMPT_PLANNED per dispatch, before the call: what changed,
        after which failure by which agent — the difficulty proxy DEV-530
        needs and the invariance record DEV-631 asked for."""
        spec = _impl_ready(db, model, runner)
        model.script("implementer",
                     Reply(implementer_edit_reply(BAD_EDITS, {TEST_PATH: TEST_FILE})),
                     Reply(implementer_edit_reply(GOOD_EDITS, {TEST_PATH: TEST_FILE})))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        plans = events(db, spec.id, EventKind.ATTEMPT_PLANNED, role="implementer")
        assert [p["retry"] for p in plans] == [0, 1]
        first, second = plans
        assert first["rationale"] == "first attempt" and first["prior_cls"] is None
        assert first["agent"] == "implementer"
        assert first["assignment"] == "recommended"  # complexity.json names it
        assert second["agent"] == "deep_implementer" and second["assignment"] == "rotation"
        assert second["prior_cls"] == "unappliable_edits"
        assert second["prior_agent"] == "implementer"
        assert second["prior_coarse_key"].startswith("unappliable_edits|")
        assert set(second["changed"]) >= {"agent", "feedback_digest"}
        assert second["identical_to"] is None
        assert second["rationale"].startswith("retry 1 after unappliable_edits")

    def test_the_architects_pass_is_planned_too(self, db, model, runner):
        spec = make_executing_spec(db)
        model.script("architect", Reply(architect_reply()))
        model.script("design_review", Reply(design_review_reply("PASS")))

        out = drive(db, spec.id, model, wait_at(GateType.DESIGN_APPROVAL), runner=runner)

        assert out.reason == "waiting"
        arch = events(db, spec.id, EventKind.ATTEMPT_PLANNED, role="architect")
        assert [p["retry"] for p in arch] == [0]
        assert arch[0]["assignment"] == "fixed" and arch[0]["rationale"] == "first attempt"


# ── existing tests beside the new ones (DEV-675) ─────────────────────────────

class TestExistingTestRegression:
    """Run 32's shape: the attempt reverted merged behaviour and the eight new
    tests passed, so the gate read "compiled and the suite passed". The
    repository's own tests now run beside the new ones; a red one is a
    verdict before any gate, and a green run is counted at the gate."""

    EXISTING = ".repo_overlay/tests/test_existing.py::test_kept"

    def _outcome(self, existing_failed: bool):
        from seam_fakes import TestOutcome
        header = (f"{test_runner.EXISTING_TESTS_MARKER} mode=imports selected=1 "
                  "for edited pkg.mod: tests/test_existing.py")
        lines = [header, "collected 3 items", "",
                 f"{TEST_PATH}::test_a PASSED", f"{TEST_PATH}::test_b PASSED",
                 f"{self.EXISTING} {'FAILED' if existing_failed else 'PASSED'}", ""]
        if existing_failed:
            lines += ["=========================== short test summary info ============================",
                      f"FAILED {self.EXISTING} - AssertionError: reverted",
                      "========================= 1 failed, 2 passed in 0.20s ========================="]
        else:
            lines += ["============================== 3 passed in 0.20s =============================="]
        return TestOutcome(not existing_failed, "\n".join(lines) + "\n", "existing")

    def test_a_red_existing_test_is_charged_before_the_gate(self, db, model, runner):
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()), Reply(implementer_reply()))
        runner.then(self._outcome(existing_failed=True), PytestPass())

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert out.task("implementer").retry_count == 1
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED, cls="tests_failed")
        assert len(ev) == 1
        assert (ev[0]["role"], ev[0]["disposition"], ev[0]["phase"]) == (
            "implementer", "charge", "pre_gate_build_check")
        assert "tests/test_existing.py::test_kept" in ev[0]["detail"]
        check = events(db, spec.id, EventKind.TEST_RAN, phase="pre_gate_build_check")[0]
        assert check["passed"] is False and check["build_failed"] is False
        assert check["new_tests"] == {"passed": 2, "failed": 0}
        assert check["existing_tests"] == {"passed": 0, "failed": 1}
        assert check["existing_failed"] == [self.EXISTING]
        # The feedback names the test and says what kind of failure it is.
        notes = rejected_gates(db, spec.id)[0].reviewer_notes or ""
        assert "broke existing tests" in notes
        assert "tests/test_existing.py::test_kept" in notes
        assert "Do NOT edit or delete the failing tests" in notes
        # Only the second attempt reached a human.
        assert len(runner.test_calls) == 2
        # The note survives the retry wipe in the attempt snapshot.
        assert any(p.name == "existing_test_failures.txt"
                   for p in db.spec_dir(spec.id).rglob("existing_test_failures.txt"))

    def test_a_green_run_is_counted_at_the_gate(self, db, model, runner):
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()))
        runner.then(self._outcome(existing_failed=False))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting"
        assert out.task("implementer").retry_count == 0
        assert ("compiled and the suite passed — 2 new + 1 existing test(s) "
                "(repository tests importing the edited modules)") in out.waiting_on[0].prompt_md
        check = events(db, spec.id, EventKind.TEST_RAN, phase="pre_gate_build_check")[0]
        assert check["passed"] is True
        assert check["existing_tests_mode"] == "imports"
        assert check["existing_tests"] == {"passed": 1, "failed": 0}
        assert check["existing_failed"] == []

    def test_a_run_without_the_header_is_unchanged(self, db, model, runner):
        """A foreign repo, or a faked run: no split, no counts, the old line."""
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert "compiled and the suite passed.**" in out.waiting_on[0].prompt_md
        check = events(db, spec.id, EventKind.TEST_RAN, phase="pre_gate_build_check")[0]
        assert "existing_tests" not in check



# ── an operator cancel during an in-flight pass ──────────────────────────────

class TestCancelMidPass:
    def test_the_in_flight_pass_is_discarded_whole(self, db, model, runner):
        """DEV-678 (run 33's cancel drill): the cancel lands while the
        implementer's model call is out. The pass finishes on its own — its
        files land, its build check runs — and then everything it concludes
        is discarded: no gate, no charge, no requeue, no failure_classified
        row, and the task rows stay as the cancel closed them."""
        spec = _impl_ready(db, model, runner)

        def cancel_then_answer(messages):
            db.cancel_spec(spec.id, reason="DEV-583 drill", by="operator")
            return Reply(implementer_reply())
        model.script("implementer", cancel_then_answer)

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "terminal" and out.status == SpecStatus.CANCELLED
        assert {t.status for t in out.tasks} <= {TaskStatus.SKIPPED, TaskStatus.DONE}
        assert out.task("implementer").status == TaskStatus.SKIPPED
        assert out.task("implementer").retry_count == 0
        assert db.list_open_gates(spec.id) == []
        assert db.list_gates_for_spec(spec.id, GateType.CODE_REVIEW) == []
        assert events(db, spec.id, EventKind.FAILURE_CLASSIFIED) == []
        assert len(model.calls_for("implementer")) == 1

    def test_a_charge_after_the_cancel_is_discarded_too(self, db, model, runner):
        """The run-33 shape exactly: the pass reaches a verdict (here a parse
        failure) after the cancel, and the charge that used to open a
        born-cancelled gate and then raise out of respond_to_gate is simply
        not made."""
        spec = _impl_ready(db, model, runner)

        def cancel_then_garbage(messages):
            db.cancel_spec(spec.id, reason="DEV-583 drill")
            return Reply("Here is the code:\n```python\nprint(1)\n```")
        model.script("implementer", cancel_then_garbage)

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.status == SpecStatus.CANCELLED
        assert out.task("implementer").status == TaskStatus.SKIPPED
        assert out.task("implementer").retry_count == 0
        assert rejected_gates(db, spec.id) == []
        assert events(db, spec.id, EventKind.FAILURE_CLASSIFIED) == []
        assert not any(t.status == TaskStatus.PENDING for t in out.tasks)


# ── a targeted retry leaves uncited files alone ──────────────────────────────

class TestTargetedRetryOutputs:
    def test_an_uncited_planned_file_survives_the_retry(self, db, model, runner):
        """DEV-677 (run 32 retry 2): the rejection cites the daemon file at a
        position; the retry re-emits that file only, exactly as the prompt
        asks. The test file it was told to leave alone comes forward from
        attempt 0 instead of being charged as a missing planned output, and
        the pass goes on to its build check and a fresh gate."""
        spec = _impl_ready(db, model, runner)
        model.script("implementer",
                     Reply(implementer_reply()),
                     Reply(file_blocks({DAEMON_PATH: DAEMON_STUB_IMPLEMENTED})))
        notes = (f"{DAEMON_PATH}:7: error: name the role, not 'the implementer'\n"
                 "Fix the log line; the test file is fine.")

        out = drive(db, spec.id, model,
                    scripted({GateType.CODE_REVIEW: [("rejected", notes)]},
                             default=wait_at(GateType.CODE_REVIEW)),
                    runner=runner)

        assert out.reason == "waiting"
        assert out.waiting_on[0].gate_type == GateType.CODE_REVIEW
        assert out.task("implementer").retry_count == 1
        # One charge: the human rejection. Nothing for a "missing" output.
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert [e["cls"] for e in ev] == ["review_rejected"]
        assert events(db, spec.id, EventKind.AGENT_RAN,
                      anomaly="missing_planned_outputs") == []
        carried = events(db, spec.id, EventKind.AGENT_RAN,
                         anomaly="outputs_carried_forward")
        assert carried == [{"role": "implementer", "model_call": False,
                            "anomaly": "outputs_carried_forward",
                            "carried": [TEST_PATH], "cited": [DAEMON_PATH],
                            "carried_cited": [],
                            "unrecoverable": [], "retry": 1}]
        files = workspace_files(db, spec.id)
        assert files[TEST_PATH] == TEST_FILE
        assert 'role="implementer"' in files[DAEMON_PATH]
        # The build check ran on the carried-forward workspace, and the gate
        # lists the carried file among the attempt's outputs.
        assert len(runner.test_calls) == 2
        assert TEST_PATH in out.waiting_on[0].prompt_md


class TestTruncatedPlannedOutputs:
    """DEV-691: our budget cutting a response off is not the model's verdict.

    Run 38's retry 2 logged "output truncated at max_tokens=32000
    (finish_reason=length)" and, in the same second, charged the implementer
    `parse_failure` for the two files the truncation had prevented. One of five
    attempts spent on a harness budget failure.

    DEV-623 closed exactly this on the unappliable-edits path. DEV-645's
    planned-output check was added later, runs earlier, and never consulted the
    truncation flag — a newer guard reopening a closed hole on a different
    path. Both shapes are pinned here so the next guard cannot do it again.
    """

    def test_a_truncated_attempt_with_missing_outputs_is_not_charged(
            self, db, model, runner):
        # The plan promises two implement outputs; the cut-off response
        # carries only one.
        spec = _impl_ready(db, model, runner)
        model.script("implementer",
                     Truncated(file_blocks({TEST_PATH: TEST_FILE})),
                     Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.reason == "waiting" and out.status == SpecStatus.EXECUTING
        assert out.task("implementer").retry_count == 0, (
            "a truncation is a harness budget failure and must not spend an attempt")
        assert rejected_gates(db, spec.id) == []
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert [(e["cls"], e["outcome"], e["disposition"]) for e in ev] == [
            ("truncated", "no_verdict", "rotate")]

    def test_the_missing_paths_are_context_on_the_event_not_the_verdict(
            self, db, model, runner):
        spec = _impl_ready(db, model, runner)
        model.script("implementer",
                     Truncated(file_blocks({TEST_PATH: TEST_FILE})),
                     Reply(implementer_reply()))

        drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)[0]
        assert ev["cls"] == "truncated"
        # the path that was cut off is still recorded — the diagnosis survives
        assert DAEMON_PATH in (ev.get("missing") or [])

    def test_it_rotates_so_a_wider_agent_gets_the_next_try(
            self, db, model, runner):
        spec = _impl_ready(db, model, runner)
        model.script("implementer",
                     Truncated(file_blocks({TEST_PATH: TEST_FILE})),
                     Reply(implementer_reply()))

        drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert [c.model for c in model.calls_for("implementer")] == [
            "implementer", "deep_implementer"]

    def test_an_untruncated_attempt_missing_an_output_is_still_charged(
            self, db, model, runner):
        # DEV-645 must survive intact: a response that finished and chose not
        # to emit a planned file IS a verdict on real output.
        spec = _impl_ready(db, model, runner)
        model.script("implementer",
                     Reply(file_blocks({TEST_PATH: TEST_FILE})),
                     Reply(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.task("implementer").retry_count == 1, (
            "DEV-645 still charges a complete response that omitted a planned file")
        ev = events(db, spec.id, EventKind.FAILURE_CLASSIFIED)
        assert [(e["cls"], e["outcome"], e["disposition"]) for e in ev] == [
            ("missing_output", "verdict", "charge")]

    def test_a_truncated_attempt_that_produced_everything_is_untouched(
            self, db, model, runner):
        # Truncation only matters here when it cost an output. A response cut
        # off after the last file still produced everything planned, and must
        # not be re-routed as a no-verdict on the strength of the flag alone.
        spec = _impl_ready(db, model, runner)
        model.script("implementer", Truncated(implementer_reply()))

        out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

        assert out.task("implementer").retry_count == 0
        assert [e["cls"] for e in events(db, spec.id, EventKind.FAILURE_CLASSIFIED)] == []
