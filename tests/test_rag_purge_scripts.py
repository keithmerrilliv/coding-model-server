"""The RAG purge scripts preview unless told --execute.

All of the live RAG is Apple documentation, and purge_bulk_code.py's
allow-list matches every one of those sources, so a bare run used to delete
the whole corpus. Each script runs here as the operator would run it, against
a throwaway database, with a stand-in chromadb that records what it is asked
to delete instead of deleting.
"""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

APPLE = "https://developer.apple.com/documentation/metal/mtldevice"
FAKE_CHROMADB = '''
import json, os

class _Col:
    def delete(self, ids):
        with open(os.environ["FAKE_CHROMA_LOG"], "a") as f:
            f.write(json.dumps(ids) + "\\n")

    def count(self):
        return 0

class PersistentClient:
    def __init__(self, path):
        pass

    def get_collection(self, name):
        return _Col()
'''


@pytest.fixture
def rag(tmp_path):
    db_dir = tmp_path / "memory_db"
    db_dir.mkdir()
    conn = sqlite3.connect(db_dir / "chroma.sqlite3")
    conn.executescript("""
        CREATE TABLE embeddings (id INTEGER PRIMARY KEY, embedding_id TEXT);
        CREATE TABLE embedding_metadata (id INTEGER, key TEXT, string_value TEXT);
        CREATE TABLE embedding_fulltext_search (string_value TEXT);
    """)
    rows = [(1, "e-apple", APPLE, "A long enough Apple documentation paragraph."),
            (2, "e-code", "<text>.swift", "struct Foo { let bar: Int = 42 }  // body"),
            (3, "e-manual", "manual", "x")]
    for rid, eid, source, text in rows:
        conn.execute("INSERT INTO embeddings VALUES (?, ?)", (rid, eid))
        conn.execute("INSERT INTO embedding_metadata VALUES (?, 'source', ?)",
                     (rid, source))
        conn.execute("INSERT INTO embedding_fulltext_search(rowid, string_value) "
                     "VALUES (?, ?)", (rid, text))
    conn.commit()
    conn.close()

    fake = tmp_path / "fake" / "chromadb"
    fake.mkdir(parents=True)
    (fake / "__init__.py").write_text(FAKE_CHROMADB)
    log = tmp_path / "deletes.log"
    env = {**os.environ,
           "CODING_MODEL_MEMORY_DB": str(db_dir),
           "FAKE_CHROMA_LOG": str(log),
           "PYTHONPATH": str(tmp_path / "fake")}

    def run(script, *args):
        out = subprocess.run([sys.executable, str(SCRIPTS / script), *args],
                             env=env, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        deleted = []
        if log.exists():
            for line in log.read_text().splitlines():
                deleted.extend(json.loads(line))
        return out.stdout, sorted(deleted)

    return run


def test_purge_without_execute_deletes_nothing_and_says_what_it_would(rag):
    out, deleted = rag("purge_bulk_code.py")
    assert deleted == []
    assert "<text>.swift" in out and "PURGE" in out
    assert "--execute" in out


def test_purge_execute_keeps_apple_docs(rag):
    out, deleted = rag("purge_bulk_code.py", "--execute")
    assert deleted == ["e-code"]
    assert any(APPLE in line and "keep" in line for line in out.splitlines())


def test_purge_deletes_apple_docs_only_when_asked(rag):
    _, deleted = rag("purge_bulk_code.py", "--execute", "--include-apple-docs")
    assert deleted == ["e-apple", "e-code"]


def test_purge_dry_run_wins_over_execute(rag):
    _, deleted = rag("purge_bulk_code.py", "--execute", "--dry-run")
    assert deleted == []


def test_cleanup_without_execute_deletes_nothing(rag):
    out, deleted = rag("cleanup_memory.py")
    assert deleted == []
    assert "too_short: 1" in out and "--execute" in out


def test_cleanup_execute_deletes_what_it_flagged(rag):
    _, deleted = rag("cleanup_memory.py", "--execute")
    assert deleted == ["e-manual"]
