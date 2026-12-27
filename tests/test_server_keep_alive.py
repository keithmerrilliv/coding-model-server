"""An idle connection outlives every wait the orchestrator honours (DEV-1184)."""
import ast
import inspect

from coding_model_autonomous import _http
from coding_model_server import server


def test_the_connection_outlives_the_longest_wait():
    assert server.KEEP_ALIVE_S > _http.MAX_RETRY_AFTER_S


def test_the_server_is_started_with_it():
    """The entrypoint runs only as a script, so its call is read, not made."""
    calls = [
        node for node in ast.walk(ast.parse(inspect.getsource(server)))
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "uvicorn.run"
    ]
    assert len(calls) == 1
    given = {k.arg: ast.unparse(k.value) for k in calls[0].keywords}
    assert given["timeout_keep_alive"] == "KEEP_ALIVE_S"
