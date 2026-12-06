"""Manifest paths cannot climb out of the workspace (DEV-1004, SEC-5).

The parser only stripped a leading "/", and the targeted retry read
`<snapshot>/<entry.path>` with no containment check, so a manifest entry of
`../../x` read a file outside the spec's workspace into the next prompt.
"""
from __future__ import annotations

import json
import os

from coding_model_server.daemon import code_generation
from coding_model_autonomous.executor import ManifestResult, parse_manifest_response


def _parse(body: str):
    return parse_manifest_response(f"<<<MANIFEST>>>\n{body}<<<END_MANIFEST>>>")


def test_parser_drops_entries_with_dotdot_components():
    got = _parse("src/a.py | a | A\n../../etc/passwd | x | X\n"
                 "src/../../out.py | y | Y\n/../root.py | z | Z\n")
    assert isinstance(got, ManifestResult)
    assert [e.path for e in got.entries] == ["src/a.py"]


def test_parser_keeps_dotted_names_that_are_not_traversal():
    got = _parse("src/..hidden.py | a | A\nsrc/a..b.py | b | B\n")
    assert isinstance(got, ManifestResult)
    assert [e.path for e in got.entries] == ["src/..hidden.py", "src/a..b.py"]


def _snapshot(spec_dir, manifest):
    snap = spec_dir / "retry_history" / "retry_0"
    snap.mkdir(parents=True)
    (snap / "manifest.json").write_text(json.dumps(manifest))
    return snap


def test_prior_manifest_read_refuses_traversal(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOKEN=hunter2\n")
    spec_dir = tmp_path / "spec"
    snap = _snapshot(spec_dir, [
        {"path": "src/a.py"},
        {"path": "../../../secret.txt"},
    ])
    (snap / "src").mkdir()
    (snap / "src" / "a.py").write_text("x = 1\n")
    entries, files = code_generation._load_prior_manifest_run(spec_dir, 1)
    assert files == {"src/a.py": "x = 1\n"}


def test_prior_manifest_read_refuses_a_symlink(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOKEN=hunter2\n")
    spec_dir = tmp_path / "spec"
    snap = _snapshot(spec_dir, [{"path": "src/a.py"}, {"path": "src/link.py"}])
    (snap / "src").mkdir()
    (snap / "src" / "a.py").write_text("x = 1\n")
    os.symlink(secret, snap / "src" / "link.py")
    entries, files = code_generation._load_prior_manifest_run(spec_dir, 1)
    assert files == {"src/a.py": "x = 1\n"}
