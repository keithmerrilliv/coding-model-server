"""DEV-924: a gated call names what its code and its compiler errors name.

The spec title describes product behaviour and the corpus is Apple API
reference. "Show the HUD" retrieved "Customizing the Metal Performance HUD";
"exiting the immersive space leaves the cancelled frame alone" retrieved
`dismissImmersiveSpace()` when the API in question was CompositorServices
frame submission. And the title never changes, so every attempt on a spec got
byte-identical context.

These tests pin the client half: which names are read from the design and the
shown code, which from a failed build's errors, what `call_agent` puts on the
wire, what the attempt's tally keeps, and that a retry's diagnostics reach the
call at the implementer sites. The server half is test_exact_title_retrieval.
"""
from unittest import mock

import pytest

from coding_model_autonomous import _http
from coding_model_autonomous import retrieval_terms as rt
from coding_model_autonomous import settings
from coding_model_autonomous.context import SpecContext
from coding_model_autonomous.executor import ManifestEntry
from coding_model_server import memory_service as ms
from coding_model_server.daemon import code_generation
from coding_model_server.daemon import planning


@pytest.fixture(autouse=True)
def _known_gate(monkeypatch):
    """The shipped gate, whatever .env holds."""
    monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_ROLES",
                        {"architect", "implementer"})
    monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_LANGUAGES", {"swift"})
    monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_FRAMEWORK_GATED_ROLES",
                        {"implementer"})
    monkeypatch.setattr(settings, "AUTONOMOUS_MEMORY_FRAMEWORKS",
                        {"Metal", "MetalKit", "CompositorServices", "SwiftUI"})


# ── symbols from the design and the shown code ──────────────────────────────

DESIGN = """# Design

The Renderer owns the device. Every Frame Is Drawn Once, By MTLFence.

```swift
import Metal

struct Renderer {
    let device: MTLDevice
    var queue: MTLCommandQueue?
    func submit(_ frame: LayerRenderer.Frame) -> String { "MTLTexture" }
}
```

```
Sources/
  Render/Renderer.swift     (New)
  Render/Palette.swift      (Modified)
```

```text
Package Sources Tests
```
"""

SOURCE = """import MetalKit
// MTLHeap is only mentioned in a comment
/* and MTLEvent in a block
   comment */
final class Game: NSObject, MTKViewDelegate {
    var state = GameState()
    let label = "MTLSamplerState in a string"
    func draw(in view: MTKView) {
        let device: MTLDevice? = view.device
        _ = MTLDevice.self
    }
}
enum GameState { case running }
extension MTKView { func present() {} }
"""


