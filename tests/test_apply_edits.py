"""Pure unit tests for anchored SEARCH/REPLACE application (DEV-581).

Everything here exercises apply_edits with no I/O and no orchestrator: parse
model text into per-file blocks, apply blocks to current content, and combine
new (whole) files with applied edits. The apply must be whitespace-exact, must
require a unique anchor, and must never partially apply.
"""
from coding_model_autonomous.apply_edits import (
    EditBlock,
    apply_search_replace,
    parse_edit_blocks,
    resolve_edits,
)


def _blocks(text):
    """Parse and return {path: [EditBlock, ...]} for convenience."""
    parsed = parse_edit_blocks(text)
    return {fe.path: fe.blocks for fe in parsed.files}, parsed.malformed


# ── apply_search_replace ─────────────────────────────────────────────────────

def test_exact_single_block_apply():
    current = "line one\nline two\nline three\n"
    blocks = [EditBlock(search="line two", replace="line 2")]
    out = apply_search_replace(current, blocks)
    assert out.ok
    assert out.content == "line one\nline 2\nline three\n"


def test_multiline_block_preserves_surrounding_content():
    current = "a\nb\nc\nd\n"
    blocks = [EditBlock(search="b\nc", replace="B\nC\nC2")]
    out = apply_search_replace(current, blocks)
    assert out.ok
    assert out.content == "a\nB\nC\nC2\nd\n"


def test_whitespace_sensitive_match_fails_on_different_indentation():
    # SEARCH uses 4 spaces; the file has a tab — must NOT match.
    current = "def f():\n\treturn 1\n"
    blocks = [EditBlock(search="def f():\n    return 1", replace="def f():\n    return 2")]
    out = apply_search_replace(current, blocks)
    assert not out.ok
    assert "not found" in out.error


def test_whitespace_sensitive_match_succeeds_on_exact_indentation():
    current = "def f():\n    return 1\n"
    blocks = [EditBlock(search="    return 1", replace="    return 2")]
    out = apply_search_replace(current, blocks)
    assert out.ok
    assert out.content == "def f():\n    return 2\n"


def test_multiple_blocks_in_one_file_apply_in_order():
    current = "alpha\nbeta\ngamma\n"
    blocks = [
        EditBlock(search="alpha", replace="ALPHA"),
        EditBlock(search="gamma", replace="GAMMA"),
    ]
    out = apply_search_replace(current, blocks)
    assert out.ok
    assert out.content == "ALPHA\nbeta\nGAMMA\n"


def test_search_not_found_is_an_error():
    current = "one\ntwo\n"
    blocks = [EditBlock(search="nonexistent", replace="x")]
    out = apply_search_replace(current, blocks)
    assert not out.ok
    assert "not found" in out.error
    # No content is returned on failure — the caller must not write anything.
    assert out.content is None


def test_search_ambiguous_two_matches_is_an_error():
    current = "dup\nmiddle\ndup\n"
    blocks = [EditBlock(search="dup", replace="X")]
    out = apply_search_replace(current, blocks)
    assert not out.ok
    assert "ambiguous" in out.error and "2 places" in out.error
    assert out.content is None


def test_empty_replace_is_a_deletion():
    current = "keep1\nDELETE ME\nkeep2\n"
    # Delete the middle line entirely, including its trailing newline.
    blocks = [EditBlock(search="DELETE ME\n", replace="")]
    out = apply_search_replace(current, blocks)
    assert out.ok
    assert out.content == "keep1\nkeep2\n"


def test_empty_search_is_rejected():
    out = apply_search_replace("anything", [EditBlock(search="", replace="x")])
    assert not out.ok
    assert "empty SEARCH" in out.error


def test_no_blocks_returns_content_unchanged():
    out = apply_search_replace("unchanged\n", [])
    assert out.ok
    assert out.content == "unchanged\n"


# ── parse_edit_blocks ────────────────────────────────────────────────────────

def test_parse_single_file_single_block():
    text = (
        "### src/App.swift\n"
        "<<<<<<< SEARCH\n"
        "let x = 1\n"
        "=======\n"
        "let x = 2\n"
        ">>>>>>> REPLACE\n"
    )
    blocks, malformed = _blocks(text)
    assert not malformed
    assert list(blocks) == ["src/App.swift"]
    assert blocks["src/App.swift"] == [EditBlock(search="let x = 1", replace="let x = 2")]


