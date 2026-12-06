"""Behavioural tests for the reviewer stage of the orchestrator daemon.

_run_reviewer was refactored from one 306-line function into a thin driver plus
four named helpers. These exercise the driver end-to-end with the LLM call, test
runner mocked, pinning the two outcomes that must not
drift:

  * reviewer PASS + tests pass  -> task BLOCKED_ON_REVIEW + a release_approval gate
  * reviewer FAIL               -> a retry is attempted (no release gate)

plus the structural-guard path (a clean exit with no summary line must not be
trusted). Everything runs against a throwaday DB under tmp_path; no network, no
sandbox, no live task store.
"""
from unittest import mock

import pytest

import coding_model_server.orchestrator_daemon as d
from coding_model_server.daemon import reviewer_stage
from coding_model_autonomous import _http
from coding_model_autonomous import test_runner
from coding_model_server.daemon import core
from coding_model_autonomous.executor import ParseError, ReviewerResult
from coding_model_autonomous.models import ArtifactKind, GateType, SpecStatus, TaskStatus


@pytest.fixture
def spec_and_task(db):
    """A spec with one CODE artifact and a reviewer task, set up on disk."""
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    spec_dir = db.spec_dir(spec.id)
    (spec_dir / "spec.md").write_text("# spec\nbuild a thing")
    (spec_dir / "design.md").write_text("# design")
    (spec_dir / "impl.py").write_text("def f():\n    return 1\n")
    db.create_artifact(spec_id=spec.id, kind=ArtifactKind.CODE, path="impl.py")
    # Plan with a pytest strategy so tests are "required". normalized_yaml is
    # only settable via update_spec_status.
    db.update_spec_status(
        spec.id, SpecStatus.EXECUTING,
        normalized_yaml="test_strategy:\n  framework: pytest\n  required: true\n",
    )
    task = db.create_task(
        spec_id=spec.id, agent="reviewer", role="reviewer", title="review demo",
    )
    # refetch so normalized_yaml/status reflect the update
    return db.get_spec(spec.id), db.get_task(task.id), spec_dir


def _reviewer_result(verdict):
    return ReviewerResult(
        test_files=[("tests/test_demo.py", "def test_ok():\n    assert True\n")],
        review_md="No issues found.",
        verdict=verdict,
        raw="<<<REVIEW>>>...",
    )


def _patches(verdict, *, tests_pass, test_output):
    """Patch the daemon's reviewer collaborators for one run."""
    return {
        "call_agent": mock.patch.object(_http, "call_agent", return_value="raw"),
        "parse": mock.patch.object(reviewer_stage, "parse_reviewer_response",
                                   return_value=_reviewer_result(verdict)),
        "build": mock.patch.object(reviewer_stage, "build_reviewer_message", return_value=[]),
        "run_tests": mock.patch.object(test_runner, "run_tests",
                                       return_value=(tests_pass, test_output)),
    }


def _run(db, spec, task, spec_dir, **kw):
    patches = _patches(**kw)
    with patches["call_agent"], patches["parse"], patches["build"], \
            patches["run_tests"]:
        reviewer_stage._run_reviewer(db, spec, task, spec_dir)


def test_pass_with_passing_tests_creates_release_gate(db, spec_and_task):
    spec, task, spec_dir = spec_and_task
    _run(db, spec, task, spec_dir,
         verdict="PASS", tests_pass=True, test_output="1 passed in 0.01s")

    gates = db.list_open_gates(spec.id)
    assert len(gates) == 1
    assert gates[0].gate_type is GateType.RELEASE_APPROVAL
    assert db.get_task(task.id).status is TaskStatus.BLOCKED_ON_REVIEW


def test_fail_verdict_over_green_tests_goes_to_adjudication_not_retry(db, spec_and_task):
    """DEV-560: run 12's reviewer FAILed a 20/20-green run on a hallucinated
    finding and the rotation discarded the implementation. Green tests must
    stop a FAIL verdict from silently burning an attempt — the human on the
    release gate adjudicates instead."""
    spec, task, spec_dir = spec_and_task
    with mock.patch.object(reviewer_stage, "_attempt_retry") as retry:
        _run(db, spec, task, spec_dir,
             verdict="FAIL", tests_pass=True, test_output="1 passed in 0.01s")
    retry.assert_not_called()
    gates = db.list_open_gates(spec.id)
    assert len(gates) == 1
    assert gates[0].gate_type is GateType.RELEASE_APPROVAL
    assert "UNCONFIRMED" in gates[0].prompt_md, \
        "the gate must warn that the findings lack test corroboration"
    assert db.get_task(task.id).status is TaskStatus.BLOCKED_ON_REVIEW


