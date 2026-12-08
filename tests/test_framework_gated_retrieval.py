"""DEV-924: the implementer retrieves only for code that imports a covered framework.

Implementer retrieval was retired in October because its query could not say
which framework it was about. The spec title for an AVAudioSourceNode spec
landed on RealityKit audio pages; the one for a CompositorServices spec landed
on `dismissImmersiveSpace`. Both were confident hits from the wrong framework,
and DEV-494 had already shown that rewording the query moves the noise around
rather than removing it.

What the code imports is the signal the query lacks. So a framework-gated role
retrieves only when the source it is shown imports a framework the corpus
covers, and the server restricts the search to those frameworks. These tests
pin the four places that has to hold: the import scan, the decision, what
`call_agent` sends, and what the server does with it.
"""
import ast
import asyncio
import os
import subprocess
import sys
from unittest import mock

import pytest

from chat_harness import drive_chat
from daemon_sources import DAEMON_SOURCES
from coding_model_autonomous import _http
from coding_model_autonomous import settings
from coding_model_autonomous.executor import ManifestEntry
from coding_model_server import memory_service as ms
from coding_model_server.daemon import code_generation
from coding_model_server.metrics import RagRetrievalCollector
from coding_model_server.routes import chat
from coding_model_server.schemas import ChatCompletionRequest, ChatMessage

# Restated rather than read from the module: the module's value is whatever
# the developer's environment says, and these tests are about the scan.
COVERED = {"Metal", "MetalKit", "MetalFX", "MetalPerformanceShaders",
           "CompositorServices", "RealityKit", "ARKit", "ModelIO",
           "GameController", "SwiftUI"}


@pytest.fixture(autouse=True)
def _known_gate(monkeypatch):
    """Every test starts from the shipped gate, whatever .env holds."""
    monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_ROLES",
                        {"architect", "implementer"})
    monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_LANGUAGES", {"swift"})
    monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_FRAMEWORK_GATED_ROLES",
                        {"implementer"})
    monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_FRAMEWORKS", set(COVERED))


# ── reading the imports ─────────────────────────────────────────────────────

