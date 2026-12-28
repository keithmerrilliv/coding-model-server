"""The chat client's search tools answer from the workspace, whatever folder the
process runs in (DEV-1202), and a file keeps the examples it quotes (DEV-1203).

bin/start-client.sh moves to the checkout, so a path left to the current folder
silently described this repository instead of the user's project.
"""
from types import SimpleNamespace

import pytest

from coding_model_client.agentic.context import AgenticContext
from coding_model_server import tool_handlers as th
from coding_model_server.tool_handlers import dispatch
from coding_model_server.tool_state import state


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    for name, var in (("ws", "in_workspace"), ("cwd", "in_checkout")):
        (tmp_path / name / "src").mkdir(parents=True)
        (tmp_path / name / "src" / f"{name}.py").write_text(f"needle_{var} = 1\n")
    monkeypatch.chdir(tmp_path / "cwd")
    monkeypatch.setattr(state, "config", SimpleNamespace(CHUNK_THRESHOLD=1_000_000))
    ok, _ = th.set_workspace(str(tmp_path / "ws"))
    assert ok
    yield tmp_path
    state.workspace_root = None


@pytest.mark.parametrize("payload", ["needle", "needle|.", "needle|src", "needle|./src/"])
def test_grep_searches_the_workspace(workspace, payload):
    out = th.grep_search(payload)
    assert "src/ws.py:1: needle_in_workspace = 1" in out
    assert "in_checkout" not in out


@pytest.mark.parametrize("pattern", ["src/*.py", "./src/*.py", "**/*.py", "s*/ws.py"])
def test_glob_matches_in_the_workspace(workspace, pattern):
    out = th.glob_files(pattern)
    assert "  src/ws.py" in out.splitlines()
    assert "cwd.py" not in out


def test_a_path_from_a_search_can_be_read_back(workspace):
    found = th.glob_files("src/*.py").splitlines()[-1].strip()
    assert "needle_in_workspace" in th.read_file_content(found)


def test_an_absolute_path_outside_the_workspace_is_named_in_full(workspace):
    outside = workspace / "cwd" / "src" / "cwd.py"
    assert f"  {outside}" in th.glob_files(f"{workspace}/cwd/src/*.py").splitlines()
    assert f"{outside}:1:" in th.grep_search(f"needle|{workspace}/cwd")


@pytest.fixture
def written(monkeypatch):
    seen = []
    monkeypatch.setattr(dispatch, "write_file_content", lambda a: seen.append(a) or "ok")
    return seen


def _turn(response):
    """What the client does with a response: read its own state, then dispatch."""
    ctx = AgenticContext("write the notes")
    th.process_remote_commands(ctx.process_response(response))
    return ctx


@pytest.mark.parametrize("marker", ["PLAN", "SCRATCHPAD"])
@pytest.mark.parametrize("lead", ["", "The file quotes a `<<<{m}>>>` marker, so I end it.\n"],
                         ids=["bare", "named in prose"])
@pytest.mark.parametrize("end", ["<<<END_FILE>>>", ""], ids=["terminated", "open"])
def test_a_quoted_example_and_the_text_after_it_reach_the_file(written, marker, lead, end):
    body = (f"notes.md\n# Format\n```\n<<<{marker}>>>\nGOAL: example\n```\n"
            "Text after the example.\n")
    ctx = _turn(lead.format(m=marker) + f"<<<WRITE_FILE>>>{body}{end}")
    assert [w.strip() for w in written] == [body.strip()]
    assert ctx.plan.is_empty and not ctx.scratchpad.facts


def test_a_real_block_is_read_and_dropped(written):
    ctx = _turn("<<<PLAN>>>\nGOAL: mine\n1. [ ] step\n<<<SCRATCHPAD>>>\nFACTS:\n- one\n"
                "<<<WRITE_FILE>>>a.txt\nhello\n<<<PLAN>>>\nnext step\n<<<CONFIDENCE>>>80\n")
    assert [w.strip() for w in written] == ["a.txt\nhello"]
    assert (ctx.plan.goal, ctx.scratchpad.facts, ctx.confidence.current_confidence) \
        == ("mine", ["one"], 80)
