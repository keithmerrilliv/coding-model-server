"""DEV-736: a synthesized file reports which top-level declarations it
rewrote that the spec did not ask to change.

Run 43's spec, plan and design each said to leave the `Audioscape` class and
the `HallucinationType` extension alone. Synthesis emits whole files, so it
re-derived both: comments deleted, bodies collapsed onto one line, the file
down from 296 lines to 207. No guard saw it, because the file was the one
under change and so could not be protected. The fixture below is that file's
shape in miniature; the real pair is checked from the spec archive, not
committed here.
"""
from __future__ import annotations

import shutil
from types import SimpleNamespace

import pytest

from coding_model_autonomous import declaration_diff as dd
from coding_model_autonomous import languages
from coding_model_autonomous.models import EventKind, GateType, SpecStatus
from coding_model_autonomous.retry_policy import _PRESERVE_ON_RETRY
from coding_model_server.daemon import core, planning, synthesis_stage

SWIFT_BASE = """\
import AVFoundation
import Foundation

/// Drives the audio engine from token metrics.
@Observable
@MainActor
final class Audioscape {
    func strike(_ metric: TokenMetrics) {
        // KL is unbounded; squash to [0,1] before it reaches the plate.
        let kl = max(0, metric.klDivergence)
        let strength = min(1.0, kl / 4.0)
        state.applyStrike(modeIdx: 0, strength: strength, brightness: 0.5)
    }
}

final class AudioscapeState: @unchecked Sendable {
    private var gain: Float = 0.5

    func setMasterGain(_ g: Float) {
        lock.lock()
        gain = g
        lock.unlock()
    }
}

extension HallucinationType {
    /// Square-plate eigenfrequency f(m,n) for the mode this type excites.
    var frequency: Float {
        let f0: Float = 110.0
        return f0 * sqrtf(2)
    }
}
"""

# What synthesis did: the same behaviour, re-derived. Comments gone, bodies
# collapsed, and the two accessors the spec asked for added to the state.
SWIFT_SYNTHESIS = """\
import AVFoundation
import Foundation

@Observable
@MainActor
final class Audioscape {
    func strike(_ metric: TokenMetrics) {
        let strength = min(1.0, max(0, metric.klDivergence) / 4.0)
        state.applyStrike(modeIdx: 0, strength: strength, brightness: 0.5)
    }
}

final class AudioscapeState: @unchecked Sendable {
    private var gain: Float = 0.5

    func setMasterGain(_ g: Float) { lock.lock(); gain = g; lock.unlock() }
    var masterGainForTesting: Float { gain }
}

extension HallucinationType {
    var frequency: Float { 110.0 * sqrtf(2) }
}
"""

# What the implementer did on both attempts: only the declared change.
SWIFT_EDITED = SWIFT_BASE.replace(
    "        lock.unlock()\n    }\n}",
    "        lock.unlock()\n    }\n\n    var masterGainForTesting: Float { gain }\n}")

SPEC = """\
# Audioscape: test-visible accessors

`Audioscape.strike(_:)` calls `AudioscapeState.applyStrike(modeIdx:strength:brightness:)`.
Add two test-visible accessors on `AudioscapeState`. They are never called
from production code.

`ElectricSheep/Audioscape.swift` is 296 lines; edit it in place. Do not
regenerate it whole, and do not touch the `Audioscape` class or the
`HallucinationType` extension at all.
"""

PATH = "ElectricSheep/Audioscape.swift"


def _labels(found, standing):
    return [c.label for c in found.of(standing)]


