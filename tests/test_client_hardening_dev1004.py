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


# ── SEC-3: GREP / LIST_DIR / GLOB / INGEST_PDF run the protected-path gate ──

def _answer(monkeypatch, reply):
    """Make the protected-path prompt answer `reply`, recording each prompt."""
    prompts = []

    def fake_input(msg=""):
        prompts.append(msg)
        return reply
    monkeypatch.setattr("builtins.input", fake_input)
    return prompts


def _no_prompt(monkeypatch):
    def fail(msg=""):
        raise AssertionError(f"unexpected prompt: {msg}")
    monkeypatch.setattr("builtins.input", fail)


@pytest.fixture
def secret_tree(tmp_path):
    """A protected directory (named like a credential store) and a project
    tree with protected entries buried in it."""
    vault = tmp_path / "env-backups"
    vault.mkdir()
    (vault / "prod.env").write_text("API_TOKEN=hunter2\n")
    proj = tmp_path / "proj"
    (proj / "keys").mkdir(parents=True)
    (proj / "keys" / "id_rsa").write_text("-----BEGIN KEY----- hunter2\n")
    (proj / "credentials").write_text("token = hunter2\n")
    (proj / "env-backups").mkdir()
    (proj / "env-backups" / "old.env").write_text("TOKEN=hunter2\n")
    (proj / "app.py").write_text("print('hunter2 is not a secret here')\n")
    return tmp_path


class TestGrepGate:
    def test_protected_root_prompts_and_denial_hides_content(self, secret_tree, monkeypatch):
        prompts = _answer(monkeypatch, "n")
        out = th.grep_search(f"^.+$|{secret_tree / 'env-backups'}")
        assert prompts, "a protected search root must prompt"
        assert out.startswith("Denied:")
        assert "hunter2" not in out

    def test_protected_single_file_prompts(self, secret_tree, monkeypatch):
        prompts = _answer(monkeypatch, "n")
        out = th.grep_search(f"^.+$|{secret_tree / 'proj' / 'keys' / 'id_rsa'}")
        assert prompts
        assert "hunter2" not in out

    def test_approved_root_is_searched(self, secret_tree, monkeypatch):
        _answer(monkeypatch, "y")
        out = th.grep_search(f"hunter2|{secret_tree / 'env-backups'}")
        assert "API_TOKEN=hunter2" in out

    def test_walk_skips_protected_entries_without_prompting(self, secret_tree, monkeypatch):
        _no_prompt(monkeypatch)
        out = th.grep_search(f"hunter2|{secret_tree / 'proj'}")
        assert "app.py" in out
        assert "BEGIN KEY" not in out
        assert "token = hunter2" not in out
        assert "TOKEN=hunter2" not in out
        assert "Protected paths skipped: 3" in out


class TestListDirGate:
    def test_protected_dir_prompts_and_denial_lists_nothing(self, secret_tree, monkeypatch):
        prompts = _answer(monkeypatch, "n")
        out = th.list_directory(str(secret_tree / "env-backups"))
        assert prompts
        assert out.startswith("Denied:")
        assert "prod.env" not in out

    def test_approved_dir_is_listed(self, secret_tree, monkeypatch):
        _answer(monkeypatch, "y")
        out = th.list_directory(str(secret_tree / "env-backups"))
        assert "prod.env" in out

    def test_ordinary_dir_does_not_prompt(self, secret_tree, monkeypatch):
        _no_prompt(monkeypatch)
        out = th.list_directory(str(secret_tree / "proj"))
        assert "app.py" in out


class TestGlobGate:
    def test_protected_root_prompts_and_denial_hides_names(self, secret_tree, monkeypatch):
        prompts = _answer(monkeypatch, "n")
        out = th.glob_files(f"{secret_tree / 'env-backups'}/*")
        assert prompts
        assert out.startswith("Denied:")
        assert "prod.env" not in out

    def test_approved_root_is_globbed(self, secret_tree, monkeypatch):
        _answer(monkeypatch, "y")
        out = th.glob_files(f"{secret_tree / 'env-backups'}/*")
        assert "prod.env" in out

    def test_recursive_glob_skips_protected_matches(self, secret_tree, monkeypatch):
        _no_prompt(monkeypatch)
        out = th.glob_files(f"{secret_tree / 'proj'}/**/*")
        assert "app.py" in out
        assert "id_rsa" not in out
        assert "credentials" not in out
        assert "old.env" not in out
        assert "protected path(s) skipped" in out


