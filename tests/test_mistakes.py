"""Deliberate mistakes in source code: which ones, where, and never in a comment or a string (DEV-1256)."""
import ast

import pytest

from coding_model_autonomous.mistakes import mistakes


def _made(path, source, **how):
    """(line, the line with the mistake) for each one."""
    return [(m.line, m.after) for m in mistakes(path, source, **how)]


@pytest.mark.parametrize("line, after", [
    ("if a == b:", "if a != b:"), ("if a < b:", "if a >= b:"), ("if a >= b:", "if a < b:"),
    ("if a and b:", "if a or b:"), ("if not a:", "if a:"), ("if a is not b:", None), ("if a not in b:", None),
    ("x = True", "x = False"), ("x = a + b", "x = a - b"), ("x = a * b", "x = a / b"), ("x -= b", "x += b"),
    ("x = -b", None), ("f(*b)", "pass"), ("x = 3", "x = 4"), ("x = 0.25", "x = 1.25"), ("x = .5", "x = 1.5"), ("x = 0xFF", None),
    ("return a", "return None"), ("return None", None), ("return f(", None), ("f(a)", "pass"),
    ("self.f(a)", "pass"), ("raise f(a)", None), ("logger.info(a)", None), ("print(1)", None),
    ("# a == b", None), ("x = 'a == 1'", None), ('if __name__ == "__main__":', None),
])
def test_python(line, after):
    block = line.endswith(":")
    source = f"def g(self, a, b, x):\n    {line}" + ("\n        pass" if block else ")" if line.endswith("f(") else "") + "\n"
    if line.endswith("f("):
        source = "def g(f, a):\n    return f(\n        a)\n"
    assert _made("src/a.py", source) == ([(2, after)] if after else [])


@pytest.mark.parametrize("line, after", [
    ("if (a === b) return;", "if (a !== b) return;"), ("if (a && !b) c();", "if (a || !b) c();"),
    ("if (!a) c();", "if (a) c();"), ("const x = a.b / 2;", "const x = a.b * 2;"),
    ("for (let i = 0; i < n; i++) {}", "for (let i = 0; i >= n; i++) {}"),
    ("return a;", "return undefined;"), ("return undefined;", None), ("return {", None),
    ("out.push(a);", ";"), ("await send(a);", ";"), ("console.log(a);", None), ("throw new Error(a);", None),
    ("// a === b", None), ("/* a < b */", None), ("const s = 'a < b';", None), ("const s = `a < ${b} < c`;", None),
    ("const r = /a < b && 1/;", None), ("const m: Map<string, B> = a;", None), ("const f = (a) => a;", None),
    ("x = a ?? b;", None), ("const n = 7;", "const n = 8;"),
    ("const x = (a) / b / c;", "const x = (a) * b / c;"), ("const r = a.replace(/ < 1/, b);", None),
    (r"const t = `a \` < ${`b ${c < 1}`} d`, n = 1;", r"const t = `a \` < ${`b ${c < 1}`} d`, n = 2;"),
])
def test_javascript_and_typescript(line, after):
    assert _made("src/a.ts", f"function g() {{\n  {line}\n") == ([(2, after)] if after else [])


@pytest.mark.parametrize("line, after", [
    ("if (a == b) return;", "if (a != b) return;"), ("float x = 0.5f;", "float x = 1.5f;"),
    ("x += b;", "x -= b;"), ("return a;", "return {};"), ("return {};", None), ("fill(a, b);", ";"),
    ("std::vector<int> v;", None), ("std::cout << a;", None), ("char c = '<';", None), ("p->next = q;", None),
    ("#define N 3", None), ("#if A == 1", None), ('auto s = R"(a < b)";', None), ("bool ok = true;", "bool ok = false;"),
])
def test_c_and_cpp(line, after):
    assert _made("src/a.cpp", f"void g() {{\n  {line}\n") == ([(2, after)] if after else [])


