"""DEV-1066: a role is shown the tree its work is tested on, and ESLint
RuleTester cases are tests the counter and the citation guard can see."""
import subprocess
from pathlib import Path

import pytest

from coding_model_autonomous import context, parsers, test_runner
from coding_model_autonomous.languages.javascript import count_js_tests


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def mirror(tmp_path, monkeypatch):
    """A bare delivery repository two commits deep, registered as `site`."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "vitest.config.ts").write_text("include: ['src/**/*.test.ts']\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "one")
    old = _git(work, "rev-parse", "HEAD")
    (work / "vitest.config.ts").write_text(
        "include: ['src/**/*.test.ts', 'evals/**/*.test.ts']\n")
    _git(work, "commit", "-q", "-am", "two")
    bare = tmp_path / "site.git"
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    monkeypatch.setenv("AUTONOMOUS_DELIVERY_REMOTES", f"site={bare}")
    return bare, old, _git(work, "rev-parse", "HEAD")


def _runner_must_not_be_asked(monkeypatch):
    def post(*_a, **_k):
        raise AssertionError("the Mac runner was asked")
    monkeypatch.setattr(test_runner._SESSION, "post", post)


def test_a_vitest_repo_with_a_local_delivery_remote_is_tested_there(mirror):
    bare, _old, _new = mirror
    assert test_runner.tested_repository("site", "vitest") == str(bare)
    assert test_runner.tested_repository("site", "jest") == str(bare)


def test_other_frameworks_and_unregistered_repos_are_tested_elsewhere(mirror):
    assert test_runner.tested_repository("site", "swift_test") is None
    assert test_runner.tested_repository("site", None) is None
    assert test_runner.tested_repository("elsewhere", "vitest") is None
    assert test_runner.tested_repository(None, "vitest") is None


def test_the_read_is_served_from_the_delivery_repository(mirror, monkeypatch):
    bare, _old, new = mirror
    _runner_must_not_be_asked(monkeypatch)
    state: dict = {}
    files, problems = test_runner.fetch_repo_files(
        "site", ["vitest.config.ts", "absent.ts"], base_ref="main",
        ref_state=state, framework="vitest")
    assert dict(files)["vitest.config.ts"].count("evals/**/*.test.ts") == 1
    assert len(problems) == 1 and problems[0].startswith("absent.ts:")
    assert state["source"] == "delivery" and state["in_sync"] is True
    assert state["local_sha"] == new and state["remote"] == str(bare)


def test_without_the_framework_the_runner_is_still_asked(mirror, monkeypatch):
    asked = []

    class Answer:
        status_code = 200

        @staticmethod
        def json():
            return {"files": [{"path": "a.swift", "content": "x"}]}

    def post(url, **_k):
        asked.append(url)
        return Answer()
    monkeypatch.setattr(test_runner._SESSION, "post", post)
    files, _problems = test_runner.fetch_repo_files("site", ["a.swift"], base_ref="main")
    assert files == [("a.swift", "x")] and len(asked) == 1


def _plan(framework: str) -> dict:
    return {"test_strategy": {"repo": "site", "base_ref": "main",
                              "framework": framework},
            "phases": [{"files": ["vitest.config.ts"]}]}


def test_assemble_reads_the_tested_tree_whatever_reader_it_was_given(
        mirror, monkeypatch, tmp_path):
    """The stale-clone case itself: the supplied reader answers with the old
    file, and the context still holds the delivery repository's."""
    _bare, _old, new = mirror
    _runner_must_not_be_asked(monkeypatch)

    def stale(repo, paths, base_ref, **_k):
        return [(p, "include: ['src/**/*.test.ts']\n") for p in paths], []

    spec_md = "## Files\n\nModify `vitest.config.ts`.\n"
    ctx, fetched = context.assemble(
        spec_id="spec_x", spec_dir=None, plan=_plan("vitest"), spec_md=spec_md,
        role="implementer", extra_candidates=["vitest.config.ts"], fetch=stale)
    assert fetched
    assert "evals/**/*.test.ts" in ctx.editable["vitest.config.ts"]
    assert ctx.ref_state["local_sha"] == new and ctx.framework == "vitest"
    files, _problems = ctx.reader()(["vitest.config.ts"])
    assert "evals/**/*.test.ts" in dict(files)["vitest.config.ts"]


