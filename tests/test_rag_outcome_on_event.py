"""A retrieval outcome rides the chat response.

The in-memory ring holds 50 entries per process and a restart erases it, so
the response carries the same record for a caller to keep.
"""
from unittest import mock

from chat_harness import drive_chat
from coding_model_server.metrics import RagRetrievalCollector
from coding_model_autonomous.executor import agent_event_fields


def _run_chat(monkeypatch, memory, collector, **kwargs):
    """Drive the real handler and RETURN the completion, so the wire shape is
    assertable. The sibling harness in test_rag_metrics discards it."""
    result, _ = drive_chat(monkeypatch, memory=memory, collector=collector,
                           **kwargs)
    return result


def _memory_returning(text, hits=None, best_distance=None):
    memory = mock.Mock()

    def ctx(query, max_tokens=1000, stats=None):
        if stats is not None:
            if hits is not None:
                stats["hits"] = hits
            if best_distance is not None:
                stats["best_distance"] = best_distance
        return text

    memory.get_context_string.side_effect = ctx
    return memory


class TestOutcomeRidesTheResponse:
    def test_injection_is_reported_on_the_wire(self, monkeypatch):
        memory = _memory_returning("MEMORY", hits=3, best_distance=0.31)
        resp = _run_chat(monkeypatch, memory, RagRetrievalCollector())
        assert resp["rag"] == {
            "outcome": "injected", "agent": "implementer",
            "hits": 3, "best_distance": 0.31,
        }

    def test_empty_is_reported_and_is_not_silence(self, monkeypatch):
        """'Ran and matched nothing' is the healthy state for a centipede spec
        against a corpus of Apple API docs — but only if it is visible."""
        memory = _memory_returning("", hits=0, best_distance=0.57)
        resp = _run_chat(monkeypatch, memory, RagRetrievalCollector())
        assert resp["rag"]["outcome"] == "empty"
        assert resp["rag"]["hits"] == 0
        assert resp["rag"]["best_distance"] == 0.57

    def test_skipped_is_reported(self, monkeypatch):
        memory = _memory_returning("MEMORY")
        resp = _run_chat(monkeypatch, memory, RagRetrievalCollector(),
                         skip_memory=True)
        assert resp["rag"]["outcome"] == "skipped"

    def test_no_memory_service_attaches_nothing(self, monkeypatch):
        """An absent key and a recorded 'skipped' are different facts: one is a
        server with retrieval switched off, the other is a caller declining it.
        DEV-488 hid for nine architect calls in exactly that gap."""
        resp = _run_chat(monkeypatch, None, RagRetrievalCollector())
        assert "rag" not in resp

    def test_ring_and_wire_report_the_same_numbers(self, monkeypatch):
        """The whole reason _record_rag exists: two call sites cannot drift."""
        collector = RagRetrievalCollector()
        memory = _memory_returning("MEMORY", hits=7, best_distance=0.42)
        resp = _run_chat(monkeypatch, memory, collector)
        ring = collector.snapshot()["recent"][0]
        assert resp["rag"]["outcome"] == ring["outcome"]
        assert resp["rag"]["hits"] == ring["hits"]
        assert resp["rag"]["best_distance"] == ring["best_distance"]
        assert resp["rag"]["agent"] == ring["agent"]

    def test_query_text_never_rides_the_response(self, monkeypatch):
        """The ring truncates a query because it feeds a dashboard poll. The
        event payload should not carry it at all: a spec paragraph in every
        AGENT_RAN row is a lot of bytes to store to answer a question nobody
        asked, and it is user content in a telemetry record."""
        memory = _memory_returning("MEMORY", hits=1, best_distance=0.3)
        resp = _run_chat(monkeypatch, memory, RagRetrievalCollector())
        assert "query" not in resp["rag"]


class TestFinishReasonReachesTheEvent:
    """DEV-691, architect sub-case. `truncated` alone cannot distinguish a
    model that stopped early from a budget overrun; run 39's architect ended
    its turn at 5,361 and 3,352 completion tokens against a 10,000 budget and
    the event could not say so."""

    def test_finish_reason_is_carried(self):
        out = agent_event_fields({"agent": "dense_architect",
                                  "finish_reason": "stop"})
        assert out["finish_reason"] == "stop"

    def test_length_is_carried_alongside_truncated(self):
        out = agent_event_fields({"agent": "x", "finish_reason": "length",
                                  "truncated": True})
        assert out["finish_reason"] == "length"
        assert out["truncated"] is True

    def test_absent_finish_reason_is_omitted(self):
        out = agent_event_fields({"agent": "x"})
        assert "finish_reason" not in out

    def test_none_finish_reason_is_omitted(self):
        """call_agent writes `fr or None`, so None is the unreported case."""
        out = agent_event_fields({"agent": "x", "finish_reason": None})
        assert "finish_reason" not in out
