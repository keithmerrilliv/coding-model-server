"""DEV-924: a framework-scoped request is answered by page title first.

A near-verbatim symbol name scores about 0.28 against the Apple-docs corpus
while prose about it sits at 0.41 to 0.48, and between 0.46 and 0.51 distance
cannot tell signal from noise. A title has no such band: the page titled
`MTLCommandBuffer` is the page about MTLCommandBuffer. So when a caller names
symbols, the server looks them up by title inside the caller's frameworks
before any embedding search, and merges several short queries into what is
left of the budget.

The collection here is a stand-in that evaluates the filters it is handed, so
these tests fail on a filter that selects the wrong rows and not only on one
that is spelled differently. The spellings themselves are checked against the
installed chromadb's own validators.
"""
import asyncio
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from chat_harness import drive_chat
from coding_model_server import memory_service as ms
from coding_model_server import runtime
from coding_model_server.metrics import RagRetrievalCollector
from coding_model_server.routes import chat
from coding_model_server.schemas import ChatCompletionRequest, ChatMessage
from coding_model_server.server import app

DOCS = "https://developer.apple.com/documentation"


def _page(doc_id, framework, title, path, body="Kind: symbol\n\nProse.", chunk=0):
    text = f"# {title}\n\n{body}" if chunk == 0 else body
    return {"id": doc_id, "document": text,
            "metadata": {"framework": framework, "doc_title": title,
                         "chunk_index": chunk, "source": f"{DOCS}/{path}"}}


CORPUS = [
    _page("dev", "Metal", "MTLDevice", "metal/mtldevice"),
    _page("dev2", "Metal", "MTLDevice", "metal/mtldevice",
          body="later text that mentions # makeBuffer( in passing", chunk=1),
    _page("buf", "Metal", "MTLBuffer", "metal/mtlbuffer"),
    _page("mkb", "Metal", "makeBuffer(length:options:)",
          "metal/mtldevice/makebuffer(length:options:)"),
    _page("mkb2", "Metal", "makeBuffer(bytes:length:options:)",
          "metal/mtldevice/makebuffer(bytes:length:options:)"),
    _page("lbl1", "Metal", "label", "metal/mtlbuffer/label"),
    _page("lbl2", "Metal", "label", "metal/mtltexture/label"),
    _page("len", "Metal", "length", "metal/mtlbuffer/length"),
    _page("view", "MetalKit", "MTKView", "metalkit/mtkview"),
    _page("frame", "CompositorServices", "LayerRenderer.Frame",
          "compositorservices/layerrenderer/frame"),
    _page("end", "CompositorServices", "endSubmission()",
          "compositorservices/layerrenderer/frame/endsubmission()"),
    _page("rkdev", "RealityKit", "MTLDevice", "realitykit/mtldevice"),
    {"id": "chat", "document": "the user prefers tabs",
     "metadata": {"source": "manual"}},
]


def _matches(meta, where):
    (key, value), = where.items()
    if key == "$and":
        return all(_matches(meta, w) for w in value)
    if key == "$or":
        return any(_matches(meta, w) for w in value)
    if isinstance(value, dict):
        (op, operand), = value.items()
        assert op == "$in", op
        return meta.get(key) in operand
    return meta.get(key) == value


def _doc_matches(document, where_document):
    (op, operand), = where_document.items()
    if op == "$or":
        return any(_doc_matches(document, w) for w in operand)
    assert op == "$contains", op
    return operand in document


class FakeCollection:
    """Evaluates `get` filters over CORPUS and replays scripted `query` rows."""

    def __init__(self, rows=CORPUS, nearest=()):
        self.rows = list(rows)
        self.nearest = list(nearest)      # per query: [(doc_id, distance), ...]
        self.gets: list = []
        self.queries: list = []

    def get(self, where=None, where_document=None, include=None, limit=None):
        self.gets.append({"where": where, "where_document": where_document,
                          "include": include, "limit": limit})
        found = [r for r in self.rows
                 if (where is None or _matches(r["metadata"], where))
                 and (where_document is None
                      or _doc_matches(r["document"], where_document))]
        found = found[:limit] if limit else found
        return {"ids": [r["id"] for r in found],
                "documents": [r["document"] for r in found],
                "metadatas": [r["metadata"] for r in found]}

    def query(self, query_embeddings, n_results, include, where=None):
        self.queries.append({"n": len(query_embeddings), "n_results": n_results,
                             "include": include, "where": where})
        by_id = {r["id"]: r for r in self.rows}
        out = {"ids": [], "documents": [], "distances": [], "metadatas": []}
        for i in range(len(query_embeddings)):
            ranked = [(by_id[doc_id], distance)
                      for doc_id, distance in (self.nearest[i] if i < len(self.nearest) else [])
                      if where is None or _matches(by_id[doc_id]["metadata"], where)]
            ranked = ranked[:n_results]
            out["ids"].append([r["id"] for r, _ in ranked])
            out["documents"].append([r["document"] for r, _ in ranked])
            out["distances"].append([d for _, d in ranked])
            out["metadatas"].append([r["metadata"] for r, _ in ranked])
        return out