def test_assemble_keeps_the_supplied_reader_for_a_runner_tested_repo(mirror):
    calls = []

    def runner(repo, paths, base_ref, **_k):
        calls.append(list(paths))
        return [(p, "from the runner") for p in paths], []

    ctx, _fetched = context.assemble(
        spec_id="spec_x", spec_dir=None, plan=_plan("swift_test"),
        spec_md="", role="implementer",
        extra_candidates=["vitest.config.ts"], fetch=runner)
    assert calls and ctx.editable["vitest.config.ts"] == "from the runner"


def test_a_context_saved_before_the_framework_field_still_loads(tmp_path):
    ctx = context.SpecContext.empty("spec_x", repo="site")
    ctx.save(tmp_path)
    import json
    path = tmp_path / context.CONTEXT_FILE
    data = json.loads(path.read_text())
    del data["framework"]
    path.write_text(json.dumps(data))
    loaded = context.SpecContext.load(tmp_path)
    assert loaded is not None and loaded.framework is None


# ── RuleTester ───────────────────────────────────────────────────────────────

RULE_TEST = """\
import { RuleTester } from 'eslint';
import plugin from './no-loose-import.js';

RuleTester.describe = describe;
RuleTester.it = it;

const tester = new RuleTester({ languageOptions: { ecmaVersion: 2022 } });

tester.run('no-loose-import', plugin.rules['no-loose-import'], {
  valid: [
    {
      name: 'V1: the guard may import it',
      code: "import a from './a';",
    },
    { code: "import b from './b';" },
  ],
  invalid: [
    {
      name: "B1: a sibling's relative import",
      code: "import c from '../c';",
      errors: [{ messageId: 'loose' }],
    },
  ],
});
"""
PATH = "tools/no-loose-import.test.ts"


def test_rule_tester_cases_are_counted():
    assert count_js_tests(RULE_TEST) == 3


def test_a_code_property_outside_a_rule_tester_file_is_not_a_test():
    assert count_js_tests("const snippet = {\n  code: 'x',\n};\n") == 0


def test_it_calls_and_cases_in_one_file_are_both_counted():
    assert count_js_tests(RULE_TEST + "\nit('loads the plugin', () => {});\n") == 4


def _bad(evidence: str, content: str = RULE_TEST) -> list:
    return parsers._unresolvable_citations(evidence, [(PATH, content)])


def test_a_case_cited_by_its_name_resolves():
    assert _bad(f"- C1 → {PATH}::V1: the guard may import it") == []
    assert _bad(f"- C2 → {PATH}::\"B1: a sibling's relative import\"") == []


def test_a_citation_of_the_run_call_is_left_alone():
    assert _bad(f"- C1 → {PATH}::tester.run invalid cases B1,B2") == []
    assert _bad(f"- C9 → {PATH}::second tester.run valid/invalid N1,N2") == []


def test_a_case_the_file_does_not_hold_is_still_unresolved():
    assert _bad(f"- C1 → {PATH}::V7: something never written") == [
        f"{PATH}::V7: something never written"]


def test_a_run_call_on_a_receiver_the_file_does_not_have_is_unresolved():
    assert _bad(f"- C1 → {PATH}::other.run invalid cases") != []
    assert _bad(f"- C1 → {PATH}::mytester.run invalid cases") != []


def test_a_file_without_rule_tester_gains_nothing():
    plain = "const tester = makeThing();\ntester.run('x');\nconst o = { name: 'V1' };\n"
    assert _bad(f"- C1 → {PATH}::tester.run cases", plain) != []
    assert _bad(f"- C1 → {PATH}::V1", plain) != []