class TestRun43:
    def test_the_fenced_declarations_are_reported_and_the_named_one_is_not(self):
        found = dd.file_rewrite(PATH, SWIFT_BASE, SWIFT_SYNTHESIS, SPEC)
        assert _labels(found, "fenced") == ["class Audioscape",
                                            "extension HallucinationType"]
        assert _labels(found, "named") == ["class AudioscapeState"]
        assert found.declarations == 4      # three declarations and the imports
        assert [c.label for c in found.outside] == _labels(found, "fenced")

    def test_the_fence_is_quoted_from_the_spec(self):
        found = dd.file_rewrite(PATH, SWIFT_BASE, SWIFT_SYNTHESIS, SPEC)
        assert found.of("fenced")[0].quote.startswith("Do not regenerate it whole")
        block = dd.render_block([found])
        assert "SYNTHESIS REWROTE 2 DECLARATION(S)" in block
        assert "> Do not regenerate it whole, and do not touch the `Audioscape` class" in block
        assert "Named in the spec, so a change is expected: `class AudioscapeState`" in block

    def test_an_edit_inside_the_declared_change_reports_nothing(self):
        # The same check, on the attempt that honoured the fence: silent.
        assert dd.rewrites({PATH: SWIFT_BASE}, {PATH: SWIFT_EDITED}, SPEC) == []
        assert dd.render_block([]) == ""

    def test_a_comment_only_difference_outside_the_change_is_reported(self):
        new = SWIFT_BASE.replace(
            "        // KL is unbounded; squash to [0,1] before it reaches the plate.\n", "")
        found = dd.rewrites({PATH: SWIFT_BASE}, {PATH: new}, SPEC)
        assert [c.label for c in found[0].outside] == ["class Audioscape"]

    def test_a_whitespace_only_reflow_outside_the_change_is_reported(self):
        new = SWIFT_BASE.replace("        let f0: Float = 110.0\n",
                                 "        let f0: Float    =    110.0\n")
        found = dd.rewrites({PATH: SWIFT_BASE}, {PATH: new}, SPEC)
        assert [c.label for c in found[0].outside] == ["extension HallucinationType"]

    def test_blank_lines_between_declarations_are_not_a_change(self):
        new = SWIFT_BASE.replace("}\n\nextension", "}\n\n\n\nextension")
        assert dd.rewrites({PATH: SWIFT_BASE}, {PATH: new}, SPEC) == []

    def test_a_dropped_declaration_is_reported_as_removed(self):
        new = SWIFT_BASE[:SWIFT_BASE.index("extension HallucinationType")]
        change = dd.rewrites({PATH: SWIFT_BASE}, {PATH: new}, SPEC)[0].outside[0]
        assert (change.label, change.removed) == ("extension HallucinationType", True)
        assert "(removed)" in dd.render_block(
            dd.rewrites({PATH: SWIFT_BASE}, {PATH: new}, SPEC))

    def test_a_declaration_the_spec_never_mentions_is_unnamed(self):
        spec = "Add an accessor on `AudioscapeState`."
        found = dd.file_rewrite(PATH, SWIFT_BASE, SWIFT_SYNTHESIS, spec)
        assert _labels(found, "unnamed") == ["class Audioscape",
                                             "extension HallucinationType"]

    def test_a_description_is_not_a_fence(self):
        # "never called" and "no isolation on X" describe; they forbid nothing.
        spec = ("The accessors on `AudioscapeState` are never called from "
                "production. No actor isolation on `AudioscapeState`.")
        found = dd.file_rewrite(PATH, SWIFT_BASE, SWIFT_SYNTHESIS, spec)
        assert _labels(found, "named") == ["class AudioscapeState"]

    @pytest.mark.parametrize("sentence", [
        # Each is from the spec archive, holds the declaration's name and a
        # word a fence uses, and fences nothing.
        "The existing tests that reach `Audioscape` still pass unchanged.",
        "`Audioscape.strike(_:)` runs once per token and that does not change.",
        "The rest of `Audioscape.swift` does not change.",
        "`Audioscape` then stays a final class, and its call sites are untouched.",
        "Do NOT delete either test, and do not move the audioscape to dodge the rule.",
        "Do not edit anything except `Audioscape`.",
    ])
    def test_a_sentence_that_only_holds_the_name_is_not_a_fence(self, sentence):
        found = dd.file_rewrite(PATH, SWIFT_BASE, SWIFT_SYNTHESIS, sentence)
        assert "class Audioscape" not in _labels(found, "fenced")

    @pytest.mark.parametrize("sentence", [
        "Do not touch the `Audioscape` class.",
        "The @MainActor final class Audioscape and HallucinationType extension remain untouched.",
        "`Audioscape` must stay byte-identical.",
        "Leave the `Audioscape` class alone.",
        "Audioscape class untouched; HallucinationType extension untouched.",
    ])
    def test_each_way_a_spec_fences_a_declaration(self, sentence):
        found = dd.file_rewrite(PATH, SWIFT_BASE, SWIFT_SYNTHESIS, sentence)
        assert "class Audioscape" in _labels(found, "fenced")

    def test_changed_imports_alone_raise_nothing(self):
        new = SWIFT_BASE.replace("import Foundation\n", "import Foundation\nimport os\n")
        assert dd.rewrites({PATH: SWIFT_BASE}, {PATH: new}, SPEC) == []
        found = dd.file_rewrite(PATH, SWIFT_BASE, new, SPEC)
        assert [c.standing for c in found.changed] == ["top_level"]

    def test_a_new_file_and_an_unknown_language_report_nothing(self):
        assert dd.rewrites({}, {PATH: SWIFT_SYNTHESIS}, SPEC) == []
        assert dd.file_rewrite("notes.md", "a\n", "b\n", SPEC) is None
        # The C family has no header rule, so it says nothing rather than
        # calling the file one changed region.
        assert dd.file_rewrite("a.cpp", "int a() { return 1; }\n",
                               "int a() { return 2; }\n", SPEC) is None