def test_fail_verdict_over_red_tests_still_retries_and_no_gate(db, spec_and_task):
    """The pre-DEV-560 path, unchanged: red tests + FAIL verdict is a real
    failure and burns a retry as before."""
    spec, task, spec_dir = spec_and_task
    with mock.patch.object(reviewer_stage, "_attempt_retry") as retry:
        _run(db, spec, task, spec_dir,
             verdict="FAIL", tests_pass=False, test_output="1 failed in 0.01s")
    retry.assert_called_once()
    assert db.list_open_gates(spec.id) == []


def _run_seq(db, spec, task, spec_dir, *, verdict, run_results):
    """Like _run, but run_tests yields successive results (full run, base run)."""
    with mock.patch.object(_http, "call_agent", return_value="raw"), \
            mock.patch.object(reviewer_stage, "parse_reviewer_response",
                              return_value=_reviewer_result(verdict)), \
            mock.patch.object(reviewer_stage, "build_reviewer_message", return_value=[]), \
            mock.patch.object(test_runner, "run_tests", side_effect=run_results) as rt:
        reviewer_stage._run_reviewer(db, spec, task, spec_dir)
    return rt


def test_reviewer_only_failures_are_advisory_when_base_suite_passes(db, spec_and_task):
    """DEV-563 policy: the design-derived suite is canonical. Aggregate red +
    implementer suite green in isolation → no rotation; the reviewer-only
    failures reach the release gate as ADVISORY."""
    spec, task, spec_dir = spec_and_task
    (spec_dir / "tests").mkdir(exist_ok=True)
    (spec_dir / "tests" / "test_impl.py").write_text("def test_ok():\n    assert True\n")
    with mock.patch.object(reviewer_stage, "_attempt_retry") as retry:
        rt = _run_seq(db, spec, task, spec_dir, verdict="PASS",
                      run_results=[(False, "1 failed in 0.01s"),
                                   (True, "1 passed in 0.01s")])
    assert rt.call_count == 2
    retry.assert_not_called()
    gates = db.list_open_gates(spec.id)
    assert len(gates) == 1
    assert gates[0].gate_type is GateType.RELEASE_APPROVAL
    assert "ADVISORY" in gates[0].prompt_md
    assert (spec_dir / "tests" / "test_demo.py").exists(), \
        "the reviewer's file must be restored after the base run"


def test_arbitrated_green_with_fail_verdict_reaches_adjudication(db, spec_and_task):
    """Arbitration composes with DEV-560: base suite green + reviewer FAIL
    verdict → the adjudication gate, never a silent retry."""
    spec, task, spec_dir = spec_and_task
    (spec_dir / "tests").mkdir(exist_ok=True)
    (spec_dir / "tests" / "test_impl.py").write_text("def test_ok():\n    assert True\n")
    with mock.patch.object(reviewer_stage, "_attempt_retry") as retry:
        _run_seq(db, spec, task, spec_dir, verdict="FAIL",
                 run_results=[(False, "1 failed in 0.01s"),
                              (True, "1 passed in 0.01s")])
    retry.assert_not_called()
    gates = db.list_open_gates(spec.id)
    assert len(gates) == 1
    assert gates[0].gate_type is GateType.RELEASE_APPROVAL
    assert "UNCONFIRMED" in gates[0].prompt_md


def test_base_suite_also_failing_still_retries(db, spec_and_task):
    """A red base suite is a genuine implementation failure — retry as ever."""
    spec, task, spec_dir = spec_and_task
    (spec_dir / "tests").mkdir(exist_ok=True)
    (spec_dir / "tests" / "test_impl.py").write_text("def test_ok():\n    assert True\n")
    with mock.patch.object(reviewer_stage, "_attempt_retry") as retry:
        _run_seq(db, spec, task, spec_dir, verdict="FAIL",
                 run_results=[(False, "1 failed in 0.01s"),
                              (False, "1 failed in 0.01s")])
    retry.assert_called_once()
    assert db.list_open_gates(spec.id) == []