class TestCodeSymbols:
    def test_design_code_is_read_and_design_prose_is_not(self):
        got = rt.code_symbols(design=DESIGN)
        assert {"MTLDevice", "MTLCommandQueue", "LayerRenderer.Frame",
                "LayerRenderer"} <= set(got)
        # Sentences open with capitals; none of this is in a fence.
        for prose in ("The", "Every", "Frame", "MTLFence", "Design"):
            assert prose not in got

    def test_a_fence_that_is_not_code_is_skipped(self):
        # An unlabelled file tree and a ```text block: 376 of the archive's
        # 554 design fences are unlabelled, and many are these.
        got = rt.code_symbols(design=DESIGN)
        for name in ("Sources", "Render", "New", "Modified", "Package", "Tests"):
            assert name not in got

    def test_an_unlabelled_fence_of_code_is_read(self):
        design = "```\nlet view = MTKView()\n```\n"
        assert rt.code_symbols(design=design) == ["MTKView"]

    def test_comments_strings_and_imports_are_not_code(self):
        got = rt.code_symbols(SOURCE)
        for name in ("MTLHeap", "MTLEvent", "MTLSamplerState", "MetalKit"):
            assert name not in got

    def test_names_the_code_declares_are_left_out(self):
        got = rt.code_symbols(SOURCE, design=DESIGN)
        for local in ("Renderer", "Game", "GameState"):
            assert local not in got

    def test_a_name_declared_in_one_file_is_local_in_every_file(self):
        other = "import Foundation\nstruct Palette {}\n"
        user = "import Metal\nlet p = Palette(); let d: MTLDevice\n"
        assert rt.code_symbols(other, user) == ["MTLDevice"]

    def test_an_extension_target_is_kept(self):
        # `extension MTKView` is still about MTKView.
        assert "MTKView" in rt.code_symbols(SOURCE)
        assert rt.code_symbols(
            "import MetalKit\nextension MTKView { }\n") == ["MTKView"]

    def test_an_import_of_a_single_declaration_declares_nothing(self):
        got = rt.code_symbols("import struct Metal.MTLOrigin\nlet o = MTLOrigin()\n")
        assert got == ["MTLOrigin"]

    def test_objective_c_declarations_and_categories(self):
        source = ("#import <Metal/Metal.h>\n"
                  "@interface Renderer : NSObject\n@end\n"
                  "@interface MTKView (Additions)\n@end\n"
                  "@protocol RendererDelegate <NSObject>\n@end\n")
        got = rt.code_symbols(source)
        assert "MTKView" in got and "NSObject" in got
        assert "Renderer" not in got and "RendererDelegate" not in got

    def test_the_stop_list(self):
        source = ("import Metal\n"
                  "final class T: XCTestCase {\n"
                  "  var a: String; var b: [Int]; var c: Result<Data, Error>\n"
                  "  var d: UnsafeMutableRawPointer; var e = MemoryLayout<Float>.size\n"
                  "  func t() { XCTAssertEqual(1, 1); let x: MTLBuffer }\n}\n")
        assert rt.code_symbols(source) == ["MTLBuffer"]

    def test_only_type_like_names_count(self):
        # Too short, no lowercase, an underscore, or a lowercase start.
        source = ("import Metal\nlet a: T; let b: ID; let c = URL_MAX; "
                  "let d = SIMD3<Float>(); let e = simd_float4x4(); "
                  "let f = MTLOrigin()\n")
        assert rt.code_symbols(source) == ["MTLOrigin"]

    def test_a_dotted_type_yields_itself_and_its_owners(self):
        source = "import CompositorServices\nvar t: LayerRenderer.Frame.Timing\n"
        assert rt.code_symbols(source) == [
            "LayerRenderer.Frame.Timing", "LayerRenderer.Frame", "LayerRenderer"]

    def test_a_module_qualifier_is_dropped(self):
        source = ("import Metal\n#if canImport(Metal)\n"
                  "let d: Metal.MTLDevice\n#endif\n")
        assert rt.code_symbols(source) == ["MTLDevice"]

    def test_a_file_that_imports_no_covered_framework_contributes_nothing(self):
        # Measured on the archive: the game logic's own Position and Field
        # outranked every MTL name before this.
        logic = ("import Foundation\nfunc move(_ p: Position, in f: Field) -> "
                 "Position { p }\nlet q: Position; let r: Position\n")
        render = "import Metal\nlet d: MTLDevice\n"
        assert rt.code_symbols(logic, render) == ["MTLDevice"]

    def test_order_is_by_frequency_then_first_appearance(self):
        source = ("import Metal\n"
                  "let a: MTLTexture\nlet b: MTLBuffer\nlet c: MTLDevice\n"
                  "let d: MTLBuffer\nlet e: MTLDevice\nlet f: MTLDevice\n")
        assert rt.code_symbols(source) == ["MTLDevice", "MTLBuffer", "MTLTexture"]

    def test_ties_are_stable(self):
        source = "import Metal\nlet a: MTLTexture, b: MTLBuffer, c: MTLDevice\n"
        assert rt.code_symbols(source) == ["MTLTexture", "MTLBuffer", "MTLDevice"]
        assert rt.code_symbols(source) == rt.code_symbols(source)

    def test_the_cap_keeps_the_most_frequent(self):
        names = [f"MTLType{i:03d}x" for i in range(80)]
        source = "import Metal\n" + "".join(
            f"let v{i}: {n}\n" * (2 if i >= 40 else 1) for i, n in enumerate(names))
        got = rt.code_symbols(source)
        assert len(got) == rt.MAX_SYMBOLS == 60
        assert got[:40] == names[40:]
        assert rt.code_symbols(source, limit=3) == names[40:43]

    def test_nothing_in_nothing_out(self):
        assert rt.code_symbols() == []
        assert rt.code_symbols(None, "", design=None) == []


