"""The chat route retrieves on `memory_query` when a request carries one.

Without it the last user message is the query, and the embedding model keeps
only its first 256 tokens (~1000 chars).
"""
from unittest import mock


from chat_harness import drive_chat
from coding_model_server.schemas import ChatMessage

# The limit that makes this bug possible. ~4 chars/token.
TRUNCATION_CHARS = 256 * 4


def _run(monkeypatch, memory, **kwargs):
    drive_chat(monkeypatch, memory=memory, messages=[
        ChatMessage(role="user", content="the whole spec goes here")], **kwargs)
    return memory.get_context_string.call_args[0][0]


class TestServerPrefersExplicitQuery:
    def test_memory_query_is_used_when_given(self, monkeypatch):
        memory = mock.Mock()
        memory.get_context_string.return_value = "ctx"
        used = _run(monkeypatch, memory, memory_query="CentipedeChain.swift")
        assert used == "CentipedeChain.swift"

    def test_falls_back_to_last_user_message(self, monkeypatch):
        """Chat behavior must not change — nothing sets memory_query there."""
        memory = mock.Mock()
        memory.get_context_string.return_value = "ctx"
        used = _run(monkeypatch, memory)
        assert used == "the whole spec goes here"
