"""Every source file of the orchestrator daemon, for tests that read its code.

The daemon is split by stage (DEV-1007): orchestrator_daemon.py plus the
coding_model_server/daemon package. A guard that scans only the first file
passes vacuously once the code it looks for moves, so source-scanning tests
read all of them through here.
"""
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1] / "src" / "coding_model_server"
DAEMON_SOURCES = [SERVER / "orchestrator_daemon.py",
                  *sorted((SERVER / "daemon").glob("*.py"))]


def daemon_text() -> str:
    """All of the daemon's source, concatenated."""
    return "\n".join(p.read_text(encoding="utf-8") for p in DAEMON_SOURCES)
