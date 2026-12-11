"""DEV-1047: the default-isolation rules reach a spec that did not declare
`default_actor_isolation`, read from its Xcode project."""
import pytest

from coding_model_autonomous import languages
from coding_model_server.daemon import build_check, core

PBXPROJ = """
				SWIFT_APPROACHABLE_CONCURRENCY = YES;
				SWIFT_DEFAULT_ACTOR_ISOLATION = MainActor;
				SWIFT_VERSION = 6.0;
"""
TS = {"framework": "xcodebuild_test", "repo": "electric-sheep", "scheme": "ElectricSheep",
      "base_ref": "main"}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(build_check, "_derived_isolation", {})
    monkeypatch.setattr(build_check, "DERIVE_ACTOR_ISOLATION", True)


def _serve(monkeypatch, content, calls=None):
    def fetch(repo, paths, base_ref="HEAD", timeout=30, ref_state=None):
        if calls is not None:
            calls.append((repo, tuple(paths), base_ref))
        return ([(paths[0], content)], []) if content is not None else ([], ["unreachable"])
    monkeypatch.setattr(build_check.test_runner, "fetch_repo_files", fetch)


def _plan(monkeypatch, ts):
    monkeypatch.setattr(core, "_load_plan", lambda spec: {"test_strategy": ts})


def test_an_undeclared_spec_gets_the_projects_isolation_and_its_rules(monkeypatch):
    calls = []
    _serve(monkeypatch, PBXPROJ, calls)
    _plan(monkeypatch, dict(TS))
    ts = build_check._operator_test_strategy(object())
    assert ts["default_actor_isolation"] == "MainActor"
    assert calls == [("electric-sheep", ("ElectricSheep.xcodeproj/project.pbxproj",), "main")]
    assert "The TEST target is NOT default-isolated" in languages.render_target_rules(ts)


def test_the_project_is_read_once(monkeypatch):
    calls = []
    _serve(monkeypatch, PBXPROJ, calls)
    _plan(monkeypatch, dict(TS))
    for _ in range(3):
        build_check._operator_test_strategy(object())
    assert len(calls) == 1


def test_a_declared_value_is_never_overridden_or_looked_up(monkeypatch):
    calls = []
    _serve(monkeypatch, PBXPROJ, calls)
    _plan(monkeypatch, {**TS, "default_actor_isolation": "nonisolated"})
    assert build_check._operator_test_strategy(object())["default_actor_isolation"] == "nonisolated"
    assert calls == []


def test_a_project_without_the_setting_changes_nothing(monkeypatch):
    _serve(monkeypatch, "SWIFT_VERSION = 6.0;\n")
    _plan(monkeypatch, dict(TS))
    ts = build_check._operator_test_strategy(object())
    assert "default_actor_isolation" not in ts
    assert languages.render_target_rules(ts) == ""


def test_an_unreadable_project_changes_nothing_and_is_asked_again_later(monkeypatch):
    calls = []
    _serve(monkeypatch, None, calls)
    _plan(monkeypatch, dict(TS))
    assert "default_actor_isolation" not in build_check._operator_test_strategy(object())
    assert "default_actor_isolation" not in build_check._operator_test_strategy(object())
    assert len(calls) == 1                      # inside the retry window: one short wait
    monkeypatch.setattr(build_check, "_ISOLATION_RETRY_S", 0.0)
    _serve(monkeypatch, PBXPROJ, calls)
    assert build_check._operator_test_strategy(object())["default_actor_isolation"] == "MainActor"


def test_a_fetch_that_raises_is_an_unreadable_project(monkeypatch):
    def boom(*a, **k):
        raise OSError("tunnel down")
    monkeypatch.setattr(build_check.test_runner, "fetch_repo_files", boom)
    _plan(monkeypatch, dict(TS))
    assert "default_actor_isolation" not in build_check._operator_test_strategy(object())


@pytest.mark.parametrize("ts", [
    {**TS, "framework": "swift_test"},          # a package has no project file
    {k: v for k, v in TS.items() if k != "scheme"},
    {k: v for k, v in TS.items() if k != "repo"},
])
def test_only_an_xcode_spec_with_a_repo_and_scheme_is_looked_up(monkeypatch, ts):
    calls = []
    _serve(monkeypatch, PBXPROJ, calls)
    _plan(monkeypatch, ts)
    assert "default_actor_isolation" not in build_check._operator_test_strategy(object())
    assert calls == []


def test_the_switch_turns_it_off(monkeypatch):
    calls = []
    _serve(monkeypatch, PBXPROJ, calls)
    _plan(monkeypatch, dict(TS))
    monkeypatch.setattr(build_check, "DERIVE_ACTOR_ISOLATION", False)
    assert "default_actor_isolation" not in build_check._operator_test_strategy(object())
    assert calls == []
