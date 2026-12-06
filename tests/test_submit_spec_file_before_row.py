"""A submitted spec's file is complete before its row is visible (DEV-1004,
CONC-4).

The daemon polls PENDING_PLAN rows every few seconds from another process.
The route used to commit the row and only then write spec.md, so a poll in
between found no file (and aborted the spec) or a partial one (and planned
from it).
"""
from __future__ import annotations

import pytest

from coding_model_autonomous.models import EventKind, SubmitSpecRequest
from coding_model_server.routes import autonomous as routes

MARKDOWN = "# Title\n\n" + "body line\n" * 2000


def test_spec_md_is_complete_when_the_row_is_inserted(db, monkeypatch):
    monkeypatch.setattr(routes, "get_autonomous_db", lambda: db)
    seen: list[str] = []
    real = db._record_event

    def record(conn, kind, **kw):
        if kind == EventKind.SPEC_SUBMITTED:
            md = db.workspace_root / kw["spec_id"] / "spec.md"
            seen.append(md.read_text() if md.exists() else "<missing>")
        return real(conn, kind, **kw)
    monkeypatch.setattr(db, "_record_event", record)

    resp = routes.submit_spec(SubmitSpecRequest(markdown=MARKDOWN))
    assert seen == [MARKDOWN]
    assert (db.spec_dir(resp.spec_id) / "spec.md").read_text() == MARKDOWN
    assert not list(db.spec_dir(resp.spec_id).glob(".*.tmp"))


def test_a_failed_write_leaves_no_row(db, monkeypatch):
    monkeypatch.setattr(routes, "get_autonomous_db", lambda: db)

    def refuse(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr("pathlib.Path.write_text", refuse)
    with pytest.raises(OSError):
        routes.submit_spec(SubmitSpecRequest(markdown=MARKDOWN))
    assert db.list_specs() == []