def _service(nearest=(), rows=CORPUS):
    svc = ms.MemoryService.__new__(ms.MemoryService)
    svc._collection = FakeCollection(rows, nearest)
    svc._get_embedding = lambda text: [float(len(text)), 1.0]
    return svc


def _titles(rows):
    return [r["title"] for r in rows]


# ── the title lookup ────────────────────────────────────────────────────────

class TestLookupTitles:
    def test_one_get_for_the_symbols_of_one_framework(self):
        svc = _service()
        rows = svc.lookup_titles(["MTLDevice", "MTLBuffer", "Renderer"], None,
                                 ["Metal"])
        assert _titles(rows) == ["MTLDevice", "MTLBuffer"]
        assert svc._collection.gets == [{
            "where": {"$and": [
                {"framework": "Metal"},
                {"doc_title": {"$in": ["MTLDevice", "MTLBuffer", "Renderer"]}},
                {"chunk_index": 0}]},
            "where_document": None,
            "include": ["documents", "metadatas"],
            "limit": 6}]

    def test_several_frameworks_are_an_in_filter(self):
        svc = _service()
        rows = svc.lookup_titles(["MTKView", "MTLDevice"], None,
                                 ["Metal", "MetalKit"])
        assert _titles(rows) == ["MTKView", "MTLDevice"]
        assert svc._collection.gets[0]["where"]["$and"][0] == {
            "framework": {"$in": ["Metal", "MetalKit"]}}

    def test_a_title_in_another_framework_is_not_returned(self):
        # RealityKit holds a page of the same title; the scope keeps it out.
        svc = _service()
        (row,) = svc.lookup_titles(["MTLDevice"], None, ["Metal"])
        assert row["framework"] == "Metal" and row["id"] == "dev"

    def test_a_page_is_returned_once_not_once_per_chunk(self):
        svc = _service()
        rows = svc.lookup_titles(["MTLDevice"], None, ["Metal"])
        assert [r["id"] for r in rows] == ["dev"]

    def test_rows_say_they_matched_by_title_and_carry_no_distance(self):
        svc = _service()
        (row,) = svc.lookup_titles(["MTLBuffer"], None, ["Metal"])
        assert row["match"] == "title" and row["distance"] is None
        assert row["document"].startswith("# MTLBuffer")
        assert row["source"] == f"{DOCS}/metal/mtlbuffer"

    def test_the_callers_order_is_the_order(self):
        svc = _service()
        rows = svc.lookup_titles(["MTLBuffer", "MTLDevice"], None, ["Metal"])
        assert _titles(rows) == ["MTLBuffer", "MTLDevice"]

    def test_a_dotted_title_matches_whole(self):
        svc = _service()
        rows = svc.lookup_titles(["LayerRenderer.Frame", "LayerRenderer"], None,
                                 ["CompositorServices"])
        assert _titles(rows) == ["LayerRenderer.Frame"]

    def test_a_member_is_probed_in_the_document_text(self):
        svc = _service()
        rows = svc.lookup_titles(["LayerRenderer.Frame"], ["endSubmission"],
                                 ["CompositorServices"])
        assert _titles(rows) == ["endSubmission()", "LayerRenderer.Frame"]
        probe = svc._collection.gets[1]
        assert probe == {
            "where": {"$and": [{"framework": "CompositorServices"},
                               {"chunk_index": 0}]},
            "where_document": {"$or": [{"$contains": "# endSubmission("},
                                       {"$contains": "# endSubmission\n"}]},
            "include": ["documents", "metadatas"],
            "limit": 48}
        assert len(svc._collection.gets) == 2, "two reads, whatever the counts"

    def test_members_alone_need_no_symbol_get(self):
        svc = _service()
        rows = svc.lookup_titles(None, ["endSubmission"], ["CompositorServices"])
        assert _titles(rows) == ["endSubmission()"]
        assert len(svc._collection.gets) == 1
        assert svc._collection.gets[0]["where_document"] is not None

    def test_an_ambiguous_member_is_settled_by_its_owner(self):
        # Two pages are titled `label`. The caller named MTLTexture, so the
        # page under mtltexture/ is the one meant.
        svc = _service()
        rows = svc.lookup_titles(["MTLTexture"], ["label"], ["Metal"])
        assert [r["id"] for r in rows] == ["lbl2"]

    def test_an_ambiguous_member_with_no_owner_is_dropped(self):
        # The wrong `label` at the head of the context is worse than none.
        svc = _service()
        assert svc.lookup_titles(["Renderer"], ["label"], ["Metal"]) == []

    def test_an_unambiguous_member_needs_no_owner(self):
        svc = _service()
        rows = svc.lookup_titles(None, ["length"], ["Metal"])
        assert [r["id"] for r in rows] == ["len"]

    def test_overloads_of_an_owned_member_yield_one_page(self):
        # Which overload is not knowable from a bare name; the first by
        # source URL is taken so the same request gets the same page.
        svc = _service()
        rows = svc.lookup_titles(["MTLDevice"], ["makeBuffer"], ["Metal"])
        assert [r["id"] for r in rows] == ["mkb2", "dev"]

    def test_a_longer_name_is_not_the_member(self):
        rows = [*CORPUS, _page("lbd", "Metal", "labelled", "metal/mtlbuffer/labelled")]
        svc = _service(rows=rows)
        got = svc.lookup_titles(["MTLTexture"], ["label"], ["Metal"])
        assert [r["id"] for r in got] == ["lbl2"]

    def test_member_pages_are_capped_below_the_page_cap(self):
        rows = [_page(f"m{i}", "Metal", f"member{i}()", f"metal/owner/member{i}()")
                for i in range(6)]
        rows += [_page(f"t{i}", "Metal", f"MTLType{i}", f"metal/mtltype{i}")
                 for i in range(8)]
        svc = _service(rows=rows)
        got = svc.lookup_titles([f"MTLType{i}" for i in range(8)],
                                [f"member{i}" for i in range(6)], ["Metal"])
        assert len(got) == ms.EXACT_MAX_PAGES == 5
        assert _titles(got) == ["member0()", "member1()",
                                "MTLType0", "MTLType1", "MTLType2"]
        assert ms.EXACT_MAX_MEMBER_PAGES == 2

    def test_the_inputs_are_capped_and_cleaned(self):
        svc = _service()
        symbols = ["MTLDevice", " MTLDevice ", "", None] + [f"S{i}" for i in range(100)]
        svc.lookup_titles(symbols, [f"m{i}" for i in range(20)], ["Metal"])
        sent = svc._collection.gets[0]["where"]["$and"][1]["doc_title"]["$in"]
        assert len(sent) == ms.EXACT_MAX_SYMBOLS == 60
        assert sent[:2] == ["MTLDevice", "S0"]
        probes = svc._collection.gets[1]["where_document"]["$or"]
        assert len(probes) == 2 * ms.EXACT_MAX_MEMBERS == 12

    @pytest.mark.parametrize("frameworks", [None, []])
    def test_symbols_without_a_framework_are_ignored(self, frameworks, caplog):
        # An unscoped title match is how the wrong framework gets in.
        svc = _service()
        with caplog.at_level("DEBUG", logger=ms.logger.name):
            assert svc.lookup_titles(["MTLDevice"], ["label"], frameworks) == []
        assert svc._collection.gets == []
        assert "no framework filter" in caplog.text

    def test_nothing_to_look_up_reads_nothing(self):
        svc = _service()
        assert svc.lookup_titles(None, [], ["Metal"]) == []
        assert svc._collection.gets == []

    def test_a_failing_store_yields_no_matches_not_an_error(self):
        svc = _service()
        svc._collection.get = mock.Mock(side_effect=RuntimeError("chroma is down"))
        assert svc.lookup_titles(["MTLDevice"], None, ["Metal"]) == []

    def test_the_filters_are_ones_chromadb_accepts(self):
        """Checked with the installed package's validators, not a store."""
        types = pytest.importorskip("chromadb.api.types")
        svc = _service()
        svc.lookup_titles(["MTLDevice"], ["label"], ["Metal"])
        svc.lookup_titles(["MTLDevice", "MTKView"], ["label", "length"],
                          ["Metal", "MetalKit"])
        assert len(svc._collection.gets) == 4
        for call in svc._collection.gets:
            types.validate_where(call["where"])
            if call["where_document"] is not None:
                types.validate_where_document(call["where_document"])


