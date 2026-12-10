"""Markdown to Atlassian Document Format, for text the pipeline sends to Jira.

Gate prompts, spec text and run comments are Markdown. Jira's REST v2 reads
a string body as wiki markup, where a line starting with ``#`` is a numbered
list item and ``:)`` is an emoticon, so Markdown sent there comes out
scrambled. ADF text nodes are literal: nothing in them is markup, and
nothing needs escaping.

The document is built to pass Jira's schema, which is stricter than
Markdown: a list item must open with a paragraph or code block, headings
and quotes cannot sit inside a list item or table cell, and inline code
takes no other mark except a link. Where Markdown allows more, the content
is kept and the structure is flattened.
"""
from __future__ import annotations

from typing import Any, Optional

Node = dict[str, Any]

# What Jira accepts as the first child of a list item, and inside one at all.
_LIST_ITEM_FIRST = ("paragraph", "codeBlock")
_LIST_ITEM_ANY = ("paragraph", "codeBlock", "bulletList", "orderedList")
_CELL_ANY = ("paragraph", "codeBlock", "bulletList", "orderedList")


def plain_document(text: str) -> Node:
    """The text in one code block: the form Jira cannot misread or refuse."""
    block: Node = {"type": "codeBlock"}
    if text:
        block["content"] = [{"type": "text", "text": text}]
    return {"version": 1, "type": "doc", "content": [block]}


def markdown_to_adf(markdown: str) -> Node:
    """An ADF document for ``markdown``. Raises ImportError when
    markdown-it-py is not installed; the caller decides the fallback."""
    from markdown_it import MarkdownIt
    from markdown_it.tree import SyntaxTreeNode

    parser = MarkdownIt("commonmark").enable(["table", "strikethrough"])
    tree = SyntaxTreeNode(parser.parse(markdown or ""))
    content = _blocks(tree.children)
    if not content:
        content = [{"type": "paragraph"}]
    return {"version": 1, "type": "doc", "content": content}


# ── Blocks ───────────────────────────────────────────────────────────────────

def _blocks(nodes: list) -> list[Node]:
    out: list[Node] = []
    for node in nodes:
        out.extend(_block(node))
    return out


def _block(node) -> list[Node]:
    kind = node.type
    if kind == "heading":
        level = int(node.tag[1:]) if node.tag[1:].isdigit() else 1
        return [_with_content({"type": "heading", "attrs": {"level": level}},
                              _inlines(node.children))]
    if kind == "paragraph":
        inline = _inlines(node.children)
        return [{"type": "paragraph", "content": inline}] if inline else []
    if kind in ("fence", "code_block"):
        block: Node = {"type": "codeBlock"}
        language = (node.info or "").strip().split(" ")[0] if kind == "fence" else ""
        if language:
            block["attrs"] = {"language": language}
        text = node.content.rstrip("\n")
        if text:
            block["content"] = [{"type": "text", "text": text}]
        return [block]
    if kind in ("bullet_list", "ordered_list"):
        return [_list(node)]
    if kind == "blockquote":
        inner = _restrict(_blocks(node.children), _LIST_ITEM_ANY)
        return [{"type": "blockquote", "content": inner}] if inner else []
    if kind == "hr":
        return [{"type": "rule"}]
    if kind == "table":
        return [_table(node)]
    if kind == "html_block":
        return [_paragraph_of(node.content.strip())]
    if kind == "inline":
        inline = _inlines([node])
        return [{"type": "paragraph", "content": inline}] if inline else []
    # A block this module does not know: keep its text, lose its shape.
    return _blocks(node.children) if node.children else []


def _list(node) -> Node:
    items: list[Node] = []
    for item in node.children:
        content = _restrict(_blocks(item.children), _LIST_ITEM_ANY)
        if not content or content[0]["type"] not in _LIST_ITEM_FIRST:
            content.insert(0, {"type": "paragraph"})
        items.append({"type": "listItem", "content": content})
    if node.type == "ordered_list":
        out: Node = {"type": "orderedList", "content": items}
        start = node.attrs.get("start")
        if start not in (None, 1, "1"):
            out["attrs"] = {"order": int(start)}
        return out
    return {"type": "bulletList", "content": items}