class TestCoveredFrameworks:
    @pytest.mark.parametrize("source,expected", [
        ("import Metal\n", ["Metal"]),
        ("@testable import MetalKit\n", ["MetalKit"]),
        ("import struct RealityKit.Entity\n", ["RealityKit"]),
        ("import class ARKit.ARSession\n", ["ARKit"]),
        ("import func ModelIO.MDLAssetLoad\n", ["ModelIO"]),
        ("import SwiftUI.Animation\n", ["SwiftUI"]),
        ("    import Metal\n", ["Metal"]),
        ("\timport Metal", ["Metal"]),                 # no trailing newline
        ("import Metal  // the device\n", ["Metal"]),
        ("import Metal\r\nimport MetalKit\r\n", ["Metal", "MetalKit"]),
        ("#import <Metal/Metal.h>\n", ["Metal"]),
        ("#include <ModelIO/ModelIO.h>\n", ["ModelIO"]),
        ("  #import <GameController/GCController.h>\n", ["GameController"]),
        ("@import CompositorServices;\n", ["CompositorServices"]),
        ("@import RealityKit.Entity;\n", ["RealityKit"]),
    ])
    def test_each_import_form_names_its_module(self, source, expected):
        assert settings.covered_frameworks(source) == expected

    @pytest.mark.parametrize("source", [
        "// import Metal\n",
        "    // import Metal\n",
        "/// import Metal\n",
        "/* import Metal */\n",
        "// #import <Metal/Metal.h>\n",
        "// @import Metal;\n",
    ])
    def test_an_import_in_a_comment_line_does_not_count(self, source):
        assert settings.covered_frameworks(source) == []

    def test_prose_that_starts_with_the_word_is_not_a_statement(self):
        # A design is Markdown around its skeletons, and a sentence can open
        # with the word.
        assert settings.covered_frameworks(
            "import Metal and build the pipeline state first\n") == []

    @pytest.mark.parametrize("source", [
        "import Foundation\n",
        "import AVFoundation\n",
        "import XCTest\n@testable import CentipedeCore\n",
        "#import <Foundation/Foundation.h>\n",
    ])
    def test_a_framework_outside_the_covered_set_is_not_reported(self, source):
        assert settings.covered_frameworks(source) == []

    def test_the_retired_failure_is_gated_out(self):
        # The AVAudioSourceNode spec's own file: nothing here is covered, so
        # the RealityKit audio pages are never searched.
        assert settings.covered_frameworks(
            "import AVFoundation\nimport Foundation\n\n"
            "final class ToneSource { let node: AVAudioSourceNode }\n") == []

    def test_names_are_case_sensitive(self):
        # The name is sent to the server as a metadata filter; "metal" would
        # match no document.
        assert settings.covered_frameworks("import metal\nimport SWIFTUI\n") == []

    def test_the_result_is_sorted_and_free_of_repeats(self):
        a = "import SwiftUI\nimport Metal\nimport Foundation\n"
        b = "import Metal\n#import <ARKit/ARKit.h>\n"
        assert settings.covered_frameworks(a, b) == ["ARKit", "Metal", "SwiftUI"]
        assert settings.covered_frameworks(b, a) == ["ARKit", "Metal", "SwiftUI"]

    def test_missing_texts_are_ignored(self):
        assert settings.covered_frameworks() == []
        assert settings.covered_frameworks(None, "") == []
        assert settings.covered_frameworks(None, "import Metal\n", "") == ["Metal"]

    def test_the_covered_set_is_configuration(self, monkeypatch):
        monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_FRAMEWORKS",
                            {"AVFoundation"})
        assert settings.covered_frameworks(
            "import AVFoundation\nimport Metal\n") == ["AVFoundation"]

    @pytest.mark.parametrize("raw,expected", [
        ("", set()),
        (None, set()),
        (" , ,", set()),
        (" Metal , SwiftUI ", {"Metal", "SwiftUI"}),
        ("metal,Metal", {"metal", "Metal"}),       # case kept, not folded
    ])
    def test_framework_names_keep_their_case(self, raw, expected):
        assert settings._parse_memory_frameworks(raw) == expected

    def test_the_shipped_defaults(self):
        """Asked in a clean subprocess, as test_autonomous_memory_roles does
        for the role set: the module constants are a snapshot of whatever the
        environment held at import, so comparing them here would test .env."""
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("AUTONOMOUS_MEMORY_")}
        out = subprocess.run(
            [sys.executable, "-c",
             "from coding_model_autonomous import executor, settings as s;"
             "print(sorted(s.AUTONOMOUS_MEMORY_FRAMEWORK_GATED_ROLES));"
             "print(sorted(s.AUTONOMOUS_MEMORY_FRAMEWORKS))"],
            env=env, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        gated, frameworks = out.stdout.strip().splitlines()
        assert gated == "['implementer']"
        assert frameworks == str(sorted(COVERED))
        # Nearly every file imports or implies these, so a gate on them is
        # no gate.
        for universal in ("Foundation", "Swift", "XCTest", "Testing",
                          "PackageDescription"):
            assert universal not in COVERED


# ── the framework a type name implies ───────────────────────────────────────

class TestFrameworkForSymbol:
    """An import can only speak for code that exists. A spec that adopts
    GameController names `GCController` while nothing imports the framework
    yet, so the name's prefix has to say where it lives."""

    @pytest.mark.parametrize("name,framework", [
        ("GCController", "GameController"),
        ("GCDualSenseGamepad", "GameController"),
        ("MTLDevice", "Metal"),
        ("MTL4CommandQueue", "Metal"),
        ("MTL4Compiler", "Metal"),
        ("MTKView", "MetalKit"),
        ("MTLFXSpatialScaler", "MetalFX"),
        ("MPSGraph", "MetalPerformanceShaders"),
        ("MDLAsset", "ModelIO"),
        ("ARSession", "ARKit"),
    ])
    def test_each_prefix(self, name, framework):
        assert settings.framework_for_symbol(name) == framework

    def test_the_longest_prefix_wins(self):
        # MTLFX before MTL, MTL4 before MTL.
        assert settings.framework_for_symbol("MTLFXTemporalScaler") == "MetalFX"
        assert settings.framework_for_symbol("MTLFunction") == "Metal"
        assert settings.framework_for_symbol("MTL4ArgumentTable") == "Metal"
        prefixes = [p for p, _ in settings.FRAMEWORK_TYPE_PREFIXES]
        for i, longer in enumerate(prefixes):
            for shorter in prefixes[i + 1:]:
                assert not shorter.startswith(longer) or shorter == longer
            assert not any(longer.startswith(earlier) for earlier in prefixes[:i]), (
                f"{longer} is listed after a prefix of itself and can never match")

    def test_the_longest_prefix_also_refuses(self):
        # `MTLFXx` is not handed down to `MTL`.
        assert settings.framework_for_symbol("MTLFXx") is None

    @pytest.mark.parametrize("name", [
        "ARCHITECTURE", "MTLS", "GCD", "MTK", "MTL", "MTL4",    # no word follows
        "MTLSContext", "GCDQueue",        # an acronym of the project's own
        "Arena", "Mtldevice", "GCcontroller",                   # not the prefix
        "Renderer", "LayerRenderer", "View", "Entity",          # no prefix at all
        "", None,
    ])
    def test_names_that_only_look_prefixed_imply_nothing(self, name):
        assert settings.framework_for_symbol(name) is None

    def test_digits_may_stand_between_prefix_and_word(self):
        assert settings.framework_for_symbol("GC2Thing") == "GameController"
        assert settings.framework_for_symbol("MTLFX2Scaler") == "MetalFX"

    def test_two_acronyms_run_together_are_refused(self):
        # The price of keeping MTLSContext out: these real names imply
        # nothing, and count only once their framework is imported.
        for name in ("MPSCNNConvolution", "ARSCNView", "MTLIOCommandQueue"):
            assert settings.framework_for_symbol(name) is None

    def test_a_project_type_can_read_like_an_api_type(self):
        # `ARCade` cannot be told from `ARCamera` by its spelling. Callers
        # pass only names the project does not declare.
        assert settings.framework_for_symbol("ARCade") == "ARKit"
        assert settings.framework_for_symbol("ARCamera") == "ARKit"

    def test_only_the_root_of_a_dotted_name_is_read(self):
        assert settings.framework_for_symbol("MTLDeviceError.Code") == "Metal"
        assert settings.framework_for_symbol("LayerRenderer.MTLDevice") is None

    def test_a_prefix_cannot_add_a_framework_the_corpus_does_not_cover(self, monkeypatch):
        monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_FRAMEWORKS",
                            {"Metal", "MetalKit"})
        assert settings.framework_for_symbol("GCController") is None
        assert settings.framework_for_symbol("MTKView") == "MetalKit"

    def test_every_mapped_framework_is_a_shipped_default(self):
        assert {f for _, f in settings.FRAMEWORK_TYPE_PREFIXES} <= COVERED
        # The three with no prefix stay import-only.
        assert not {"CompositorServices", "RealityKit", "SwiftUI"} & {
            f for _, f in settings.FRAMEWORK_TYPE_PREFIXES}