def test_reviewer_only_suite_remains_canonical(db, spec_and_task):
    """With no implementer test files on disk, the reviewer's suite IS the
    suite — no arbitration run, failures cost budget as today."""
    spec, task, spec_dir = spec_and_task
    with mock.patch.object(reviewer_stage, "_attempt_retry") as retry:
        rt = _run_seq(db, spec, task, spec_dir, verdict="FAIL",
                      run_results=[(False, "1 failed in 0.01s")])
    assert rt.call_count == 1
    retry.assert_called_once()


def test_structural_guard_blocks_hallucinated_pass(db, spec_and_task):
    # Reviewer says PASS and the runner exits "clean" but emits no summary
    # line — the guard must force a retry, not a release gate.
    spec, task, spec_dir = spec_and_task
    with mock.patch.object(reviewer_stage, "_attempt_retry") as retry:
        _run(db, spec, task, spec_dir,
             verdict="PASS", tests_pass=True, test_output="(no tests ran)")
    retry.assert_called_once()
    assert db.list_open_gates(spec.id) == []


def test_review_report_artifact_written(db, spec_and_task):
    spec, task, spec_dir = spec_and_task
    _run(db, spec, task, spec_dir,
         verdict="PASS", tests_pass=True, test_output="1 passed in 0.01s")
    assert (spec_dir / "review_report.md").exists()
    kinds = {a.kind for a in db.list_artifacts(spec.id)}
    assert ArtifactKind.REVIEW_REPORT in kinds


class TestVerifyReviewCitations:
    """The cite-check regex must treat URLs / IP:port as non-citations.

    Regression: `http://192.0.2.10:3001/` matched `50.101:3001` as a
    `file.ext:line` cite, annotating mid-URL and logging a spurious 100%
    unverified rate on clean reviews.
    """

    def test_url_with_ip_port_is_not_a_citation(self, tmp_path):
        md = "Evidence: server runs at http://192.0.2.10:3001/ and works."
        annotated, checked, unverified = core._verify_review_citations(md, tmp_path)
        assert checked == 0          # nothing looked like a cite
        assert unverified == 0
        assert annotated == md       # URL left untouched, no mid-string annotation

    def test_hostname_port_is_not_a_citation(self, tmp_path):
        md = "See http://example.com:8080/path for the dashboard."
        annotated, checked, _ = core._verify_review_citations(md, tmp_path)
        assert checked == 0
        assert annotated == md

    def test_real_missing_cite_is_annotated(self, tmp_path):
        md = "Bug at src/converter.py:42 — off-by-one."
        annotated, checked, unverified = core._verify_review_citations(md, tmp_path)
        assert checked == 1          # real path:line cite detected
        assert unverified == 1       # file doesn't exist in the empty spec dir
        assert "[unverified — file not in spec dir]" in annotated

    def test_real_existing_cite_not_annotated(self, tmp_path):
        (tmp_path / "converter.py").write_text("x = 1\n")
        md = "Looks fine at converter.py:1."
        annotated, checked, unverified = core._verify_review_citations(md, tmp_path)
        assert checked == 1
        assert unverified == 0
        assert "unverified" not in annotated

    def test_line_past_eof_is_annotated(self, tmp_path):
        """DEV-561: run 12's fabricated finding cited World.swift:209 in a
        192-line file and the check called both citations verified — a line
        past EOF is the cheapest hallucination signal there is."""
        (tmp_path / "World.swift").write_text("\n".join(f"// {i}" for i in range(192)) + "\n")
        md = "major defect at World.swift:209 — iterator invalidation."
        annotated, checked, unverified = core._verify_review_citations(md, tmp_path)
        assert checked == 1
        assert unverified == 1
        assert "[unverified — World.swift has only 192 lines]" in annotated

    def test_line_at_eof_is_verified(self, tmp_path):
        (tmp_path / "core.py").write_text("a = 1\nb = 2\nc = 3\n")
        md = "See core.py:3 for the assignment."
        annotated, _, unverified = core._verify_review_citations(md, tmp_path)
        assert unverified == 0
        assert "unverified" not in annotated

    def test_mixed_cites_to_one_file_count_independently(self, tmp_path):
        (tmp_path / "core.py").write_text("a = 1\nb = 2\n")
        md = "Real at core.py:2 but invented at core.py:99."
        annotated, checked, unverified = core._verify_review_citations(md, tmp_path)
        assert checked == 2
        assert unverified == 1
        assert "core.py:99 [unverified — core.py has only 2 lines]" in annotated
        assert "core.py:2 [" not in annotated


