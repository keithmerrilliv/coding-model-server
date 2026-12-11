"""The memory search can be restricted to named frameworks.

A request's `memory_frameworks` become a metadata filter on the search, and
the retrieval record says which frameworks were searched whatever the outcome.
"""
import asyncio
from unittest import mock

import pytest

from chat_harness import drive_chat
from coding_model_server import memory_service as ms
from coding_model_server.metrics import RagRetrievalCollector
from coding_model_server.routes import chat
from coding_model_server.schemas import ChatCompletionRequest, ChatMessage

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