class TestIngestPdfGate:
    def test_protected_local_file_is_not_uploaded(self, secret_tree, monkeypatch):
        prompts = _answer(monkeypatch, "n")
        calls = []
        monkeypatch.setattr("requests.post", lambda *a, **k: calls.append(a))
        state.external_handlers = {"ingest_pdf": lambda p: calls.append(p) or "ingested"}
        out = th.ingest_pdf_content(f"local:{secret_tree / 'env-backups' / 'prod.env'}")
        assert prompts
        assert out.startswith("Denied:")
        assert calls == []

    def test_protected_server_path_is_not_ingested(self, secret_tree, monkeypatch):
        prompts = _answer(monkeypatch, "n")
        calls = []
        state.external_handlers = {"ingest_pdf": lambda p: calls.append(p) or "ingested"}
        out = th.ingest_pdf_content(str(secret_tree / "proj" / "keys" / "id_rsa"))
        assert prompts
        assert out.startswith("Denied:")
        assert calls == []

    def test_ordinary_server_path_is_ingested(self, secret_tree, monkeypatch):
        _no_prompt(monkeypatch)
        calls = []
        state.external_handlers = {"ingest_pdf": lambda p: calls.append(p) or "ingested"}
        assert th.ingest_pdf_content(str(secret_tree / "proj" / "manual.pdf")) == "ingested"
        assert calls


def test_read_file_gate_unchanged(secret_tree, monkeypatch):
    prompts = _answer(monkeypatch, "n")
    out = th.read_file_content(str(secret_tree / "proj" / "credentials"))
    assert prompts and "Allow read of PROTECTED path?" in prompts[0]
    assert out.startswith("Denied:")


# ── SEC-6: REMOTE_EXEC auto-approve gate ─────────────────────────────────────

@pytest.mark.parametrize("command", [
    # Global options that turn a read-only subcommand into execution or aim it
    # at another repo. The attached forms are the ones that used to pass.
    "git '-ccore.fsmonitor=touch /tmp/pwned' status",
    "git -ccore.pager=sh log",
    "git -c core.fsmonitor=x status",
    "git --config-env=core.fsmonitor=EVIL status",
    "git --exec-path=/tmp/evil status",
    "git -C/tmp/evil status",
    "git -C /tmp/evil status",
    "git --git-dir=/tmp/evil/.git log",
    "git --work-tree=/tmp/evil status",
    "git --namespace=x log",
    # Writing / executing flags of allow-listed subcommands.
    "git diff --output=/tmp/x",
    "git log --output /tmp/x",
    "git show --out=/tmp/x HEAD",
    "git grep -Ovim foo",
    "git grep --open-files-in-pager=vim foo",
    # Ref deletion / overwrite.
    "git branch -D feature",
    "git branch -d feature",
    "git branch --delete feature",
    "git branch -df feature",
    "git branch -f main HEAD~3",
    "git tag -d v1.0",
    "git tag --delete v1.0",
    # Other allow-listed binaries with a write or exec flag.
    "rg --pre=/tmp/evil pattern",
    "rg --pre /tmp/evil pattern",
    "rg --pre-glob '*.pdf' pattern",
    "sort -o /tmp/x in.txt",
    "sort -ro/tmp/x in.txt",
    "sort --output=/tmp/x in.txt",
    "sort --out=/tmp/x in.txt",
    "sort --compress-program=/tmp/evil in.txt",
    "tree -o /tmp/x",
    "uniq in.txt out.txt",
    # Attached short-flag values pointing into a protected path.
    "grep -f/home/u/.ssh/id_rsa x",
    "grep -f~/.aws/credentials x",
    "cat -A/etc/shadow",
])
def test_unsafe_forms_do_not_auto_approve(command):
    from coding_model_server.tool_handlers.safety import _is_auto_approvable_command
    ok, reason = _is_auto_approvable_command(command)
    assert not ok, f"must not auto-approve: {command!r}"
    assert reason