# ── several queries, one ranking ────────────────────────────────────────────

class TestSearchQueries:
    def test_each_query_is_searched_under_the_same_filter(self):
        svc = _service(nearest=[[("dev", 0.30)], [("buf", 0.40)]])
        rows = svc.search_queries(["render a frame", "cannot find 'x'"],
                                  frameworks=["Metal"])
        assert [(r["id"], r["distance"]) for r in rows] == [
            ("dev", 0.30), ("buf", 0.40)]
        assert svc._collection.queries == [{
            "n": 2, "n_results": 5,
            "include": ["documents", "distances", "metadatas"],
            "where": {"framework": "Metal"}}]
        assert all(r["match"] == "embedding" for r in rows)

    def test_a_document_two_queries_find_is_kept_at_its_best(self):
        svc = _service(nearest=[[("dev", 0.45), ("buf", 0.47)],
                                [("buf", 0.31), ("dev", 0.50)]])
        rows = svc.search_queries(["a", "b"])
        assert [(r["id"], r["distance"]) for r in rows] == [
            ("buf", 0.31), ("dev", 0.45)]

    def test_the_relevance_ceiling_still_applies(self, monkeypatch):
        monkeypatch.setattr(ms, "MEMORY_RELEVANCE_THRESHOLD", 0.52)
        svc = _service(nearest=[[("dev", 0.52), ("buf", 0.53)], [("view", 0.9)]])
        assert [r["id"] for r in svc.search_queries(["a", "b"])] == ["dev"]

    def test_no_frameworks_is_no_filter(self):
        svc = _service(nearest=[[("chat", 0.2)]])
        rows = svc.search_queries(["a"])
        assert svc._collection.queries[0]["where"] is None
        # A chat memory has no page: its "source" is the literal "manual".
        assert rows[0]["page"] == "chat" and rows[0]["source"] is None
        assert rows[0]["title"] == "the user prefers tabs"

    def test_at_most_four_queries_run(self):
        svc = _service()
        svc.search_queries([f"q{i}" for i in range(9)])
        assert svc._collection.queries[0]["n"] == ms.MAX_EMBEDDING_QUERIES == 4

    def test_blank_and_repeated_queries_are_not_searched(self):
        svc = _service()
        svc.search_queries(["a", "", "  ", "a", "b"])
        assert svc._collection.queries[0]["n"] == 2
        assert svc.search_queries(["", "  "]) == []

    def test_a_failing_store_yields_nothing(self):
        svc = _service()
        svc._collection.query = mock.Mock(side_effect=RuntimeError("down"))
        assert svc.search_queries(["a"]) == []