@pytest.mark.parametrize("value", ["0.0", "0.f", ".0f", "false", "nullptr", '""', "std::nullopt"])
def test_a_cpp_return_of_nothing_is_not_replaced_by_nothing(value):
    """`return {};` is the same value, so no test could notice it (DEV-1256)."""
    assert all("return {};" not in m.after for m in mistakes("a.cpp", f"double f() {{\n    return {value};\n}}\n"))


def test_one_mistake_to_a_line_and_the_most_telling_one():
    assert _made("a.py", "if a == 1 and b + 2 > 3:\n    pass\n") == [(1, "if a != 1 and b + 2 > 3:")]


def test_types_are_gone_when_the_code_runs():
    source = ("export type A =\n  | { ok: true; n: 1 }\n  | { ok: false };\ninterface B {\n  size: 3;\n}\n"
              "const n = 5;\n")
    assert _made("src/a.ts", source) == [(7, "const n = 6;")]
    assert _made("src/a.ts", source.replace(";", "")) == [(7, "const n = 6")]


def test_every_mistake_is_the_file_with_one_line_changed():
    source = "def f(a, b):\n    if a == b:\n        return a + 1\n    return b\n"
    made = mistakes("src/a.py", source)
    assert [(m.line, m.before, m.after) for m in made] == [
        (2, "if a == b:", "if a != b:"), (3, "return a + 1", "return a - 1"), (4, "return b", "return None")]
    for m in made:
        lines, changed = source.split("\n"), m.source.split("\n")
        assert len(lines) == len(changed)
        assert [n for n, (x, y) in enumerate(zip(lines, changed), 1) if x != y] == [m.line]
        assert changed[m.line - 1].strip() == m.after and m.path == "src/a.py"
        ast.parse(m.source)


def test_a_text_over_several_lines_does_not_move_the_count():
    python = '"""Doc.\n\na == 1\n"""\nx = 1\n'
    script = "/* a\n b < 1 */\nconst t = `one\n${a < 1}\n`;\nconst n = 1;\n"
    cpp = "#define A \\\n  1\nint n = 1;\n"
    assert _made("a.py", python) == [(5, "x = 2")]
    assert _made("a.js", script) == [(6, "const n = 2;")]
    assert _made("a.cpp", cpp) == [(3, "int n = 2;")]


def test_a_line_is_right_behind_a_comment_that_ends_on_it():
    assert _made("a.js", "/* a\n*/ if (a === b) c();\n") == [(2, "*/ if (a !== b) c();")]


def test_a_statement_that_goes_on_is_not_replaced_as_a_whole():
    assert _made("a.py", "def f(a, b):\n    return f(a) \\\n        or b\n") == [(3, "and b")]


def test_only_the_lines_asked_for():
    source = "".join(f"x{n} = {n}\n" for n in range(1, 9))
    assert [line for line, _ in _made("a.py", source, lines={2, 5, 99})] == [2, 5]
    assert _made("a.py", source, lines=set()) == []


def test_the_most_are_spread_over_the_file_and_always_the_same():
    source = "".join(f"x{n} = {n}\n" for n in range(1, 101))
    lines = [line for line, _ in _made("a.py", source, most=4)]
    assert lines == [1, 26, 51, 76] == [line for line, _ in _made("a.py", source, most=4)]
    assert _made("a.py", source, most=0) == []
    assert len(_made("a.py", source, most=1000)) == 100


@pytest.mark.parametrize("path, source", [
    ("README.md", "a == b\n"), ("data.json", '{"a": 1}'), ("Makefile", "A == 1\n"), ("a.swift", "a == b\n"),
    ("a.py", ""), ("a.py", "def f(:\n  x == (\n"), ("a.ts", "`never closed"), ("a.cpp", "#define A \\"),
])
def test_what_has_no_rules_or_cannot_be_read_gets_none(path, source):
    assert mistakes(path, source) == []