@pytest.mark.parametrize("command", [
    "git status",
    "git --no-pager log --oneline -5",
    "git log -S foo",
    "git diff --stat HEAD",
    "git branch -a",
    "git branch -vv",
    "git branch --list",
    "git tag -l",
    "git grep -n foo",
    "git config --get user.name",
    "rg -n pattern src",
    "sort -k2 -t, data.csv",
    "sort -rn data.txt",
    "tree -L 2",
    "uniq -c in.txt",
    "uniq -f 2 in.txt",
    "grep -rn TODO src",
])
def test_ordinary_forms_still_auto_approve(command):
    from coding_model_server.tool_handlers.safety import _is_auto_approvable_command
    ok, reason = _is_auto_approvable_command(command)
    assert ok, f"should auto-approve: {command!r} ({reason})"


# ── BUG-8: the confidence-marker sanitizer spares identifiers ────────────────

_IDENTIFIER_CODE = (
    "CONFIDENCE_THRESHOLD = 0.8\n"
    "label = \"CONFIDENTIAL\"\n"
    "if score < CONFIDENCE_THRESHOLD:\n"
    "    print(CONFIDENT_ENOUGH)\n"
)


def test_sanitizer_keeps_identifiers_and_strings():
    from coding_model_server.tool_handlers.editing import _sanitize_generated_content
    assert _sanitize_generated_content(_IDENTIFIER_CODE) == _IDENTIFIER_CODE


@pytest.mark.parametrize("marker", [
    "<<<CONFIDENCE>>>95",
    "<<<CONFIDENCE>>> 95",
    "<CONFIDENCE>42",
    "<CONFIDENCY>95</CONFIDENCY>",
    "<<CONFIDENT>>80",
])
def test_sanitizer_still_strips_marker_shapes(marker):
    from coding_model_server.tool_handlers.editing import _sanitize_generated_content
    out = _sanitize_generated_content(f"x = 1\n{marker}\ny = 2\n")
    assert "CONFIDEN" not in out
    assert "x = 1" in out and "y = 2" in out


def test_write_file_payload_keeps_identifiers(tmp_path):
    target = tmp_path / "settings.py"
    resp = f"<<<WRITE_FILE>>>{target}\n{_IDENTIFIER_CODE}<<<CONFIDENCE>>>90"
    th.process_remote_commands(resp)
    assert target.read_text().rstrip("\n") == _IDENTIFIER_CODE.rstrip("\n")


def test_dispatch_leaves_fenced_content_alone(tmp_path):
    """A marker quoted in a fenced block of a WRITE_FILE payload is content,
    as it already is for the write-time sanitizer."""
    target = tmp_path / "README.md"
    body = "Report it like this:\n```\n<<<CONFIDENCE>>>85\n```\n"
    th.process_remote_commands(f"<<<WRITE_FILE>>>{target}\n{body}")
    assert "<<<CONFIDENCE>>>85" in target.read_text()


def test_agentic_context_keeps_identifiers():
    from coding_model_client.agentic.context import AgenticContext
    ctx = AgenticContext("fix the threshold")
    cleaned = ctx.process_response(f"<<<CONFIDENCE>>>70\n{_IDENTIFIER_CODE}")
    assert "CONFIDENCE_THRESHOLD = 0.8" in cleaned
    assert '"CONFIDENTIAL"' in cleaned
    assert "<<<CONFIDENCE>>>" not in cleaned
    assert ctx.confidence.update_from_response("<<<CONFIDENCE>>>70") is True


# ── git remote / branch / tag writes (review follow-up) ─────────────────────

@pytest.mark.parametrize("cmd", [
    "git remote add evil https://example.invalid/x.git",
    "git remote set-url origin https://example.invalid/x.git",
    "git remote rename origin old",
    "git remote remove origin",
    "git remote prune origin",
    "git branch newbranch",
    "git tag v9.9.9",
])
def test_git_ref_and_remote_writes_do_not_auto_approve(cmd):
    from coding_model_server.tool_handlers.safety import _is_auto_approvable_command
    ok, _reason = _is_auto_approvable_command(cmd)
    assert not ok


@pytest.mark.parametrize("cmd", [
    "git remote", "git remote -v", "git remote show origin", "git remote get-url origin",
    "git branch", "git branch -a", "git branch --list 'DEV-*'", "git branch -l 'DEV-*'",
    "git branch --contains HEAD", "git tag", "git tag -l 'v0.*'", "git tag --list",
])
def test_git_ref_and_remote_reads_still_auto_approve(cmd):
    from coding_model_server.tool_handlers.safety import _is_auto_approvable_command
    ok, reason = _is_auto_approvable_command(cmd)
    assert ok, reason
