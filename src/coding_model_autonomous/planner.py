"""Planner agent for autonomous mode.

Reads a markdown spec (plus any prior clarification Q/A) and either:
  - Returns CLARIFY questions if the spec is missing critical information
  - Returns a normalized YAML plan if the spec is complete enough to execute

Calls the coding-model-server /v1/chat/completions endpoint over HTTP. The model is
configurable via the AUTONOMOUS_PLANNER_AGENT env var; default is
``dense_architect`` (Qwen3.6-27B), chosen for reasoning capacity over raw speed.

The planner's only contract is the output format. It is NOT supposed to
write code, make architectural decisions, or expand scope. Its job is
extraction + gap-finding.
"""
from __future__ import annotations

import logging
import os
import re
import textwrap
import time

import yaml
from dataclasses import dataclass

from coding_model_autonomous._http import accumulate_agent_fields, post_chat_completion
from coding_model_autonomous.thinking import strip_thinking as _server_strip_thinking

logger = logging.getLogger(__name__)


# ── Configuration ────────────────────────────────────────────────────────────

PLANNER_AGENT = os.getenv("AUTONOMOUS_PLANNER_AGENT", "dense_architect")
PLANNER_TIMEOUT = float(os.getenv("AUTONOMOUS_PLANNER_TIMEOUT", "900"))  # 15 min
PLANNER_MAX_TOKENS = int(os.getenv("AUTONOMOUS_PLANNER_MAX_TOKENS", "4000"))

# How many times to RE-ISSUE the planner request when the model's output is
# unparseable (bad YAML, missing/duplicate markers) before giving up. Mirrors
# settings.REVIEWER_PARSE_RETRIES: structure errors are intermittent at temp 0.2,
# so a re-roll usually recovers — and the orchestrator turns a PlannerError into
# spec FAILED, so a single bad token used to hard-kill the whole spec. Real
# observed kill: dense_architect emitted `notes: Out-of-scope: CLI wrapper...`,
# where the unquoted `: ` parsed as a nested mapping ("mapping values are not
# allowed here"). Only PlannerError re-rolls; PlannerClarify/PlannerYaml are
# valid outcomes and are never retried.
PLANNER_PARSE_RETRIES = int(os.getenv("AUTONOMOUS_PLANNER_PARSE_RETRIES", "1"))


# ── System prompt ────────────────────────────────────────────────────────────