# ── the decision ────────────────────────────────────────────────────────────

class TestRetrievalDecision:
    def test_a_gated_role_with_a_covered_framework_retrieves(self):
        assert settings.retrieval_decision(
            "implementer", "swift", ["Metal"]) == (True, "retrieved")

    @pytest.mark.parametrize("frameworks", [None, []])
    def test_a_gated_role_without_one_does_not(self, frameworks):
        assert settings.retrieval_decision(
            "implementer", "swift", frameworks) == (False, "no_covered_framework")

    def test_existing_two_argument_callers_are_unchanged(self):
        assert settings.retrieval_decision("architect", "swift") == (True, "retrieved")
        assert settings.retrieval_decision("implementer", "swift") == (
            False, "no_covered_framework")

    @pytest.mark.parametrize("frameworks", [None, [], ["Metal"]])
    def test_an_ungated_role_is_unaffected(self, frameworks):
        assert settings.retrieval_decision(
            "architect", "swift", frameworks) == (True, "retrieved")

    def test_the_gate_is_a_refinement_not_an_opt_in(self, monkeypatch):
        # Listed as framework-gated, holding a covered framework, and still
        # off: the role never opted in.
        monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_ROLES", {"architect"})
        assert settings.retrieval_decision(
            "implementer", "swift", ["Metal"]) == (False, "role_not_opted_in")

    @pytest.mark.parametrize("language,reason", [
        ("python", "language_not_covered"), (None, "language_unknown")])
    def test_the_language_gate_still_answers_first(self, language, reason):
        # A Python spec should read as a language decision whether or not a
        # framework was found, or the record blames the wrong gate.
        for frameworks in (None, ["Metal"]):
            assert settings.retrieval_decision(
                "implementer", language, frameworks) == (False, reason)

    def test_the_role_match_ignores_case(self):
        assert settings.retrieval_decision(
            "Implementer", "swift", None) == (False, "no_covered_framework")

    def test_an_empty_gated_set_lifts_the_gate(self, monkeypatch):
        monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_FRAMEWORK_GATED_ROLES",
                            set())
        assert settings.retrieval_decision(
            "implementer", "swift", None) == (True, "retrieved")