def test_parse_multiple_blocks_same_file():
    text = (
        "### a.py\n"
        "<<<<<<< SEARCH\n"
        "first\n"
        "=======\n"
        "FIRST\n"
        ">>>>>>> REPLACE\n"
        "<<<<<<< SEARCH\n"
        "second\n"
        "=======\n"
        "SECOND\n"
        ">>>>>>> REPLACE\n"
    )
    blocks, malformed = _blocks(text)
    assert not malformed
    assert len(blocks["a.py"]) == 2


def test_parse_replace_body_may_contain_hash_headings():
    # A `###` inside the REPLACE body is content, not a new file header.
    text = (
        "### doc.md\n"
        "<<<<<<< SEARCH\n"
        "old\n"
        "=======\n"
        "### A Heading In The File\n"
        "new\n"
        ">>>>>>> REPLACE\n"
    )
    blocks, malformed = _blocks(text)
    assert not malformed
    assert list(blocks) == ["doc.md"]
    assert blocks["doc.md"][0].replace == "### A Heading In The File\nnew"


def test_parse_block_without_header_is_malformed():
    text = (
        "<<<<<<< SEARCH\n"
        "x\n"
        "=======\n"
        "y\n"
        ">>>>>>> REPLACE\n"
    )
    blocks, malformed = _blocks(text)
    assert not blocks
    assert malformed and "no `### path` header" in malformed[0]


def test_parse_empty_replace_block():
    text = (
        "### f.txt\n"
        "<<<<<<< SEARCH\n"
        "gone\n"
        "=======\n"
        ">>>>>>> REPLACE\n"
    )
    blocks, malformed = _blocks(text)
    assert not malformed
    assert blocks["f.txt"][0] == EditBlock(search="gone", replace="")


# ── resolve_edits: combine whole-file (new) + applied edits (existing) ────────

def test_new_file_passthrough():
    # A new file (whole-file block) passes through untouched; no edits involved.
    res = resolve_edits(
        whole_files=[("new/module.py", "print('hi')\n")],
        edit_text="",
        existing={},
    )
    assert not res.errors
    assert res.files == [("new/module.py", "print('hi')\n")]


def test_resolve_applies_edit_against_existing_content():
    existing = {"src/App.swift": "let x = 1\nlet y = 2\n"}
    edit_text = (
        "### src/App.swift\n"
        "<<<<<<< SEARCH\n"
        "let x = 1\n"
        "=======\n"
        "let x = 42\n"
        ">>>>>>> REPLACE\n"
    )
    res = resolve_edits(whole_files=[], edit_text=edit_text, existing=existing)
    assert not res.errors
    assert res.files == [("src/App.swift", "let x = 42\nlet y = 2\n")]


def test_resolve_mixed_new_and_existing():
    existing = {"exist.py": "a = 1\n"}
    edit_text = (
        "### exist.py\n"
        "<<<<<<< SEARCH\n"
        "a = 1\n"
        "=======\n"
        "a = 99\n"
        ">>>>>>> REPLACE\n"
    )
    res = resolve_edits(
        whole_files=[("brand_new.py", "b = 2\n")],
        edit_text=edit_text,
        existing=existing,
    )
    assert not res.errors
    got = dict(res.files)
    assert got["brand_new.py"] == "b = 2\n"
    assert got["exist.py"] == "a = 99\n"


def test_resolve_unappliable_edit_becomes_error_and_no_write():
    existing = {"exist.py": "a = 1\n"}
    edit_text = (
        "### exist.py\n"
        "<<<<<<< SEARCH\n"
        "this line is not in the file\n"
        "=======\n"
        "whatever\n"
        ">>>>>>> REPLACE\n"
    )
    res = resolve_edits(whole_files=[], edit_text=edit_text, existing=existing)
    assert res.errors
    assert "exist.py" in res.errors[0]
    # The file is NOT in the resolved set — nothing gets written on failure.
    assert "exist.py" not in dict(res.files)


def test_resolve_edit_for_unknown_file_is_error():
    # Model emitted edits for a file we never showed it → no base to apply to.
    edit_text = (
        "### mystery.py\n"
        "<<<<<<< SEARCH\n"
        "x\n"
        "=======\n"
        "y\n"
        ">>>>>>> REPLACE\n"
    )
    res = resolve_edits(whole_files=[], edit_text=edit_text, existing={})
    assert res.errors
    assert "mystery.py" in res.errors[0]
    assert "not among the existing files" in res.errors[0]


