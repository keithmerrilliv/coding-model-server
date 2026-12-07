"""DEV-924: the offline comparison builds its three requests from the archive.

`scripts/replay_retrieval_queries.py` asks the memory search endpoint for each
archived spec three ways: the title alone, the title under the framework
filter, and the filter plus symbols, members and diagnostic queries. These
tests run it over a small archive in `--dry-run`, which contacts nothing, and
pin which specs it covers and what it would send.
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from coding_model_autonomous import settings

SCRIPT = (Path(__file__).resolve().parent.parent / "scripts"
          / "replay_retrieval_queries.py")
_spec = importlib.util.spec_from_file_location("replay_retrieval_queries", SCRIPT)
rq = importlib.util.module_from_spec(_spec)
sys.modules["replay_retrieval_queries"] = rq
_spec.loader.exec_module(rq)

RENDERER = "import Metal\nfinal class Renderer { let device: MTLDevice }\n"
DESIGN = "# Design\n\n```swift\nimport Metal\nlet queue: MTLCommandQueue\n```\n"
BUILD = ("/Users/admin/w/Sources/Renderer.swift:4:9: error: value of type "
         "'MTLDevice' has no member 'makeFence'\n")


def _spec_dir(root, name, *, language, title, design=DESIGN, files=None,
              body="Body prose."):
    d = root / name
    d.mkdir(parents=True)
    (d / "spec.md").write_text(f"# {title}\n\n{body}\n")
    if language is not None:
        (d / "plan.yaml").write_text(f"title: t\nlanguage: {language}\n")
    if design:
        (d / "design.md").write_text(design)
    if files is not None:
        (d / "context.json").write_text(json.dumps(
            {"editable": files, "protected": {}}))
    return d


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_LANGUAGES",
                        {"swift", "objective-c"})
    monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_FRAMEWORKS",
                        {"Metal", "MetalKit", "GameController"})
    root = tmp_path / "specs"
    metal = _spec_dir(root, "spec_metal", language="swift",
                      title="Draw a frame",
                      body="Submit through `MTL4CommandQueue` and end with "
                           "`commandBuffer.waitUntilCompleted()`; the "
                           "`MTLDevice` stays. Poll `GCController`.",
                      files={"Sources/Renderer.swift": RENDERER})
    # An older failure, a newer one, and a newest output with no error in it.
    for n, text in ((0, BUILD.replace("makeFence", "olderMember")), (1, BUILD)):
        retry = metal / "retry_history" / f"retry_{n}"
        retry.mkdir(parents=True)
        (retry / "build_failure.txt").write_text(text)
    (metal / "build_check_output.txt").write_text("** TEST SUCCEEDED **\n")
    _spec_dir(root, "spec_logic", language="swift", title="Move the centipede",
              design="# Design\n\n```swift\nimport Foundation\n```\n",
              files={"Sources/Game.swift": "import Foundation\nstruct Game {}\n"})
    # Nothing imports a covered framework; the spec names one's API.
    _spec_dir(root, "spec_pad", language="swift", title="Read the pad",
              design="# Design\n\n```swift\nimport Foundation\n```\n",
              body="Poll `GCController` each frame.",
              files={"Sources/Pad.swift": "import Foundation\nstruct Pad {}\n"})
    _spec_dir(root, "spec_python", language="python", title="Parse a plan")
    _spec_dir(root, "spec_noplan", language=None, title="No plan at all")
    return root


def test_only_specs_in_a_covered_language_are_built(archive):
    assert rq.spec_inputs(archive / "spec_python") is None
    assert rq.spec_inputs(archive / "spec_noplan") is None
    assert rq.spec_inputs(archive / "spec_metal")["language"] == "swift"


def test_the_three_requests_for_a_gated_spec(archive):
    entry = rq.spec_inputs(archive / "spec_metal")
    assert entry["title"] == "Draw a frame"
    assert entry["frameworks"] == ["GameController", "Metal"]
    assert entry["implied_frameworks"] == ["GameController"]
    assert entry["requests"]["A"] == {"query": "Draw a frame", "frameworks": []}
    assert entry["requests"]["B"] == {"query": "Draw a frame",
                                      "frameworks": ["GameController", "Metal"]}
    assert entry["requests"]["C"] == {
        "query": "Draw a frame", "frameworks": ["GameController", "Metal"],
        "symbols": ["MTLDevice", "MTL4CommandQueue", "GCController",
                    "MTLCommandQueue"],
        "members": ["makeFence", "waitUntilCompleted"],
        "queries": ["value of type 'MTLDevice' has no member 'makeFence'"]}


def test_the_spec_text_feeds_the_symbols_and_each_has_its_tier(archive):
    entry = rq.spec_inputs(archive / "spec_metal")
    # The error names MTLDevice (1); the spec and the design name two the
    # shown file does not use (2). Nothing is left for tiers 3 and 4.
    assert list(zip(entry["symbols"], entry["tiers"])) == [
        ("MTLDevice", 1), ("MTL4CommandQueue", 2), ("GCController", 2),
        ("MTLCommandQueue", 2)]
    # Members say where they came from: the build output, then the spec.
    assert list(zip(entry["members"], entry["member_origins"])) == [
        ("makeFence", "error"), ("waitUntilCompleted", "spec")]


def test_a_spec_that_only_names_an_api_passes_on_the_implied_framework(archive):
    entry = rq.spec_inputs(archive / "spec_pad")
    assert entry["frameworks"] == ["GameController"] == entry["implied_frameworks"]
    assert set(entry["requests"]) == {"A", "B", "C"}


def test_diagnostics_come_from_the_newest_output_that_has_an_error(archive):
    entry = rq.spec_inputs(archive / "spec_metal")
    # Not the error-free output beside the spec, and not retry_0's.
    assert entry["feedback_from"] == "retry_history/retry_1/build_failure.txt"
    assert [m for m, origin in zip(entry["members"], entry["member_origins"])
            if origin == "error"] == ["makeFence"]


def test_a_spec_with_no_covered_framework_gets_a_alone(archive):
    entry = rq.spec_inputs(archive / "spec_logic")
    assert entry["frameworks"] == []
    assert set(entry["requests"]) == {"A"}


def test_dry_run_prints_the_inputs_and_writes_them(archive, tmp_path, capsys,
                                                   monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("--dry-run must not contact a server")

    monkeypatch.setattr(rq, "search", no_network)
    monkeypatch.setattr(rq, "admin_key", no_network)
    out = tmp_path / "inputs.json"
    assert rq.main(["--dry-run", "--archive", str(archive),
                    "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "== spec_metal  [swift]" in printed
    assert "frameworks: GameController (implied), Metal\n" in printed
    assert "members:    makeFence[error], waitUntilCompleted[spec]" in printed
    assert "(none: gated off, A only)" in printed
    assert "C would send:" in printed and "spec_python" not in printed
    # Each symbol is shown with the tier it came from, and the split.
    assert ("symbols:    4 (t1 1, t2 3, t3 0, t4 0): MTLDevice[1], "
            "MTL4CommandQueue[2], GCController[2], MTLCommandQueue[2]") in printed
    assert "symbols:    0 (t1 0, t2 0, t3 0, t4 0): -" in printed
    assert ("3 of 5 archived specs are in a covered language; 2 pass the "
            "framework gate (2 gain a framework by implication, 1 pass on "
            "implication alone; 2 with symbols") in printed
    # The openings by inference are listed, so a false one can be spotted.
    assert ("gate opened by implication: spec_pad  [GameController]  "
            "Read the pad") in printed
    data = json.loads(out.read_text())
    assert data["dry_run"] is True
    assert data["summary"] == {
        "specs_in_archive": 5, "specs_covered": 3, "with_frameworks": 2,
        "with_implied_framework": 2, "gate_opened_by_implication": 1,
        "with_diagnostics": 1, "with_symbols": 2, "with_new_to_code": 2,
        "with_members": 1, "with_extra_queries": 1}
    assert data["gate_opened_by_implication"] == ["spec_pad"]
    assert [e["spec_id"] for e in data["specs"]] == [
        "spec_logic", "spec_metal", "spec_pad"]


def test_a_live_run_sends_each_request_and_prints_the_hits(archive, capsys,
                                                           monkeypatch):
    sent = []

    def fake_search(session, url, body):
        sent.append((url, body))
        if "symbols" in body:
            return {"results": [
                {"title": "MTLDevice", "framework": "Metal", "distance": None,
                 "match": "title"},
                {"title": "Frame pacing", "framework": "Metal",
                 "distance": 0.4123, "match": "embedding"}],
                "exact_hits": 1, "queries": 2, "elapsed_ms": 37}
        return {"results": []}

    monkeypatch.setattr(rq, "search", fake_search)
    monkeypatch.setattr(rq, "admin_key", lambda: "not-printed-key")
    assert rq.main(["--archive", str(archive), "--spec", "spec_metal",
                    "--server", "198.51.100.7", "--port", "5999"]) == 0
    assert [url for url, _ in sent] == [
        "http://198.51.100.7:5999/v1/memory/search"] * 3
    printed = capsys.readouterr().out
    assert "C:  (37 ms, 1 by title, 2 queries)" in printed
    assert "title      -       Metal" in printed and "MTLDevice" in printed
    assert "embedding  0.412   Metal" in printed
    assert "(nothing under the relevance ceiling)" in printed
    assert "not-printed-key" not in printed


def test_no_key_is_an_error_before_any_request(archive, monkeypatch, capsys):
    monkeypatch.setattr(rq, "admin_key", lambda: "")
    assert rq.main(["--archive", str(archive)]) == 2
    assert "ADMIN_API_KEY" in capsys.readouterr().err


def test_the_key_is_read_from_the_environment_first(monkeypatch, tmp_path):
    monkeypatch.setattr(rq, "REPO", tmp_path)
    (tmp_path / ".env").write_text("OTHER=1\nADMIN_API_KEY='from-file'\n")
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    assert rq.admin_key() == "from-file"
    monkeypatch.setenv("ADMIN_API_KEY", "from-env")
    assert rq.admin_key() == "from-env"