# ── what the call actually sends ────────────────────────────────────────────

class _Resp:
    status_code = 200

    def __init__(self, payload):
        self._p = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._p


def _capture(monkeypatch, rag=None):
    """Record the kwargs call_agent sends to the server."""
    sent = {}
    payload = {"choices": [{"message": {"content": "hi"},
                            "finish_reason": "stop"}]}
    if rag is not None:
        payload["rag"] = rag

    def fake(model, messages, **kw):
        sent.update(kw)
        return _Resp(payload)

    monkeypatch.setattr(_http, "post_chat_completion", fake)
    return sent


_MSG = [{"role": "user", "content": "x"}]


class TestCallAgent:
    def test_a_retrieving_call_sends_its_frameworks_beside_the_query(self, monkeypatch):
        sent = _capture(monkeypatch)
        _http.call_agent("implementer", _MSG, memory_query="render a frame",
                         language="swift", frameworks=["Metal", "MetalKit"])
        assert sent["skip_memory"] is False
        assert sent["memory_query"] == "render a frame"
        assert sent["memory_frameworks"] == ["Metal", "MetalKit"]

    @pytest.mark.parametrize("frameworks", [None, []])
    def test_a_gated_call_without_a_framework_sends_nothing_to_retrieve_on(
            self, monkeypatch, frameworks):
        sent = _capture(monkeypatch)
        meta = {}
        _http.call_agent("implementer", _MSG, memory_query="tone generator",
                         language="swift", frameworks=frameworks, meta=meta)
        assert sent["skip_memory"] is True
        assert "memory_query" not in sent
        assert "memory_frameworks" not in sent
        # And the record says which gate it was, or this reads as the role
        # never having opted in.
        assert meta["rag"] == {"outcome": "not_requested",
                               "gate": "no_covered_framework"}

    def test_frameworks_are_not_sent_when_another_gate_refuses(self, monkeypatch):
        sent = _capture(monkeypatch)
        _http.call_agent("implementer", _MSG, memory_query="q",
                         language="python", frameworks=["Metal"])
        assert sent["skip_memory"] is True
        assert "memory_frameworks" not in sent

    def test_an_ungated_role_sends_no_filter_of_its_own(self, monkeypatch):
        sent = _capture(monkeypatch)
        _http.call_agent("architect", _MSG, memory_query="q", language="swift")
        assert sent["skip_memory"] is False
        assert "memory_frameworks" not in sent

    def test_an_ungated_role_sends_the_filter_its_caller_passes(self, monkeypatch):
        sent = _capture(monkeypatch)
        _http.call_agent("architect", _MSG, memory_query="q", language="swift",
                         frameworks=["RealityKit"])
        assert sent["memory_frameworks"] == ["RealityKit"]

    def test_the_servers_record_keeps_its_frameworks_and_gains_the_gate(self, monkeypatch):
        _capture(monkeypatch, rag={"outcome": "empty", "hits": 0,
                                   "frameworks": ["Metal"]})
        meta = {}
        _http.call_agent("implementer", _MSG, memory_query="q",
                         language="swift", frameworks=["Metal"], meta=meta)
        assert meta["rag"] == {"outcome": "empty", "hits": 0,
                               "frameworks": ["Metal"], "gate": "retrieved"}

    def test_the_log_line_names_the_frameworks(self, monkeypatch, caplog):
        _capture(monkeypatch)
        with caplog.at_level("INFO", logger="orchestrator.http"):
            _http.call_agent("implementer", _MSG, memory_query="q",
                             language="swift", frameworks=["Metal", "MetalKit"])
            _http.call_agent("implementer", _MSG, memory_query="q",
                             language="swift")
        lines = [r.getMessage() for r in caplog.records
                 if r.getMessage().startswith("calling agent=")]
        assert "rag=on (retrieved, language=swift, frameworks=Metal,MetalKit)" in lines[0]
        assert "rag=off (no_covered_framework, language=swift, frameworks=none)" in lines[1]


# ── the search ──────────────────────────────────────────────────────────────

