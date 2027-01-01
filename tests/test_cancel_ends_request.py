"""Cancelling a spec ends its model request, and no other one (DEV-1227)."""
import asyncio
from unittest import mock

import pytest
import requests
from chat_harness import FakeRequest
from fastapi import HTTPException

import coding_model_server.routes.autonomous as autonomous_routes
from coding_model_autonomous import _http, outcome
from coding_model_autonomous.models import SpecStatus
from coding_model_server import llama_server, orchestrator_daemon, spec_requests as sr
from coding_model_server.llama_server import LlamaServerManager, UpstreamCancel
from coding_model_server.routes import chat
from coding_model_server.runtime import AdmissionController
from coding_model_server.schemas import ChatCompletionRequest, ChatMessage


@pytest.fixture
def registry(monkeypatch):
    """A registry of its own for the routes, as the real one never forgets."""
    fresh = sr.SpecRequests()
    monkeypatch.setattr(chat, "spec_requests", fresh)
    monkeypatch.setattr(autonomous_routes, "spec_requests", fresh)
    return fresh


# ── a cut request and crash recovery ────────────────────────────────────────


def _post(manager, url, cancel):
    return manager._post_with_recovery(url, {}, stream=False, model_config={"path": "m"}, rid="r", cancel=cancel)


def test_a_cancel_is_no_crash_to_recover_from(monkeypatch):
    """A dead child is started again and the request sent once more. Not this one."""
    manager, cancel = LlamaServerManager(), UpstreamCancel()
    monkeypatch.setattr(manager, "ensure_running", mock.Mock())

    def cut(*args):
        cancel.close()
        raise requests.exceptions.ConnectionError("cut")
    monkeypatch.setattr(llama_server, "post_json", cut)
    with pytest.raises(requests.exceptions.ConnectionError):
        _post(manager, "http://x/", cancel)
    manager.ensure_running.assert_not_called()


def test_a_crash_is_still_recovered_from(monkeypatch):
    manager, answer = LlamaServerManager(), sr.Answer(200, "{}")
    monkeypatch.setattr(manager, "ensure_running", mock.Mock())
    monkeypatch.setattr(llama_server, "post_json",
                        mock.Mock(side_effect=[requests.exceptions.ConnectionError("died"), answer]))
    assert _post(manager, "http://x/", UpstreamCancel()) is answer
    manager.ensure_running.assert_called_once()


# ── the routes ──────────────────────────────────────────────────────────────


def _chat(monkeypatch, spec_id, proxy_sync=None):
    """The chat route with its model played by *proxy_sync*; (manager, admission, call)."""
    manager, admission = mock.Mock(), AdmissionController(1)
    manager.tokenize.side_effect = lambda text: len(text or "") // 4
    manager.proxy_sync.side_effect = proxy_sync or (lambda *a, **k: {"ok": True})
    monkeypatch.setattr(chat, "llama_server_manager", manager)
    monkeypatch.setattr(chat, "chat_admission", admission)
    raw = FakeRequest()
    raw.headers = {sr.HEADER: spec_id} if spec_id else {}
    request = ChatCompletionRequest(model="implementer", messages=[ChatMessage(role="user", content="hi")], stream=False)
    return manager, admission, lambda: asyncio.run(chat.chat_completions(request, raw))


def test_a_cancelled_spec_gets_no_model(monkeypatch, registry):
    registry.cancel("spec_a")
    manager, admission, call = _chat(monkeypatch, "spec_a")
    with pytest.raises(HTTPException) as refused:
        call()
    assert refused.value.status_code == 409 and "spec_a was cancelled" in refused.value.detail
    manager.ensure_running.assert_not_called()
    assert admission.in_flight == 0


def test_a_running_request_ends_with_409_and_gives_its_places_back(monkeypatch, registry):
    def until_cut(*args, upstream_cancel, **kwargs):
        assert registry.cancel("spec_a") == 1
        assert upstream_cancel.closed
        raise requests.exceptions.ConnectionError("cut")
    manager, admission, call = _chat(monkeypatch, "spec_a", until_cut)
    with pytest.raises(HTTPException) as refused:
        call()
    assert refused.value.status_code == 409
    assert admission.in_flight == 0
    manager.release_slot.assert_called_once_with()


def test_a_lost_connection_nobody_cut_is_what_it_was(monkeypatch, registry):
    def lost(*args, **kwargs):
        raise requests.exceptions.ConnectionError("gone")
    _, _, call = _chat(monkeypatch, "spec_a", lost)
    with pytest.raises(HTTPException) as refused:
        call()
    assert refused.value.status_code == 502


@pytest.mark.parametrize("spec_id", ["spec_a", None])
def test_an_answer_is_what_it_was_and_only_a_spec_can_be_cut(monkeypatch, registry, spec_id):
    manager, _, call = _chat(monkeypatch, spec_id)
    assert call() == {"ok": True}
    cancel = manager.proxy_sync.call_args.kwargs["upstream_cancel"]
    assert isinstance(cancel, UpstreamCancel) if spec_id else cancel is None
    assert registry.cancel("spec_a") == 0


def test_the_cancel_command_ends_the_request_and_says_so(db, monkeypatch, registry):
    monkeypatch.setattr(autonomous_routes, "get_autonomous_db", lambda: db)
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    db.update_spec_status(spec.id, SpecStatus.EXECUTING)
    request = mock.Mock()
    with registry.running(spec.id, request):
        assert autonomous_routes.cancel_spec(spec.id)["requests_ended"] == 1
    request.close.assert_called_once_with()


# ── the orchestrator ────────────────────────────────────────────────────────


def test_a_request_names_the_spec_it_is_for():
    assert sr.HEADER not in _http._headers()
    with _http.for_spec("spec_a"):
        assert _http._headers()[sr.HEADER] == "spec_a"
    assert sr.HEADER not in _http._headers()


def test_every_pass_of_a_spec_runs_in_its_name():
    scheduler, seen = orchestrator_daemon.SpecScheduler(max_workers=1), []
    for spec_id in ("spec_a", "spec_b"):
        assert scheduler.submit(spec_id, "plan", lambda x: seen.append((x, _http._headers()[sr.HEADER])), spec_id)
    assert scheduler.drain(5)
    assert seen == [("spec_a", "spec_a"), ("spec_b", "spec_b")]


@pytest.mark.parametrize("retry", [True, False])
def test_409_ends_the_work_and_is_not_tried_again(monkeypatch, retry):
    post = mock.Mock(return_value=mock.Mock(status_code=409, text="spec spec_a was cancelled"))
    monkeypatch.setattr(_http._SESSION, "post", post)
    with pytest.raises(_http.SpecCancelled, match="spec_a was cancelled"):
        _http.post_chat_completion("m", [], timeout=5, retry_5xx=retry)
    post.assert_called_once()


def test_it_is_the_exception_that_judges_nobody():
    judged = outcome.classify_exception(_http.SpecCancelled("x"), role="architect")
    assert judged.cls is outcome.FailureClass.SHUTDOWN