def test_parse_error_persists_raw_and_retries(db, spec_and_task):
    # Guards a latent bug: the parse-error branch referenced result.text, but
    # ParseError only has .reason/.raw — it would AttributeError exactly when
    # an operator needs the failed-response dump.
    # Also pins the robustness fix: a single unparseable/truncated review must
    # NOT kill the spec — it re-runs the reviewer (the 122B reviewer's
    # degenerate truncation is intermittent).
    spec, task, spec_dir = spec_and_task
    perr = ParseError(reason="no <<<REVIEW>>> block", raw="garbage model output")
    with mock.patch.object(_http, "call_agent", return_value="raw"), \
            mock.patch.object(reviewer_stage, "build_reviewer_message", return_value=[]), \
            mock.patch.object(reviewer_stage, "parse_reviewer_response", return_value=perr):
        reviewer_stage._run_reviewer(db, spec, task, spec_dir)

    dump = spec_dir / "reviewer_failed_response.txt"
    assert dump.exists()
    assert "garbage model output" in dump.read_text()
    # First failure re-runs the reviewer rather than failing the spec.
    assert db.get_task(task.id).status is TaskStatus.PENDING
    assert db.get_spec(spec.id).status is SpecStatus.EXECUTING
    assert db.list_open_gates(spec.id) == []


def test_parse_error_soft_fails_to_retry_when_exhausted(db, spec_and_task):
    # When reviewer re-runs are exhausted, an unparseable review becomes a soft
    # FAIL routed through _attempt_retry (outcome.dispose charges it) — NOT
    # a direct spec failure (the old behavior that killed specs on one truncation).
    spec, task, spec_dir = spec_and_task
    if not db.list_tasks_for_spec_by_role(spec.id, "implementer"):
        db.create_task(spec_id=spec.id, agent="implementer", role="implementer",
                       title="implement")
    perr = ParseError(reason="no REVIEW block", raw="prose")
    with mock.patch.object(d.settings, "REVIEWER_PARSE_RETRIES", 0), \
            mock.patch.object(_http, "call_agent", return_value="prose"), \
            mock.patch.object(reviewer_stage, "build_reviewer_message", return_value=[]), \
            mock.patch.object(reviewer_stage, "parse_reviewer_response", return_value=perr):
        reviewer_stage._run_reviewer(db, spec, task, spec_dir)

    # DEV-629: real output that does not parse, past the reviewer's own
    # re-runs, is charged to the implementer as a soft FAIL — never a direct
    # spec failure (the old behavior that killed specs on one truncation).
    impl = db.list_tasks_for_spec_by_role(spec.id, "implementer")[0]
    assert impl.retry_count == 1 and impl.status is TaskStatus.PENDING
    assert db.get_spec(spec.id).status is SpecStatus.EXECUTING


# ── DEV-405: a PASS verdict over a red test run must be unrepresentable ──

def test_pass_verdict_over_failing_tests_is_overridden_to_fail(db, spec_and_task):
    """spec_96d7e07f attempt 5: failure_report.md opened "Reviewer verdict:
    PASS" directly above failing test output. Tests are canonical — the
    recorded verdict must be FAIL, with the override named."""
    spec, task, spec_dir = spec_and_task
    with mock.patch.object(reviewer_stage, "_attempt_retry") as retry:
        _run(db, spec, task, spec_dir,
             verdict="PASS", tests_pass=False,
             test_output="1 failed in 0.01s")

    retry.assert_called_once()
    assert db.list_open_gates(spec.id) == [], "no release gate over red tests"
    report = (spec_dir / "failure_report.md").read_text()
    assert report.startswith("Reviewer verdict: FAIL"), (
        "the recorded verdict must be the reconciled one")
    assert "overridden to FAIL" in report, "the override must be named"


def test_fail_verdict_is_not_double_annotated(db, spec_and_task):
    spec, task, spec_dir = spec_and_task
    with mock.patch.object(reviewer_stage, "_attempt_retry"):
        _run(db, spec, task, spec_dir,
             verdict="FAIL", tests_pass=False,
             test_output="1 failed in 0.01s")
    report = (spec_dir / "failure_report.md").read_text()
    assert "overridden" not in report, (
        "an honest FAIL needs no reconciliation banner")


