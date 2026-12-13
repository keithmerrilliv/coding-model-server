"""DEV-763: a retry is told about every earlier attempt, and an edit block
that an earlier block of the same set already consumed is named as such.

Run 47 lost two of three implementer attempts to one ambiguous SEARCH. The
feedback a retry carries is the last attempt's alone, and the rotation gave
attempt 3 to a model that had never seen attempt 1's refusal. The history
section lists each earlier verdict in a line. It travels beside the feedback,
never inside it, so two dispatches with the same feedback still compare as
the same dispatch.

DEV-737 (absorbed): when one block's SEARCH is a run of lines of another's,
the earlier block has rewritten what the later one quotes. That used to read
as an ordinary "SEARCH text not found", which invites the same edit set again.
"""
import pytest

from coding_model_autonomous import messages
from coding_model_autonomous import outcome as o
from coding_model_autonomous import retry_policy as rp
from coding_model_autonomous.apply_edits import EditBlock, apply_search_replace
from coding_model_server.daemon import implementer_stage

AMBIGUOUS = ("`ElectricSheep/MetalViewRepresentable.swift`: edit block #1: "
             "SEARCH text matches 2 places (ambiguous) The SEARCH was:\n  func draw")
BUILD = ("/work/HalluRenderer.swift:191:41: error: static member "
         "'maxFramesInFlight' cannot be used on instance of type 'HalluRenderer'")


@pytest.fixture
def spec_task(db):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    task = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="build")
    return spec, task


def _fail(db, spec, task, cls, agent, detail, disposition="charge"):
    o._record(db, spec, task,
              o.Failure(cls, "implementer", "apply", detail, feedback=detail,
                        phase="apply", extra={"agent": agent}),
              disposition, 0)
    db.increment_task_retry(task.id)
    return db.get_task(task.id)


def _run_47(db, spec, task):
    task = _fail(db, spec, task, o.FailureClass.UNAPPLIABLE_EDITS,
                 "implementer", AMBIGUOUS)
    return _fail(db, spec, task, o.FailureClass.BUILD_FAILURE,
                 "deep_implementer", BUILD)


class TestHistoryRows:
    def test_the_third_attempt_sees_both_earlier_ones_oldest_first(self, db, spec_task):
        spec, task = spec_task
        task = _run_47(db, spec, task)
        rows = rp.attempt_history(db, spec.id, task.id, task.retry_count)
        assert [(r["retry"], r["agent"], r["cls"]) for r in rows] == [
            (0, "implementer", "unappliable_edits"),
            (1, "deep_implementer", "build_failure")]
        # One line each: the SEARCH preview under the first line stays out.
        assert rows[0]["detail"].endswith("matches 2 places (ambiguous)")
        assert "maxFramesInFlight" in rows[1]["detail"]

    def test_a_first_retry_has_no_history(self, db, spec_task):
        # Its one earlier attempt is the feedback the prompt already carries.
        spec, task = spec_task
        task = _fail(db, spec, task, o.FailureClass.UNAPPLIABLE_EDITS,
                     "implementer", AMBIGUOUS)
        assert rp.attempt_history(db, spec.id, task.id, task.retry_count) == []

    def test_a_first_attempt_has_no_history(self, db, spec_task):
        spec, task = spec_task
        assert rp.attempt_history(db, spec.id, task.id, 0) == []

    def test_another_tasks_failures_are_not_this_tasks_history(self, db, spec_task):
        spec, task = spec_task
        other = db.create_task(spec_id=spec.id, agent="architect",
                               role="architect", title="design")
        _run_47(db, spec, other)
        assert rp.attempt_history(db, spec.id, task.id, 2) == []

    def test_a_long_first_line_is_cut(self, db, spec_task):
        spec, task = spec_task
        task = _fail(db, spec, task, o.FailureClass.BUILD_FAILURE,
                     "implementer", "x" * 900)
        task = _fail(db, spec, task, o.FailureClass.BUILD_FAILURE,
                     "deep_implementer", BUILD)
        rows = rp.attempt_history(db, spec.id, task.id, task.retry_count)
        assert len(rows[0]["detail"]) == rp.ATTEMPT_HISTORY_DETAIL_CHARS
        assert rows[0]["detail"].endswith("…")