# ── DEV-690: the prompt's own example path is not a new file ─────────────────

class TestPlaceholderEditBlocks:
    """Run 38 attempt 0 emitted a SEARCH/REPLACE block for `path/to/File.ext`,
    the placeholder in its own instructions. The feedback told it to emit that
    path as a whole file — which the ledger refuses (DEV-646, DEV-656). Two
    guards contradicting each other from the model's side, the DEV-677 shape."""

    EDIT = ("### path/to/File.ext\n"
            "<<<<<<< SEARCH\n"
            "old line\n"
            "=======\n"
            "new line\n"
            ">>>>>>> REPLACE\n")

    def _resolve(self, edit_text, existing=None):
        return resolve_edits(whole_files=[], edit_text=edit_text,
                             existing=existing or {})

    def test_it_is_not_called_a_new_file_to_emit(self):
        out = self._resolve(self.EDIT)
        joined = " ".join(out.errors)
        assert "PLACEHOLDER" in joined
        assert "EMIT WHOLE" not in joined
        assert "<<<FILE:" not in joined

    def test_it_says_to_drop_the_block(self):
        out = self._resolve(self.EDIT)
        joined = " ".join(out.errors)
        assert "Drop this block" in joined
        assert "refused when written" in joined

    def test_the_failure_is_labelled(self):
        out = self._resolve(self.EDIT)
        assert [f.reason for f in out.failures] == ["placeholder_path"]
        assert out.failures[0].path == "path/to/File.ext"

    def test_nothing_is_written_for_it(self):
        out = self._resolve(self.EDIT)
        assert "path/to/File.ext" not in dict(out.files)

    def test_a_genuinely_new_planned_file_still_gets_emit_whole(self):
        """The DEV-638 instruction is untouched for a real path."""
        edit = self.EDIT.replace("path/to/File.ext", "tests/test_thing.py")
        out = self._resolve(edit)
        joined = " ".join(out.errors)
        assert "EMIT WHOLE" in joined
        assert "PLACEHOLDER" not in joined
        assert [f.reason for f in out.failures] == ["no_base"]


# ── DEV-770: a SEARCH/REPLACE block inside a <<<FILE: path>>> block ──────────
#
# Runs 48 and 49, retry 0, deep_implementer both times: the one existing-file
# edit was wrapped in the whole-file marker instead of a `### path` header, and
# the applier refused it as "no ### path header". The response is unambiguous.

PACKAGE_BEFORE = """\
// swift-tools-version:6.0
import PackageDescription

let package = Package(
    name: "Centipede",
    targets: [
        .target(name: "CentipedeCore"),
        .testTarget(name: "CentipedeCoreTests", dependencies: ["CentipedeCore"]),
    ]
)
"""

RUN49_RETRY0 = """\
<<<FILE: Package.swift>>>
<<<<<<< SEARCH
        .testTarget(name: "CentipedeCoreTests", dependencies: ["CentipedeCore"]),
=======
        .testTarget(name: "CentipedeCoreTests", dependencies: ["CentipedeCore"]),
        .target(name: "CentipedeRender"),
        .testTarget(name: "CentipedeRenderTests", dependencies: ["CentipedeRender"]),
>>>>>>> REPLACE
<<<END_FILE>>>
<<<FILE: Sources/CentipedeRender/FrameSnapshot.swift>>>
public struct GridPosition: Hashable, Sendable {}
<<<END_FILE>>>
"""


def test_file_marker_serves_as_the_header_for_an_edit_set():
    from coding_model_autonomous.apply_edits import parse_edit_blocks
    parsed = parse_edit_blocks(RUN49_RETRY0)
    assert parsed.malformed == []
    assert [fe.path for fe in parsed.files] == ["Package.swift"]
    assert len(parsed.files[0].blocks) == 1