# ── symbols and messages from the compiler errors ───────────────────────────

def _errors(*messages):
    """A rejection note as the daemon writes it: located errors in a fence."""
    lines = [f"/Users/admin/work/Sources/App/File{i}.swift:{10 + i}:{5 + i}: "
             f"error: {m}" for i, m in enumerate(messages)]
    return ("## The code does not compile\n\n```\n" + "\n".join(lines) + "\n```\n")


class TestDiagnosticTerms:
    def test_value_of_type_has_no_member(self):
        got = rt.diagnostic_terms(_errors(
            "value of type 'LayerRenderer.Frame' has no member 'endSubmission'"))
        assert got.types == ["LayerRenderer.Frame", "LayerRenderer"]
        assert got.members == ["endSubmission"]

    def test_type_has_no_member(self):
        got = rt.diagnostic_terms(_errors(
            "type 'MTLPixelFormat' has no member 'bgra8'"))
        assert got.types == ["MTLPixelFormat"] and got.members == ["bgra8"]

    def test_cannot_find_in_scope_splits_types_from_free_names(self):
        got = rt.diagnostic_terms(_errors(
            "cannot find 'MTLFence' in scope",
            "cannot find 'makeFence' in scope",
            "cannot find type 'MTLHeap' in scope"))
        assert got.types == ["MTLFence", "MTLHeap"]
        assert got.members == ["makeFence"]

    def test_unavailable_member_loses_its_signature(self):
        got = rt.diagnostic_terms(_errors(
            "'makeBuffer(length:options:)' is unavailable in visionOS",
            "'MTLDevice.makeHeap' is only available in macOS 13 or newer"))
        assert got.members == ["makeBuffer", "makeHeap"]
        assert got.types == ["MTLDevice"]

    def test_wrapped_type_spellings_are_read(self):
        got = rt.diagnostic_terms(_errors(
            "cannot convert value of type '[MTLBuffer]?' to expected argument "
            "type '(any MTLTexture)?'"))
        assert got.types == ["MTLBuffer", "MTLTexture"]
        assert got.members == []

    def test_a_quoted_local_value_is_not_a_member(self):
        # Only the forms that put a member at fault yield one.
        got = rt.diagnostic_terms(_errors(
            "cannot assign to property: 'row' is a 'let' constant",
            "static member 'maxParticles' cannot be used on instance"))
        assert got.members == [] and got.types == []

    def test_keywords_and_stop_names_are_dropped(self):
        got = rt.diagnostic_terms(_errors(
            "cannot find 'self' in scope",
            "value of type 'String' has no member 'id'",
            "type 'Int' has no member 'init'",
            "cannot convert value of type 'Float' to expected argument type 'Double'"))
        assert got.types == [] and got.members == []

    def test_paths_lines_and_prefixes_are_stripped_from_the_queries(self):
        got = rt.diagnostic_terms(_errors(
            "value of type 'MTLDevice' has no member 'makeFence'"))
        assert got.queries == [
            "value of type 'MTLDevice' has no member 'makeFence'"]

    def test_a_coloured_log_reads_the_same(self):
        raw = ("/w/Sources/R.swift:3:9: \x1b[1;31merror: \x1b[1;39mcannot find "
               "type 'MTLHeap' in scope\x1b[0m\n")
        got = rt.diagnostic_terms(raw)
        assert got.types == ["MTLHeap"]
        assert got.queries == ["cannot find type 'MTLHeap' in scope"]

    def test_only_located_errors_count(self):
        raw = ("error: emit-module command failed with exit code 1\n"
               "/w/R.swift:3:9: warning: variable 'MTLHeap' was never used\n"
               "/w/R.swift:4:9: note: did you mean 'MTLFence'?\n")
        got = rt.diagnostic_terms(raw)
        assert (got.types, got.members, got.queries) == ([], [], [])

    def test_repeats_are_removed(self):
        got = rt.diagnostic_terms(_errors(
            "cannot find type 'MTLHeap' in scope",
            "cannot find type 'MTLHeap' in scope",
            "value of type 'MTLHeap' has no member 'makeFence'",
            "value of type 'MTLDevice' has no member 'makeFence'"))
        assert got.types == ["MTLHeap", "MTLDevice"]
        assert got.members == ["makeFence"]
        assert len(got.queries) == 3

    def test_names_the_code_declares_are_not_types_to_look_up(self):
        got = rt.diagnostic_terms(
            _errors("value of type 'Renderer' has no member 'device'",
                    "cannot convert value of type 'Renderer' to expected "
                    "argument type 'MTLDevice'"),
            declared={"Renderer"})
        assert got.types == ["MTLDevice"]

    def test_a_message_that_names_nothing_is_not_a_query(self):
        # Syntax and local values: as queries these can only land in the band
        # where distance cannot tell signal from noise.
        got = rt.diagnostic_terms(
            _errors("expected expression",
                    "consecutive statements on a line must be separated by ';'",
                    "call can throw, but it is not marked with 'try'",
                    "cannot assign to property: 'row' is a 'let' constant",
                    "cannot convert value of type 'Renderer' to expected "
                    "argument type 'Game'",
                    "cannot find type 'MTLHeap' in scope"),
            declared={"Renderer", "Game"})
        assert got.queries == ["cannot find type 'MTLHeap' in scope"]

    def test_the_caps(self):
        got = rt.diagnostic_terms(_errors(*(
            f"value of type 'MTLKind{i}x' has no member 'member{i}x'"
            for i in range(10))))
        assert len(got.queries) == rt.MAX_QUERIES - 1 == 3
        assert len(got.members) == rt.MAX_MEMBERS == 6
        assert got.members[0] == "member0x"
        assert len(got.types) == 10

    def test_a_long_message_is_cut(self):
        long = "cannot find type 'MTLHeap' in scope " + "x" * 400
        (query,) = rt.diagnostic_terms(_errors(long)).queries
        assert len(query) == rt.MAX_DIAGNOSTIC_QUERY_CHARS == 200
        assert query.startswith("cannot find type 'MTLHeap'")

    @pytest.mark.parametrize("feedback", [None, "", "The reviewer disliked it."])
    def test_no_diagnostics_no_terms(self, feedback):
        got = rt.diagnostic_terms(feedback)
        assert (got.types, got.members, got.queries) == ([], [], [])


