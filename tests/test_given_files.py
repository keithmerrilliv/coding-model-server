"""A file the spec gives finished is written from the spec, whoever wrote it
(DEV-1232)."""
from unittest import mock

import pytest

from coding_model_autonomous import _http, context
from coding_model_autonomous.models import EventKind, SpecStatus
from coding_model_autonomous.parsers import ImplementerResult
from coding_model_server.daemon import code_generation, core

TEST_TS = "it('adds', () => {\n  expect(add(1, 2)).toBe(3);\n});\n"
SPEC = f"""# Add

Two files. `src/add.test.ts` is finished.

`src/add.test.ts`:

```ts
{TEST_TS}```

## Change surface

| Path | Action |
|---|---|
| `src/add.ts` | new |
| `src/add.test.ts` | new, given below |
"""
ADD_TS = "export const add = (a: number, b: number) => a + b;\n"


# A model's answers, assembled, so that this file holds no marker itself.
OPEN, EDIT = "<" * 3, "<" * 7


def emitted(path, text):
    return f"{OPEN}FILE: {path}>>>\n{text}{OPEN}END_FILE>>>\n"


def edited(path, old, new):
    return f"### {path}\n{EDIT} SEARCH\n{old}\n{'=' * 7}\n{new}\n{'>' * 7} REPLACE\n\n"


# ── which files are given ───────────────────────────────────────────────────


def test_a_marked_row_and_a_labelled_block_give_a_file():
    assert context.given_files(SPEC) == {"src/add.test.ts": TEST_TS}


def test_one_sign_without_the_other_gives_nothing():
    assert context.given_files(SPEC.replace("new, given below", "new")) == {}
    assert context.given_files(SPEC.replace("`src/add.test.ts`:\n", "The tests:\n")) == {}
    assert context.given_files("") == {}


def test_the_words_older_specs_used_give_nothing():
    for words in ("new (transcribe as given)", "modified (whole file given)", "new test file, verbatim from File 2"):
        assert context.given_files(SPEC.replace("new, given below", words)) == {}


def test_a_modified_file_can_be_given_too():
    assert context.given_files(SPEC.replace("new, given below", "modified, given below")) == {"src/add.test.ts": TEST_TS}


def test_a_block_may_hold_shorter_fences_and_rows_of_its_own():
    text = "Use it:\n\n```ts\nadd(1, 2)\n```\n\n| `src/other.ts` | new, given below |\n\n`src/other.ts`:\n"
    spec = ("| Path | Action |\n|---|---|\n| `docs/add.md` | new, given below |\n\n"
            f"`docs/add.md`:\n\n````markdown\n{text}````\n")
    assert context.given_files(spec) == {"docs/add.md": text}


def test_a_label_without_a_block_or_with_two_gives_nothing():
    assert context.given_files(SPEC.replace("```ts", "text").replace("```", "text")) == {}
    assert context.given_files(SPEC + f"\n`src/add.test.ts`:\n\n```ts\n{TEST_TS}```\n") == {}
    assert context.given_files("| `a.ts` | new, given below |\n\n`a.ts`:\n\n```ts\nnever closed\n") == {}


def test_an_empty_file_can_be_given():
    spec = "| `src/py.typed` | new, given below |\n\n`src/py.typed`:\n\n```\n```\n"
    assert context.given_files(spec) == {"src/py.typed": ""}


# ── writing them ────────────────────────────────────────────────────────────


@pytest.fixture
def env(db):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    db.update_spec_status(spec.id, SpecStatus.EXECUTING, normalized_yaml="test_strategy:\n  framework: vitest\n")
    spec_dir = db.spec_dir(spec.id)
    (spec_dir / "spec.md").write_text(SPEC)
    task = db.create_task(spec_id=spec.id, agent="implementer", role="implementer", title="build")
    return db.get_spec(spec.id), db.get_task(task.id), spec_dir


def given_events(db, spec):
    return [e.payload for e in db.list_events_by_kind(spec_id=spec.id, kind=EventKind.AGENT_RAN)
            if e.payload.get("mode") == "given_files"]


def write(db, env, files, role="implementer"):
    spec, task, spec_dir = env
    landed, _ = core._write_role_files(db, spec, task, spec_dir, files, role=role)
    return dict(landed)


def test_the_specs_text_lands_and_not_the_models_copy(db, env):
    short = TEST_TS.replace("  expect(add(1, 2)).toBe(3);\n", "")
    landed = write(db, env, [("src/add.ts", ADD_TS), ("src/add.test.ts", short)])
    assert landed == {"src/add.ts": ADD_TS, "src/add.test.ts": TEST_TS}
    assert (env[2] / "src/add.test.ts").read_text() == TEST_TS
    assert [(e["replaced"], e["added"]) for e in given_events(db, env[0])] == [(["src/add.test.ts"], [])]