def test_run49_retry0_response_resolves_to_the_edited_package_and_the_new_file():
    from coding_model_autonomous.apply_edits import resolve_edits
    # What the whole-file parser hands over: BOTH blocks, the first one with
    # the markers as its "content".
    whole = [("Package.swift", RUN49_RETRY0.split("<<<END_FILE>>>")[0]
              .split(">>>\n", 1)[1]),
             ("Sources/CentipedeRender/FrameSnapshot.swift",
              "public struct GridPosition: Hashable, Sendable {}")]
    res = resolve_edits(whole, RUN49_RETRY0, {"Package.swift": PACKAGE_BEFORE})
    assert res.errors == []
    files = dict(res.files)
    assert '.target(name: "CentipedeRender"),' in files["Package.swift"]
    assert "<<<<<<<" not in files["Package.swift"]
    assert files["Sources/CentipedeRender/FrameSnapshot.swift"].startswith("public struct")


def test_end_file_resets_the_target_so_a_stray_block_is_still_refused():
    from coding_model_autonomous.apply_edits import parse_edit_blocks
    text = ("<<<FILE: a.swift>>>\nwhole content\n<<<END_FILE>>>\n"
            "<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE\n")
    parsed = parse_edit_blocks(text)
    assert parsed.files == []
    assert any("no `### path` header" in m for m in parsed.malformed)


# ── DEV-777 class 6: an ambiguous SEARCH names the copies and their #if branches

def test_ambiguous_search_names_lines_and_conditional_branches():
    from coding_model_autonomous.apply_edits import EditBlock, apply_search_replace
    body = "    func draw(in view: MTKView) {\n        render()\n    }\n"
    content = ("#if os(macOS)\nstruct A {\n" + body + "}\n"
               "#elseif os(iOS) || os(visionOS)\nstruct A {\n" + body + "}\n#endif\n")
    r = apply_search_replace(content, [EditBlock(search=body, replace="")])
    assert not r.ok and r.reason == "ambiguous"
    assert "at lines 3, 9" in r.error
    assert "#if os(macOS)` at line 1" in r.error
    assert "#elseif os(iOS) || os(visionOS)` at line 7" in r.error
    assert "widening the block will not make it unique" in r.error


def test_ambiguous_search_without_conditional_branches_only_names_lines():
    from coding_model_autonomous.apply_edits import EditBlock, apply_search_replace
    content = "let a = 1\nlet a = 1\n"
    r = apply_search_replace(content, [EditBlock(search="let a = 1\n", replace="")])
    assert not r.ok and r.reason == "ambiguous"
    assert "at lines 1, 2" in r.error
    assert "conditional-compilation" not in r.error


# ── DEV-842: a right answer in the wrong wrapper is not a failed attempt ─────
# Run 69's first two attempts carried every edit correctly and were charged
# anyway: attempt 0 for a broken-off edit block it then re-emitted whole,
# attempt 1 for echoing the spec's "Edit 1" labels into its headers.

from coding_model_autonomous.apply_edits import TIER_SUPERSEDED  # noqa: E402

_EXISTING = {"Gen/LSystem.cpp": "int a = 1;\nint b = 2;\n"}
_NEW = "Tests/NewTests.swift"
_BROKEN_START = (f"### {_NEW}\n<<<<<<< SEARCH\nimport Testing\n"
                 ">>>>>>> END_FILE>>>\n")


def test_a_broken_start_is_superseded_by_the_whole_file_that_follows():
    edit_text = _BROKEN_START + f"<<<FILE: {_NEW}>>>\nimport Testing\n<<<END_FILE>>>\n"
    res = resolve_edits(whole_files=[(_NEW, "import Testing\n")],
                        edit_text=edit_text, existing=_EXISTING)
    assert res.errors == []
    assert res.files == [(_NEW, "import Testing\n")]
    assert [(a.path, a.tier) for a in res.applied] == [(_NEW, TIER_SUPERSEDED)]


def test_a_broken_start_with_no_whole_file_still_refuses():
    res = resolve_edits(whole_files=[], edit_text=_BROKEN_START, existing=_EXISTING)
    assert len(res.errors) == 1 and "no `=======` divider" in res.errors[0]
    assert res.failures[0].path == _NEW


def test_a_broken_edit_to_an_existing_file_still_refuses():
    """A whole file does not stand in for an EXISTING path: the model was
    editing it, and which half it meant cannot be told."""
    broken = "### Gen/LSystem.cpp\n<<<<<<< SEARCH\nint a = 1;\n>>>>>>> END\n"
    res = resolve_edits(whole_files=[("Gen/LSystem.cpp", "int a = 9;\n")],
                        edit_text=broken, existing=_EXISTING)
    assert any("no `=======` divider" in e for e in res.errors)