class TestRetrievalTerms:
    def test_a_first_attempt_has_code_symbols_only(self):
        terms = rt.retrieval_terms([SOURCE], design=DESIGN)
        assert terms.members == [] and terms.queries == []
        assert terms.symbols[0] == "MTLDevice"        # in both, most frequent
        assert "MTKView" in terms.symbols

    def test_what_the_compiler_named_comes_first(self):
        feedback = _errors(
            "value of type 'LayerRenderer.Frame' has no member 'endSubmission'",
            "cannot find 'GameState' in scope",
            "cannot find type 'MTLFence' in scope")
        terms = rt.retrieval_terms([SOURCE], design=DESIGN, feedback=feedback)
        assert terms.symbols[:3] == [
            "LayerRenderer.Frame", "LayerRenderer", "MTLFence"]
        # Then the code's, without repeating one the errors already named.
        assert terms.symbols[3] == "MTLDevice"
        assert terms.symbols.count("LayerRenderer") == 1
        assert terms.members == ["endSubmission"]
        # GameState is declared in the shown code: not a type, not a query.
        assert "GameState" not in terms.symbols
        assert terms.queries == [
            "value of type 'LayerRenderer.Frame' has no member 'endSubmission'",
            "cannot find type 'MTLFence' in scope"]

    def test_the_total_is_capped(self):
        source = "import Metal\n" + "".join(
            f"let v{i}: MTLType{i:03d}x\n" for i in range(80))
        terms = rt.retrieval_terms(
            [source], feedback=_errors("cannot find type 'MTLHeap' in scope"))
        assert len(terms.symbols) == 60 and terms.symbols[0] == "MTLHeap"

    def test_absent_inputs_are_ignored(self):
        terms = rt.retrieval_terms([None, ""], design=None, feedback=None)
        assert (terms.symbols, terms.members, terms.queries) == ([], [], [])

    def test_the_client_sends_no_more_than_the_server_keeps(self):
        assert rt.MAX_SYMBOLS == ms.EXACT_MAX_SYMBOLS
        assert rt.MAX_MEMBERS == ms.EXACT_MAX_MEMBERS
        assert rt.MAX_QUERIES == ms.MAX_EMBEDDING_QUERIES