def _table(node) -> Node:
    rows: list[Node] = []
    for section in node.children:            # thead, tbody
        for row in section.children:
            cells: list[Node] = []
            for cell in row.children:
                inline = _inlines(cell.children)
                paragraph: Node = {"type": "paragraph"}
                if inline:
                    paragraph["content"] = inline
                cells.append({
                    "type": "tableHeader" if cell.type == "th" else "tableCell",
                    "content": [paragraph],
                })
            if cells:
                rows.append({"type": "tableRow", "content": cells})
    return {"type": "table", "content": rows}


def _restrict(blocks: list[Node], allowed: tuple[str, ...]) -> list[Node]:
    """``blocks`` with anything outside ``allowed`` flattened to paragraphs."""
    out: list[Node] = []
    for block in blocks:
        if block["type"] in allowed:
            out.append(block)
        elif block["type"] == "heading":
            inline = [_marked(n, {"type": "strong"}) for n in block.get("content", [])]
            if inline:
                out.append({"type": "paragraph", "content": inline})
        elif block["type"] == "rule":
            continue
        elif block["type"] == "table":
            for row in block["content"]:
                for cell in row["content"]:
                    out.extend(_restrict(cell["content"], allowed))
        else:
            out.extend(_restrict(block.get("content", []), allowed))
    return out


def _paragraph_of(text: str) -> Node:
    return _with_content({"type": "paragraph"}, [_text(text)] if text else [])


def _with_content(node: Node, content: list[Node]) -> Node:
    if content:
        node["content"] = content
    return node


# ── Inlines ──────────────────────────────────────────────────────────────────

_MARKS = {"strong": "strong", "em": "em", "s": "strike"}


def _inlines(nodes: list, marks: Optional[list[Node]] = None) -> list[Node]:
    marks = marks or []
    out: list[Node] = []
    for node in nodes:
        kind = node.type
        if kind == "inline":
            out.extend(_inlines(node.children, marks))
        elif kind == "text":
            if node.content:
                out.append(_text(node.content, marks))
        elif kind == "code_inline":
            if node.content:
                # Inline code takes a link and nothing else.
                links = [m for m in marks if m["type"] == "link"]
                out.append(_text(node.content, [{"type": "code"}] + links))
        elif kind == "softbreak":
            out.append(_text(" ", marks))
        elif kind == "hardbreak":
            out.append({"type": "hardBreak"})
        elif kind in _MARKS:
            mark = {"type": _MARKS[kind]}
            inner = marks if mark in marks else marks + [mark]
            out.extend(_inlines(node.children, inner))
        elif kind == "link":
            href = str(node.attrs.get("href") or "")
            inner = marks
            if href and not any(m["type"] == "link" for m in marks):
                inner = marks + [{"type": "link", "attrs": {"href": href}}]
            out.extend(_inlines(node.children, inner))
        elif kind == "image":
            label = node.content or str(node.attrs.get("src") or "")
            if label:
                out.append(_text(label, marks))
        elif kind == "html_inline":
            if node.content:
                out.append(_text(node.content, marks))
        elif node.children:
            out.extend(_inlines(node.children, marks))
        elif getattr(node, "content", ""):
            out.append(_text(node.content, marks))
    return _merged(out)


def _text(text: str, marks: Optional[list[Node]] = None) -> Node:
    node: Node = {"type": "text", "text": text}
    if marks:
        node["marks"] = [dict(m) for m in marks]
    return node


def _marked(node: Node, mark: Node) -> Node:
    """``node`` with ``mark`` added, unless it is inline code or not text."""
    if node.get("type") != "text":
        return node
    marks = list(node.get("marks", []))
    if any(m["type"] == "code" for m in marks) or mark in marks:
        return node
    return {**node, "marks": marks + [mark]}


def _merged(nodes: list[Node]) -> list[Node]:
    """Adjacent text nodes with the same marks joined into one."""
    out: list[Node] = []
    for node in nodes:
        last = out[-1] if out else None
        if (last is not None and last["type"] == "text" and node["type"] == "text"
                and last.get("marks") == node.get("marks")):
            last["text"] += node["text"]
        else:
            out.append(node)
    return out
