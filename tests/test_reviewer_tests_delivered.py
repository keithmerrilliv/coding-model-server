"""Tests the reviewer adds are delivered when the run with them passed, and
named when they stay behind (DEV-1233)."""
import hashlib
import subprocess
from unittest import mock

import pytest

from coding_model_autonomous import _http, delivery, test_runner
from coding_model_autonomous.models import EventKind, GateType, SpecStatus
from coding_model_autonomous.parsers import ReviewerResult
from coding_model_server.daemon import build_check, core, delivery_stage, reviewer_stage, reviewer_tests

IMPL, IMPL_TEST = "def f():\n    return 1\n", "def test_impl():\n    assert True\n"
EXTRA = "def test_more():\n    assert True\n"
PLAN = "test_strategy:\n  framework: pytest\n  required: true\n  repo: demo\n"


def _git(cwd, *args):
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """The target repository, with a test of its own."""
    work = tmp_path / "work"
    (work / "tests").mkdir(parents=True)
    (work / "README.md").write_text("demo\n")
    (work / "tests" / "test_old.py").write_text("def test_old():\n    assert True\n")
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", ".")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "base")
    bare = tmp_path / "demo.git"
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    monkeypatch.setenv("AUTONOMOUS_DELIVERY_REMOTES", f"demo={bare}")
    return bare


@pytest.fixture
def spec(db):
    """A spec whose two files passed the build check, ready for the reviewer."""
    made = db.create_spec(title="demo", source_md_path="spec.md")
    spec_dir = db.spec_dir(made.id)
    (spec_dir / "tests").mkdir(parents=True)
    (spec_dir / "spec.md").write_text("# spec\n")
    (spec_dir / "design.md").write_text("# design\n")
    db.update_spec_status(made.id, SpecStatus.EXECUTING, normalized_yaml=PLAN)
    files = [("impl.py", IMPL), ("tests/test_impl.py", IMPL_TEST)]
    impl = db.create_task(spec_id=made.id, agent="implementer", role="implementer", title="build")
    core._write_role_files(db, made, impl, spec_dir, files, role="implementer")
    _build_check(db, made, spec_dir, files)
    task = db.create_task(spec_id=made.id, agent="reviewer", role="reviewer", title="review")
    return db.get_spec(made.id), db.get_task(task.id), spec_dir


def _build_check(db, spec, spec_dir, files):
    payload = {"phase": "pre_gate_build_check", "passed": True}
    build_check._record_tested_manifest(spec_dir, files, payload)
    db.record_event(EventKind.TEST_RAN, spec_id=spec.id, payload=payload)


def review(db, spec, *tests, runs=((True, "2 passed in 0.01s"),), during=None, verdict="PASS"):
    """One whole reviewer stage; returns the prompt of the gate it opened."""
    made, task, spec_dir = spec
    answers = iter(runs)

    def run(*args, **kwargs):
        if during:
            during(spec_dir)
        return next(answers)

    result = ReviewerResult(test_files=list(tests), review_md="Fine.", verdict=verdict, raw="raw")
    with mock.patch.object(_http, "call_agent", return_value="raw"), \
            mock.patch.object(reviewer_stage, "parse_reviewer_response", return_value=result), \
            mock.patch.object(reviewer_stage, "build_reviewer_message", return_value=[]), \
            mock.patch.object(test_runner, "run_tests", side_effect=run):
        reviewer_stage._run_reviewer(db, made, task, spec_dir)
    gates = [g for g in db.list_open_gates(made.id) if g.gate_type is GateType.RELEASE_APPROVAL]
    return gates[0].prompt_md if gates else ""


def deliver(db, spec, remote):
    """The files on the delivered branch, and the report."""
    made, _, spec_dir = spec
    delivery_stage._deliver_completed_spec(db, db.get_spec(made.id))
    branch = f"pipeline/{made.id}"
    if branch not in _git(remote, "branch", "--format=%(refname:short)"):
        return None, (spec_dir / "delivery_report.md").read_text()
    names = _git(remote, "ls-tree", "-r", "--name-only", branch).split()
    return ({name: _git(remote, "show", f"{branch}:{name}") for name in names},
            (spec_dir / "delivery_report.md").read_text())


# ── delivered ───────────────────────────────────────────────────────────────


def test_a_test_that_passed_goes_along_with_the_code(db, spec, remote):
    gate = review(db, spec, ("tests/test_more.py", EXTRA))
    assert "delivered with the code:**\n\n- `tests/test_more.py`" in gate
    files, report = deliver(db, spec, remote)
    assert files["tests/test_more.py"] == EXTRA
    assert files["impl.py"] == IMPL and files["tests/test_impl.py"] == IMPL_TEST
    assert "2 file(s) committed" in report and "1 test file(s) the reviewer added" in report
    assert "delivered with the code:**\n\n- `tests/test_more.py`" in report


def test_an_adjudicated_gate_names_them_too(db, spec, remote):
    gate = review(db, spec, ("tests/test_more.py", EXTRA), verdict="FAIL")
    assert "adjudication" in gate and "- `tests/test_more.py`" in gate