# ── what the call actually sends ────────────────────────────────────────────

class _Resp:
    status_code = 200

    def __init__(self, payload):
        self._p = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._p


def _capture(monkeypatch, rag=None):
    sent = {}
    payload = {"choices": [{"message": {"content": "hi"},
                            "finish_reason": "stop"}]}
    if rag is not None:
        payload["rag"] = rag

    def fake(model, messages, **kw):
        sent.update(kw)
        return _Resp(payload)

    monkeypatch.setattr(_http, "post_chat_completion", fake)
    return sent


_MSG = [{"role": "user", "content": "x"}]
_TERMS = dict(memory_symbols=["MTLDevice", "MTKView"],
              memory_members=["makeBuffer"],
              memory_queries=["cannot find type 'MTLHeap' in scope"])
_NEW_FIELDS = ("memory_symbols", "memory_members", "memory_queries")


class TestCallAgent:
    def test_a_retrieving_call_sends_all_three(self, monkeypatch):
        sent = _capture(monkeypatch)
        _http.call_agent("implementer", _MSG, memory_query="render a frame",
                         language="swift", frameworks=["Metal"], **_TERMS)
        assert sent["skip_memory"] is False
        assert sent["memory_frameworks"] == ["Metal"]
        assert sent["memory_symbols"] == ["MTLDevice", "MTKView"]
        assert sent["memory_members"] == ["makeBuffer"]
        assert sent["memory_queries"] == ["cannot find type 'MTLHeap' in scope"]

    def test_empty_lists_are_not_sent(self, monkeypatch):
        sent = _capture(monkeypatch)
        _http.call_agent("implementer", _MSG, memory_query="q", language="swift",
                         frameworks=["Metal"], memory_symbols=["MTLDevice"],
                         memory_members=[], memory_queries=None)
        assert sent["memory_symbols"] == ["MTLDevice"]
        assert "memory_members" not in sent and "memory_queries" not in sent

    @pytest.mark.parametrize("frameworks", [None, []])
    def test_nothing_is_sent_without_a_framework(self, monkeypatch, frameworks):
        # Gated off: the names would have no scope to be matched in.
        sent = _capture(monkeypatch)
        _http.call_agent("implementer", _MSG, memory_query="q", language="swift",
                         frameworks=frameworks, **_TERMS)
        assert sent["skip_memory"] is True
        for name in _NEW_FIELDS:
            assert name not in sent

    def test_an_ungated_role_without_frameworks_sends_none_of_them(self, monkeypatch):
        # It retrieves, unscoped as before; an unscoped title match is how the
        # wrong framework gets in.
        sent = _capture(monkeypatch)
        _http.call_agent("architect", _MSG, memory_query="q", language="swift",
                         **_TERMS)
        assert sent["skip_memory"] is False
        for name in _NEW_FIELDS:
            assert name not in sent

    def test_the_architects_ordinary_call_is_unchanged(self, monkeypatch):
        sent = _capture(monkeypatch)
        _http.call_agent("architect", _MSG, memory_query="q", language="swift")
        assert set(sent) >= {"skip_memory", "memory_query"}
        for name in ("memory_frameworks", *_NEW_FIELDS):
            assert name not in sent

    def test_nothing_is_sent_when_another_gate_refuses(self, monkeypatch):
        sent = _capture(monkeypatch)
        _http.call_agent("implementer", _MSG, memory_query="q", language="python",
                         frameworks=["Metal"], **_TERMS)
        assert sent["skip_memory"] is True
        for name in _NEW_FIELDS:
            assert name not in sent

    def test_the_log_line_counts_them(self, monkeypatch, caplog):
        _capture(monkeypatch)
        with caplog.at_level("INFO", logger="orchestrator.http"):
            _http.call_agent("implementer", _MSG, memory_query="q",
                             language="swift", frameworks=["Metal"], **_TERMS)
        (line,) = [r.getMessage() for r in caplog.records
                   if r.getMessage().startswith("calling agent=")]
        assert "symbols=2, members=1, extra_queries=1" in line