def test_a_given_file_nobody_wrote_is_written(db, env):
    landed = write(db, env, [("src/add.ts", ADD_TS)])
    assert landed["src/add.test.ts"] == TEST_TS
    assert [(e["replaced"], e["added"]) for e in given_events(db, env[0])] == [([], ["src/add.test.ts"])]


def test_a_true_copy_is_no_event(db, env):
    write(db, env, [("src/add.ts", ADD_TS), ("src/add.test.ts", TEST_TS)])
    assert given_events(db, env[0]) == []


def test_a_later_write_of_another_file_does_not_write_it_again(db, env):
    write(db, env, [("src/add.ts", ADD_TS)])
    assert write(db, env, [("src/add.ts", ADD_TS + "\n")]) == {"src/add.ts": ADD_TS + "\n"}


def test_it_holds_for_the_synthesizer(db, env):
    assert write(db, env, [("src/add.test.ts", "// mine\n")], role="synthesizer") == {"src/add.test.ts": TEST_TS}


def test_the_reviewer_writes_beside_it_and_not_over_it(db, env):
    write(db, env, [("src/add.ts", ADD_TS)])
    landed = write(db, env, [("src/add.test.ts", "// mine\n"), ("src/add.more.test.ts", "// more\n")], role="reviewer")
    assert landed == {"src/add.more.test.ts": "// more\n"}
    assert (env[2] / "src/add.test.ts").read_text() == TEST_TS


def test_a_spec_that_gives_nothing_is_written_as_before(db, env):
    (env[2] / "spec.md").write_text(SPEC.replace("new, given below", "new"))
    assert write(db, env, [("src/add.test.ts", "// mine\n")]) == {"src/add.test.ts": "// mine\n"}
    (env[2] / "spec.md").unlink()
    assert write(db, env, [("src/add.ts", ADD_TS)]) == {"src/add.ts": ADD_TS}


# ── asking for the others only ──────────────────────────────────────────────


def generate(db, env, answers, design="## Files\nsrc/add.ts", existing=()):
    spec, task, spec_dir = env
    view = mock.Mock(existing_files=list(existing), new_files=["src/add.ts", "src/add.test.ts"],
                     reference_files=[], existing_by_path=dict(existing))
    with mock.patch.object(code_generation.planning, "_spec_context",
                           return_value=mock.Mock(select=mock.Mock(return_value=view))), \
            mock.patch.object(code_generation.reviewer_stage, "_unresolved_for", return_value=[]), \
            mock.patch.object(_http, "call_agent", side_effect=answers) as call:
        result = code_generation._generate_implementation(
            db, spec, task, spec_dir, SPEC, design, "implementer", [], None)
    return result, ["\n".join(m["content"] for m in c.args[1]) for c in call.call_args_list]


def test_the_model_is_told_not_to_write_it(db, env):
    result, prompts = generate(db, env, [emitted("src/add.ts", ADD_TS)])
    assert isinstance(result, ImplementerResult)
    section = prompts[0].split("## Files written for you")[1]
    assert "- `src/add.test.ts`\n" in section
    assert "- `src/add.ts`\n" not in section


def test_a_spec_that_gives_nothing_has_no_such_section(db, env):
    with mock.patch.object(context, "given_files", return_value={}):
        _, prompts = generate(db, env, [emitted("src/add.ts", ADD_TS)])
    assert "## Files written for you" not in prompts[0]


def test_an_edit_aimed_at_it_fails_nothing(db, env):
    answer = edited("src/add.ts", "a - b", "a + b") + edited("src/add.test.ts", "not there", "x")
    result, prompts = generate(db, env, [answer], existing=[
        ("src/add.ts", ADD_TS.replace("a + b", "a - b")), ("src/add.test.ts", "// the old tests\n")])
    assert result.apply_errors == [] and result.apply_failures == []
    assert dict(result.files)["src/add.ts"] == ADD_TS
    # It is not offered for editing either.
    assert "// the old tests" not in prompts[0]


def test_an_edit_that_fails_elsewhere_still_fails():
    answer = edited("src/add.ts", "not there", "x")
    result = code_generation._resolve_edit_mode_response(
        answer, [("src/add.ts", ADD_TS)], given={"src/add.test.ts": TEST_TS})
    assert len(result.apply_errors) == len(result.apply_failures) == 1


def test_file_by_file_it_costs_no_call(db, env):
    manifest = f"{OPEN}MANIFEST>>>\nsrc/add.ts | adds | add\nsrc/add.test.ts | tests |\n{OPEN}END_MANIFEST>>>"
    spec, task, spec_dir = env
    with mock.patch.object(_http, "call_agent", side_effect=[manifest, emitted("src/add.ts", ADD_TS)]) as call:
        result = code_generation._generate_via_manifest(
            db, spec, task, spec_dir, SPEC, "DESIGN", "implementer", [], None)
    assert call.call_count == 2
    assert dict(result.files)["src/add.test.ts"] == TEST_TS