class TestRetrieve:
    def test_title_matches_first_then_hits_that_are_not_those_pages(self):
        # `dev2` is a later chunk of the MTLDevice page already matched by
        # title; `len` is a different page.
        svc = _service(nearest=[[("dev2", 0.30), ("len", 0.41)]])
        found = svc.retrieve("device", frameworks=["Metal"], symbols=["MTLDevice"])
        assert [r["id"] for r in found["exact"]] == ["dev"]
        assert [r["id"] for r in found["hits"]] == ["len"]
        assert found["queries"] == 1

    def test_the_query_comes_first_and_the_extras_after(self):
        svc = _service(nearest=[[("dev", 0.4)], [("buf", 0.3)], [("len", 0.35)]])
        found = svc.retrieve("title", frameworks=["Metal"],
                             queries=["error one", "error two"])
        assert found["queries"] == 3 and found["exact"] == []
        assert [r["id"] for r in found["hits"]] == ["buf", "len", "dev"]

    def test_the_total_of_queries_is_capped_with_the_title_kept(self):
        svc = _service()
        found = svc.retrieve("title", queries=[f"e{i}" for i in range(6)])
        assert found["queries"] == 4
        assert svc._collection.queries[0]["n"] == 4

    def test_hits_are_cut_to_n_results_after_the_merge(self):
        rows = [_page(f"p{i}", "Metal", f"T{i}", f"metal/t{i}") for i in range(9)]
        svc = _service(rows=rows, nearest=[
            [(f"p{i}", 0.30 + i / 100) for i in range(5)],
            [(f"p{i}", 0.20 + i / 100) for i in range(5, 9)]])
        found = svc.retrieve("a", queries=["b"], n_results=5)
        assert [r["id"] for r in found["hits"]] == ["p5", "p6", "p7", "p8", "p0"]


# ── the context string ──────────────────────────────────────────────────────

class TestContextString:
    def test_title_matches_lead_and_stats_say_how_each_matched(self):
        svc = _service(nearest=[[("len", 0.41)], [("lbl1", 0.44)]])
        stats: dict = {}
        text = svc.get_context_string(
            "draw", stats=stats, frameworks=["Metal"],
            symbols=["MTLBuffer", "MTLDevice"], queries=["cannot find 'x'"])
        assert text.index("1. # MTLBuffer") < text.index("2. # MTLDevice") \
            < text.index("3. # length") < text.index("4. # label")
        assert stats["sources"] == [
            {"title": "MTLBuffer", "distance": None, "match": "title"},
            {"title": "MTLDevice", "distance": None, "match": "title"},
            {"title": "length", "distance": 0.41, "match": "embedding"},
            {"title": "label", "distance": 0.44, "match": "embedding"}]
        assert stats["hits"] == 4 and stats["exact_hits"] == 2
        assert stats["queries"] == 2
        # The best EMBEDDING distance: a title match has none to offer.
        assert stats["best_distance"] == 0.41

    def test_only_title_matches_leave_no_best_distance(self):
        svc = _service()
        stats: dict = {}
        text = svc.get_context_string("draw", stats=stats, frameworks=["Metal"],
                                      symbols=["MTLDevice"])
        assert "# MTLDevice" in text
        assert stats["best_distance"] is None
        assert stats["exact_hits"] == 1 and stats["hits"] == 1

    def test_no_match_of_either_kind_is_empty_with_a_zero_recorded(self):
        svc = _service()
        stats: dict = {}
        assert svc.get_context_string("draw", stats=stats, frameworks=["Metal"],
                                      symbols=["Renderer"]) == ""
        assert stats["hits"] == 0 and stats["exact_hits"] == 0
        assert stats["queries"] == 1 and stats["best_distance"] is None

    def test_title_matches_count_against_the_same_budget(self):
        big = "x" * 300
        rows = [_page("a", "Metal", "MTLAlpha", "metal/mtlalpha", body=big),
                _page("b", "Metal", "MTLBravo", "metal/mtlbravo", body=big),
                _page("c", "Metal", "MTLCharlie", "metal/mtlcharlie", body=big)]
        svc = _service(rows=rows)
        stats: dict = {}
        text = svc.get_context_string(
            "q", max_tokens=175, stats=stats, frameworks=["Metal"],
            symbols=["MTLAlpha", "MTLBravo", "MTLCharlie"])
        assert len(text) <= 175 * 4 + 1
        assert [s["title"] for s in stats["sources"]] == ["MTLAlpha", "MTLBravo"]
        assert stats["exact_hits"] == 3, "found; the budget is a separate fact"

    def test_a_hit_that_fits_fills_what_a_card_too_big_left(self):
        rows = [_page("a", "Metal", "MTLAlpha", "metal/mtlalpha", body="x" * 300),
                _page("b", "Metal", "MTLBravo", "metal/mtlbravo", body="y" * 600),
                _page("s", "Metal", "small", "metal/mtlalpha/small", body="z" * 40)]
        svc = _service(rows=rows, nearest=[[("s", 0.4)]])
        stats: dict = {}
        svc.get_context_string("q", max_tokens=125, stats=stats,
                               frameworks=["Metal"],
                               symbols=["MTLAlpha", "MTLBravo"])
        assert [(s["title"], s["match"]) for s in stats["sources"]] == [
            ("MTLAlpha", "title"), ("small", "embedding")]

    def test_symbols_without_frameworks_fall_back_to_the_embedding_search(self):
        svc = _service(nearest=[[("len", 0.41)]])
        stats: dict = {}
        text = svc.get_context_string("draw", stats=stats, symbols=["MTLDevice"])
        assert "# length" in text and "# MTLDevice" not in text
        assert stats["exact_hits"] == 0 and svc._collection.gets == []

    def test_without_the_new_arguments_nothing_changes(self):
        """The call, the text and the stats of a request that names no
        symbols, members or extra queries are what they were."""
        svc = _service()
        calls = []

        def search(query, n_results=5, **kwargs):
            calls.append((query, n_results, kwargs))
            return [{"document": "# draw(in:)\n\nKind: method", "distance": 0.4},
                    {"document": "# second\n" + "b" * 5000, "distance": 0.45},
                    {"document": "# third\nshort", "distance": 0.46}]

        svc.search_memory = search
        for extra in ({}, {"symbols": None, "members": [], "queries": []}):
            stats: dict = {}
            text = svc.get_context_string("draw", stats=stats,
                                          frameworks=["Metal"], **extra)
            assert text == ("## RELEVANT MEMORIES (FACTS & DECISIONS):\n"
                            "1. # draw(in:)\n\nKind: method\n\n")
            # Stops at the first entry that does not fit, as it always has,
            # and names no `match`, `exact_hits` or `queries`.
            assert stats == {"hits": 3, "best_distance": 0.4,
                             "sources": [{"title": "draw(in:)", "distance": 0.4}]}
        assert calls == [("draw", 5, {"frameworks": ["Metal"]})] * 2
        assert svc._collection.gets == [] and svc._collection.queries == []


