"""Seam-tier fixtures (DEV-634).

Every knob the daemon reads from the environment at import is pinned here,
so a seam test means the same thing on the main tree (where the daemon's
import loads ``.env``) as in CI (where it does not). The pins are the
shipped defaults, not this box's overrides.
"""
from __future__ import annotations

import os

import pytest

# The daemon loads .env into os.environ at import (orchestrator_daemon.py:54).
# This directory collects before tests/test_*.py, so without care that import
# would be the suite's first and this box's .env — ADMIN_API_KEY included —
# would be what Config captures. Import Config first (the order the rest of
# the suite already relies on) and keep the daemon's .env out of the process
# environment: the seam tier pins every knob it needs below.
import coding_model_server.config  # noqa: F401  — capture Config before .env
_env_before = dict(os.environ)
for _k in set(os.environ) - set(_env_before):
    del os.environ[_k]
os.environ.update(_env_before)

from coding_model_autonomous import outcome, planner, retry_policy, settings  # noqa: E402
from coding_model_autonomous.db import Database  # noqa: E402

from seam_fakes import FakeModelServer, FakeRunner, Reply  # noqa: E402
from seam_harness import DAEMON_PATH, DAEMON_STUB  # noqa: E402
from coding_model_server.daemon import planning
from coding_model_server.daemon import build_check
from coding_model_server.daemon import implementer_stage
from coding_model_server.daemon import synthesis_stage

ROTATION = ["implementer", "deep_implementer", "ornith", "fast_implementer"]


@pytest.fixture(autouse=True)
def seam_env(monkeypatch):
    """Pin the daemon's env-derived globals to the shipped defaults."""
    # Optional phases.
    # DEV-440 made this default-OFF. The seam matrix still exercises the
    # stage, so it opts in explicitly rather than inheriting a default.
    monkeypatch.setattr(settings, "DESIGN_REVIEW_ENABLED", True)
    monkeypatch.setattr(settings, "DESIGN_REVIEW_MAX_REVISIONS", 1)
    monkeypatch.setattr(settings, "TESTABILITY_CHECK_ENABLED", True)
    # Implementer shape: single-call, whole-file unless a test arms edit mode.
    monkeypatch.setattr(settings, "DIFF_BASED_EDITS", False)
    monkeypatch.setattr(settings, "IMPLEMENTER_MODE", "auto")
    monkeypatch.setattr(settings, "MANIFEST_FILE_THRESHOLD", 8)
    # Token budgets: the shipped defaults, so max_tokens assertions hold on a
    # box whose .env raises them.
    for role, n in (("architect", 8000), ("implementer", 16000), ("reviewer", 16000)):
        monkeypatch.setitem(settings.ROLE_TO_MAX_TOKENS, role, n)
    monkeypatch.setattr(settings, "ARCHITECT_MAX_TOKENS", 8000)
    monkeypatch.setattr(settings, "IMPLEMENTER_MAX_TOKENS", 16000)
    monkeypatch.setattr(settings, "REVIEWER_MAX_TOKENS", 16000)
    monkeypatch.setattr(settings, "IMPLEMENTER_MAX_TOKENS_CEILING", 48000)
    monkeypatch.setattr(settings, "IMPLEMENTER_TOKENS_PER_FILE", 1500)
    monkeypatch.setattr(settings, "IMPLEMENTER_TOKENS_BASE", 4000)
    monkeypatch.setattr(settings, "DESIGN_REVIEW_MAX_TOKENS", 8000)
    # Budgets. MAX_RETRIES is imported by name into the daemon — pin both.
    monkeypatch.setattr(settings, "MAX_RETRIES", 5)
    monkeypatch.setattr(settings, "MAX_RETRIES", 5)
    monkeypatch.setattr(settings, "ARCHITECT_PARSE_RETRIES", 2)
    monkeypatch.setattr(settings, "REVIEWER_PARSE_RETRIES", 1)
    monkeypatch.setattr(planner, "PLANNER_PARSE_RETRIES", 1)
    monkeypatch.setattr(planning, "PLAN_VALIDATION_MAX_ROUNDS", 2)
    monkeypatch.setattr(implementer_stage, "BUILD_FAILURE_ARCHITECT_THRESHOLD", 1)
    # DEV-652: the runner-outage requeue is capped by outcome._CAPS now, not
    # by a local constant. NO_VERDICT_CAP is its env-derived fallback and the
    # tier already depends on the shipped 5 (the architect park asserts "x6").
    monkeypatch.setattr(outcome, "NO_VERDICT_CAP", 5)
    # DEV-631: also env-derived. Pinned to the shipped default so the
    # tier exercises the real contract; the rotation cases below opt out
    # explicitly, because truncating the walk is the whole point of it.
    monkeypatch.setattr(outcome, "INVARIANT_AGENTS", 2)
    # DEV-1115: drive() has no clock, so the existing-fetch outage backoff
    # would read as a stall. Zero it here; tests/test_runner_config_fault.py
    # covers the schedule itself.
    monkeypatch.setattr(outcome, "OUTAGE_BACKOFF_START", 0.0)
    monkeypatch.setattr(build_check, "BLOCK_ON_BUILD_WARNINGS", False)
    monkeypatch.setattr(planning, "ALLOW_UNREAD_FILE_MODIFICATION", False)
    # Agents, so assertions can name models.
    monkeypatch.setattr(settings, "ROLE_TO_AGENT", {
        "architect": "dense_architect", "implementer": "implementer",
        "reviewer": "reviewer"})
    monkeypatch.setattr(settings, "DESIGN_REVIEW_AGENT", "reviewer")
    monkeypatch.setattr(planner, "PLANNER_AGENT", "dense_architect")
    monkeypatch.setattr(synthesis_stage, "_SYNTHESIS_AGENT", "synthesizer")
    monkeypatch.setattr(retry_policy, "_IMPLEMENTER_ROTATION", list(ROTATION))
    # Delivery: no remote → skipped, never touches git.
    monkeypatch.delenv("AUTONOMOUS_DELIVERY_REMOTES", raising=False)
    yield


@pytest.fixture
def db(tmp_path):
    database = Database(db_path=tmp_path / "seam.sqlite",
                        workspace_root=tmp_path / "ws")
    yield database
    database.close_all()


@pytest.fixture
def model(monkeypatch) -> FakeModelServer:
    server = FakeModelServer().install(monkeypatch)
    # A single-call attempt that lacks a file asks for it in one follow-up
    # call (role per_file). By default that call answers with no file, so a
    # case about the charge that follows needs no script for it; a case about
    # the follow-up itself scripts per_file.
    server.always("per_file", Reply("I have nothing further to add."))
    return server


@pytest.fixture
def runner(monkeypatch) -> FakeRunner:
    return FakeRunner({DAEMON_PATH: DAEMON_STUB}).install(monkeypatch)


@pytest.fixture
def edit_mode(monkeypatch):
    """Arm diff-based edits (the DEV-581 / DEV-638 path)."""
    monkeypatch.setattr(settings, "DIFF_BASED_EDITS", True)
