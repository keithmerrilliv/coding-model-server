"""Markdown sent to Jira becomes a document Jira's schema accepts, and
text that wiki markup would misread stays literal."""
import pytest

from coding_model_autonomous.jira_adf import markdown_to_adf, plain_document
from coding_model_autonomous.jira_client import AtlassianApiJiraClient


def _walk(node):
    yield node
    for child in node.get("content", []):
        yield from _walk(child)


def _types(doc):
    return [n["type"] for n in doc["content"]]


def _text(node):
    return "".join(n.get("text", "") for n in _walk(node))


def test_headings_are_headings_not_numbered_items():
    doc = markdown_to_adf("# Title\n\n## Overview\n\nBody.\n\n### Deep\n")
    assert _types(doc) == ["heading", "heading", "paragraph", "heading"]
    assert [n["attrs"]["level"] for n in doc["content"] if n["type"] == "heading"] == [1, 2, 3]
    assert not any(n["type"] == "orderedList" for n in _walk(doc))


def test_a_numbered_list_is_one_list_in_order():
    doc = markdown_to_adf("**Steps:**\n1. One.\n2. Two.\n3. Three.\n")
    lists = [n for n in _walk(doc) if n["type"] == "orderedList"]
    assert len(lists) == 1
    assert [_text(i) for i in lists[0]["content"]] == ["One.", "Two.", "Three."]


def test_a_list_starting_past_one_keeps_its_number():
    doc = markdown_to_adf("4. Four.\n5. Five.\n")
    assert doc["content"][0]["attrs"] == {"order": 4}


def test_smiley_sequences_in_code_and_prose_stay_text():
    doc = markdown_to_adf(
        "**record(initials:score:wave:):** call `normalizedInitials(_:)` :)\n")
    assert not any(n["type"] == "emoji" for n in _walk(doc))
    code = [n for n in _walk(doc)
            if any(m["type"] == "code" for m in n.get("marks", []))]
    assert [n["text"] for n in code] == ["normalizedInitials(_:)"]
    assert "record(initials:score:wave:):" in _text(doc)


def test_a_fence_is_a_code_block_with_its_language_and_literal_body():
    doc = markdown_to_adf("```swift\nlet a = [1]  // *not bold*\n# not a heading\n```\n")
    block = doc["content"][0]
    assert block["type"] == "codeBlock"
    assert block["attrs"] == {"language": "swift"}
    assert block["content"] == [
        {"type": "text", "text": "let a = [1]  // *not bold*\n# not a heading"}]


def test_inline_code_carries_no_other_mark():
    doc = markdown_to_adf("**bold `code` bold** and [`linked`](https://example.com)\n")
    for node in _walk(doc):
        marks = [m["type"] for m in node.get("marks", [])]
        if "code" in marks:
            assert set(marks) <= {"code", "link"}


def test_no_text_node_is_empty():
    doc = markdown_to_adf("# \n\n- \n\n``\n\n****\n\n| a | b |\n|---|---|\n|   | x |\n")
    assert all(n["text"] for n in _walk(doc) if n["type"] == "text")


def test_a_list_item_opens_with_a_paragraph_and_holds_no_heading():
    doc = markdown_to_adf("- - nested first\n- ## heading in item\n- > quoted\n")
    for item in (n for n in _walk(doc) if n["type"] == "listItem"):
        assert item["content"][0]["type"] in ("paragraph", "codeBlock")
        assert all(c["type"] in ("paragraph", "codeBlock", "bulletList", "orderedList")
                   for c in item["content"])
    assert "heading in item" in _text(doc) and "quoted" in _text(doc)


def test_a_table_keeps_its_cells():
    doc = markdown_to_adf("| Name | Score |\n|---|---|\n| KMA | 1200 |\n")
    table = doc["content"][0]
    assert table["type"] == "table"
    assert [c["type"] for c in table["content"][0]["content"]] == ["tableHeader"] * 2
    assert [_text(c) for c in table["content"][1]["content"]] == ["KMA", "1200"]


def test_bullets_with_pipes_and_checkboxes_stay_bullets():
    doc = markdown_to_adf("- [ ] C1: empty\n- C2 | setup: `var t` | act: `t.go()`\n")
    assert _types(doc) == ["bulletList"]
    assert _text(doc["content"][0]["content"][0]).startswith("[ ] C1")


def test_empty_text_is_still_a_document():
    assert markdown_to_adf("")["content"] == [{"type": "paragraph"}]
    assert plain_document("")["content"] == [{"type": "codeBlock"}]


# ── The real client posts documents through REST v3 ──────────────────────────

class _Refused(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.response = type("R", (), {"status_code": status})()


class _Wire:
    def __init__(self, fail_with=None):
        self.posts = []
        self.fail_with = fail_with

    def post(self, path, data=None):
        self.posts.append((path, data))
        if self.fail_with is not None and len(self.posts) == 1:
            raise self.fail_with
        return {"key": "AUTO-1"}


def _client(wire):
    client = AtlassianApiJiraClient.__new__(AtlassianApiJiraClient)
    client._jira = wire
    client.project_key = "AUTO"
    return client


def test_create_issue_posts_a_document_to_v3():
    wire = _Wire()
    key = _client(wire).create_issue("s", "# Design\n\n`f(_:)`", parent_epic_key="AUTO-9")
    path, data = wire.posts[0]
    assert key == "AUTO-1" and path == "rest/api/3/issue"
    fields = data["fields"]
    assert fields["parent"] == {"key": "AUTO-9"}
    assert fields["description"]["type"] == "doc"
    assert fields["description"]["content"][0]["type"] == "heading"


def test_create_epic_and_comment_post_documents():
    wire = _Wire()
    client = _client(wire)
    client.create_epic("s", "spec text")
    client.add_comment("AUTO-1", "**note**")
    assert wire.posts[0][1]["fields"]["description"]["type"] == "doc"
    assert wire.posts[1][0] == "rest/api/3/issue/AUTO-1/comment"
    assert wire.posts[1][1]["body"]["type"] == "doc"


def test_a_refused_document_is_sent_again_as_plain_text():
    wire = _Wire(fail_with=_Refused(400))
    _client(wire).create_issue("s", "# Design")
    assert len(wire.posts) == 2
    assert wire.posts[1][1]["fields"]["description"] == plain_document("# Design")


def test_any_other_failure_is_not_retried():
    wire = _Wire(fail_with=_Refused(502))
    with pytest.raises(_Refused):
        _client(wire).create_issue("s", "# Design")
    assert len(wire.posts) == 1