# ── a title match is injected as a card ─────────────────────────────────────

LONG_PAGE = (
    "# makeBuffer(length:options:)\n\nKind: Instance Method\n\n"
    "Allocates a new zero-filled buffer of a given length.\n\n"
    "```swift\nfunc makeBuffer(length: Int, options: MTLResourceOptions = []) "
    "-> (any MTLBuffer)?\n```\n\n"
    "Availability: iOS 8.0+, macOS 10.11+\n\n"
    + "The device allocates the storage and returns the buffer. " * 40)


def _long(doc_id, title, path, sentences=80):
    """A page whose first chunk is about 2,000 characters."""
    return _page(doc_id, "Metal", title, path,
                 body="Kind: Class\n\n" + "A sentence about the subject. " * sentences)


class TestCard:
    def test_a_short_page_is_untouched(self):
        page = "# MTLOrigin\n\nKind: Structure\n\nThe location of a pixel.\n"
        assert ms._card(page) == page
        exactly = "x" * ms.EXACT_CARD_MAX_CHARS
        assert ms._card(exactly) == exactly

    def test_a_long_page_keeps_its_head_and_says_it_was_cut(self):
        assert len(LONG_PAGE) > 2000
        card = ms._card(LONG_PAGE)
        assert len(card) <= ms.EXACT_CARD_MAX_CHARS == 500
        assert card.endswith(" […]")
        # Title, kind, abstract, declaration and availability all survive.
        for kept in ("# makeBuffer(length:options:)", "Kind: Instance Method",
                     "Allocates a new zero-filled buffer",
                     "-> (any MTLBuffer)?\n```", "Availability: iOS 8.0+"):
            assert kept in card

    def test_the_cut_falls_on_a_sentence_end(self):
        card = ms._card(LONG_PAGE)
        assert card.endswith("returns the buffer. […]")

    def test_the_cut_falls_on_a_line_break_when_that_is_the_boundary(self):
        page = "# T\n\n" + "\n".join(f"- row {i} of the table" for i in range(200))
        card = ms._card(page)
        body = card[:-len(" […]")]
        assert page.startswith(body + "\n- row"), "ends on a whole line"

    def test_one_unbroken_line_is_cut_at_a_word(self):
        page = "# T\n\n" + "word " * 600
        card = ms._card(page)
        assert len(card) <= 500 and card.endswith("word […]")
        assert len(card) > 450, "not cut back to the heading"

    def test_text_with_no_boundary_at_all_is_cut_at_the_limit(self):
        # The only space is in the heading; cutting there would leave "#".
        card = ms._card("# MTLBravo\n\n" + "y" * 900)
        assert len(card) == 500 and card.startswith("# MTLBravo\n\nyyy")

    def test_a_cut_inside_a_fence_closes_it(self):
        # An open fence would swallow every entry after this one.
        page = "# Options\n\n```swift\n" + "\n".join(
            f"case option{i} = {i}" for i in range(300)) + "\n```\n"
        card = ms._card(page)
        assert len(card) <= 500
        assert card.endswith("\n``` […]") and card.count("```") == 2

    def test_whole_pages_would_not_have_fitted(self):
        """The reason for the card: two first chunks are the whole budget."""
        rows = [_long(f"t{i}", f"MTLType{i}", f"metal/mtltype{i}") for i in range(2)]
        assert sum(len(r["document"]) for r in rows) > 1000 * 4

    def test_sources_are_unchanged_by_the_card(self):
        rows = [_page("mkb", "Metal", "makeBuffer(length:options:)",
                      "metal/mtldevice/makebuffer(length:options:)")]
        rows[0]["document"] = LONG_PAGE
        svc = _service(rows=rows)
        stats: dict = {}
        svc.get_context_string("q", stats=stats, frameworks=["Metal"],
                               members=["makeBuffer"])
        assert stats["sources"] == [{"title": "makeBuffer(length:options:)",
                                     "distance": None, "match": "title"}]