# ── the attempt's tally ─────────────────────────────────────────────────────

class TestTally:
    def test_frameworks_are_counted_per_call_and_exact_hits_summed(self):
        tally: dict = {}
        _http.accumulate_agent_fields(tally, {"rag": {
            "outcome": "injected", "hits": 3, "exact_hits": 2, "queries": 2,
            "frameworks": ["Metal", "MetalKit"], "gate": "retrieved"}})
        _http.accumulate_agent_fields(tally, {"rag": {
            "outcome": "empty", "hits": 0, "exact_hits": 0, "queries": 1,
            "frameworks": ["Metal"], "gate": "retrieved"}})
        rag = tally["rag"]
        assert rag["frameworks"] == {"Metal": 2, "MetalKit": 1}
        assert rag["exact_hits"] == 2
        assert rag["calls"] == 2 and rag["hits"] == 3

    def test_a_record_without_them_adds_neither(self):
        # Absence stays absent: an unfiltered call is not a zero.
        tally = _http.accumulate_agent_fields({}, {"rag": {
            "outcome": "injected", "hits": 1, "best_distance": 0.4}})
        assert "frameworks" not in tally["rag"]
        assert "exact_hits" not in tally["rag"]

    def test_a_title_only_record_leaves_the_closest_distance_alone(self):
        # A title match has no distance, so it must not read as the closest.
        title = {"title": "MTLDevice", "distance": None, "match": "title"}
        near = {"title": "Frame pacing", "distance": 0.41, "match": "embedding"}
        tally: dict = {}
        _http.accumulate_agent_fields(tally, {"rag": {
            "outcome": "injected", "hits": 1, "exact_hits": 1,
            "sources": [title]}})
        assert "best_distance" not in tally["rag"]
        _http.accumulate_agent_fields(tally, {"rag": {
            "outcome": "injected", "hits": 2, "exact_hits": 1,
            "best_distance": 0.41, "sources": [title, near]}})
        assert tally["rag"]["best_distance"] == 0.41
        assert tally["rag"]["sources"] == [title, near]

    def test_it_reaches_the_event_payload(self):
        tally = _http.accumulate_agent_fields({}, {"agent": "a", "rag": {
            "outcome": "injected", "exact_hits": 1, "frameworks": ["Metal"]}})
        rag = _http.agent_event_fields(tally)["rag"]
        assert rag["frameworks"] == {"Metal": 1} and rag["exact_hits"] == 1


# ── a retry's diagnostics reach the call ────────────────────────────────────

RENDERER = ("import Metal\n\nfinal class Renderer {\n"
            "    let device: MTLDevice\n    var buffer: MTLBuffer?\n}\n")
REJECTION = _errors(
    "value of type 'MTLDevice' has no member 'makeFence'",
    "cannot find type 'MTLHeapDescriptor' in scope")