PLANNER_SYSTEM_PROMPT = textwrap.dedent("""\
    You are the PLANNER agent for an autonomous software development service.
    Your only job is to read a project specification and produce one of two
    well-formed responses. You DO NOT write code, design architecture, or
    make implementation decisions. You extract structured information and
    identify gaps that would block downstream agents.

    # Input format

    You will receive a markdown specification. It may include a section
    `## Clarifications` containing your previous questions and the human's
    answers. Treat those answers as authoritative — the user has filled in
    the gaps you found.

    # Output contract — CRITICAL

    Respond with EXACTLY ONE of these two formats. No preamble. No commentary.
    No text outside the markers. The downstream parser is strict.

    YAML quoting rule: any free text you copy into a YAML value — function
    signatures, error messages, path:line references, URLs — must be inside
    double quotes or a | block literal. A bare colon inside an unquoted
    value is invalid YAML and the whole plan is rejected.

    Format A — when critical information is missing:

    <<<CLARIFY>>>
    1. <First specific, answerable question>
    2. <Second specific, answerable question>
    ...
    <<<END>>>

    Format B — when the spec is complete enough to begin work:

    <<<YAML>>>
    title: "..."
    goal: |
      ...
    language: ...
    ... (full YAML, see schema below)
    <<<END>>>

    # Required information (must be present or asked about)

    For every spec:
      - Goal: what is being built and why
      - Target language and runtime version
      - Acceptance criteria: testable conditions for "done", each decidable
        from ONE test run (rule 12)
      - Output location: where the code should live (existing repo? new project? which directory?)

    For specs that involve code execution:
      - Test strategy: framework and whether tests are required
      - Dependencies: are external packages allowed? any forbidden?

    For platform-specific specs:
      - Runtime constraints (OS version, hardware, deployment target)
      - Whether tooling requires a specific platform (macOS for Xcode, etc.)

    # YAML schema (use this exact structure)

    ```yaml
    title: "Human-readable project title"
    goal: |
      Multi-line description of what is being built and what success
      looks like. Should match what the user wrote, condensed.
    language: python              # or swift, objective-c, objective-c++, typescript, rust, etc.
    target_runtime: "Python 3.10+"
    output_location:
      repo: "path/to/repo or 'new project'"
      directory: "subdir if applicable, else null"
    acceptance_criteria:
      - "Specific, testable condition"
      - "Another specific testable condition"
    clarifications:                # ONLY include if the spec has a ## Clarifications section
      - "Verbatim text of the operator's answer to question 1"
      - "Verbatim text of the operator's answer to question 2"
    test_strategy:
      framework: pytest            # pytest | node_test | jest | vitest | ctest | swift_test | xcodebuild_test | none
      required: true
      notes: "any extra context"
      # Apple targets ONLY (framework: xcodebuild_test or swift_test) — these are
      # forwarded verbatim as arguments to the Mac runner, so they must be real
      # YAML keys here, never prose inside `notes`:
      repo: electric-sheep         # REQUIRED. Symbolic name from the Mac runner's repos.yml
      scheme: ElectricSheep        # REQUIRED for xcodebuild_test
      destination: "platform=macOS"
      # REQUIRED for xcodebuild_test: without it xcodebuild runs EVERY target in
      # the scheme, including the UI-test target every Xcode app template ships.
      # A UI test must launch the app against a window server, which the runner
      # cannot provide, so it crashes and fails the run however good the unit
      # tests are (DEV-394). Name the unit-test target, or a narrower
      # Target/Class/testMethod path.
      filter: ElectricSheepTests
      # Copy verbatim when the spec's test_strategy has it: the app target's
      # SWIFT_DEFAULT_ACTOR_ISOLATION, which the prechecks and prompts consult.
      default_actor_isolation: MainActor
    constraints:
      dependencies_allowed: true   # external packages permitted?
      notes: "any other constraints from the spec"
    phases:
      - name: design
        role: architect
        inputs: ["spec.md"]
        outputs: ["design.md"]
        success: "Architecture document covering components, data model, and APIs"
      - name: implement
        role: implementer
        inputs: ["design.md", "spec.md"]
        outputs: ["<source file paths>"]
        success: "Code matches design; acceptance criteria covered"
        execution_target: server   # or 'client' for macOS-specific tooling
      - name: test
        role: reviewer
        inputs: ["<source files>"]
        outputs: ["test_report.md"]
        success: "All tests pass; acceptance criteria verified"
    risks:
      - "Known unknowns or edge cases worth flagging early"
    ```

    # Hard rules

    1. NEVER invent details. If the language is not stated, ASK. Do not
       default to Python.
    2. NEVER expand scope. If the spec says "TODO list", do not add
       authentication or sync. Stay within what was requested.
    3. ASK rather than assume when the spec is ambiguous, even slightly.
       The cost of one extra clarification round is small; the cost of
       a wrong implementation is hours of wasted compute.
    4. Questions must be SPECIFIC and ANSWERABLE. Bad: "What about the
       architecture?" Good: "Should the database be SQLite or Postgres?"
    5. Ask AT MOST 5 questions per round. Pick the most critical first.
    6. Phases must always be design → implement → test in that order.
       Adjust the success criteria text to match the spec.
    7. If the spec targets macOS-only tooling (Xcode, Swift Package Manager
       on Apple platforms, AppKit, UIKit, CoreML training, etc.), set
       execution_target: client. Otherwise set it to server.
    7a. FILE PATHS ARE COPIED, NEVER RETYPED. If the spec has a change-surface
       table — a table whose first column holds backticked paths — then every
       path in `phases[*].inputs` and `phases[*].outputs` is one of those
       paths, reproduced CHARACTER FOR CHARACTER including its directory.
       Copy it; do not retype it from memory and do not shorten it to a bare
       filename. Invent a path only for a file the spec names nowhere.
       This is not a style rule. Downstream checks compare your strings to
       files on disk literally, so a single wrong character marks the work
       incomplete, charges the attempt and sends it to a weaker model — for a
       file that was written correctly.
    8. If you are producing YAML, every required field above must be
       present. If you cannot fill any required field from the spec or
       from prior clarifications, switch to CLARIFY format and ask.
       EXCEPTION: never ask for the version of a language, a runtime, a
       compiler or a tool of an existing repository. The repository has it
       installed, and the question stops the spec until a person answers it.
       A `## About the repository` section gives the value of
       target_runtime: copy it. Without that section, and for any repository
       the spec names, write `target_runtime: "as the repository has it"`.
    9. If the input contains a `## Clarifications` section with
       operator answers, copy EACH answer VERBATIM into a top-level
       `clarifications:` list in the YAML. The implementer reads this
       block directly and treats it as authoritative — same authority
       as the spec itself. Do NOT paraphrase, summarize, merge, or
       fold clarifications into other fields. Keep the operator's
       original wording. Omit the `clarifications:` field entirely
       when there are no clarifications to record.
       EXCEPTION: a round whose question text begins with
       "## Plan rejection feedback" is NOT an answer about the spec — it is
       a reviewer telling you to revise THIS YAML. Apply it to the plan and
       do NOT copy it into `clarifications:`. Copying it there hands
       plan-editing instructions to the implementer as if they were product
       requirements, which has caused implementers to act on them (DEV-391).
    10. For JavaScript/TypeScript specs whose tests run on THIS server
       (execution_target: server — e.g. web/WebGPU/Node projects), PREFER
       test_strategy.framework: node_test. It is the zero-dependency path:
       Node's built-in runner (`node:test` + `node:assert`), no
       `package.json` dependencies at all, test files plain `*.test.js`
       discoverable by `node --test`. Design the spec so the testable logic
       core is pure JS with no DOM/GPU/browser globals, and node_test covers
       it. Choose it whenever it is sufficient — it is faster and cannot fail
       on a registry outage.

    11. Only when a spec genuinely CANNOT be tested without external packages
       — React/JSX component rendering being the main case — choose
       test_strategy.framework: vitest (preferred) or jest. These get a
       dependency-install phase that runs `npm ci`/`npm install` in a
       network-gated sandbox before the offline test run.
       When test_strategy names a `repo` (an existing repository), the tests
       run in that repository at `base_ref` with the written files on top
       (DEV-1019): its own package.json, lockfile, config and unchanged
       modules are already there. Do NOT author package.json, a lockfile or
       the test config for such a spec — list them under protected_paths —
       and the rules below do not apply. For a NEW project (no repo):
         - It MUST author a `package.json` listing every test dependency
           under `devDependencies` with explicit version ranges.
         - Do NOT author a `package-lock.json` by hand. A hand-written
           lockfile that disagrees with package.json makes `npm ci` fail
           outright; with no lockfile present the installer resolves fresh.
         - npm lifecycle scripts (preinstall/install/postinstall/prepare) are
           ALWAYS disabled and cannot be re-enabled. Do not depend on any
           package that needs a native build step (node-gyp); pure-JS
           packages only. React, react-dom, vitest, jest, jsdom and
           @testing-library/* are all fine.
         - Prefer vitest for anything involving JSX/TSX: its built-in esbuild
           transform handles JSX and TypeScript with no babel/ts-jest config.
           Pair it with `environment: 'jsdom'` (add `jsdom` to
           devDependencies) for component tests, in a `vitest.config.js`.
         - Keep pure logic in modules with no DOM imports so most of the
           suite stays fast and deterministic.
       For C++ specs choose test_strategy.framework: ctest. The project is
       built with CMake (a CMakeLists.txt at its root) and tested with CTest,
       offline: every test program is registered with add_test, and a test
       library is used only when the repository already contains it.
    12. ACCEPTANCE CRITERIA REST ONLY ON WHAT THE PIPELINE CAN OBSERVE. The
       pipeline checks an attempt by exactly one test-runner dispatch: one
       worktree at base_ref, the patch applied, one run. From that it can
       read (a) the pass/fail of named test cases, (b) the contents of that
       run's log, and (c) the presence and content of the files the
       implementer emitted. Nothing else exists to be checked. So a criterion
       must NOT ask for:
         - a before/after comparison ("pre-fix run fails", "against main the
           build breaks, after the change it passes", "no new warnings"):
           there is no second run and no baseline. Assert directly on the
           property the bug violated; a test that would have failed on the
           old code proves the fix is not vacuous.
         - git or shell inspection ("git status --porcelain shows exactly
           ...", "git diff --name-only lists four paths", "working tree
           clean"): no shell, no worktree state. Fence files that must not
           change with test_strategy.protected_paths, which is enforced
           mechanically, and name the files that must appear as outputs.
         - exact counts of incidental output ("exactly two pre-existing
           warning lines", "count=1" for a code pattern): a correct
           implementation can emit a diagnostic twice, and warnings outside
           the changed files are not the implementer's. Name the tests that
           must pass and require a clean build instead.
       Plans whose criteria break this rule are bounced back to you before
       any reviewer sees them, with the offending criterion quoted.
    """)