class TestEmbeddingHitBehindCards:
    def _five_cards_and(self, hit):
        rows = [_long(f"t{i}", f"MTLType{i}", f"metal/mtltype{i}") for i in range(5)]
        rows.append(hit)
        svc = _service(rows=rows, nearest=[[(hit["id"], 0.41)]])
        stats: dict = {}
        text = svc.get_context_string(
            "pacing", stats=stats, frameworks=["Metal"],
            symbols=[f"MTLType{i}" for i in range(5)])
        return text, stats

    def test_five_cards_and_a_whole_short_hit_fit_the_default_budget(self):
        hit = _page("hit", "Metal", "Frame pacing", "metal/frame-pacing",
                    body="A short article chunk. " * 40)
        assert 900 < len(hit["document"]) < 1300
        text, stats = self._five_cards_and(hit)
        assert len(text) <= 1000 * 4 + 1
        assert stats["sources"] == [
            *({"title": f"MTLType{i}", "distance": None, "match": "title"}
              for i in range(5)),
            {"title": "Frame pacing", "distance": 0.41, "match": "embedding"}]
        assert text.count(" […]") == 5
        assert hit["document"] in text, "whole: it fitted"

    def test_a_full_length_hit_is_cut_to_the_room_left(self):
        hit = _long("hit", "Frame pacing", "metal/frame-pacing")
        assert len(hit["document"]) > 2000
        text, stats = self._five_cards_and(hit)
        assert len(text) <= 1000 * 4 + 1
        # Truthful: it is in the prompt, and not all of it.
        assert stats["sources"][-1] == {"title": "Frame pacing", "distance": 0.41,
                                        "match": "embedding", "trimmed": True}
        assert all("trimmed" not in s for s in stats["sources"][:5])
        entry = text[text.index("6. # Frame pacing"):]
        assert len(entry) >= ms.TRIMMED_HIT_MIN_CHARS == 600
        # Same rules as a card: a sentence end, then the marker.
        assert entry.rstrip("\n").endswith("about the subject. […]")
        assert hit["document"] not in text
        assert stats["hits"] == 6 and stats["best_distance"] == 0.41

    def test_too_little_room_and_the_hit_is_passed_over(self):
        rows = [_long(f"t{i}", f"MTLType{i}", f"metal/mtltype{i}") for i in range(5)]
        hit = _long("hit", "Frame pacing", "metal/frame-pacing")
        svc = _service(rows=[*rows, hit], nearest=[[("hit", 0.41)]])
        stats: dict = {}
        # Five cards and under 600 characters over.
        text = svc.get_context_string(
            "pacing", max_tokens=750, stats=stats, frameworks=["Metal"],
            symbols=[f"MTLType{i}" for i in range(5)])
        assert [s["match"] for s in stats["sources"]] == ["title"] * 5
        assert "Frame pacing" not in text
        assert stats["hits"] == 6, "found; the budget is a separate fact"

    def test_only_the_first_hit_that_overflows_is_cut(self):
        rows = [_long("t0", "MTLType0", "metal/mtltype0"),
                _long("h1", "First article", "metal/first", sentences=40),
                _long("h2", "Second article", "metal/second"),
                _long("h3", "Third article", "metal/third")]
        svc = _service(rows=rows, nearest=[[("h1", 0.40), ("h2", 0.42),
                                            ("h3", 0.44)]])
        stats: dict = {}
        text = svc.get_context_string("q", stats=stats, frameworks=["Metal"],
                                      symbols=["MTLType0"])
        assert len(text) <= 1000 * 4 + 1
        assert [(s["title"], s.get("trimmed", False)) for s in stats["sources"]] == [
            ("MTLType0", False), ("First article", False),
            ("Second article", True)]

    def test_with_no_card_a_hit_is_whole_or_absent(self):
        """No title match, so the embedding path is what it was: a hit that
        does not fit is passed over, never cut."""
        rows = [_long("h1", "First article", "metal/first"),
                _long("h2", "Second article", "metal/second"),
                _page("h3", "Metal", "Short note", "metal/short", body="Brief.")]
        svc = _service(rows=rows, nearest=[[("h1", 0.40), ("h2", 0.42),
                                            ("h3", 0.44)]])
        stats: dict = {}
        text = svc.get_context_string("q", stats=stats, frameworks=["Metal"],
                                      symbols=["Renderer"], queries=["another"])
        assert stats["exact_hits"] == 0
        assert [s["title"] for s in stats["sources"]] == [
            "First article", "Short note"]
        assert all("trimmed" not in s for s in stats["sources"])
        assert rows[0]["document"] in text and "[…]" not in text

    def test_the_old_path_is_untouched(self):
        # No symbols, members or queries: stops at the first overflow, cuts
        # nothing and names no `match` or `trimmed`.
        svc = _service()
        svc.search_memory = lambda query, n_results=5, **kw: [
            {"document": "# first\n" + "a" * 3000, "distance": 0.40},
            {"document": "# second\n" + "b" * 3000, "distance": 0.42},
            {"document": "# third\nshort", "distance": 0.44}]
        stats: dict = {}
        text = svc.get_context_string("q", stats=stats, frameworks=["Metal"])
        assert stats["sources"] == [{"title": "first", "distance": 0.4}]
        assert "[…]" not in text and "# third" not in text