WHOLE_FILE = "<<<FILE: Renderer.swift>>>\nfinal class Renderer {}\n<<<END_FILE>>>"


def _spec_with_task(db):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    spec_dir = db.spec_dir(spec.id)
    spec_dir.mkdir(parents=True, exist_ok=True)
    task = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="impl")
    return db.get_spec(spec.id), db.get_task(task.id), spec_dir


def _recording_agent(seen):
    def fake_call_agent(role, messages, **kwargs):
        seen.append(kwargs)
        return WHOLE_FILE
    return fake_call_agent


class TestSingleCallSite:
    def _run(self, db, rejection_notes):
        spec, task, spec_dir = _spec_with_task(db)
        seen: list = []
        with mock.patch.object(settings, "DIFF_BASED_EDITS", False), \
                mock.patch.object(settings, "IMPLEMENTER_MODE", "single"), \
                mock.patch.object(planning, "_spec_context",
                                  return_value=SpecContext.from_files(
                                      spec.id, [("Renderer.swift", RENDERER)])), \
                mock.patch.object(_http, "call_agent",
                                  side_effect=_recording_agent(seen)):
            code_generation._generate_implementation(
                db, spec, task, spec_dir, "# Draw a frame",
                "## Files\nRenderer.swift", "implementer", [], rejection_notes)
        (kwargs,) = seen
        return kwargs

    def test_a_first_attempt_sends_the_codes_symbols(self, db):
        kwargs = self._run(db, None)
        assert kwargs["frameworks"] == ["Metal"]
        assert kwargs["memory_symbols"] == ["MTLDevice", "MTLBuffer"]
        assert kwargs["memory_members"] == [] and kwargs["memory_queries"] == []
        assert kwargs["memory_query"] == "Draw a frame"

    def test_a_retry_sends_what_the_compiler_named(self, db):
        kwargs = self._run(db, REJECTION)
        assert kwargs["memory_symbols"] == [
            "MTLDevice", "MTLHeapDescriptor", "MTLBuffer"]
        assert kwargs["memory_members"] == ["makeFence"]
        assert kwargs["memory_queries"] == [
            "value of type 'MTLDevice' has no member 'makeFence'",
            "cannot find type 'MTLHeapDescriptor' in scope"]
        # The title is still the first query; the diagnostics are added to it.
        assert kwargs["memory_query"] == "Draw a frame"


ENTRIES = [ManifestEntry(path="Renderer.swift", purpose="draws a frame",
                         exports="Renderer")]


class TestPerFileCallSite:
    def _run(self, db, rejection_notes):
        spec, task, _ = _spec_with_task(db)
        seen: list = []
        with mock.patch.object(settings, "DIFF_BASED_EDITS", False), \
                mock.patch.object(_http, "call_agent",
                                  side_effect=_recording_agent(seen)):
            code_generation._generate_one_file(
                db, spec, task, "SPEC", "# Design", ENTRIES, ENTRIES[0], [],
                "implementer", [], rejection_notes,
                existing_by_path={"Renderer.swift": RENDERER},
                reference_files=[("View.swift",
                                  "import MetalKit\nlet v: MTKView\n")])
        (kwargs,) = seen
        return kwargs

    def test_a_first_attempt_sends_the_codes_symbols(self, db):
        kwargs = self._run(db, None)
        assert kwargs["frameworks"] == ["Metal", "MetalKit"]
        assert kwargs["memory_symbols"] == ["MTLDevice", "MTLBuffer", "MTKView"]
        assert kwargs["memory_members"] == [] and kwargs["memory_queries"] == []

    def test_a_retry_sends_what_the_compiler_named(self, db):
        kwargs = self._run(db, REJECTION)
        assert kwargs["memory_symbols"][:2] == ["MTLDevice", "MTLHeapDescriptor"]
        assert kwargs["memory_members"] == ["makeFence"]
        assert len(kwargs["memory_queries"]) == 2