def test_a_missing_verdict_heading_rereads_the_reviewer_and_charges_nobody(
        db, spec_and_task):
    """DEV-807, end to end through the REAL parser.

    Run 56's reviewer found no issues, mapped every criterion, and skipped the
    `### Verdict` heading. That used to be recorded as a FAIL verdict on a
    71-passed, 0-failed suite. It must instead be no verdict: the reviewer
    re-runs on its own budget and the implementer's attempts are untouched.
    """
    spec, task, spec_dir = spec_and_task
    impl = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="implement")
    before = db.get_task(impl.id).retry_count

    raw = (
        "<<<REVIEW>>>\n"
        "## Code Review\n"
        "### Issues Found\n"
        "No issues found.\n"
        "### Verdict Evidence\n"
        "- criterion 1 -> tests/test_demo.py::test_ok\n"
        "### Notes\n"
        "All acceptance criteria are satisfied.\n"
        "<<<END_REVIEW>>>\n"
    )
    with mock.patch.object(_http, "call_agent", return_value=raw), \
            mock.patch.object(reviewer_stage, "build_reviewer_message", return_value=[]):
        reviewer_stage._run_reviewer(db, spec, task, spec_dir)

    # The reviewer is asked again; the spec lives on; no gate was opened, so
    # nobody is asked to adjudicate a verdict that was never stated.
    assert db.get_task(task.id).status is TaskStatus.PENDING
    assert db.get_spec(spec.id).status is SpecStatus.EXECUTING
    assert db.list_open_gates(spec.id) == []
    # The implementation was not judged, so it was not charged.
    assert db.get_task(impl.id).retry_count == before

    # And the dump says which heading was missing, rather than leaving the
    # operator to read the regex as I had to.
    dump = (spec_dir / "reviewer_failed_response.txt").read_text()
    assert "### Verdict" in dump
    assert "Verdict Evidence" in dump


# Run 60's reviewer dispatch, verbatim: the VM never came up far enough to run
# anything, so the output is infrastructure and nothing else.
_VM_SYNC_REFUSAL = (
    "[vm] worktree sync failed: admin@192.168.64.2: Permission denied "
    "(publickey,password,keyboard-interactive).\n"
    "rsync: connection unexpectedly closed (0 bytes received so far) [sender]\n"
)


def _no_verdict_run(db, spec, task, spec_dir, test_output):
    impl = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="implement")
    before = db.get_task(impl.id).retry_count
    with mock.patch.object(reviewer_stage, "_attempt_retry") as retry:
        _run(db, spec, task, spec_dir,
             verdict="PASS", tests_pass=False, test_output=test_output)
    return impl, before, retry


@pytest.mark.parametrize("test_output", [
    _VM_SYNC_REFUSAL,
    "mac-runner unreachable: connection refused\n",
], ids=["vm_never_ran", "runner_unreachable"])
def test_a_reviewer_run_that_never_ran_the_code_charges_nobody(
        db, spec_and_task, test_output):
    """DEV-816. The pipeline recorded run 60's refusal as TESTS_FAILED and
    charged the implementer, discarding a byte-perfect retry 0. DEV-705's
    classifier guarded only the build check. Here it must be a no-verdict:
    the reviewer requeues, no retry is attempted, the implementer is
    untouched, and no gate asks a human to judge a run that did not happen."""
    spec, task, spec_dir = spec_and_task
    impl, before, retry = _no_verdict_run(db, spec, task, spec_dir, test_output)

    retry.assert_not_called()
    assert db.get_task(task.id).status is TaskStatus.PENDING
    assert db.get_task(impl.id).retry_count == before
    assert db.list_open_gates(spec.id) == []
    assert db.get_spec(spec.id).status is SpecStatus.EXECUTING


def test_a_real_red_run_that_mentions_the_vm_is_still_a_verdict(db, spec_and_task):
    """The negative control. A suite that ran and failed is a verdict even if
    a `[vm]` line rides along — DEV-705's rule: a test result outranks the
    prefix. Without this the fix could launder every real failure."""
    spec, task, spec_dir = spec_and_task
    output = ("[vm] phases: boot 12s, sync 3s, resolve 40s, test 90s\n"
              "Test case 'FooTests.test_bar()' failed on 'My Mac' (0.01 seconds)\n"
              "** TEST FAILED **\n")
    _, _, retry = _no_verdict_run(db, spec, task, spec_dir, output)
    retry.assert_called_once()