class _FakeCollection:
    """Records the query Chroma would have been handed."""

    def __init__(self):
        self.kwargs = None

    def query(self, **kwargs):
        self.kwargs = kwargs
        return {"documents": [["# makeRenderPipelineState\n\nKind: method"]],
                "distances": [[0.31]]}


def _service():
    svc = ms.MemoryService.__new__(ms.MemoryService)
    svc._collection = _FakeCollection()
    svc._get_embedding = lambda text: [0.0, 1.0]
    return svc


class TestSearchMemory:
    def test_one_framework_is_an_equality_filter(self):
        svc = _service()
        hits = svc.search_memory("pipeline state", frameworks=["Metal"])
        assert svc._collection.kwargs["where"] == {"framework": "Metal"}
        assert [h["distance"] for h in hits] == [0.31]

    def test_several_frameworks_are_an_in_filter(self):
        svc = _service()
        svc.search_memory("pipeline state", frameworks=["Metal", "MetalKit"])
        assert svc._collection.kwargs["where"] == {
            "framework": {"$in": ["Metal", "MetalKit"]}}

    @pytest.mark.parametrize("frameworks", [None, []])
    def test_no_frameworks_is_no_filter_at_all(self, frameworks):
        # Absent rather than where=None or where={}: the unfiltered query must
        # stay the query it has always been.
        svc = _service()
        svc.search_memory("pipeline state", frameworks=frameworks)
        assert "where" not in svc._collection.kwargs

    def test_positional_callers_still_work(self):
        svc = _service()
        svc.search_memory("pipeline state", 5)
        assert svc._collection.kwargs["n_results"] == 5
        assert "where" not in svc._collection.kwargs

    def test_context_string_hands_the_filter_to_the_search(self):
        svc = ms.MemoryService.__new__(ms.MemoryService)
        seen = {}

        def search(query, n_results=5, **kwargs):
            seen.update(kwargs)
            return [{"document": "# draw(in:)\n\nKind: method", "distance": 0.4}]

        svc.search_memory = search
        assert "draw(in:)" in svc.get_context_string(
            "draw", frameworks=["MetalKit"])
        assert seen == {"frameworks": ["MetalKit"]}

    def test_context_string_without_a_filter_calls_the_search_as_before(self):
        # The stand-ins across the suite take (query, n_results) and nothing
        # else; an always-passed keyword would break every one of them.
        svc = ms.MemoryService.__new__(ms.MemoryService)
        svc.search_memory = lambda query, n_results=5: []
        assert svc.get_context_string("draw") == ""
        assert svc.get_context_string("draw", frameworks=[]) == ""


# ── the chat route ──────────────────────────────────────────────────────────

def _memory(text="MEMORY", hits=2, best_distance=0.33):
    memory = mock.Mock()

    def ctx(query, max_tokens=1000, stats=None, **kwargs):
        if stats is not None:
            stats["hits"] = hits
            stats["best_distance"] = best_distance
        return text

    memory.get_context_string.side_effect = ctx
    return memory


def _inject(monkeypatch, memory, **request_kwargs):
    """Run _maybe_inject_rag_context alone; return the outcome it recorded."""
    monkeypatch.setattr(chat, "rag_metrics", RagRetrievalCollector())
    monkeypatch.setattr(chat.runtime.services, "memory", memory, raising=False)
    request = ChatCompletionRequest(
        model="implementer", messages=[ChatMessage(role="user", content="hello")],
        **request_kwargs)
    outcome: dict = {}
    asyncio.run(chat._maybe_inject_rag_context("SYSTEM", request, outcome))
    return outcome


