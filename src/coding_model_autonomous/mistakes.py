"""Deliberate mistakes in source code, one at a time (DEV-1256).

Tests that pass say nothing about whether they could have failed. This makes
small mistakes in the code they are about, such as a comparison turned round or
a number changed, so that somebody can run the tests and see whether they
notice. Each mistake is a whole new text of the file with one line changed.

The rules are fixed and the choice is the same every time: a model asked for
mistakes would vouch for its own ideas, and a run could not be repeated.
Nothing here runs or writes anything.
"""
from __future__ import annotations

import dataclasses
import io
import re
import tokenize
from pathlib import PurePosixPath
from typing import Collection, Iterator, NamedTuple, Optional

_PYTHON = frozenset({".py"})
_SCRIPT = frozenset({".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx"})
_C = frozenset({".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp"})


@dataclasses.dataclass(frozen=True)
class Mistake:
    path: str
    line: int       # from 1
    before: str     # the line as it was, without its indentation
    after: str      # and with the mistake
    source: str     # the whole file with the mistake


class _Token(NamedTuple):
    kind: str       # "name", "number", "op" or "other"
    text: str
    line: int       # from 1
    column: int     # from 0


# Turned round, not moved by one: `<` for `<=` is often no mistake at all.
_COMPARISONS = {"==": "!=", "!=": "==", "===": "!==", "!==": "===",
                "<": ">=", ">=": "<", ">": "<=", "<=": ">"}
_LOGIC = {"and": "or", "or": "and", "&&": "||", "||": "&&"}
_TRUTH = {"True": "False", "False": "True", "true": "false", "false": "true"}
_ARITHMETIC = {"+": "-", "-": "+", "*": "/", "/": "*", "+=": "-=", "-=": "+="}

# What only tells a person something: no test should have to notice it.
_TELLING = re.compile(r"^\s*(?:self\.)?_?(?:log|logger|logging|console|print|warnings)\b")
_DECLARES_TYPE = re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?(?:type|interface)\s+\w+")
_RETURN = re.compile(r"^(\s*)return\b[ \t]*(.+?)(;?)[ \t]*$")
# What `return {};` gives back as well, so putting it there changes nothing.
_C_ZERO = re.compile(r"\{\}|0[uUlL]*|0?\.0+f?|0\.f?|false|nullptr|\"\"|std::nullopt")
_CALL = re.compile(r"^(\s*)(?!return\b|throw\b|await\s+import\b|raise\b|delete\b|using\b|else\b|new\b)"
                   r"(?:await\s+)?[A-Za-z_$][\w$.\[\]>-]*(?:::\w+)*\(.*\);$")
_PY_CALL = re.compile(r"^(\s*)(?!return\b|raise\b|yield\b|assert\b|del\b|super\b)(?:await\s+)?"
                      r"[A-Za-z_][\w.\[\]]*\(.*\)$")