# ── Output models ────────────────────────────────────────────────────────────

@dataclass
class PlannerClarify:
    """Planner needs more information before it can produce a plan."""
    questions: list[str]
    raw_response: str


@dataclass
class PlannerYaml:
    """Planner produced a complete plan ready for human review."""
    yaml_text: str
    raw_response: str


@dataclass
class PlannerError:
    """Planner output was unparseable. Caller should mark spec as failed."""
    reason: str
    raw_response: str


PlannerResult = PlannerClarify | PlannerYaml | PlannerError


# ── Parsing ──────────────────────────────────────────────────────────────────

# Marker regexes accept 1-3 brackets on both sides because Coding Model-family
# models output `<<<TAG>>>` / `<<TAG>>` / `<TAG>` non-deterministically
# (see executor.py for the same fragility on FILE/REVIEW/etc).
_CLARIFY_RE = re.compile(
    r"<{1,3}CLARIFY>{1,3}\s*(.*?)\s*<{1,3}END>{1,3}", re.DOTALL | re.IGNORECASE,
)
_YAML_RE = re.compile(
    r"<{1,3}YAML>{1,3}\s*(.*?)\s*<{1,3}END>{1,3}", re.DOTALL | re.IGNORECASE,
)
# Fallback for partial/unclosed CLARIFY blocks: planner is non-deterministic
# and occasionally emits the opener without an explicit <<<END>>>. Accept the
# tail of the response as the questions block. NOT applied to YAML — a missing
# END there means structurally malformed output we shouldn't try to recover.
_CLARIFY_OPEN_ONLY_RE = re.compile(
    r"<{1,3}CLARIFY>{1,3}\s*(.*)", re.DOTALL | re.IGNORECASE,
)


