"""Client tool-handler hardening (DEV-1004).

Four defects in the interactive client's tool handlers:

  * SEC-7  live credential stores were missing from the protected-path list;
  * SEC-3  GREP / LIST_DIR / GLOB / INGEST_PDF never ran the protected-path
           gate that READ_FILE runs;
  * SEC-6  the REMOTE_EXEC auto-approve gate let git global options (-c, -C,
           --git-dir, ...) and writing/exec flags (rg --pre, sort -o, ...)
           through, and skipped attached short-flag path values;
  * BUG-8  the CONFIDENCE-marker sanitizer deleted ordinary identifiers.
"""
import logging
import os

import pytest

from coding_model_server import tool_handlers as th
from coding_model_server.tool_handlers.safety import _is_protected_path
from coding_model_server.tool_state import state


@pytest.fixture(autouse=True)
def configured(monkeypatch, tmp_path):
    class _Cfg:
        CHUNK_THRESHOLD = 1_000_000
        CHUNK_SIZE = 100_000
        CHUNK_OVERLAP = 200
        ALLOW_SHELL_MODE = True

    th.configure(
        config=_Cfg(),
        colors={k: "" for k in (
            "BLUE", "GREEN", "RED", "FAIL", "WARNING", "CYAN", "YELLOW",
            "BOLD", "ENDC", "DIM", "MAGENTA",
        )},
        print_colored_fn=lambda *a, **k: None,
        logger_inst=logging.getLogger("test"),
        temp_tracker={"add": lambda p: None},
        external_handlers={},
        permission_mode="yolo",
        verbose_mode=False,
    )
    monkeypatch.setenv("ALLOW_REMOTE_EXEC_YOLO", "1")
    monkeypatch.delenv("EXTRA_AUTO_APPROVE_COMMANDS", raising=False)
    th.reset_write_counts()
    ok, _ = th.set_workspace(str(tmp_path))
    assert ok
    yield
    state.workspace_root = None


# ── SEC-7: credential stores are protected ───────────────────────────────────

@pytest.mark.parametrize("path", [
    "~/.claude/.credentials.json",
    "~/.config/gh/hosts.yml",
    "~/.config/coding-model-server/delivery_deploy_key",
    "~/.config/coding-model-server/delivery_deploy_key_centipede",
    "~/.config/coding-model-server/env-backups/2026-12-01.env",
    "~/.config/coding-model-runner/token",
    "~/.config/coding-model-server/.env",
    "/srv/app/.env.bak-20261205-cors",
    "/srv/app/.env.bak.20261205",
    "/srv/app/env-backups/old",
])
def test_credential_stores_are_protected(path):
    protected, reason = _is_protected_path(path)
    assert protected, f"{path} should be protected"
    assert reason


@pytest.mark.parametrize("path", [
    "/srv/app/.envrc_notes.md",
    "/srv/app/environment.py",
    "/srv/app/docs/backup.md",
    "~/.config/ghostty/config",
    "~/.claude-notes/todo.md",
])
def test_credential_store_entries_do_not_over_match(path):
    protected, reason = _is_protected_path(path)
    assert not protected, f"{path} wrongly protected ({reason})"