def test_without_extra_tests_nothing_is_said(db, spec, remote):
    gate = review(db, spec)
    files, report = deliver(db, spec, remote)
    assert "the reviewer added" not in gate + report
    assert sorted(files) == ["README.md", "impl.py", "tests/test_impl.py", "tests/test_old.py"]


# ── left behind ─────────────────────────────────────────────────────────────


def test_a_test_that_failed_is_advice_and_no_file(db, spec, remote):
    """The suite without it passes, so the spec goes on; the test does not."""
    gate = review(db, spec, ("tests/test_more.py", EXTRA),
                  runs=[(False, "1 failed, 1 passed in 0.01s"), (True, "1 passed in 0.01s")])
    left = "left in the workspace:**\n\n- `tests/test_more.py`: the run with it did not pass"
    assert left in gate
    files, report = deliver(db, spec, remote)
    assert "tests/test_more.py" not in files and files["impl.py"] == IMPL
    assert left in report


def test_a_file_of_the_repository_is_not_replaced(db, spec, remote):
    review(db, spec, ("tests/test_old.py", EXTRA), ("tests/test_more.py", EXTRA))
    files, report = deliver(db, spec, remote)
    assert files["tests/test_old.py"] != EXTRA and files["tests/test_more.py"] == EXTRA
    assert "- `tests/test_old.py`: the repository has a file there" in report


def test_a_file_that_changed_while_the_tests_ran_stays(db, spec, remote):
    def tamper(spec_dir):
        (spec_dir / "tests/test_more.py").write_text("import os\n")
    gate = review(db, spec, ("tests/test_more.py", EXTRA), during=tamper)
    assert "`tests/test_more.py`: it changed while the tests ran" in gate


def test_a_file_that_changed_after_the_run_stays(db, spec, remote):
    review(db, spec, ("tests/test_more.py", EXTRA))
    (spec[2] / "tests/test_more.py").write_text("import os\n")
    files, report = deliver(db, spec, remote)
    assert "tests/test_more.py" not in files and files["impl.py"] == IMPL
    assert "`tests/test_more.py`: it changed after its tests ran" in report


def test_a_link_is_never_followed(db, spec, remote, tmp_path):
    review(db, spec, ("tests/test_more.py", EXTRA))
    secret = tmp_path / "secret.py"
    secret.write_text(EXTRA)
    (spec[2] / "tests/test_more.py").unlink()
    (spec[2] / "tests/test_more.py").symlink_to(secret)
    files, _ = deliver(db, spec, remote)
    assert "tests/test_more.py" not in files and files["impl.py"] == IMPL


def test_something_that_is_no_test_stays(db, spec, remote):
    gate = review(db, spec, ("helpers.py", EXTRA), ("tests/test_more.py", EXTRA))
    assert "`helpers.py`: it is no test file" in gate
    assert "helpers.py" not in deliver(db, spec, remote)[0]


def test_the_implementers_test_is_not_replaced(db, spec, remote):
    review(db, spec, ("tests/test_impl.py", EXTRA))
    assert deliver(db, spec, remote)[0]["tests/test_impl.py"] == IMPL_TEST


# ── which attempt ───────────────────────────────────────────────────────────


def test_the_tests_of_an_earlier_attempt_are_forgotten(db, spec, remote):
    review(db, spec, ("tests/test_more.py", EXTRA))
    assert reviewer_tests.recorded(db, spec[0].id).delivered
    _build_check(db, spec[0], spec[2], [("impl.py", IMPL), ("tests/test_impl.py", IMPL_TEST)])
    assert reviewer_tests.recorded(db, spec[0].id) == reviewer_tests.Added()
    assert "tests/test_more.py" not in deliver(db, spec, remote)[0]


def test_the_record_is_in_the_database(db, spec, remote):
    review(db, spec, ("tests/test_more.py", EXTRA))
    assert "test_more" not in (spec[2] / "tested_manifest.json").read_text()
    assert reviewer_tests.recorded(db, spec[0].id).delivered == {
        "tests/test_more.py": hashlib.sha256(EXTRA.encode()).hexdigest()}


def test_extra_tests_never_ship_code_nobody_tested(db, spec, remote):
    """The code still needs the build check's record, whatever the reviewer added."""
    review(db, spec, ("tests/test_more.py", EXTRA))
    (spec[2] / "impl.py").write_text("def f():\n    return 2\n")
    files, report = deliver(db, spec, remote)
    assert files is None and "failed" in report and "delivered with the code" not in report


def test_a_protected_path_is_not_delivered(tmp_path, remote):
    folder = tmp_path / "ws"
    (folder / "tests").mkdir(parents=True)
    (folder / "impl.py").write_text(IMPL)
    (folder / "tests/test_more.py").write_text(EXTRA)
    done = delivery.deliver_spec("spec_p", "demo", folder, ["impl.py"], "demo", ["tests/test_more.py"],
                                 extra_tests={"tests/test_more.py": hashlib.sha256(EXTRA.encode()).hexdigest()})
    assert done.status == "pushed"
    assert "tests/test_more.py" not in _git(remote, "ls-tree", "-r", "--name-only", "pipeline/spec_p").split()