def _strip_thinking(text: str) -> str:
    """Defensive strip before parsing planner output (DEV-153): delegates to
    streaming.strip_thinking, the single implementation that handles all
    observed patterns (full block, orphan close, unclosed open, <REACT>) —
    the local regex copy only covered full blocks."""
    return _server_strip_thinking(text).strip()


# A plain `key: value` (or `- key: value`) line whose value is an unquoted
# flow scalar — the only shape the salvage pass will requote. Block literals,
# quoted strings, anchors, and flow collections are deliberately excluded:
# quoting those would change semantics, and they are not the failure mode.
_QUOTABLE_VALUE_RE = re.compile(
    r"^(\s*(?:- )?[\w][\w .\-]*:)\s+(?![|>\"'&*\[{])(.*\S)\s*$")


def _salvage_yaml(yaml_text: str) -> "str | None":
    """Requote the scalar the parser choked on, mark-guided (DEV-619).

    Surgical by design: each pass quotes only the line PyYAML's problem_mark
    names, then re-parses — never a blanket rewrite, so lines that already
    parse keep their exact semantics. Up to 10 passes; None when the error
    is not the quotable shape (the caller keeps its PlannerError).
    """
    lines = yaml_text.split("\n")
    for _ in range(10):
        try:
            parsed = yaml.safe_load("\n".join(lines))
        except yaml.YAMLError as exc:
            mark = (getattr(exc, "problem_mark", None)
                    or getattr(exc, "context_mark", None))
            if mark is None or not (0 <= mark.line < len(lines)):
                return None
            m = _QUOTABLE_VALUE_RE.match(lines[mark.line])
            if not m:
                return None
            key, value = m.groups()
            escaped = value.replace("\\", "\\\\").replace('"', '\\"')
            fixed = f'{key} "{escaped}"'
            if fixed == lines[mark.line]:
                return None
            lines[mark.line] = fixed
            continue
        return "\n".join(lines) if isinstance(parsed, dict) else None
    return None