# ── the chat route ──────────────────────────────────────────────────────────

def _memory(text="MEMORY", **found):
    memory = mock.Mock()

    def ctx(query, max_tokens=1000, stats=None, **kwargs):
        if stats is not None:
            stats.update(found)
        return text

    memory.get_context_string.side_effect = ctx
    return memory


class TestChatRoute:
    def test_the_new_fields_reach_the_service(self, monkeypatch):
        memory = _memory(hits=3, best_distance=0.41, exact_hits=2, queries=2)
        drive_chat(monkeypatch, memory=memory, collector=RagRetrievalCollector(),
                   memory_query="draw", memory_frameworks=["Metal"],
                   memory_symbols=["MTLDevice", "MTLBuffer"],
                   memory_members=["makeBuffer"],
                   memory_queries=["cannot find type 'MTLHeap' in scope"])
        call = memory.get_context_string.call_args
        assert call.args == ("draw",)
        assert call.kwargs["frameworks"] == ["Metal"]
        assert call.kwargs["symbols"] == ["MTLDevice", "MTLBuffer"]
        assert call.kwargs["members"] == ["makeBuffer"]
        assert call.kwargs["queries"] == ["cannot find type 'MTLHeap' in scope"]

    def test_the_outcome_carries_exact_hits_queries_and_match(self, monkeypatch):
        sources = [{"title": "MTLDevice", "distance": None, "match": "title"},
                   {"title": "length", "distance": 0.41, "match": "embedding"}]
        memory = _memory(hits=2, best_distance=0.41, exact_hits=1, queries=3,
                         sources=sources)
        resp, _ = drive_chat(monkeypatch, memory=memory,
                             collector=RagRetrievalCollector(),
                             memory_frameworks=["Metal"],
                             memory_symbols=["MTLDevice"])
        assert resp["rag"] == {
            "outcome": "injected", "agent": "implementer", "hits": 2,
            "best_distance": 0.41, "sources": sources, "frameworks": ["Metal"],
            "exact_hits": 1, "queries": 3}

    def test_title_matches_alone_record_no_best_distance(self, monkeypatch):
        memory = _memory(hits=1, best_distance=None, exact_hits=1, queries=1,
                         sources=[{"title": "MTLDevice", "distance": None,
                                   "match": "title"}])
        collector = RagRetrievalCollector()
        resp, _ = drive_chat(monkeypatch, memory=memory, collector=collector,
                             memory_frameworks=["Metal"],
                             memory_symbols=["MTLDevice"])
        assert "best_distance" not in resp["rag"]
        assert resp["rag"]["exact_hits"] == 1
        # The dashboard's ring takes the absence as it always has.
        entry = collector.snapshot()["recent"][0]
        assert entry["outcome"] == "injected" and entry["best_distance"] is None

    def test_an_empty_lookup_records_its_zero(self, monkeypatch):
        memory = _memory(text="", hits=0, best_distance=None, exact_hits=0,
                         queries=2)
        resp, _ = drive_chat(monkeypatch, memory=memory,
                             collector=RagRetrievalCollector(),
                             memory_frameworks=["Metal"],
                             memory_symbols=["Renderer"],
                             memory_queries=["cannot find 'x' in scope"])
        assert resp["rag"]["outcome"] == "empty"
        assert resp["rag"]["exact_hits"] == 0 and resp["rag"]["queries"] == 2

    @pytest.mark.parametrize("request_kwargs", [
        {}, {"memory_frameworks": ["Metal"]},
        {"memory_symbols": [], "memory_members": None, "memory_queries": []}])
    def test_a_request_without_them_is_the_request_it_was(self, monkeypatch,
                                                          request_kwargs):
        memory = _memory(hits=1, best_distance=0.4)
        resp, _ = drive_chat(monkeypatch, memory=memory,
                             collector=RagRetrievalCollector(), **request_kwargs)
        kwargs = memory.get_context_string.call_args.kwargs
        for name in ("symbols", "members", "queries"):
            assert name not in kwargs
        assert "exact_hits" not in resp["rag"] and "queries" not in resp["rag"]

    def test_the_schema_defaults_are_unset(self):
        request = ChatCompletionRequest(
            model="implementer", messages=[ChatMessage(role="user", content="x")])
        assert request.memory_symbols is None
        assert request.memory_members is None
        assert request.memory_queries is None

    def test_record_rag_keeps_every_existing_caller_working(self, monkeypatch):
        monkeypatch.setattr(chat, "rag_metrics", RagRetrievalCollector())
        outcome: dict = {}
        chat._record_rag(outcome, "injected", agent="a", hits=1, best_distance=0.4)
        assert outcome == {"outcome": "injected", "agent": "a", "hits": 1,
                           "best_distance": 0.4}

    def test_the_real_service_runs_under_the_route(self, monkeypatch):
        """End to end below the HTTP layer: the request's fields select the
        title lookup and the outcome names what it found."""
        svc = _service(nearest=[[("len", 0.41)]])
        monkeypatch.setattr(chat, "rag_metrics", RagRetrievalCollector())
        monkeypatch.setattr(chat.runtime.services, "memory", svc, raising=False)
        request = ChatCompletionRequest(
            model="implementer",
            messages=[ChatMessage(role="user", content="hello")],
            memory_query="draw", memory_frameworks=["Metal"],
            memory_symbols=["MTLDevice"], memory_members=["makeBuffer"])
        outcome: dict = {}
        prompt, suffix = asyncio.run(
            chat._maybe_inject_rag_context("SYSTEM", request, outcome))
        assert "# makeBuffer(bytes:length:options:)" in suffix
        assert outcome["exact_hits"] == 2 and outcome["queries"] == 1
        assert [s["match"] for s in outcome["sources"]] == [
            "title", "title", "embedding"]
        assert outcome["best_distance"] == 0.41