class TestChatRoute:
    def test_the_requests_frameworks_reach_the_search(self, monkeypatch):
        memory = _memory()
        resp, _ = drive_chat(monkeypatch, memory=memory,
                             collector=RagRetrievalCollector(),
                             memory_query="render a frame",
                             memory_frameworks=["Metal", "MetalKit"])
        call = memory.get_context_string.call_args
        assert call.args == ("render a frame",)
        assert call.kwargs["frameworks"] == ["Metal", "MetalKit"]
        assert resp["rag"]["outcome"] == "injected"
        assert resp["rag"]["frameworks"] == ["Metal", "MetalKit"]

    @pytest.mark.parametrize("request_kwargs", [
        {}, {"memory_frameworks": None}, {"memory_frameworks": []}])
    def test_a_request_without_them_searches_unfiltered(self, monkeypatch,
                                                        request_kwargs):
        memory = _memory()
        resp, _ = drive_chat(monkeypatch, memory=memory,
                             collector=RagRetrievalCollector(), **request_kwargs)
        assert "frameworks" not in memory.get_context_string.call_args.kwargs
        assert resp["rag"]["outcome"] == "injected"
        assert "frameworks" not in resp["rag"]

    def test_an_empty_search_still_says_what_it_searched(self, monkeypatch):
        # "Nothing in Metal's pages" and "nothing in the corpus" are different
        # findings.
        outcome = _inject(monkeypatch, _memory(text="", hits=0),
                          memory_frameworks=["Metal"])
        assert outcome["outcome"] == "empty"
        assert outcome["frameworks"] == ["Metal"]

    def test_an_error_still_says_what_it_searched(self, monkeypatch):
        memory = mock.Mock()
        memory.get_context_string.side_effect = RuntimeError("chroma is down")
        outcome = _inject(monkeypatch, memory, memory_frameworks=["Metal"])
        assert outcome["outcome"] == "error"
        assert outcome["frameworks"] == ["Metal"]

    def test_a_timeout_still_says_what_it_searched(self, monkeypatch):
        async def out_of_time(awaitable, timeout):
            raise asyncio.TimeoutError

        monkeypatch.setattr(chat.asyncio, "wait_for", out_of_time)
        outcome = _inject(monkeypatch, _memory(), memory_frameworks=["Metal"])
        assert outcome["outcome"] == "timeout"
        assert outcome["frameworks"] == ["Metal"]

    def test_a_skipped_call_names_no_frameworks(self, monkeypatch):
        # Nothing was searched, so there is no filter to report.
        memory = _memory()
        outcome = _inject(monkeypatch, memory, skip_memory=True,
                          memory_frameworks=["Metal"])
        assert outcome == {"outcome": "skipped", "agent": "implementer"}
        memory.get_context_string.assert_not_called()

    def test_record_rag_keeps_its_existing_fields(self, monkeypatch):
        collector = RagRetrievalCollector()
        monkeypatch.setattr(chat, "rag_metrics", collector)
        outcome: dict = {}
        chat._record_rag(outcome, "injected", agent="implementer", query="q",
                         hits=1, best_distance=0.4,
                         sources=[{"title": "t", "distance": 0.4}],
                         frameworks=["Metal"])
        assert outcome == {"outcome": "injected", "agent": "implementer",
                           "hits": 1, "best_distance": 0.4,
                           "sources": [{"title": "t", "distance": 0.4}],
                           "frameworks": ["Metal"]}
        assert collector.snapshot()["recent"][0]["hits"] == 1


# ── the call sites ──────────────────────────────────────────────────────────

ENTRIES = [ManifestEntry(path="Renderer.swift", purpose="draws a frame",
                         exports="Renderer")]


def _per_file_frameworks(db, design, existing, reference):
    """Run the per-file path once; return the frameworks it passed."""
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    task = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="impl demo")
    seen = []

    def fake_call_agent(role, messages, **kwargs):
        seen.append(kwargs.get("frameworks"))
        return "<<<FILE: Renderer.swift>>>\nstruct Renderer {}\n<<<END_FILE>>>"

    with mock.patch.object(settings, "DIFF_BASED_EDITS", False), \
         mock.patch.object(_http, "call_agent", side_effect=fake_call_agent):
        code_generation._generate_one_file(
            db, spec, task, "SPEC", design, ENTRIES, ENTRIES[0], [],
            "implementer", [], None,
            existing_by_path=existing, reference_files=reference)
    assert len(seen) == 1
    return seen[0]


class TestPerFileCallSite:
    def test_frameworks_come_from_the_code_the_prompt_carries(self, db):
        got = _per_file_frameworks(
            db,
            design="## Renderer\n\n```swift\nimport SwiftUI\nstruct V {}\n```\n",
            existing={"Renderer.swift": "import Metal\nstruct Renderer {}\n"},
            reference=[("Scene.swift", "import RealityKit\nimport Foundation\n")])
        assert got == ["Metal", "RealityKit", "SwiftUI"]

    def test_code_with_no_covered_import_passes_an_empty_list(self, db):
        got = _per_file_frameworks(
            db, design="## Tone\n\n```swift\nimport AVFoundation\n```\n",
            existing={"Renderer.swift": "import Foundation\n"},
            reference=[("Clock.swift", "import Foundation\n")])
        assert got == []