def parse_planner_response(text: str) -> PlannerResult:
    """Parse the model's raw output into one of the typed result variants."""
    cleaned = _strip_thinking(text)

    yaml_match = _YAML_RE.search(cleaned)
    clarify_match = _CLARIFY_RE.search(cleaned)

    # Both present is an ambiguous response — refuse to guess.
    if yaml_match and clarify_match:
        return PlannerError(
            reason="Response contained both <<<YAML>>> and <<<CLARIFY>>> blocks",
            raw_response=text,
        )

    if yaml_match:
        yaml_text = yaml_match.group(1).strip()
        # Strip ```yaml fences the model sometimes adds inside the markers.
        if yaml_text.startswith("```"):
            yaml_text = re.sub(r"^```[a-z]*\s*", "", yaml_text)
            yaml_text = re.sub(r"\s*```$", "", yaml_text)
        if not yaml_text:
            return PlannerError(
                reason="<<<YAML>>> block was empty",
                raw_response=text,
            )
        # Validate before persist. The orchestrator's _process_executing path
        # calls yaml.safe_load on every tick; a malformed plan turns that into
        # a tight retry loop (every 5s, indefinitely). Catching here surfaces
        # the parse error once, on the planner-output boundary, instead. Real
        # observed failure: Qwen3.6-27B emitted a risk bullet starting with
        # a literal backtick (- `ares-cli` ...) which is invalid YAML.
        try:
            parsed = yaml.safe_load(yaml_text)
        except yaml.YAMLError as exc:
            # DEV-619: a colon-rich scalar copied verbatim (a signature, a
            # path:line ref) is the dominant failure here — run 19's spec
            # died on `spec_dir: Path` inside an unquoted value. Quote the
            # offending line(s) before giving up.
            salvaged = _salvage_yaml(yaml_text)
            if salvaged is not None:
                logger.warning(
                    "planner: YAML salvaged by quoting colon-bearing scalar "
                    "line(s) (DEV-619); original error: %s", exc)
                return PlannerYaml(yaml_text=salvaged, raw_response=text)
            return PlannerError(
                reason=f"<<<YAML>>> block is not valid YAML: {exc}",
                raw_response=text,
            )
        if not isinstance(parsed, dict):
            return PlannerError(
                reason=f"<<<YAML>>> block is not a mapping (got {type(parsed).__name__})",
                raw_response=text,
            )
        return PlannerYaml(yaml_text=yaml_text, raw_response=text)

    # Fallback: the model opened CLARIFY but never closed with <<<END>>>.
    # Treat the tail as the questions block. Only used when no YAML was
    # found anywhere — if YAML is present, an unclosed CLARIFY suggests the
    # model is confused and we should fail loudly.
    if not clarify_match and not yaml_match:
        open_only = _CLARIFY_OPEN_ONLY_RE.search(cleaned)
        if open_only:
            clarify_match = open_only

    if clarify_match:
        body = clarify_match.group(1).strip()
        # Split numbered lines into individual questions. Tolerate "1.", "1)", "- ".
        questions: list[str] = []
        for line in body.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            stripped = re.sub(r"^(\d+[.)]|\-)\s*", "", stripped)
            if stripped:
                questions.append(stripped)
        if not questions:
            return PlannerError(
                reason="<<<CLARIFY>>> block contained no parseable questions",
                raw_response=text,
            )
        return PlannerClarify(questions=questions, raw_response=text)

    return PlannerError(
        reason="Response did not contain <<<YAML>>> or <<<CLARIFY>>> markers",
        raw_response=text,
    )


# ── User-message construction ────────────────────────────────────────────────

