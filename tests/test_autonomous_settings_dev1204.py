"""DEV-1204 — coding-model-autonomous reads its settings when it starts, not when it is imported."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from coding_model_client import autonomous

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
SETTINGS = ("CODING_MODEL_SERVER_IP", "CODING_MODEL_SERVER_PORT", "ADMIN_API_KEY")

ENV_BODY = (
    "CODING_MODEL_SERVER_IP=10.0.0.7\n"
    "CODING_MODEL_SERVER_PORT=6001\n"
    "ADMIN_API_KEY=from-file\n"
)


@pytest.fixture
def clean_settings(monkeypatch):
    """Start every settings test with the three variables unset.

    `load_dotenv` writes into `os.environ`, and `delenv` on a variable that is
    not set records nothing, so the value it writes would outlive the test.
    Each variable is set first and then deleted, which makes monkeypatch put
    the original value back at the end of the test.
    """
    for name in SETTINGS:
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def env_file(tmp_path, clean_settings):
    path = tmp_path / ".env"
    path.write_text(ENV_BODY, encoding="utf-8")
    clean_settings.setattr(autonomous, "ENV_FILE", path)
    return path


class _StandInArgs:
    def func(self, args):
        return (autonomous._base_url(), autonomous._headers())


class _StandInParser:
    def parse_args(self, argv):
        return _StandInArgs()


@pytest.fixture
def stand_in_parser(clean_settings):
    clean_settings.setattr(autonomous, "_build_parser", _StandInParser)


def test_import_loads_no_file():
    script = (
        "import dotenv\n"
        "def _boom(*args, **kwargs):\n"
        "    raise AssertionError('load_dotenv ran at import time')\n"
        "dotenv.load_dotenv = _boom\n"
        "import coding_model_client.autonomous\n"
        "assert coding_model_client.autonomous.ENV_FILE is not None\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": str(SRC_DIR)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_main_reads_the_env_file(env_file, stand_in_parser):
    url, headers = autonomous.main([])
    assert url == "http://10.0.0.7:6001"
    assert headers["X-Admin-Key"] == "from-file"


def test_environment_wins_over_the_file(env_file, stand_in_parser, clean_settings):
    clean_settings.setenv("ADMIN_API_KEY", "from-environment")
    url, headers = autonomous.main([])
    assert url == "http://10.0.0.7:6001"
    assert headers["X-Admin-Key"] == "from-environment"


def test_defaults_without_a_file(clean_settings):
    clean_settings.setattr(autonomous, "ENV_FILE", Path("/nonexistent/dev-1204/.env"))
    assert autonomous._base_url() == "http://127.0.0.1:5000"
    assert "X-Admin-Key" not in autonomous._headers()


def test_setting_changed_after_import_is_used(clean_settings):
    assert autonomous._base_url().endswith(":5000")
    clean_settings.setenv("CODING_MODEL_SERVER_PORT", "7002")
    assert autonomous._base_url().endswith(":7002")