# ── the search endpoint ─────────────────────────────────────────────────────

client = TestClient(app)  # no context form: lifespan stays off
H = {"X-Admin-Key": "test"}


class TestSearchEndpoint:
    def test_the_old_request_returns_what_it_always_did(self):
        memory = mock.Mock()
        memory.search_memory.return_value = [
            {"document": "# draw(in:)", "distance": 0.4}]
        with mock.patch.object(runtime.services, "memory", memory):
            r = client.post("/v1/memory/search", json={"query": "draw"}, headers=H)
        assert r.status_code == 200, r.text
        assert r.json() == {"results": [{"document": "# draw(in:)",
                                         "distance": 0.4}]}
        memory.search_memory.assert_called_once_with("draw")
        memory.retrieve.assert_not_called()

    def test_explicit_nulls_are_still_the_old_request(self):
        memory = mock.Mock()
        memory.search_memory.return_value = []
        with mock.patch.object(runtime.services, "memory", memory):
            r = client.post("/v1/memory/search", headers=H, json={
                "query": "draw", "frameworks": None, "symbols": None})
        assert r.json() == {"results": []}
        memory.retrieve.assert_not_called()

    def test_the_new_request_returns_titles_frameworks_and_how_each_matched(self):
        svc = _service(nearest=[[("len", 0.41)], [("lbl1", 0.44)]])
        with mock.patch.object(runtime.services, "memory", svc):
            r = client.post("/v1/memory/search", headers=H, json={
                "query": "draw", "frameworks": ["Metal"],
                "symbols": ["MTLDevice"], "members": ["makeBuffer"],
                "queries": ["cannot find 'x' in scope"]})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["results"] == [
            {"title": "makeBuffer(bytes:length:options:)", "framework": "Metal",
             "distance": None, "match": "title",
             "source": f"{DOCS}/metal/mtldevice/makebuffer(bytes:length:options:)"},
            {"title": "MTLDevice", "framework": "Metal", "distance": None,
             "match": "title", "source": f"{DOCS}/metal/mtldevice"},
            {"title": "length", "framework": "Metal", "distance": 0.41,
             "match": "embedding", "source": f"{DOCS}/metal/mtlbuffer/length"},
            {"title": "label", "framework": "Metal", "distance": 0.44,
             "match": "embedding", "source": f"{DOCS}/metal/mtlbuffer/label"}]
        assert body["exact_hits"] == 2 and body["queries"] == 2
        assert isinstance(body["elapsed_ms"], int)

    def test_an_empty_frameworks_list_asks_for_the_new_shape_unfiltered(self):
        # How a caller compares "no filter" in the same shape as the rest.
        svc = _service(nearest=[[("rkdev", 0.33), ("chat", 0.5)]])
        with mock.patch.object(runtime.services, "memory", svc):
            r = client.post("/v1/memory/search", headers=H,
                            json={"query": "device", "frameworks": []})
        body = r.json()
        assert [(h["title"], h["framework"], h["match"]) for h in body["results"]] == [
            ("MTLDevice", "RealityKit", "embedding"),
            ("the user prefers tabs", None, "embedding")]
        assert body["exact_hits"] == 0
        assert svc._collection.queries[0]["where"] is None

    def test_no_memory_service_is_still_a_503(self):
        with mock.patch.object(runtime.services, "memory", None):
            r = client.post("/v1/memory/search", headers=H,
                            json={"query": "x", "frameworks": ["Metal"]})
        assert r.status_code == 503
