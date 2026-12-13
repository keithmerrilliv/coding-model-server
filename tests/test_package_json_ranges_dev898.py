"""DEV-898: the package.json normalizer pins what an attempt added and keeps
the ranges the repository already had.

On keithmerrill.com's first pipeline run the spec gave package.json as the
site's existing file plus a test script and four devDependencies. The
normalizer stripped every caret, fifteen of them, including the site's own
runtime dependencies, so the delivered branch would have changed a dependency
policy nobody asked to change. Pinning is for reproducible installs of what a
change introduces; a range already at the base ref is the repository's.
"""
import json

from coding_model_autonomous import languages, prompts
from coding_model_autonomous.models import SpecStatus
from coding_model_autonomous.context import SpecContext
from coding_model_autonomous.normalize import normalize_boilerplate
from coding_model_server.daemon import build_check

BASE = json.dumps({
    "name": "site",
    "scripts": {"build": "next build"},
    "dependencies": {"@react-three/drei": "^10.7.7", "three": "^0.183.2",
                     "next": "16.5.1"},
    "devDependencies": {"typescript": "^5", "@types/react": "^19"},
}, indent=2) + "\n"


def _with(dependencies=None, dev=None):
    data = json.loads(BASE)
    data["scripts"]["test"] = "vitest run"
    data["dependencies"].update(dependencies or {})
    data["devDependencies"].update(dev or {})
    return json.dumps(data, indent=2) + "\n"


def _deps(content):
    data = json.loads(content)
    return data["dependencies"], data["devDependencies"]


def _normalize(content, base=BASE):
    out, notes = normalize_boilerplate([("package.json", content)],
                                       {"package.json": base} if base else None)
    return dict(out)["package.json"], notes


class TestAgainstTheRepositoryVersion:
    def test_only_the_added_dependency_is_pinned(self):
        out, notes = _normalize(_with(dev={"vitest": "^3.2.4"}))
        deps, dev = _deps(out)
        assert dev["vitest"] == "3.2.4"
        assert deps["@react-three/drei"] == "^10.7.7" and deps["three"] == "^0.183.2"
        assert dev["typescript"] == "^5" and dev["@types/react"] == "^19"
        assert notes == ["package.json: pinned 1 dependency range(s) to exact versions"]

    def test_a_verbatim_file_with_an_exact_addition_is_left_byte_identical(self):
        content = _with(dev={"vitest": "3.2.4"})
        out, notes = _normalize(content)
        assert out == content and notes == []

    def test_a_range_the_model_stripped_is_put_back(self):
        # Rule 11 used to tell the model to pin everything, and a model that
        # still does must not change the repository's policy.
        data = json.loads(_with(dev={"vitest": "3.2.4"}))
        data["dependencies"]["@react-three/drei"] = "10.7.7"
        data["devDependencies"]["typescript"] = "5"
        out, notes = _normalize(json.dumps(data, indent=2) + "\n")
        deps, dev = _deps(out)
        assert deps["@react-three/drei"] == "^10.7.7" and dev["typescript"] == "^5"
        assert notes == ["package.json: kept 2 dependency spec(s) as the "
                         "repository has them"]

    def test_a_version_the_attempt_moved_is_the_attempts_and_is_pinned(self):
        out, notes = _normalize(_with(dependencies={"three": "^0.190.0"}))
        assert _deps(out)[0]["three"] == "0.190.0"
        assert "pinned 1" in notes[0]

    def test_both_at_once_are_both_reported(self):
        data = json.loads(_with(dev={"vitest": "^3.2.4"}))
        data["dependencies"]["three"] = "0.183.2"
        out, notes = _normalize(json.dumps(data, indent=2) + "\n")
        deps, dev = _deps(out)
        assert deps["three"] == "^0.183.2" and dev["vitest"] == "3.2.4"
        assert notes == ["package.json: pinned 1 dependency range(s) to exact "
                         "versions; kept 1 dependency spec(s) as the "
                         "repository has them"]

    def test_a_dependency_moved_between_groups_is_the_attempts(self):
        # `typescript` is a devDependency in the repository; listed as a
        # runtime dependency it is a new entry there.
        out, _ = _normalize(_with(dependencies={"typescript": "^5"}))
        assert _deps(out)[0]["typescript"] == "5"

    def test_a_new_project_is_pinned_as_before(self):
        out, notes = _normalize(_with(dev={"vitest": "^3.2.4"}), base=None)
        deps, dev = _deps(out)
        assert deps["three"] == "0.183.2" and dev["typescript"] == "5"
        assert dev["vitest"] == "3.2.4"
        assert "pinned 5 dependency range(s)" in notes[0]

    def test_an_unreadable_repository_version_pins_as_before(self):
        out, _ = _normalize(_with(), base="{ not json")
        assert _deps(out)[0]["three"] == "0.183.2"

    def test_another_files_base_is_not_used(self):
        out, _ = normalize_boilerplate(
            [("web/package.json", _with())], {"package.json": BASE})
        assert _deps(dict(out)["web/package.json"])[0]["three"] == "0.183.2"

    def test_a_base_changes_nothing_for_other_languages(self):
        swift = "struct A { let d = Date() }\n"
        with_base = languages.normalize_file("A.swift", swift, "struct A {}\n")
        assert with_base == languages.normalize_file("A.swift", swift)


class TestTheDaemonSuppliesTheBase:
    def _spec(self, db):
        spec = db.create_spec(title="demo", source_md_path="spec.md")
        db.update_spec_status(spec.id, SpecStatus.EXECUTING, normalized_yaml="")
        task = db.create_task(spec_id=spec.id, agent="implementer",
                              role="implementer", title="build")
        return db.get_spec(spec.id), task

    def test_the_persisted_context_is_the_base(self, db):
        spec, task = self._spec(db)
        SpecContext(spec_id=spec.id, repo="site", base_ref="main",
                    candidates=["package.json"], declared=[], protected_paths=[],
                    editable={"package.json": BASE}).save(db.spec_dir(spec.id))
        out = build_check._normalize_generated_files(
            db, spec, task, [("package.json", _with(dev={"vitest": "^3.2.4"}))],
            "implementer")
        deps, dev = _deps(dict(out)["package.json"])
        assert deps["three"] == "^0.183.2" and dev["vitest"] == "3.2.4"

    def test_without_a_context_every_range_is_pinned(self, db):
        spec, task = self._spec(db)
        out = build_check._normalize_generated_files(
            db, spec, task, [("package.json", _with())], "implementer")
        assert _deps(dict(out)["package.json"])[0]["three"] == "0.183.2"


class TestThePromptsAgree:
    def test_the_implementer_is_told_to_pin_what_it_adds_and_keep_the_rest(self):
        rule = prompts.IMPLEMENTER_SYSTEM_PROMPT
        assert "pin every dependency you ADD to an exact version" in rule
        assert "stays exactly as that file has it, range included" in rule

    def test_the_reviewer_does_not_fail_a_range_the_repository_had(self):
        rule = prompts.REVIEWER_SYSTEM_PROMPT
        assert ("range on a dependency this change ADDED fails"
                in " ".join(rule.split()))
        assert "is NOT a finding" in rule
        assert "`^`, `~`, `>=` ranges all fail" not in rule