def test_labelled_headers_edit_the_file_they_name():
    edit_text = (
        "### Gen/LSystem.cpp (Edit 1 - first line)\n"
        "<<<<<<< SEARCH\nint a = 1;\n=======\nint a = 10;\n>>>>>>> REPLACE\n\n"
        "### Gen/LSystem.cpp (Edit 2 - second line)\n"
        "<<<<<<< SEARCH\nint b = 2;\n=======\nint b = 20;\n>>>>>>> REPLACE\n")
    res = resolve_edits(whole_files=[], edit_text=edit_text, existing=_EXISTING)
    assert res.errors == []
    assert res.files == [("Gen/LSystem.cpp", "int a = 10;\nint b = 20;\n")]


def test_a_label_on_an_unknown_path_names_the_bare_path_to_emit():
    """DEV-938 narrows DEV-842's note: the labelled name is never the file to
    emit. A planned new file is emitted whole at its bare path."""
    edit_text = ("### Gen/Other.cpp (Edit 1)\n"
                 "<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE\n")
    res = resolve_edits(whole_files=[], edit_text=edit_text, existing=_EXISTING)
    assert len(res.errors) == 1
    assert "<<<FILE: Gen/Other.cpp>>>" in res.errors[0]
    assert "<<<FILE: Gen/Other.cpp (Edit 1)>>>" not in res.errors[0]
    assert res.failures[0].reason == "mislabelled_marker"


def test_without_known_paths_the_header_is_read_as_written():
    parsed = parse_edit_blocks(
        "### a.cpp (Edit 1)\n<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE\n")
    assert [fe.path for fe in parsed.files] == ["a.cpp (Edit 1)"]


# ── DEV-938: a dashed label after the path is still that path ────────────────
# spec_c3f76d6f's implementer wrote `<<<FILE: README.md — Edit 1 (replace
# Metal4Renderer bullet)>>>` around a SEARCH/REPLACE block, copying the spec's
# own prose into the marker. The applier called that a NEW file and told the
# model to emit it whole at that name; the next attempt could have written a
# junk path that delivery would then push.

_README = {"README.md": "- old bullet\n\nnot built yet\n"}
_DASHED = (
    "<<<FILE: README.md — Edit 1 (replace Metal4Renderer bullet)>>>\n"
    "<<<<<<< SEARCH\n- old bullet\n=======\n- new bullet\n>>>>>>> REPLACE\n"
    "<<<END_FILE>>>\n"
    "<<<FILE: README.md — Edit 2 (replace last line)>>>\n"
    "<<<<<<< SEARCH\nnot built yet\n=======\n## Run the app\n>>>>>>> REPLACE\n"
    "<<<END_FILE>>>\n")


def test_a_dashed_label_in_a_file_marker_edits_the_file_it_names():
    res = resolve_edits(whole_files=[], edit_text=_DASHED, existing=_README)
    assert res.errors == []
    assert res.files == [("README.md", "- new bullet\n\n## Run the app\n")]


def test_a_dashed_label_in_a_header_edits_the_file_it_names():
    edit_text = ("### README.md - Edit 1\n"
                 "<<<<<<< SEARCH\n- old bullet\n=======\n- new bullet\n>>>>>>> REPLACE\n")
    res = resolve_edits(whole_files=[], edit_text=edit_text, existing=_README)
    assert res.errors == []
    assert res.files[0][0] == "README.md"


def test_a_colon_label_edits_the_file_it_names():
    edit_text = ("### README.md: first edit\n"
                 "<<<<<<< SEARCH\n- old bullet\n=======\n- new bullet\n>>>>>>> REPLACE\n")
    res = resolve_edits(whole_files=[], edit_text=edit_text, existing=_README)
    assert res.errors == [] and res.files[0][0] == "README.md"


def test_a_labelled_marker_on_an_unknown_file_is_not_called_a_new_file():
    edit_text = ("<<<FILE: docs/GUIDE.md — Edit 1>>>\n"
                 "<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE\n<<<END_FILE>>>\n")
    res = resolve_edits(whole_files=[], edit_text=edit_text, existing=_README)
    assert [f.reason for f in res.failures] == ["mislabelled_marker"]
    joined = " ".join(res.errors)
    assert "EMIT WHOLE" not in joined and "not a file path" in joined
    assert "docs/GUIDE.md" not in dict(res.files)