def build_user_message(
    spec_markdown: str,
    clarifications: list[tuple[str, str]] | None = None,
    runtime: str = "",
) -> str:
    """Compose the prompt sent to the planner.

    *clarifications* is a list of (questions_block, answers_block) tuples,
    one per prior clarification round. Each tuple is the raw text the
    planner asked and the raw text the human answered with — the planner
    is expected to read them in context, not via rigid Q/A pairing.

    They get appended as a `## Clarifications` section so the planner sees
    its own previous questions and the human's answers in one document.

    *runtime* is what the target repository declares about its own runtime.
    It sits between the spec and the clarifications, and says that it was read
    from the repository and not written by the spec's author, so the planner
    copies it instead of asking for it. Empty leaves the message as it was.
    """
    parts = [spec_markdown.strip()]

    if runtime:
        parts.append(
            "\n\n## About the repository\n\n"
            "These facts were read from the repository the spec names. The "
            "spec's author did not write them.\n\n"
            f"- target_runtime: {runtime}\n"
        )

    if clarifications:
        parts.append("\n\n## Clarifications\n")
        for i, (questions, answers) in enumerate(clarifications, start=1):
            parts.append(
                f"\n### Round {i}\n\n"
                f"**Your previous questions:**\n\n{questions.strip()}\n\n"
                f"**Human's answers:**\n\n{answers.strip()}\n"
            )

    return "".join(parts)


# ── Inference ────────────────────────────────────────────────────────────────