PY_BASE = '''\
"""Module docstring."""
import os

LIMIT = 10
_TABLE: dict[str, int] = {
    "a": 1,
}


# Why the limit is ten.
@cache
def load(path):
    with open(path) as fh:
        return fh.read()


class Store:
    def get(self, key):
        return self._items[key]


async def fetch(url):
    return await client.get(url)


if __name__ == "__main__":
    load(os.environ["P"])
'''

TS_BASE = '''\
import { z } from 'zod';

/** Fields a citation may name. */
export const CITATION_FIELDS = ['title', 'page'] as const;

export type CitationField = (typeof CITATION_FIELDS)[number];

export interface Turn {
  text: string;
}

export function toJsonSchema(schema: z.AnyZodObject): object {
  return walk(schema);
}

export default class Navigator {
  run(): void {}
}

const hidden = (x: number) => {
  return x + 1;
};
'''


class TestEachLanguage:
    def _regions(self, path, content):
        pack = languages.pack_for_path(path)
        return [(r.label, r.line) for r in dd.split_regions(pack, content)]

    def test_python_declarations(self):
        assert self._regions("m.py", PY_BASE) == [
            ("assignment LIMIT", 4), ("assignment _TABLE", 5),
            ("def load", 10), ("class Store", 17), ("def fetch", 22),
            (dd.TOP_LEVEL_CODE, 1)]

    def test_a_python_decorator_and_comment_belong_to_the_function_below(self):
        new = PY_BASE.replace("# Why the limit is ten.\n@cache\n", "")
        found = dd.file_rewrite("m.py", PY_BASE, new, "Change `Store.get`.")
        assert [c.label for c in found.outside] == ["def load"]

    def test_a_python_main_guard_is_top_level_code(self):
        new = PY_BASE.replace('load(os.environ["P"])', 'load("x")')
        found = dd.file_rewrite("m.py", PY_BASE, new, "Change `load`.")
        assert [c.label for c in found.changed] == [dd.TOP_LEVEL_CODE]

    def test_python_reports_only_the_rewritten_function(self):
        new = PY_BASE.replace("        return self._items[key]",
                              "        return self._items.get(key)")
        found = dd.file_rewrite("m.py", PY_BASE, new, "Do not change `Store`.")
        assert [(c.label, c.standing) for c in found.changed] == [
            ("class Store", "fenced")]

    def test_typescript_declarations(self):
        assert self._regions("turn.ts", TS_BASE) == [
            ("const CITATION_FIELDS", 3), ("type CitationField", 6),
            ("interface Turn", 8), ("function toJsonSchema", 12),
            ("class Navigator", 16), ("const hidden", 20),
            (dd.TOP_LEVEL_CODE, 1)]

    def test_typescript_reports_only_the_rewritten_function(self):
        new = TS_BASE.replace("  return walk(schema);",
                              "  return walk(schema, []);")
        found = dd.file_rewrite("turn.ts", TS_BASE, new,
                                "Change `CITATION_FIELDS` only.")
        assert [(c.label, c.standing) for c in found.changed] == [
            ("function toJsonSchema", "unnamed")]

    def test_a_typescript_doc_comment_belongs_to_the_constant_below(self):
        new = TS_BASE.replace("/** Fields a citation may name. */\n", "")
        found = dd.file_rewrite("turn.tsx", TS_BASE, new, "")
        assert [c.label for c in found.changed] == ["const CITATION_FIELDS"]

    def test_an_anonymous_default_export_is_named_default(self):
        js = ("export default function () {\n  return 1;\n}\n\n"
              "const { a, b } = load();\n\nexport default a;\n")
        assert [label for label, _ in self._regions("a.js", js)] == [
            "function default", dd.TOP_LEVEL_CODE]

    def test_javascript_shares_the_typescript_rule(self):
        js = "export function a() {\n  return 1;\n}\n\nfunction* gen() {\n  yield 1;\n}\n"
        assert [label for label, _ in self._regions("a.js", js)] == [
            "function a", "function gen"]

    def test_swift_branches_declaring_the_same_type_are_kept_apart(self):
        base = ("#if os(macOS)\nstruct View {\n    let a = 1\n}\n#else\n"
                "struct View {\n    let a = 2\n}\n#endif\n")
        new = base.replace("let a = 2", "let a = 3")
        found = dd.file_rewrite("V.swift", base, new, "")
        assert [(c.label, c.line) for c in found.changed] == [("struct View", 6)]

    def test_swift_functions_globals_and_attributed_types(self):
        swift = ("@MainActor public final class A {\n}\n\n"
                 "private func helper(_ x: Int) -> Int {\n    x\n}\n\n"
                 "let shared = A()\n\nextension A.Inner {\n}\n")
        assert [label for label, _ in self._regions("A.swift", swift)] == [
            "class A", "func helper", "let shared", "extension A.Inner"]


