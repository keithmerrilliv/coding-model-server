"""The requests of a spec, and a request that can be cut while it waits (DEV-1227)."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import pytest
import requests

from coding_model_server import spec_requests as sr
from coding_model_server.llama_server import UpstreamCancel


@pytest.fixture
def model():
    """A server that answers when it is told to. Gives its URL, what it was
    sent, and the event that lets it answer."""
    sent, go = [], threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            sent.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            go.wait(10)
            body = json.dumps({"answer": "grüß"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            """The caller is gone: what this is about."""

    server = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1/chat/completions", sent, go
    go.set()
    server.shutdown()
    server.server_close()


def _until(condition):
    end = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < end, "it did not happen"
        time.sleep(0.005)


# ── which requests are whose ────────────────────────────────────────────────


def test_a_cancel_ends_every_request_of_its_spec_and_no_other():
    registry, mine, also_mine, other = sr.SpecRequests(), mock.Mock(), mock.Mock(), mock.Mock()
    with registry.running("a", mine), registry.running("a", also_mine), registry.running("b", other):
        assert registry.cancel("a") == 2
        mine.close.assert_called_once_with()
        also_mine.close.assert_called_once_with()
        other.close.assert_not_called()
    assert registry.cancel("b") == 0


def test_a_request_that_has_ended_is_not_ended_again():
    registry, request = sr.SpecRequests(), mock.Mock()
    with registry.running("a", request):
        pass
    with pytest.raises(ValueError), registry.running("a", request):
        raise ValueError
    assert registry.cancel("a") == 0
    request.close.assert_not_called()


def test_a_request_that_starts_after_the_cancel_is_ended_at_once():
    registry, late = sr.SpecRequests(), mock.Mock()
    registry.cancel("a")
    with registry.running("a", late):
        late.close.assert_called_once_with()
    assert registry.is_cancelled("a") and not registry.is_cancelled("b") and not registry.is_cancelled(None)


# ── a request that can be cut ───────────────────────────────────────────────


def test_an_answer_comes_back_whole(model):
    url, sent, go = model
    go.set()
    answer = sr.post_json(url, {"messages": ["ü"]}, 5, UpstreamCancel())
    assert (answer.status_code, answer.json()) == (200, {"answer": "grüß"})
    assert "answer" in answer.text and sent == [{"messages": ["ü"]}]


def test_a_cancel_ends_the_wait_for_an_answer(model):
    url, sent, _ = model
    cancel, ended = UpstreamCancel(), []

    def ask():
        try:
            sr.post_json(url, {}, 30, cancel)
        except requests.exceptions.ConnectionError as e:
            ended.append(e)
    thread = threading.Thread(target=ask)
    thread.start()
    _until(lambda: sent)
    cancel.close()
    thread.join(3)
    assert not thread.is_alive() and len(ended) == 1


def test_cancelled_before_it_connected_it_gets_no_answer(model):
    url, _, go = model
    go.set()
    cancel = UpstreamCancel()
    cancel.close()
    with pytest.raises(requests.exceptions.ConnectionError):
        sr.post_json(url, {}, 5, cancel)


def test_the_errors_are_those_the_caller_knows(model):
    url, *_ = model
    with pytest.raises(requests.exceptions.ReadTimeout):
        sr.post_json(url, {}, 0.1, UpstreamCancel())
    with pytest.raises(requests.exceptions.ConnectionError):
        sr.post_json("http://127.0.0.1:1/v1/chat/completions", {}, 5, UpstreamCancel())
