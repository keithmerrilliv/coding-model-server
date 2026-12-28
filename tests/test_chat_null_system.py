"""A null system message is valid, and is not the text "None" (DEV-801)."""
from chat_harness import drive_chat
from coding_model_server.schemas import ChatMessage


def _system_as_sent(monkeypatch, content):
    messages = [ChatMessage(role="system", content=content),
                ChatMessage(role="user", content="hello")]
    drive_chat(monkeypatch, messages=messages)
    return messages[0].content


def test_a_null_system_message_carries_only_the_budget_guidance(monkeypatch):
    sent = _system_as_sent(monkeypatch, None)
    assert sent.strip() and "None" not in sent.splitlines()[0]
    assert _system_as_sent(monkeypatch, "Be brief.") == f"Be brief.\n{sent}"
