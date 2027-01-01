"""Which model requests run for which spec, and a request another thread can cut.

A cancelled spec's request would otherwise write its answer to nobody while
every other spec waits for the model. This module tracks the running requests
per spec and provides a non-streaming JSON post whose socket can be shut down
from another thread, so the model stops instead of finishing a request nobody
reads.
"""
import http.client
import json
import socket
import threading
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Optional, Protocol

import requests.exceptions


HEADER = "X-Spec-Id"  # the request header that names the spec


class Closable(Protocol):
    def close(self) -> None: ...


class SpecRequests:
    """Which closable requests belong to which spec, and which specs are gone.

    One lock guards all of the state so any thread may register, cancel or
    ask. No close() is called while the lock is held: a close() runs user code
    on another thread's object and holding the lock across it could stall
    every other spec's bookkeeping.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: dict[str, list[Closable]] = {}
        self._cancelled: set[str] = set()

    def is_cancelled(self, spec_id: Optional[str]) -> bool:
        if spec_id is None:
            return False
        with self._lock:
            return spec_id in self._cancelled

    @contextmanager
    def running(self, spec_id: str, request: Closable) -> Iterator[None]:
        """Own this request to this spec for the length of the block.

        A spec cancelled before the block starts gets its request closed at
        once, but the block still runs: the caller decides what to do with a
        request that is cut before it began.
        """
        with self._lock:
            already_cancelled = spec_id in self._cancelled
            self._running.setdefault(spec_id, []).append(request)
        if already_cancelled:
            request.close()
        try:
            yield
        finally:
            with self._lock:
                live = self._running.get(spec_id)
                if live is not None:
                    for index, item in enumerate(live):
                        if item is request:
                            del live[index]
                            break
                    if not live:
                        del self._running[spec_id]

    def cancel(self, spec_id: str) -> int:
        """Cut every request of this spec now, and remember the spec is gone.

        A cancelled spec never comes back: a request that had not started yet
        is closed on arrival rather than being left to run for a spec that is
        over. Returns how many requests were cut.
        """
        with self._lock:
            self._cancelled.add(spec_id)
            pending = self._running.pop(spec_id, [])
        for request in pending:
            request.close()
        return len(pending)


spec_requests = SpecRequests()  # the one the server uses


@dataclass(frozen=True)
class Answer:
    status_code: int
    text: str

    def json(self) -> Any:
        return json.loads(self.text)


class _SocketShutter:
    """A connection another thread can cut.

    Only shut down, not closed: a closed HTTPConnection opens a new one by
    itself at the next send, and a request cancelled before it was sent would
    go out after all. Shut down, its next send or read fails at once.
    """

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    def close(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # already gone


def post_json(url: str, payload: dict, timeout: float, cancel: Any) -> Answer:
    """POST payload as JSON and wait for the whole answer.

    This uses http.client rather than requests because, without streaming,
    requests gives no access to the connection until the model is finished, so
    nothing could cut it. The connection is registered on ``cancel`` right
    after connecting, which also ends a cancel that happened before then.
    """
    parts = urllib.parse.urlsplit(url)
    secure = parts.scheme == "https"
    host = parts.hostname or ""
    port = parts.port or (443 if secure else 80)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    body = json.dumps(payload).encode("utf-8")
    connection: http.client.HTTPConnection = (
        http.client.HTTPSConnection(host, port, timeout=timeout)
        if secure
        else http.client.HTTPConnection(host, port, timeout=timeout)
    )
    try:
        connection.connect()
        assert connection.sock is not None
        cancel.register(_SocketShutter(connection.sock))
        connection.putrequest("POST", path)
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(len(body)))
        connection.endheaders(body)
        response = connection.getresponse()
        raw = response.read()
        # A wrong byte must not lose an answer that otherwise arrived whole.
        return Answer(status_code=response.status,
                      text=raw.decode("utf-8", errors="replace"))
    except TimeoutError as e:
        # TimeoutError is an OSError, so this has to be caught first.
        raise requests.exceptions.ReadTimeout(str(e)) from e
    except (OSError, http.client.HTTPException) as e:
        raise requests.exceptions.ConnectionError(str(e)) from e
    finally:
        try:
            connection.close()
        except OSError:
            pass
