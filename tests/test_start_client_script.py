"""DEV-1168: bin/start-client.sh hands the client the admin key, and only that.

The script loads ~/.config/coding-model-server/.env in preference to the
repository's .env. On a host where the key is in the repository's file, the
client started without one and every message was refused with a 401.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "start-client.sh"
SEEN = ("ADMIN_API_KEY", "ALLOW_SHELL_MODE", "ALLOW_ALL", "OTHER_API_KEY", "FROM_CONFIG")


@pytest.fixture
def start(tmp_path):
    """Run a copy of the script in a tree of its own, with a stand-in for
    python that reports what the client would have been given."""
    repo, home = tmp_path / "repo", tmp_path / "home"
    (repo / "bin").mkdir(parents=True)
    (repo / "venv" / "bin").mkdir(parents=True)
    (home / ".config" / "coding-model-server").mkdir(parents=True)
    shutil.copy(SCRIPT, repo / "bin")
    python = repo / "venv" / "bin" / "python3"
    python.write_text("#!/bin/bash\n" + "".join(
        f'printf "SEEN %s=%s\\n" {name} "${{{name}-<unset>}}"\n' for name in SEEN)
        + 'printf "ARGS %s\\n" "$*"\n')
    python.chmod(0o755)

    def run(config=None, repo_env=None, env=None, args=()):
        if config is not None:
            (home / ".config" / "coding-model-server" / ".env").write_text(config)
        if repo_env is not None:
            (repo / ".env").write_text(repo_env)
        proc = subprocess.run(["bash", str(repo / "bin" / "start-client.sh"), *args],
                              capture_output=True, text=True, timeout=20,
                              env={"HOME": str(home), "PATH": os.environ["PATH"], **(env or {})})
        assert proc.returncode == 0, proc.stderr
        seen = dict(line[5:].split("=", 1) for line in proc.stdout.splitlines()
                    if line.startswith("SEEN "))
        return seen, proc
    return run


REPO_ENV = "ADMIN_API_KEY=repo-key\nALLOW_SHELL_MODE=true\nALLOW_ALL=true\nOTHER_API_KEY=secret\n"


def test_the_key_comes_from_the_repository_when_the_config_file_has_none(start):
    seen, proc = start(config="FROM_CONFIG=1\n", repo_env=REPO_ENV)
    assert seen["ADMIN_API_KEY"] == "repo-key"
    assert seen["FROM_CONFIG"] == "1"
    assert "Warning" not in proc.stderr


def test_nothing_else_comes_from_the_repository_with_it(start):
    seen, _ = start(config="FROM_CONFIG=1\n", repo_env=REPO_ENV)
    assert json.dumps([seen[n] for n in ("ALLOW_SHELL_MODE", "ALLOW_ALL", "OTHER_API_KEY")]) \
        == json.dumps(["<unset>"] * 3)


def test_the_config_files_key_wins(start):
    seen, _ = start(config="ADMIN_API_KEY=config-key\n", repo_env=REPO_ENV)
    assert seen["ADMIN_API_KEY"] == "config-key"


def test_a_key_already_in_the_environment_is_kept(start):
    seen, _ = start(config="FROM_CONFIG=1\n", repo_env=REPO_ENV, env={"ADMIN_API_KEY": "mine"})
    assert seen["ADMIN_API_KEY"] == "mine"


@pytest.mark.parametrize("repo_env", [None, "OTHER_API_KEY=secret\n"], ids=["no file", "no key"])
def test_no_key_anywhere_is_said_and_the_client_still_starts(start, repo_env):
    # A server run without a key accepts the client, so this is no error.
    seen, proc = start(config="FROM_CONFIG=1\n", repo_env=repo_env, args=("--name", "x"))
    assert seen["ADMIN_API_KEY"] in ("", "<unset>")
    assert "no ADMIN_API_KEY" in proc.stderr
    assert "ARGS -m coding_model_client --name x" in proc.stdout


def test_agent_with_no_name_prints_its_usage(capsys):
    from coding_model_client.commands import handle_user_command
    for typed in ("/agent", "/agent ", "/AGENT"):
        assert handle_user_command(typed, [], "implementer", {}) == (True, "implementer")
        assert "Usage: /agent <name>" in capsys.readouterr().out