def test_a_clean_unknown_path_still_gets_emit_whole():
    edit_text = ("### docs/GUIDE.md\n"
                 "<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE\n")
    res = resolve_edits(whole_files=[], edit_text=edit_text, existing=_README)
    assert [f.reason for f in res.failures] == ["no_base"]
    assert "EMIT WHOLE" in res.errors[0]


# ── misplaced-marker repairs (DEV-989) ───────────────────────────────────────
# Both responses are Ornith-1.5-35B's, verbatim in shape, from spec_dc6049cd.

_ES_BEFORE = (
    "        case .entropyCascade:\n"
    "                // Shift toward gray (entropy state)\n"
    "                let decay = 0.1 * entropyLevel * dt\n"
    "                particle.color = old(decay)\n"
    "        }\n"
)
_ES_OLD = ("                // Shift toward gray (entropy state)\n"
        "                let decay = 0.1 * entropyLevel * dt\n"
        "                particle.color = old(decay)")
_ES_NEW = ("                // Shift toward gray (entropy state): toward the mean\n"
        "                let decay = 0.1 * entropyLevel * dt\n"
        "                particle.color = gray(decay)")
_ES_PATH = "ElectricSheep/HallucinationSimulator.swift"


def _resolve(text):
    return resolve_edits(whole_files=[], edit_text=text,
                        existing={_ES_PATH: _ES_BEFORE})


def test_a_replace_marker_before_the_divider_is_read_as_the_divider():
    text = (f"### {_ES_PATH}\n<<<<<<< SEARCH\n{_ES_OLD}\n>>>>>>> REPLACE\n"
            f"=======\n{_ES_NEW}\n>>>>>>> REPLACE\n```\n")
    parsed = parse_edit_blocks(text)
    assert parsed.malformed == []
    assert parsed.files[0].blocks == [EditBlock(search=_ES_OLD, replace=_ES_NEW)]
    assert len(parsed.repaired) == 1
    out = _resolve(text)
    assert out.errors == []
    assert out.files == [(_ES_PATH, _ES_BEFORE.replace(_ES_OLD, _ES_NEW))]


def test_old_and_new_text_in_two_dividerless_blocks_make_one_edit():
    text = (f"### {_ES_PATH}\n\n<<<<< SEARCH\n{_ES_OLD}\n>>>>>>> REPLACE\n\n"
            f"<<<<< SEARCH\n{_ES_NEW}\n>>>>>>> REPLACE")
    parsed = parse_edit_blocks(text)
    assert parsed.malformed == []
    assert parsed.files[0].blocks == [EditBlock(search=_ES_OLD, replace=_ES_NEW)]
    assert len(parsed.repaired) == 1
    out = _resolve(text)
    assert out.errors == []
    assert out.files == [(_ES_PATH, _ES_BEFORE.replace(_ES_OLD, _ES_NEW))]


def test_a_well_formed_block_after_a_broken_one_is_not_taken_as_its_half():
    text = (f"### {_ES_PATH}\n<<<<<<< SEARCH\n{_ES_OLD}\n>>>>>>> REPLACE\n"
            f"<<<<<<< SEARCH\n{_ES_OLD}\n=======\n{_ES_NEW}\n>>>>>>> REPLACE\n")
    parsed = parse_edit_blocks(text)
    assert len(parsed.malformed) == 1
    assert parsed.files[0].blocks == [EditBlock(search=_ES_OLD, replace=_ES_NEW)]
    assert parsed.repaired == []


def test_a_lone_dividerless_block_stays_malformed():
    text = f"### {_ES_PATH}\n<<<<<<< SEARCH\n{_ES_OLD}\n>>>>>>> REPLACE\n"
    parsed = parse_edit_blocks(text)
    assert len(parsed.malformed) == 1
    assert parsed.files == []
    assert parsed.repaired == []


def test_a_repaired_pair_with_no_header_still_names_no_file():
    text = (f"<<<<<<< SEARCH\n{_ES_OLD}\n>>>>>>> REPLACE\n"
            f"<<<<<<< SEARCH\n{_ES_NEW}\n>>>>>>> REPLACE\n")
    parsed = parse_edit_blocks(text)
    assert parsed.files == []
    assert parsed.malformed_paths == [None]