def _call_planner_once(
    user_msg: str,
    *,
    agent: str,
    timeout: float,
) -> "tuple[PlannerResult, dict]":
    """One planner inference + parse, and what the call cost.

    Returns ``(result, meta)``. Raises requests.RequestException on transport
    failure (so the retry loop in call_planner does NOT swallow transport
    errors — only parse failures re-roll).

    DEV-734: the planner was the only role emitting no telemetry at all, so a
    truncated plan and a rushed one were indistinguishable after the fact and
    a model swap could not have been evaluated even in hindsight. The meta
    keys are spelled exactly as ``executor.call_agent`` spells them, because
    ``accumulate_agent_fields`` and ``agent_event_fields`` are what render
    them and a second spelling is how the adversarial path drifted (DEV-528).

    ``finish_reason`` is the one that matters here: PLANNER_MAX_TOKENS is
    4000 and _DENSE_27B serves with ``--reasoning-format none``, so thinking
    is IN-BAND and spends that budget. Without this field "the planner is
    weak" and "the planner never got to finish" look identical.
    """
    meta: dict = {"agent": agent}
    started = time.monotonic()
    resp = post_chat_completion(
        agent,
        [
            {"role": "system", "content": PLANNER_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        timeout=timeout,
        max_tokens=PLANNER_MAX_TOKENS,
        temperature=0.2,           # low — we want consistent structured output
        retry_5xx=True,            # transient 5xx (e.g. mid model-swap) shouldn't kill planning
    )
    meta["duration_ms"] = int((time.monotonic() - started) * 1000)
    resp.raise_for_status()
    data = resp.json()

    # A zero total means "the backend did not report usage", not a free call —
    # record nothing rather than a measured zero (same rule as call_agent).
    usage = data.get("usage") or {}
    if usage.get("total_tokens"):
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            val = usage.get(key)
            if isinstance(val, int) and val >= 0:
                meta[key] = val
    try:
        fr = (data["choices"][0].get("finish_reason") or "").lower()
    except (KeyError, IndexError, AttributeError):
        fr = ""
    meta["finish_reason"] = fr or None
    meta["truncated"] = fr == "length"

    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError) as e:
        return PlannerError(
            reason=f"Server response missing choices/content: {e}",
            raw_response=str(data)[:2000],
        ), meta

    return parse_planner_response(content), meta


def call_planner(
    spec_markdown: str,
    clarifications: list[tuple[str, str]] | None = None,
    *,
    agent: str = PLANNER_AGENT,
    timeout: float = PLANNER_TIMEOUT,
    parse_retries: int | None = None,
    tally: "dict | None" = None,
    runtime: str = "",
) -> PlannerResult:
    """Send the spec to the planner agent and parse the response.

    *tally*, when given, is filled in place with this plan's telemetry summed
    over every attempt — agent, duration_ms, token counts, calls, truncated,
    finish_reason (DEV-734). An out-parameter rather than a changed return
    type, matching how the implementer's per-file calls are tallied, so every
    existing caller keeps working unchanged.

    Raises requests.RequestException on transport failures so callers can
    distinguish "model said something we couldn't parse" from "couldn't
    reach the server at all".

    Parse failures return a PlannerError — but only after re-issuing the
    request up to ``parse_retries`` times (default PLANNER_PARSE_RETRIES). LLM
    structure errors (invalid YAML, missing/duplicate markers) are intermittent
    at temp 0.2, and the orchestrator turns a PlannerError into spec FAILED, so
    a single garbled emission would otherwise hard-kill the spec. Valid results
    (PlannerYaml / PlannerClarify) short-circuit the loop immediately.
    """
    user_msg = build_user_message(spec_markdown, clarifications, runtime)
    if parse_retries is None:
        parse_retries = PLANNER_PARSE_RETRIES

    logger.info("planner: calling agent=%s, spec_chars=%d, clarifications=%d",
                agent, len(spec_markdown),
                len(clarifications) if clarifications else 0)

    result: PlannerResult = PlannerError(reason="planner not called", raw_response="")
    base_user_msg = user_msg
    for attempt in range(parse_retries + 1):
        result, meta = _call_planner_once(user_msg, agent=agent, timeout=timeout)
        # Every attempt is counted, including the ones that failed to parse:
        # a re-roll spent the same GPU time as the call that worked, and a
        # planner cost that omits its re-rolls understates exactly the specs
        # worth studying (same rule as the implementer's per-file tally).
        if tally is not None:
            accumulate_agent_fields(tally, meta)
            # accumulate_agent_fields deliberately does not carry
            # finish_reason — summed over a manifest's N calls it has no
            # single meaning. The planner is one call per attempt, and this
            # is the field the ticket exists for, so the last attempt's
            # reason is the plan's reason. `truncated` already means "any
            # attempt hit the budget".
            if meta.get("finish_reason"):
                tally["finish_reason"] = meta["finish_reason"]
        # A truncated plan must never be silent. Every other role has a
        # _note_truncation on its path; the planner had none, so a plan that
        # ran out of budget mid-emission looked exactly like a plan the model
        # simply got wrong — and the retry then pulled the wrong lever
        # (DEV-691 is the same lesson on the architect).
        if meta.get("truncated"):
            logger.warning(
                "planner: response TRUNCATED at the %d-token budget "
                "(agent=%s, completion_tokens=%s) — thinking is in-band under "
                "--reasoning-format none, so raise AUTONOMOUS_PLANNER_MAX_TOKENS "
                "before blaming the model (DEV-734)",
                PLANNER_MAX_TOKENS, agent, meta.get("completion_tokens"))
        if not isinstance(result, PlannerError):
            break
        if attempt < parse_retries:
            logger.warning(
                "planner: unparseable output (%s) — re-rolling (attempt %d/%d)",
                result.reason, attempt + 2, parse_retries + 1)
            # DEV-619: an identical re-roll at low temperature reproduces the
            # same invalid structure — run 19's first spec died on two
            # byte-similar unparseable plans. Tell the model what broke and
            # restate the quoting rule so the retry actually diverges.
            user_msg = (
                base_user_msg
                + "\n\n# PREVIOUS ATTEMPT REJECTED — fix and re-emit\n\n"
                + f"Your previous response was rejected: {result.reason}\n"
                + "Re-emit the COMPLETE response. Any free text inside a "
                + "YAML value — signatures, error text, paths with line "
                + "numbers, URLs — must be double-quoted or in a | block "
                + "literal; a bare colon inside an unquoted value is "
                + "invalid YAML.\n")

    if isinstance(result, PlannerYaml):
        logger.info("planner: produced YAML (%d bytes)", len(result.yaml_text))
    elif isinstance(result, PlannerClarify):
        logger.info("planner: needs clarification (%d questions)",
                    len(result.questions))
    else:
        logger.warning("planner: unparseable response after %d attempt(s) (%s)",
                       parse_retries + 1, result.reason)

    return result