# What a retrieving implementer call must say: the frameworks its code
# imports, and the names and queries read from that code and from the
# previous attempt's errors. A site that leaves the last three out retrieves
# on the title alone, the query this ticket exists to replace.
_REQUIRED = {"frameworks", "implied_frameworks", "memory_symbols",
             "memory_members", "memory_queries"}
# Each must be read off the one object retrieval_terms returns, under these
# names. A site that computes its own frameworks can pair one text's filter
# with another text's symbols, and misses the frameworks a symbol implies.
_FROM_TERMS = {"frameworks": "frameworks", "implied_frameworks": "implied",
               "memory_symbols": "symbols", "memory_members": "members",
               "memory_queries": "queries"}


def _reads_terms(call: ast.Call) -> bool:
    """Whether every retrieval argument is `<one name>.<field>`."""
    owners = set()
    for keyword in call.keywords:
        field = _FROM_TERMS.get(keyword.arg)
        if field is None:
            continue
        value = keyword.value
        if not (isinstance(value, ast.Attribute) and value.attr == field
                and isinstance(value.value, ast.Name)):
            return False
        owners.add(value.value.id)
    return len(owners) == 1


def _ungated_implementer_sites(source: str) -> tuple[int, list[int]]:
    """(retrieving implementer call sites found, lines of those missing any
    of ``_REQUIRED`` or taking one from somewhere other than the shared
    terms) in one module's source."""
    found, offenders = 0, []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        if name != "call_agent" or not node.args:
            continue
        role = node.args[0]
        if not (isinstance(role, ast.Constant) and role.value == "implementer"):
            continue
        kw = {k.arg for k in node.keywords}
        if "memory_query" not in kw:
            continue
        found += 1
        if not _REQUIRED <= kw or not _reads_terms(node):
            offenders.append(node.lineno)
    return found, offenders


def test_every_retrieving_implementer_site_passes_its_frameworks():
    """A gated role that passes no frameworks never retrieves, and says
    `no_covered_framework` although nobody looked. The next implementer call
    site is where that comes back, and nothing downstream would look wrong.

    Every daemon module is read, not orchestrator_daemon.py alone: since the
    DEV-1007 split that file holds no call_agent at all.
    """
    total, offenders, own_frameworks = 0, [], []
    for path in DAEMON_SOURCES:
        source = path.read_text(encoding="utf-8")
        found, missing = _ungated_implementer_sites(source)
        total += found
        offenders += [f"{path.name}:{line}" for line in missing]
        if "covered_frameworks(" in source:
            own_frameworks.append(path.name)
        if found:
            assert "retrieval_terms(" in source, path.name
    assert not own_frameworks, (
        "the daemon computes frameworks itself instead of through "
        f"retrieval_terms in {own_frameworks}")
    assert total >= 3, "the scan found fewer implementer call sites than the daemon has"
    assert not offenders, (
        "call_agent(\"implementer\", ...) sites pass memory_query without "
        f"all of {sorted(_REQUIRED)} at {offenders}")


def test_the_guard_can_fail():
    """The negative control: the scan flags a site that leaves it out and
    passes one that does not."""
    bad = ("_http.call_agent('implementer', m, memory_query='q',\n"
           "                 language='swift')\n")
    title_only = ("_http.call_agent('implementer', m, memory_query='q',\n"
                  "                 language='swift', frameworks=fw)\n")
    good = ("_http.call_agent('implementer', m, memory_query='q',\n"
            "                 language='swift', frameworks=t.frameworks,\n"
            "                 implied_frameworks=t.implied,\n"
            "                 memory_symbols=t.symbols, memory_members=t.members,\n"
            "                 memory_queries=t.queries)\n")
    # Every argument present, but the frameworks worked out at the site.
    own = good.replace("frameworks=t.frameworks", "frameworks=fw")
    # Or read off a different object from the symbols.
    mixed = good.replace("memory_symbols=t.symbols", "memory_symbols=u.symbols")
    other = "_http.call_agent('architect', m, memory_query='q', language='swift')\n"
    assert _ungated_implementer_sites(bad) == (1, [1])
    assert _ungated_implementer_sites(title_only) == (1, [1])
    assert _ungated_implementer_sites(good) == (1, [])
    assert _ungated_implementer_sites(own) == (1, [1])
    assert _ungated_implementer_sites(mixed) == (1, [1])
    assert _ungated_implementer_sites(other) == (0, [])