def mistakes(path: str, source: str, lines: Optional[Collection[int]] = None,
             most: int = 12) -> list[Mistake]:
    """At most *most* mistakes in *source*, one line each, in the order of the
    lines and spread over them. Only the lines in *lines*, when given. Empty
    for a language without rules here, and for a file that cannot be read."""
    language = _language(path)
    if language is None or most < 1:
        return []
    text = source.split("\n")
    found: dict[int, str] = {}
    unseen = _types_only(text) if language == "script" else frozenset()
    try:
        for line, changed in _candidates(language, source, text):
            if (lines is None or line in lines) and line not in unseen \
                    and not _TELLING.match(text[line - 1]):
                found.setdefault(line, changed)     # the first rule that fits a line
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return []
    chosen = sorted(found)
    if len(chosen) > most:
        chosen = [chosen[i * len(chosen) // most] for i in range(most)]
    return [Mistake(path, line, text[line - 1].strip(), found[line].strip(),
                    "\n".join([*text[:line - 1], found[line], *text[line:]]))
            for line in chosen]


def _language(path: str) -> Optional[str]:
    end = PurePosixPath(path).suffix.lower()
    return ("python" if end in _PYTHON else "script" if end in _SCRIPT
            else "c" if end in _C else None)


def _types_only(text: list[str]) -> frozenset[int]:
    """The lines of `type` and `interface` declarations: they are gone when the
    code runs, so no test can notice anything in them."""
    found, depth, inside = set(), 0, False
    for number, line in enumerate(text, 1):
        if not inside and _DECLARES_TYPE.match(line):
            inside, depth = True, 0
        if inside:
            found.add(number)
            depth += sum(line.count(c) for c in "{([") - sum(line.count(c) for c in "})]")
            following = text[number].lstrip() if number < len(text) else ""
            if depth <= 0 and not line.rstrip().endswith("=") and not following.startswith(("|", "&")):
                inside = False
    return frozenset(found)


def _candidates(language: str, source: str, text: list[str]) -> Iterator[tuple[int, str]]:
    """(line, its text with a mistake), the most telling rules first."""
    tokens = list(_python_tokens(source) if language == "python" else _c_tokens(source, language))

    def swap(token: _Token, new: str, more: int = 0) -> tuple[int, str]:
        line = text[token.line - 1]
        return token.line, line[:token.column] + new + line[token.column + len(token.text) + more:]

    for table in (_COMPARISONS, _LOGIC, _TRUTH):
        for token in tokens:
            if token.text in table and "__main__" not in text[token.line - 1]:
                if token.kind == "name" or _stands_free(token, text):
                    yield swap(token, table[token.text])
    for i, token in enumerate(tokens[:-1]):
        after = tokens[i + 1]
        if after.line != token.line:
            continue
        if token.text == "not" and after.text != "in" and (not i or tokens[i - 1].text != "is"):
            yield swap(token, "", more=after.column - token.column - len(token.text))
        elif token.text == "!" and language != "python" and after.column == token.column + 1:
            if after.kind == "name" or after.text == "(":
                yield swap(token, "")
    for previous, token in zip(tokens, tokens[1:]):
        if token.text in _ARITHMETIC and _stands_free(token, text):
            if previous.kind in ("name", "number") or previous.text in (")", "]"):
                yield swap(token, _ARITHMETIC[token.text])
    whole = {token.line for token in tokens}
    for number, line in enumerate(text, 1):
        if number in whole and (changed := _whole_line(language, line)) is not None:
            yield number, changed
    for token in tokens:
        if token.kind == "number" and (new := _other_number(token.text)) is not None:
            yield swap(token, new)


def _stands_free(token: _Token, text: list[str]) -> bool:
    """A space on both sides, as every formatter writes a comparison or a sum.
    `vector<int>`, `Map<string, number>` and `=>` have none."""
    line = text[token.line - 1]
    end = token.column + len(token.text)
    return token.column > 0 and line[token.column - 1] == " " and line[end:end + 1] in (" ", "")


def _whole_line(language: str, line: str) -> Optional[str]:
    """The line giving back nothing, or doing nothing, if it is complete by itself."""
    if line.count("(") != line.count(")") or line.count("{") != line.count("}") \
            or line.count("[") != line.count("]"):
        return None
    nothing = {"python": "None", "script": "undefined", "c": "{}"}[language]
    given = _RETURN.match(line)
    same = given and (given[2].strip() in ("None", "null", "undefined", nothing)
                      or language == "c" and _C_ZERO.fullmatch(given[2].strip()))
    if given and not same and (language == "python" or given[3]):
        if not (language == "python" and given[2].rstrip().endswith(("\\", ","))):
            return f"{given[1]}return {nothing}{given[3]}"
    call = (_PY_CALL if language == "python" else _CALL).match(line)
    if call:
        return call[1] + ("pass" if language == "python" else ";")
    return None


def _other_number(text: str) -> Optional[str]:
    """One more, in the same spelling. None for hex, exponents and suffixed numbers."""
    if re.fullmatch(r"\d+", text):
        return str(int(text) + 1)
    if re.fullmatch(r"\d*\.\d+|\d+\.", text):
        whole, _, rest = text.partition(".")
        return f"{int(whole or 0) + 1}.{rest}"
    if re.fullmatch(r"\d+(?:\.\d*)?f", text):
        whole, dot, rest = text[:-1].partition(".")
        return f"{int(whole) + 1}{dot}{rest}f"
    return None


# ── reading code: what is not a comment or a string ─────────────────────────


def _python_tokens(source: str) -> Iterator[_Token]:
    kinds = {tokenize.NAME: "name", tokenize.NUMBER: "number", tokenize.OP: "op"}
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type in kinds:
            # Inside an f-string on 3.12 and later the parts are tokens too;
            # their places are right, so a mistake there is as good as any.
            yield _Token(kinds[token.type], token.string, token.start[0], token.start[1])


_C_TOKEN = re.compile(r"""
    (?P<skip>//[^\n]*|/\*.*?\*/|R"(?P<raw>[^()\\\s]*)\(.*?\)(?P=raw)"|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')
  | (?P<number>\d[\w.]*)
  | (?P<name>[A-Za-z_$][\w$]*)
  | (?P<op>===|!==|<<=|>>=|\*\*|&&|\|\||==|!=|<=|>=|=>|->|\+\+|--|\+=|-=|\*=|/=|<<|>>|::|\?\?|\?\.|[^\s\w])
""", re.VERBOSE | re.DOTALL)
# After one of these a slash begins a pattern in JavaScript, not a division.
_BEFORE_PATTERN = frozenset("( , = : [ ! & | ? { } ; => && || return typeof case + - * %".split())
_PATTERN = re.compile(r"/(?![*/])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+/[a-z]*")


def _c_tokens(source: str, language: str) -> Iterator[_Token]:
    """C, C++, JavaScript and TypeScript, as far as finding operators needs it."""
    line, start, at, previous = 1, 0, 0, ""
    while at < len(source):
        char = source[at]
        if char == "\n":
            line, start, at = line + 1, at + 1, at + 1
            continue
        if char in " \t\r":
            at += 1
            continue
        if language == "c" and char == "#" and not source[start:at].strip():
            end = at                                    # a directive, with its continued lines
            while (end := source.find("\n", end)) != -1 and source[end - 1] == "\\":
                end += 1
            end = len(source) if end == -1 else end
        elif language == "script" and char == "`":
            end = _template_end(source, at)
        elif language == "script" and char == "/" and (not previous or previous in _BEFORE_PATTERN) \
                and (pattern := _PATTERN.match(source, at)):
            end = pattern.end()
        else:
            found = _C_TOKEN.match(source, at)
            if found is None:
                at += 1
                continue
            end = found.end()
            if found.lastgroup != "skip" and found["skip"] is None:
                kind = "number" if found["number"] else "name" if found["name"] else "op"
                previous = found[0]
                yield _Token(kind, found[0], line, at - start)
        newlines = source.count("\n", at, end)
        if newlines:
            line += newlines
            start = source.rfind("\n", at, end) + 1
        at = end


def _template_end(source: str, at: int) -> int:
    """Behind a template string, with the ones nested in its `${}` parts."""
    at += 1
    while at < len(source):
        if source[at] == "\\":
            at += 2
        elif source[at] == "`":
            return at + 1
        elif source.startswith("${", at):
            depth, at = 1, at + 2
            while at < len(source) and depth:
                if source[at] == "`":
                    at = _template_end(source, at)
                    continue
                depth += {"{": 1, "}": -1}.get(source[at], 0)
                at += 1
        else:
            at += 1
    return at