PLAN = "test_strategy:\n  framework: pytest\n  repo: selftest\n"


@pytest.fixture
def env(db, monkeypatch):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    db.update_spec_status(spec.id, SpecStatus.EXECUTING, normalized_yaml=PLAN)
    spec = db.get_spec(spec.id)
    spec_dir = db.spec_dir(spec.id)
    (spec_dir / "spec.md").write_text(SPEC)
    impl = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="build")
    rev = db.create_task(spec_id=spec.id, agent="reviewer",
                         role="reviewer", title="test")
    monkeypatch.setattr(synthesis_stage, "_synthesis_cannot_emit",
                        lambda *a, **k: None)
    view = SimpleNamespace(existing_files=[(PATH, SWIFT_BASE)])
    monkeypatch.setattr(planning, "_spec_context",
                        lambda *a, **k: SimpleNamespace(select=lambda *a, **k: view))
    return spec, impl, rev, spec_dir


def _synthesis_writes(content, passed=True):
    def run(db_, spec_, task, sdir, framework, opts):
        for path in sdir.iterdir():
            if path.name in _PRESERVE_ON_RETRY or path.name == "retry_history":
                continue
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        core._write_role_files(db_, spec_, task, sdir, [(PATH, content)],
                               role="synthesizer")
        return passed, "2 passed in 0.1s" if passed else "1 failed"
    return run


def _anomalies(db, spec):
    events = db.list_events_by_kind(spec_id=spec.id, kind=EventKind.AGENT_RAN,
                                    limit=50)
    payloads = [synthesis_stage._outcome._payload(ev) for ev in events]
    return [p for p in payloads
            if p.get("anomaly") == "synthesis_rewrote_declarations"]


class TestTheReleaseGate:
    def test_the_gate_names_the_rewritten_declarations(self, db, env, monkeypatch):
        spec, impl, rev, _ = env
        monkeypatch.setattr(synthesis_stage, "_run_synthesis",
                            _synthesis_writes(SWIFT_SYNTHESIS))
        assert synthesis_stage._synthesize_or_fail(
            db, spec, db.get_task(impl.id), db.get_task(rev.id), "rejected") is None
        gate = db.list_gates_for_spec(spec.id, GateType.RELEASE_APPROVAL)[0]
        assert "SYNTHESIS REWROTE 2 DECLARATION(S)" in gate.prompt_md
        assert "`class Audioscape` at line 4" in gate.prompt_md
        [event] = _anomalies(db, spec)
        assert event["model_call"] is False
        assert event["files"] == [{
            "path": PATH, "declarations": 4,
            "fenced": ["class Audioscape", "extension HallucinationType"],
            "unnamed": [], "named": ["class AudioscapeState"],
            "top_level_changed": False, "removed": []}]

    def test_a_synthesis_inside_the_declared_change_says_nothing(self, db, env, monkeypatch):
        spec, impl, rev, _ = env
        monkeypatch.setattr(synthesis_stage, "_run_synthesis",
                            _synthesis_writes(SWIFT_EDITED))
        assert synthesis_stage._synthesize_or_fail(
            db, spec, db.get_task(impl.id), db.get_task(rev.id), "rejected") is None
        gate = db.list_gates_for_spec(spec.id, GateType.RELEASE_APPROVAL)[0]
        assert "SYNTHESIS REWROTE" not in gate.prompt_md
        assert _anomalies(db, spec) == []

    def test_a_failed_synthesis_still_records_the_rewrite(self, db, env, monkeypatch):
        # Run 43 never reached a gate: the event is the only trace it leaves.
        spec, impl, rev, _ = env
        monkeypatch.setattr(synthesis_stage, "_run_synthesis",
                            _synthesis_writes(SWIFT_SYNTHESIS, passed=False))
        assert synthesis_stage._synthesize_or_fail(
            db, spec, db.get_task(impl.id), db.get_task(rev.id), "rejected") is not None
        assert len(_anomalies(db, spec)) == 1

    def test_a_context_problem_does_not_cost_the_run_its_gate(self, db, env, monkeypatch):
        spec, impl, rev, _ = env

        def broken(*a, **k):
            raise RuntimeError("runner unreachable")
        monkeypatch.setattr(planning, "_spec_context", broken)
        monkeypatch.setattr(synthesis_stage, "_run_synthesis",
                            _synthesis_writes(SWIFT_SYNTHESIS))
        assert synthesis_stage._synthesize_or_fail(
            db, spec, db.get_task(impl.id), db.get_task(rev.id), "rejected") is None
        assert db.list_gates_for_spec(spec.id, GateType.RELEASE_APPROVAL)
