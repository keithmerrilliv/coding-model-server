"""Who has waited longest for the card gets it next (DEV-1237)."""
from unittest import mock

import pytest

from coding_model_server import card_queue
from coding_model_server.card_queue import CardQueue
from coding_model_server.llama_server import LlamaServerManager, ModelBusyError

A = {"path": "/models/a.gguf", "n_ctx": 32768}
B = {"path": "/models/b.gguf", "n_ctx": 65536}
C = {"path": "/models/c.gguf", "n_ctx": 65536}


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def server(clock, monkeypatch):
    """A manager whose models start and stop at once and run no process."""
    manager = LlamaServerManager()
    manager._queue = CardQueue(clock)
    manager.started = []

    def start(config):
        manager.started.append(config["path"][-6])
        manager.process = mock.Mock(poll=mock.Mock(return_value=None))
        manager._state = "running"
        manager.current_model_path = config["path"]
        manager.current_model_config = config
        manager.current_runtime_signature = manager._runtime_signature(config)

    monkeypatch.setattr(manager, "start", start)
    for name in ("_shutdown_unlocked", "_wait_for_vram_release", "_check_vram_or_raise",
                 "_restore_slot_state", "_quarantine_unconfirmed_restore"):
        monkeypatch.setattr(manager, name, mock.Mock())
    monkeypatch.setattr(manager, "_gpu_free_mib", mock.Mock(return_value=None))
    monkeypatch.setattr(manager, "_reap_orphaned_slots", mock.Mock(return_value=False))
    return manager


def ask(server, config, agent):
    """True when the request got the card and is running on it."""
    try:
        server.ensure_running(config, agent_id=agent, reserve_slot=True)
        return True
    except ModelBusyError:
        return False


# ── on the server ───────────────────────────────────────────────────────────


def test_the_longest_waiter_gets_the_card_and_not_the_first_to_ask(server, clock):
    assert ask(server, A, "a")
    assert not ask(server, B, "b")
    clock.now += 2
    assert not ask(server, C, "c")
    server.release_slot()
    clock.now += 2
    assert not ask(server, C, "c")      # free, but b was first
    clock.now += 1
    assert ask(server, B, "b")
    server.release_slot()
    clock.now += 1
    assert ask(server, C, "c")
    assert server.started == ["a", "b", "c"]


def test_the_refusal_names_who_is_ahead(server, clock):
    ask(server, A, "a")
    ask(server, B, "b")
    server.release_slot()
    with pytest.raises(ModelBusyError, match="b has waited longer for the card"):
        server.ensure_running(C, agent_id="c")


def test_a_loaded_model_does_not_keep_the_card_forever(server, clock):
    """What starved a spec for an hour: one request for the loaded model after the other."""
    assert ask(server, A, "a")
    waited = 0
    while waited < 3600:
        clock.now += 5
        waited += 5
        if ask(server, B, "b"):
            break
        if ask(server, A, "a"):         # the next request for the same model
            server.release_slot()
        if waited % 30 == 0:            # the one before it ends
            server.release_slot()
    assert waited <= card_queue.PATIENCE_S + 40
    assert server.started == ["a", "b"]


def test_others_may_use_the_loaded_model_while_nobody_has_waited_long(server, clock):
    ask(server, A, "a")
    ask(server, B, "b")
    clock.now += 18
    assert not ask(server, B, "b")
    assert ask(server, A, "a")


def test_several_that_waited_for_one_model_run_on_one_load(server, clock):
    ask(server, A, "a")
    for agent, config in (("b", B), ("c", C)):
        ask(server, config, agent)
    for _ in range(40):                 # both have waited much longer than the patience
        clock.now += 5
        ask(server, B, "b")
        ask(server, C, "c")
    server.release_slot()
    assert ask(server, B, "b")
    clock.now += 5
    assert ask(server, B, "b")          # a second spec, one interval later
    clock.now += card_queue.JOIN_S
    assert not ask(server, C, "c")      # b is at work
    assert not ask(server, B, "b")      # and takes nothing new now: c has waited


def test_a_waiter_that_went_away_holds_nobody_up(server, clock):
    ask(server, A, "a")
    ask(server, B, "b")
    server.release_slot()
    clock.now += card_queue.FORGET_S + 1
    assert ask(server, C, "c")


def test_an_idle_card_goes_to_the_longest_waiter_too(server, clock):
    ask(server, A, "a")
    ask(server, B, "b")
    server.release_slot()
    server.process = None
    server._state = "idle"
    assert not ask(server, C, "c")
    assert ask(server, B, "b")


def test_a_crash_under_a_request_is_recovered_without_queueing(server, clock):
    ask(server, A, "a")
    ask(server, B, "b")
    server.process.poll.return_value = -9
    server.ensure_running(A, agent_id="a")
    assert server.started == ["a", "a"]


def test_without_anybody_waiting_nothing_changes(server, clock):
    for config, agent in ((A, "a"), (B, "b"), (B, "b"), (A, "a")):
        assert ask(server, config, agent)
        server.release_slot()
        clock.now += 300
    assert server.started == ["a", "b", "a"]


def test_the_status_says_who_waits_and_how_long(server, clock):
    assert server.snapshot()["waiting"] == []
    ask(server, A, "a")
    ask(server, B, "b")
    clock.now += 12
    ask(server, C, "c")
    ask(server, B, "b")
    assert server.snapshot()["waiting"] == [{"agent": "b", "seconds": 12}, {"agent": "c", "seconds": 0}]
    clock.now += card_queue.FORGET_S + 1
    assert server.snapshot()["waiting"] == []


# ── the order by itself ─────────────────────────────────────────────────────


def test_a_waiter_keeps_its_place_by_asking(clock):
    queue = CardQueue(clock)
    queue.turned_away("b", "b")
    clock.now += 10
    queue.turned_away("c", "c")
    for _ in range(10):
        clock.now += 10
        queue.turned_away("c", "c")
        queue.turned_away("b", "b")
    assert queue.ahead_for_a_swap("c") == "b" and queue.ahead_for_a_swap("b") is None
    assert [w["seconds"] for w in queue.waiting()] == [110, 100]


def test_one_that_comes_back_after_it_was_forgotten_starts_again(clock):
    queue = CardQueue(clock)
    queue.turned_away("b", "b")
    clock.now += card_queue.FORGET_S + 1
    queue.turned_away("c", "c")
    queue.turned_away("b", "b")
    assert queue.ahead_for_a_swap("b") == "c"


def test_once_loaded_a_model_waits_no_longer(clock):
    queue = CardQueue(clock)
    queue.turned_away("b", "b")
    queue.loaded("b")
    assert queue.waiting() == [] and queue.ahead_for_a_swap("c") is None


def test_a_request_without_a_name_can_wait_too(clock):
    queue = CardQueue(clock)
    queue.turned_away("b", None)
    assert queue.ahead_for_a_swap("c") == "?"