class TestHistoryInThePrompt:
    ROWS = [{"retry": 0, "agent": "implementer", "cls": "unappliable_edits",
             "detail": "edit block #1: SEARCH text matches 2 places (ambiguous)"},
            {"retry": 1, "agent": "deep_implementer", "cls": "build_failure",
             "detail": "error: static member cannot be used on instance"}]

    def _user(self, **kw):
        return messages.build_implementer_message(
            "spec", "design", rejection_notes="the last attempt's feedback",
            **kw)[1]["content"]

    def test_each_attempt_is_a_line_between_the_feedback_and_the_task(self):
        user = self._user(attempt_history=self.ROWS)
        assert ("- Attempt 1 (implementer): unappliable_edits — edit block #1: "
                "SEARCH text matches 2 places (ambiguous)\n") in user
        assert "- Attempt 2 (deep_implementer): build_failure — " in user
        assert (user.index("the last attempt's feedback")
                < user.index("## Earlier Attempts on This Task")
                < user.index("Your task: fix the issues"))

    def test_no_history_leaves_the_prompt_as_it_was(self):
        assert self._user(attempt_history=[]) == self._user()
        assert "Earlier Attempts" not in self._user()

    def test_the_per_file_prompt_carries_it_too(self):
        target = messages.ManifestEntry(path="src/a.py", purpose="p", exports=[])

        def user(**kw):
            return messages.build_per_file_message(
                "spec", "design", [target], target, "", rejection_notes="notes",
                **kw)[1]["content"]
        assert "- Attempt 2 (deep_implementer): build_failure" in user(
            attempt_history=self.ROWS)
        assert user(attempt_history=None) == user()

    def test_the_history_is_not_part_of_the_feedback_digest(self, db, spec_task):
        # Same agent, same feedback, one more attempt on record: still the
        # same dispatch, so the loop can still recognise the repeat.
        spec, task = spec_task

        def plan(t):
            return rp.plan_attempt(db, spec.id, t, role="implementer",
                                   agent="implementer", feedback=AMBIGUOUS,
                                   prompt_inputs=("design", ""), strategy={})
        before = plan(task)
        after = plan(_run_47(db, spec, task))
        assert before.feedback_digest == after.feedback_digest
        assert before.prompt_digest == after.prompt_digest


FILE = "\n".join(["def a():", "    x = 1", "    y = 2", "    return x + y", "",
                  "def b():", "    return 0", ""])
WHOLE_A = "def a():\n    x = 1\n    y = 2\n    return x + y"


class TestConsumedByAnEarlierBlock:
    def test_a_block_inside_an_earlier_blocks_search_says_so(self):
        out = apply_search_replace(FILE, [
            EditBlock(WHOLE_A, "def a():\n    return 3"),
            EditBlock("    y = 2", "    y = 5")])
        assert not out.ok and out.reason == "consumed_by_earlier"
        assert out.failed_index == 2
        assert "edit block #2: its SEARCH lies inside edit block #1's SEARCH" in out.error
        assert "ONE block" in out.error

    def test_a_block_that_contains_an_earlier_blocks_search_says_so(self):
        # The earlier change is large enough that no tier still finds the
        # later block's quote of the original lines.
        out = apply_search_replace(FILE, [
            EditBlock("    x = 1\n    y = 2",
                      "    first, second = load_pair()\n    x, y = first, second"),
            EditBlock(WHOLE_A, "def a():\n    return 3")])
        assert not out.ok and out.reason == "consumed_by_earlier"
        assert "its SEARCH contains edit block #1's SEARCH" in out.error

    def test_trailing_whitespace_does_not_hide_the_containment(self):
        out = apply_search_replace(FILE, [
            EditBlock(WHOLE_A, "def a():\n    return 3"),
            EditBlock("    y = 2   ", "    y = 5")])
        assert out.reason == "consumed_by_earlier"

    def test_an_earlier_replace_that_keeps_the_lines_still_applies(self):
        # Contained, but block 1 left the quoted line in place: not an error.
        out = apply_search_replace(FILE, [
            EditBlock(WHOLE_A, "def a():\n    x = 10\n    y = 2\n    return x + y"),
            EditBlock("    y = 2", "    y = 5")])
        assert out.ok and "    x = 10\n    y = 5\n" in out.content

    def test_an_unrelated_miss_is_still_plain_not_found(self):
        out = apply_search_replace(FILE, [
            EditBlock("    return 0", "    return 1"),
            EditBlock("    z = 9", "    z = 0")])
        assert not out.ok and out.reason == "not_found"
        assert "SEARCH text not found" in out.error

    def test_a_whole_file_follow_up_can_answer_it(self):
        assert "consumed_by_earlier" in implementer_stage._RECOVERABLE_APPLY_REASONS
