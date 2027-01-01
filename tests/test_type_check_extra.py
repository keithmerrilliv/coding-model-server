"""Extra checks for behaviours the given suite does not pin down directly:
running nothing when the check does not apply, warning on an unjudged run,
and putting `node_modules` back after the base run however it ends.
"""
import logging
from contextlib import contextmanager

import pytest

from coding_model_autonomous import type_check as tc


def _make_tree(tmp_path, *, compiler=True):
    tree = tmp_path / "tree"
    (tree / "src").mkdir(parents=True)
    (tree / "tsconfig.json").write_text("{}\n")
    (tree / "src" / "a.ts").write_text("const a = 1\n")
    if compiler:
        (tree / tc.COMPILER).parent.mkdir(parents=True)
        (tree / tc.COMPILER).write_text("")
    return tree


def _patch_checkout(monkeypatch, tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    (base / "tsconfig.json").write_text("{}\n")

    @contextmanager
    def fake(source, sha, purpose):
        assert purpose == "types"
        yield base

    monkeypatch.setattr(tc.checkout, "checked_out", fake)
    return base


def test_check_without_applicability_runs_nothing(tmp_path):
    tree = _make_tree(tmp_path, compiler=False)
    calls = []

    def run(cmd, folder):
        calls.append((cmd, folder))
        return False, "src/a.ts(1,7): error TS2322: Bad."

    assert tc.check(tree, "source", "sha", run) == (True, "")
    assert calls == []


def test_unjudged_first_run_logs_a_warning_and_opens_no_base(tmp_path, monkeypatch, caplog):
    tree = _make_tree(tmp_path)

    def forbidden(source, sha, purpose):
        raise AssertionError("no base checkout for an unjudged first run")

    monkeypatch.setattr(tc.checkout, "checked_out", forbidden)

    def run(cmd, folder):
        assert cmd == [tc.COMPILER, "--noEmit", "--pretty", "false"]
        return False, "Killed"

    with caplog.at_level(logging.WARNING, logger="orchestrator.test_runner"):
        ok, text = tc.check(tree, "source", "sha", run)
    assert ok
    assert text.startswith("[type check] could not be judged")
    assert "[type check] could not be judged" in caplog.text


def test_unjudged_base_run_restores_node_modules(tmp_path, monkeypatch):
    tree = _make_tree(tmp_path)
    base = _patch_checkout(monkeypatch, tmp_path)

    def run(cmd, folder):
        assert (folder / tc.COMPILER).exists()
        if folder == base:
            return False, "Killed"
        return False, "src/a.ts(1,7): error TS2322: Bad."

    ok, text = tc.check(tree, "source", "sha", run)
    assert ok
    assert text.startswith("[type check] the repository alone could not be judged")
    assert (tree / tc.COMPILER).exists()
    assert not (base / tc.COMPILER).exists()


def test_base_run_exception_still_restores_node_modules(tmp_path, monkeypatch):
    tree = _make_tree(tmp_path)
    base = _patch_checkout(monkeypatch, tmp_path)

    def run(cmd, folder):
        if folder == base:
            raise RuntimeError("boom")
        return False, "src/a.ts(1,7): error TS2322: Bad."

    with pytest.raises(RuntimeError, match="boom"):
        tc.check(tree, "source", "sha", run)
    assert (tree / tc.COMPILER).exists()
    assert not (base / tc.COMPILER).exists()
