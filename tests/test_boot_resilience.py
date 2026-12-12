"""The Apple Deep Docs service survives a bad boot (DEV-918).

The MCP failed to start after an OS upgrade stranded its venv. The child's
stderr went to DEVNULL, so the journal never said why, and the lifespan dropped
the service, so the route answered 503 until a restart even after the venv was
fixed.
"""
import logging
import os
import sys
from unittest import mock

from fastapi.testclient import TestClient

from coding_model_server import mcp_service


def _run_lifespan(deep_docs_starts):
    """Run the app lifespan with every heavy service stubbed."""
    import coding_model_server.server as srv
    from coding_model_server import runtime

    with mock.patch.object(srv, "WebSearchService", return_value=mock.Mock()), \
            mock.patch.object(srv, "AppleDeepDocsService") as ADD, \
            mock.patch.object(srv.gpu_sampler, "start"), \
            mock.patch.object(srv.gpu_sampler, "stop"), \
            mock.patch.object(runtime.llama_server_manager, "shutdown"):
        ADD.return_value.start.return_value = deep_docs_starts
        with TestClient(srv.app):
            return runtime.services.apple_deep_docs, ADD


def test_deep_docs_service_is_kept_when_its_first_start_fails():
    """Kept, so the next request's start retry can recover it."""
    deep_docs, ADD = _run_lifespan(deep_docs_starts=False)
    assert deep_docs is ADD.return_value


def test_a_failed_handshake_logs_the_childs_stderr(tmp_path, caplog):
    """A child that dies before the handshake says why, in the server log."""
    mcp = tmp_path / "appledeepdoc-mcp"
    (mcp / "venv" / "bin").mkdir(parents=True)
    os.symlink(sys.executable, mcp / "venv" / "bin" / "python")
    (mcp / "main.py").write_text(
        "import sys\n"
        "sys.stderr.write(\"ModuleNotFoundError: No module named 'fastmcp'\\n\")\n"
        "sys.exit(1)\n")

    svc = mcp_service.AppleDeepDocsService(mcp_path=str(mcp))
    with caplog.at_level(logging.ERROR, logger=mcp_service.logger.name):
        assert svc.start() is False
    svc.stop()

    assert svc.stderr_log_path == str(tmp_path / "appledeepdoc-mcp.stderr.log")
    assert "No module named 'fastmcp'" in caplog.text
