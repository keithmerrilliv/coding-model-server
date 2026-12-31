"""Failure classification and disposition — one judgement per failed attempt (DEV-629).

Phase 2 of the pipeline-kernel refactor. The daemon used to decide at each
of roughly thirty ``except`` sites, by exception type, whether a failed
attempt was retried against the budget, bounced, or ended the spec. Nothing
asked the only question that matters: **was the model's output ever
evaluated?** A dead transport, a 413, a runner outage, a sandbox that could
not import the target package, an empty completion and a length-cut
response were each filed as if the code had been judged — runs 19, 20 and
21 died that way, and DEV-623 charged a truncation as unappliable edits.

``classify_*`` turn an exception, a model response or a test run into a
:class:`Failure` with one of three outcomes:

* **no-verdict** — nothing was evaluated. Requeue (or rotate to a different
  agent when the fault was agent-shaped: a 413, a truncation, an empty
  completion) with ``retry_count`` untouched. Never terminal. A run of
  consecutive no-verdicts on one attempt parks the task behind a gate that
  names the infrastructure, so an outage cannot spin forever either.
* **verdict** — real output was judged and found wanting: a parse failure,
  edits that did not apply, a build failure, red tests, a rejected review.
  Charged against ``MAX_RETRIES`` with the rotation, then synthesis.
* **terminal** — the spec cannot proceed: synthesis failed after the budget,
  the architect cannot produce an acceptable design, the operator aborted.
  The only branch that fails a spec, and it closes every task row with it
  (DEV-532).

``dispose`` is the only place that requeues, rotates, charges a retry, opens
a synthetic gate or fails a spec. Every disposition is one
``FAILURE_CLASSIFIED`` event, which is the taxonomy DEV-529 asked for.
The daemon supplies what this module must not import — the synthesis escape
hatch — as :class:`Hooks`.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Iterable, Optional

import requests

from . import diagnostics as _diagnostics
from .context import PromptTooLarge, RunnerOutage
from .models import EventKind, GateType, SpecStatus, TaskStatus

logger = logging.getLogger("orchestrator.outcome")


class Outcome(str, Enum):
    NO_VERDICT = "no_verdict"
    VERDICT = "verdict"
    TERMINAL = "terminal"


class FailureClass(str, Enum):
    # no-verdict
    TRANSPORT = "transport"                    # ConnectionError / Timeout
    HTTP_REFUSAL = "http_refusal"              # the model server answered 4xx/5xx
    SERVER_MALFORMED = "server_malformed"      # a 200 with no choices / content
    EMPTY_COMPLETION = "empty_completion"      # nothing visible after think-stripping
    TRUNCATED = "truncated"                    # finish_reason=length
    RUNNER_OUTAGE = "runner_outage"            # fetch outage / mac-runner unreachable
    RUNNER_CONFIG = "runner_config"            # the runner refused the request itself (DEV-1115)
    PROMPT_TOO_LARGE = "prompt_too_large"      # no window holds the prompt (DEV-633)
    SANDBOX_PROVISIONING = "sandbox_provisioning"  # the repo's own package missing
    SHUTDOWN = "shutdown"                      # SIGTERM between calls
    UNKNOWN_EXCEPTION = "unknown_exception"    # a daemon bug, not a judgement
    # verdict
    PARSE_FAILURE = "parse_failure"            # output no parser could read
    # A readable response that left out a file the plan's implement phase
    # declares. Its own class because it is not a format fault and its remedies
    # differ from one: `sub_causes` on the event says, per path, whether the
    # file existed in an earlier attempt (`not_re_emitted`) or never has
    # (`never_emitted`).
    MISSING_OUTPUT = "missing_output"
    UNAPPLIABLE_EDITS = "unappliable_edits"
    BUILD_FAILURE = "build_failure"
    TESTS_FAILED = "tests_failed"
    REVIEW_REJECTED = "review_rejected"
    # terminal
    SYNTHESIS_FAILED = "synthesis_failed"
    DESIGN_EXHAUSTED = "design_exhausted"
    ABORTED = "aborted"


NO_VERDICT_CLASSES = frozenset({
    FailureClass.TRANSPORT, FailureClass.HTTP_REFUSAL,
    FailureClass.SERVER_MALFORMED, FailureClass.EMPTY_COMPLETION,
    FailureClass.TRUNCATED, FailureClass.RUNNER_OUTAGE,
    FailureClass.RUNNER_CONFIG, FailureClass.PROMPT_TOO_LARGE,
    FailureClass.SANDBOX_PROVISIONING, FailureClass.SHUTDOWN,
    FailureClass.UNKNOWN_EXCEPTION,
})
VERDICT_CLASSES = frozenset({
    FailureClass.PARSE_FAILURE, FailureClass.MISSING_OUTPUT,
    FailureClass.UNAPPLIABLE_EDITS,
    FailureClass.BUILD_FAILURE, FailureClass.TESTS_FAILED,
    FailureClass.REVIEW_REJECTED,
})
TERMINAL_CLASSES = frozenset({
    FailureClass.SYNTHESIS_FAILED, FailureClass.DESIGN_EXHAUSTED,
    FailureClass.ABORTED,
})

# Consecutive no-verdicts on ONE attempt (same task, same retry_count) before
# the task is parked behind a gate that names the infrastructure. A verdict
# advances retry_count and so resets the count. Runner outages at the
# existing-file fetch are deliberately uncapped (DEV-620: a powered-off Mac
# lasts hours and nothing has been spent); the build-check outage keeps
# DEV-538's cap of three because it ages a generated attempt.
NO_VERDICT_CAP = int(os.getenv("AUTONOMOUS_NO_VERDICT_CAP", "5"))
# DEV-1131: see Failure.cap.
MISSING_PACKAGE_CAP = 1

# DEV-631: how many DISTINCT agents must produce the same coarse_key before the
# failure is called invariant and the rotation stops paying for it. Two is the
# point at which the rotation's only lever — a different model — has been
# pulled and the outcome did not move. 0 disables the check.
INVARIANT_AGENTS = int(os.getenv("AUTONOMOUS_INVARIANT_AGENTS", "2"))
_CAPS: dict[tuple[FailureClass, str], Optional[int]] = {
    (FailureClass.RUNNER_OUTAGE, "existing_fetch"): None,
    (FailureClass.RUNNER_OUTAGE, "build_check"): 3,
    # DEV-633: nothing about the prompt changes between attempts — the
    # allocator already dropped everything droppable and tried every window.
    # Retrying is N identical sums, so park on the first and name the knob
    # the operator has to move.
    (FailureClass.PROMPT_TOO_LARGE, "dispatch"): 1,
    # DEV-1115: the runner is up and refused the request itself (an unknown
    # repo or ref, a rejected key). Its answer will be the same on every
    # retry, so park on the first one and quote it on the gate.
    (FailureClass.RUNNER_CONFIG, "existing_fetch"): 0,
}

# DEV-1115: the runner's read path reports a refusal as
# "read_files HTTP <status>: <body>" (test_runner.fetch_repo_files). Every
# 4xx names something wrong with the request; 408 and 429 are the two that
# clear with time, so they stay outages.
_RUNNER_REFUSAL_RE = re.compile(r"^read_files HTTP (4\d\d)\b")
_TRANSIENT_4XX = frozenset({408, 429})

# DEV-1115: the uncapped existing-fetch outage (DEV-620) is retried after a
# delay that doubles from OUTAGE_BACKOFF_START to OUTAGE_BACKOFF_MAX seconds
# instead of on every daemon tick. Once the delay is at its ceiling, a repeat
# with an unchanged signature is not recorded again until
# OUTAGE_SUMMARY_SECONDS have passed since the last record; the record that
# ends the silence says how long it lasted.
OUTAGE_BACKOFF_START = 5.0
OUTAGE_BACKOFF_MAX = 300.0
OUTAGE_SUMMARY_SECONDS = 1800.0
_HEX_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]+")

_MISSING_MODULE_RE = re.compile(r"No module named '([\w.]+)'")
_SRC_IMPORT_RE = re.compile(r"No module named 'src\.([A-Za-z_]\w*)")


def import_root_hint(text: str) -> str:
    """Return hint for src.<pkg> import errors, or "" if no match."""
    m = _SRC_IMPORT_RE.search(text or "")
    if not m:
        return ""
    pkg = m.group(1)
    return (
        f"The import root is wrong, not the module. The test sandbox puts the repository's `src/` directory on "
        f"`sys.path`, so `src/` is the package root and is not a package: `src.{pkg}` does not exist. Import the code under "
        f"test by its package name — `from {pkg}.<module> import <name>` — and fix the test's import line. Do not change "
        f"the module's own imports; nothing is missing from `{pkg}`."
    )


def with_import_root_hint(failure: Failure) -> Failure:
    """Prepend import-root hint to BUILD_FAILURE feedback when applicable.

    Mutates the input Failure in place and returns it. Idempotent: applying
    twice leaves feedback unchanged.
    """
    if failure.cls is not FailureClass.BUILD_FAILURE:
        return failure

    text = failure.feedback or failure.detail or ""
    hint = import_root_hint(text)
    if not hint:
        return failure

    if (failure.feedback or "").startswith(hint):
        return failure

    failure.feedback = hint + "\n\n" + (failure.feedback or failure.detail or "")
    return failure

# ── diagnostics: the stable text of a build or test failure ──────────────────
# The parsers that produce a failure's identity live in diagnostics.py
# (DEV-838). These names stay importable from here because the failure stream
# below and the tests reach them through this module.
ANSI_SGR_RE = _diagnostics.ANSI_SGR_RE
SIG_PATH_RE = _diagnostics.SIG_PATH_RE
SIG_ERROR_RE = _diagnostics.SIG_ERROR_RE
ATTRIBUTED_ERROR_RE = _diagnostics.ATTRIBUTED_ERROR_RE
attributed_diagnostics = _diagnostics.attributed_diagnostics
diagnostic_messages = _diagnostics.diagnostic_messages
DIAG_MISSING_CONFORMANCE = _diagnostics.DIAG_MISSING_CONFORMANCE
DIAG_MUTABILITY = _diagnostics.DIAG_MUTABILITY
DIAG_UNDECLARED_TYPE = _diagnostics.DIAG_UNDECLARED_TYPE
DIAG_FILE_PLACEMENT = _diagnostics.DIAG_FILE_PLACEMENT
DIAG_CROSS_FILE_DRIFT = _diagnostics.DIAG_CROSS_FILE_DRIFT
DIAG_OTHER = _diagnostics.DIAG_OTHER
DIAGNOSTIC_CLASSES = _diagnostics.DIAGNOSTIC_CLASSES
_DIAG_CLASS_RES = _diagnostics.DIAG_CLASS_RES
_SYMBOL_RE = _diagnostics.SYMBOL_RE
_SYMBOL_NOISE = _diagnostics.SYMBOL_NOISE
classify_diagnostic = _diagnostics.classify_diagnostic
diagnostic_classes = _diagnostics.diagnostic_classes
diagnostic_symbols = _diagnostics.diagnostic_symbols
_CITED_FILE_RE = _diagnostics.CITED_FILE_RE
cited_files = _diagnostics.cited_files
_REPO_ROOT_SEGMENTS = _diagnostics.REPO_ROOT_SEGMENTS
repo_relative = _diagnostics.repo_relative

# How many diagnostics one failure_classified event carries.
DIAGNOSTICS_ON_EVENT = 40


@dataclass
class Failure:
    """One failed attempt, classified."""
    cls: FailureClass
    role: str                    # the task role that failed
    source: str = "model_call"   # model_call | parse | apply | build_check | tests | gate | runner | daemon
    detail: str = ""             # first line is the signature
    feedback: str = ""           # what a charged retry is told (verdict only)
    rotate: bool = False         # no-verdict: pick a different agent next time
    exc_type: str = ""
    phase: str = ""              # free text for the event (e.g. "existing_fetch")
    charge_role: str = ""        # verdict: whose budget pays (defaults to role)
    extra: dict = field(default_factory=dict)
    # (path, message) of the first located compiler error in the output the
    # detail was drawn from. The detail is one truncated line and, on
    # swift_test, that line is the bare "SwiftCompile ... failed", so the
    # identity of a build failure cannot be read back out of it.
    located: Optional[tuple] = None

    @property
    def outcome(self) -> Outcome:
        if self.cls in NO_VERDICT_CLASSES:
            return Outcome.NO_VERDICT
        if self.cls in VERDICT_CLASSES:
            return Outcome.VERDICT
        return Outcome.TERMINAL

    @property
    def signature(self) -> str:
        first = (self.detail or "").strip().splitlines()[0] if (self.detail or "").strip() else ""
        return f"{self.cls.value}:{first[:140]}"

    @property
    def cap(self) -> Optional[int]:
        if self.cls is FailureClass.SHUTDOWN:
            return None
        # DEV-1131: a sandbox that cannot import the repository's own package
        # is rebuilt the same way for the next attempt, so it fails the same
        # way. One retry covers a setup hiccup; then park. A VM that did not
        # boot, or a runner that could not prepare the repo, can clear, and
        # keeps the default cap.
        if (self.cls is FailureClass.SANDBOX_PROVISIONING
                and (self.extra or {}).get("module")):
            return MISSING_PACKAGE_CAP
        return _CAPS.get((self.cls, self.phase), NO_VERDICT_CAP)


@dataclass
class Disposition:
    action: str      # requeue | rotate | charge | synthesize | park | terminal | handled | discarded
    failure: Failure
    detail: str = ""
    consecutive: int = 0


@dataclass
class Hooks:
    """What dispose needs from the daemon and must not import.

    ``synthesize(db, spec, impl_task, reviewer_task, feedback)`` is the
    exhaustion escape hatch: it runs synthesis and either opens the release
    gate or returns a terminal Failure. ``max_retries`` is read at call time
    so tests can pin it.
    """
    max_retries: Callable[[], int]
    synthesize: Optional[Callable[..., "Failure | None"]] = None
    reviewer_parse_retries: Callable[[], int] = lambda: 1


# ── classification ───────────────────────────────────────────────────────────

def classify_exception(exc: BaseException, *, role: str,
                       source: str = "model_call", phase: str = "") -> Failure:
    """Sort an exception out of a runner into a Failure."""
    name = type(exc).__name__
    if name in ("ShutdownRequested", "SpecCancelled"):
        return Failure(FailureClass.SHUTDOWN, role, "daemon", str(exc),
                       exc_type=name, phase=phase)
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return Failure(FailureClass.TRANSPORT, role, source, f"{name}: {exc}",
                       exc_type=name, phase=phase)
    if isinstance(exc, requests.HTTPError):
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
        body = getattr(resp, "text", "") or ""
        if resp is not None and status == 502 and "reasoning-only response" in body:
            # DEV-760: DEV-617's guard — the model spent its whole budget
            # thinking. That is an empty completion, not a server refusal, and
            # requests' own message ("502 Server Error: Bad Gateway") drops the
            # spent-token count the server put in the body. Keep the body, so
            # every occurrence is a query rather than a journal read.
            try:
                detail = str(resp.json().get("detail") or body)
            except ValueError:
                detail = body
            return Failure(FailureClass.EMPTY_COMPLETION, role, source,
                           detail[:300], rotate=True, exc_type=name,
                           phase=phase,
                           extra={"status": status, "reasoning_only": True})
        # A 4xx is about THIS request against THIS agent (413: the prompt
        # does not fit its window) — rotate. A 5xx is the server mid-crash —
        # the same agent will do once it is back.
        rotate = status is not None and 400 <= int(status) < 500
        return Failure(FailureClass.HTTP_REFUSAL, role, source,
                       f"HTTP {status or '?'}: {exc}", rotate=rotate,
                       exc_type=name, phase=phase,
                       extra={"status": status})
    if isinstance(exc, PromptTooLarge) or name == "PromptTooLarge":
        # Raised by the budget allocator BEFORE the call: no window holds the
        # prompt even stripped of every droppable section. Nothing has been
        # spent and nothing was judged (DEV-633).
        return Failure(FailureClass.PROMPT_TOO_LARGE, role, "daemon", str(exc),
                       rotate=False, exc_type=name, phase="dispatch")
    if isinstance(exc, RunnerOutage) or name in (
            "RunnerOutageAtImplement", "RunnerOutage"):
        return runner_fetch_failure(role, str(exc), exc_type=name,
                                    phase=phase or "existing_fetch")
    if isinstance(exc, RuntimeError) and "missing choices" in str(exc):
        return Failure(FailureClass.SERVER_MALFORMED, role, source, str(exc),
                       rotate=False, exc_type=name, phase=phase)
    return Failure(FailureClass.UNKNOWN_EXCEPTION, role, "daemon",
                   f"{name}: {exc}", exc_type=name, phase=phase)


def runner_refusal_status(detail: str) -> Optional[int]:
    """The HTTP status of a read-path answer that refuses the request itself,
    or None when *detail* is anything else (DEV-1115)."""
    m = _RUNNER_REFUSAL_RE.match((detail or "").strip())
    if not m:
        return None
    status = int(m.group(1))
    return None if status in _TRANSIENT_4XX else status


def runner_fetch_failure(role: str, detail: str, *, exc_type: str = "",
                         phase: str = "existing_fetch") -> Failure:
    """Classify a whole-fetch failure at the runner's read path (DEV-1115).

    A refusal of the request (see :func:`runner_refusal_status`) is
    RUNNER_CONFIG: an operator has to act, so it parks at once. Anything else
    stays RUNNER_OUTAGE, which DEV-620 leaves uncapped at the existing-file
    fetch.
    """
    status = runner_refusal_status(detail)
    if status is not None:
        return Failure(FailureClass.RUNNER_CONFIG, role, "runner", detail,
                       exc_type=exc_type, phase=phase,
                       extra={"status": status})
    return Failure(FailureClass.RUNNER_OUTAGE, role, "runner", detail,
                   exc_type=exc_type, phase=phase)


def outage_backoff_seconds(consecutive: int) -> float:
    """How long a task waits after its *consecutive*-th recorded outage
    requeue (DEV-1115): 5, 10, 20, ... seconds, never more than 5 minutes."""
    if consecutive <= 0:
        return 0.0
    return min(OUTAGE_BACKOFF_START * 2 ** min(consecutive - 1, 30),
               OUTAGE_BACKOFF_MAX)


def classify_model_output(raw: str, meta: Optional[dict], *, role: str,
                          parse_reason: Optional[str] = None,
                          strip_thinking: Optional[Callable[[str], str]] = None,
                          phase: str = "") -> Optional[Failure]:
    """Judge a completion that came back but did not parse (or did not apply).

    Truncation and an empty completion are no-verdict: the model never got
    to answer. A parse failure of a real answer is a verdict. Returns None
    when nothing is wrong with the output itself.
    """
    meta = meta or {}
    visible = (strip_thinking(raw) if strip_thinking else raw) or ""
    if meta.get("truncated"):
        return Failure(FailureClass.TRUNCATED, role, "model_call",
                       f"finish_reason=length at max_tokens={meta.get('max_tokens', '?')} "
                       f"(agent={meta.get('agent', '?')}); {parse_reason or 'output cut off'}",
                       rotate=True, phase=phase,
                       extra={"agent": meta.get("agent"),
                              "max_tokens": meta.get("max_tokens")})
    if not visible.strip():
        return Failure(FailureClass.EMPTY_COMPLETION, role, "model_call",
                       f"empty completion ({len(raw or '')} raw chars, "
                       f"agent={meta.get('agent', '?')})", rotate=True, phase=phase,
                       extra={"agent": meta.get("agent")})
    if parse_reason:
        return Failure(FailureClass.PARSE_FAILURE, role, "parse", parse_reason,
                       phase=phase)
    return None


def repo_packages(paths: Iterable[str]) -> set[str]:
    """Top-level importable package names implied by repo-relative paths:
    ``src/<pkg>/...`` and ``<pkg>/...py`` both name ``<pkg>``."""
    out: set[str] = set()
    for p in paths:
        parts = [x for x in str(p).replace("\\", "/").split("/") if x]
        if len(parts) >= 2 and parts[0] == "src":
            out.add(parts[1])
        elif len(parts) >= 2 and parts[-1].endswith(".py"):
            out.add(parts[0])
    return {x for x in out if re.match(r"^[A-Za-z_]\w*$", x)}


# DEV-705: the runner's VM layer prefixes its own infrastructure events with
# `[vm] `, and tart's refusal carries its own unmistakable sentence. None of
# these mean the code under test is wrong — the code was never run. Matching
# the specific phrasings rather than any `[vm]` line keeps a test that happens
# to print the token from being reclassified out of a real failure.
_VM_INFRA_PHRASES = (
    "the number of vms exceeds the system limit",
    "tart clone",
    "tart run exited",
    "before the guest came up",
    "worktree sync failed",
    "vm containment is enabled",
    "another vm dispatch has held the single vm slot",
    "vm containment unavailable",
    "ssh transport failed",          # ES run 2, 2026-09-17
)

# Evidence the build or the suite actually produced a result. Their PRESENCE
# is what makes an output a verdict; a `[vm]` line alongside them means the
# tests ran and something printed the token, not that the VM failed.
_TEST_RUN_MARKERS = (
    "error:",                     # compiler diagnostic
    "test case '",                # XCTest
    "** test succeeded **",
    "** test failed **",
    "executed ",                  # "Executed 44 tests"
    " passed",                    # pytest / swift-testing summaries
    " failures",
    "assertion",
)


def _looks_like_a_test_run(output: str) -> bool:
    """True when the output carries a build or suite result of any kind."""
    low = (output or "").lower()
    return any(m in low for m in _TEST_RUN_MARKERS)


def _vm_infrastructure_refusal(output: str) -> Optional[str]:
    """The line proving the VM never carried the tests, or None.

    A leaked-VM refusal used to arrive as `passed=False` with no build reason
    and was charged to the implementer as TESTS_FAILED — on a target where a
    dispatch costs 3-4 minutes, and for a fault on the runner host that the
    model could not have patched its way out of (DEV-705).
    """
    if not output:
        return None
    ran = _looks_like_a_test_run(output)
    for line in output.splitlines():
        stripped = line.strip()
        low = stripped.lower()
        if not (low.startswith("[vm]")
                or "the number of vms exceeds the system limit" in low):
            continue
        if any(phrase in low for phrase in _VM_INFRA_PHRASES):
            return stripped
        # DEV-705 follow-up, ES run 2. Requiring BOTH the prefix AND a known
        # phrase meant every phrasing I had not already seen fell through:
        # `[vm] ssh transport failed mid-run` read as an ordinary inconclusive
        # result and opened a human gate on an unverified build. Enumerating
        # the failures I had seen was the mistake. The `[vm]` prefix is
        # written only by the runner's VM layer, so it means infrastructure
        # UNLESS the output also carries a real build or suite result — in
        # which case the tests ran and something merely printed the token.
        if not ran:
            return stripped
    return None


# Written by the Mac runner when its registered clone, not the patch, could not
# give a tree to build: diverged history, a commit nobody has, LFS pointers in
# place of content (DEV-1084, DEV-1085). Nothing was built.
RUNNER_REPO_MARKER = "[runner repo]"


def _runner_repo_refusal(output: str) -> Optional[str]:
    for line in (output or "").splitlines():
        if line.strip().startswith(RUNNER_REPO_MARKER):
            return line.strip()
    return None


def classify_test_run(output: str, *, role: str, passed: bool,
                      build_reason: Optional[str], unreachable: bool,
                      packages: Iterable[str] = (), phase: str = "build_check",
                      feedback: str = "") -> Optional[Failure]:
    """Judge a test dispatch. ``unreachable`` and ``build_reason`` are the
    daemon's own detectors, passed in so this stays import-free."""
    if unreachable:
        return Failure(FailureClass.RUNNER_OUTAGE, role, "runner",
                       (output or "").strip().splitlines()[0] if output else "runner unreachable",
                       phase=phase)
    if not passed and (stuck := _diagnostics.detect_hung_test(output)):
        return Failure(FailureClass.TESTS_FAILED, role, "tests",
                       f"a test never ended: {stuck[0]}", feedback=feedback, phase=phase)
    # Before anything that could read as a verdict: the VM never ran the code.
    # Infrastructure outranks a build reason here, because a guest that did not
    # come up produces both, and only one of them is the cause (DEV-705).
    if not passed and (vm_line := _vm_infrastructure_refusal(output or "")):
        return Failure(FailureClass.SANDBOX_PROVISIONING, role, "sandbox",
                       f"the test VM never ran the code: {vm_line}",
                       phase=phase, extra={"vm_infrastructure": True})
    if not passed and (repo_line := _runner_repo_refusal(output or "")):
        return Failure(FailureClass.SANDBOX_PROVISIONING, role, "sandbox",
                       f"the runner could not prepare the repository: {repo_line}",
                       phase=phase, extra={"runner_repo": True})
    if build_reason:
        m = _MISSING_MODULE_RE.search(build_reason) or _MISSING_MODULE_RE.search(output or "")
        if m:
            top = m.group(1).split(".")[0]
            if top in set(packages):
                return Failure(FailureClass.SANDBOX_PROVISIONING, role, "sandbox",
                               f"the sandbox cannot import the repository's own "
                               f"package {top!r}: {build_reason}", phase=phase,
                               extra={"module": m.group(1)})
        first = next(iter(_diagnostics.located_diagnostics(output or "")), None)
        return Failure(FailureClass.BUILD_FAILURE, role, "build_check",
                       build_reason, feedback=feedback, phase=phase,
                       located=(first.path, first.message) if first else None)
    if not passed:
        return Failure(FailureClass.TESTS_FAILED, role, "tests",
                       (output or "").strip().splitlines()[-1] if output else "tests failed",
                       feedback=feedback, phase=phase)
    return None


# ── disposition ──────────────────────────────────────────────────────────────

_ROLE_ORDER = {"architect": 0, "implementer": 1, "reviewer": 2}
_TERMINAL_TASK = (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.SKIPPED)
_TERMINAL_SPEC = (SpecStatus.DONE, SpecStatus.FAILED, SpecStatus.CANCELLED)


def spec_is_terminal(db: Any, spec: Any) -> "SpecStatus | None":
    """The spec's LIVE terminal status, or None while it is still running.

    Re-read from the store, not from the object a runner was handed: that
    object was fetched before the pass started, and an operator cancel
    (DEV-583) lands while the pass is in flight. Unreadable reads as live —
    a store fault must not silently discard a real verdict."""
    try:
        fresh = db.get_spec(spec.id)
    except Exception:
        return None
    status = getattr(fresh, "status", None)
    return status if status in _TERMINAL_SPEC else None


def _payload(ev: Any) -> dict:
    try:
        return json.loads(getattr(ev, "payload_json", None) or "{}")
    except (TypeError, ValueError):
        return {}


def _classified_events(db: Any, spec_id: str, task_id: str) -> list[dict]:
    try:
        events = db.list_events_by_kind(spec_id=spec_id,
                                        kind=EventKind.FAILURE_CLASSIFIED,
                                        limit=500)
    except Exception:
        return []
    out = []
    for ev in events:  # newest first
        if getattr(ev, "task_id", None) != task_id:
            continue
        out.append(_payload(ev))
    return out


def _implementer_task_ids(db: Any, spec_id: str) -> set:
    try:
        return {t.id for t in db.list_tasks_for_spec_by_role(spec_id, "implementer")}
    except Exception:
        return set()


def verdict_diagnostics(db: Any, spec_id: str) -> list:
    """Newest first: the diagnostics of every verdict charged to the
    implementer (its own failures and the ones found at the reviewer
    stage — dispose records both on the implementer task)."""
    ids = _implementer_task_ids(db, spec_id)
    try:
        events = db.list_events_by_kind(spec_id=spec_id,
                                        kind=EventKind.FAILURE_CLASSIFIED,
                                        limit=500)
    except Exception:
        return []
    out = []
    for ev in events:  # newest first
        if getattr(ev, "task_id", None) not in ids:
            continue
        p = _payload(ev)
        if p.get("outcome") != Outcome.VERDICT.value:
            continue
        out.append(set(p.get("diagnostics") or []))
    return out


def consecutive_same_diagnostics(db: Any, spec_id: str, current: set, *,
                                 already_recorded: bool = True) -> int:
    """How many prior consecutive verdicts carried exactly *current*'s
    diagnostics (DEV-434's repeat count, read from the stream).

    ``already_recorded`` says whether the failure *current* describes has
    itself been recorded yet. On the retry path it has — the notes were read
    back off the latest rejected gate, whose verdict dispose recorded — so
    the newest match is this same failure and must not be counted. On the
    pre-gate build check it has not.
    """
    if not current:
        return 0
    history = verdict_diagnostics(db, spec_id)
    if already_recorded and history and history[0] == current:
        history = history[1:]
    n = 0
    for diags in history:
        if diags == current:
            n += 1
        else:
            break
    return n


def persistent_diagnostics(db: Any, spec_id: str, current: set, *,
                           lookback: int) -> set:
    """Diagnostics present in *current* AND in each of the previous
    *lookback* verdicts (DEV-541's routing signal, read from the stream).

    Whole-signature equality is too strict to detect an unfixable defect:
    incidental errors come and go between attempts while the design-caused
    one survives. So the signal is an individual message that outlives
    repeated attempts, not a set that repeats verbatim.
    """
    if not current or lookback < 1:
        return set()
    prior = verdict_diagnostics(db, spec_id)[:lookback]
    if len(prior) < lookback:
        return set()  # not enough history to call anything persistent
    survived = set(current)
    for diags in prior:
        survived &= diags
    # DEV-529 / DEV-509 option 3: an alternating symptom with a stable cause.
    # A current message whose class (never `other`) or whose named symbol
    # appears in EVERY prior attempt counts as persistent even when the
    # exact text does not — "cannot find 'SeededRNG'" one attempt and
    # "'SeededRNG' has no member 'next'" the next are one missing type.
    common_classes = None
    common_symbols = None
    for diags in prior:
        classes = {classify_diagnostic(m) for m in diags} - {DIAG_OTHER}
        symbols = diagnostic_symbols(diags)
        common_classes = classes if common_classes is None else common_classes & classes
        common_symbols = symbols if common_symbols is None else common_symbols & symbols
    for m in current:
        cls = classify_diagnostic(m)
        if cls != DIAG_OTHER and common_classes and cls in common_classes:
            survived.add(m)
        elif common_symbols and diagnostic_symbols([m]) & common_symbols:
            survived.add(m)
    return survived


def count_own_records(db: Any, spec_id: str, kind: EventKind,
                      match: Callable[[dict], bool], *, what: str,
                      task_id: Optional[str] = None,
                      stop: Optional[Callable[[dict], bool]] = None) -> int:
    """How many of its own rows a self-bounded loop has already recorded.

    The one counter behind every cap that lives outside :func:`dispose`
    (DEV-838): the planner's no-verdicts, crash recovery, testability
    revisions and free harness retries. Each counts the rows it wrote, never
    ``task.retry_count``, which human rejections, upstream routing and
    crash recovery all share (DEV-558, DEV-545). Every row is read: a
    newest-N window let a late pass lose its early records, and a counter
    kept in the workspace was deleted by the retry wipe.

    ``stop`` ends the count at the newest row it matches, for a loop whose
    count restarts at a known point, such as an approved park (DEV-1005).

    A count that cannot be read is 0 and says so (DEV-630). Failing closed
    would park every spec on a transient read error; failing silently is how
    a cap stops binding without anyone noticing.
    """
    try:
        events = db.list_events_by_kind(spec_id=spec_id, kind=kind, limit=-1)
    except Exception as exc:
        logger.warning("spec %s: could not count toward the %s (%s) — the "
                       "%s is NOT enforced this tick (DEV-630)", spec_id, what,
                       exc, what)
        return 0
    n = 0
    for ev in events:
        if task_id is not None and ev.task_id != task_id:
            continue
        try:
            payload = json.loads(ev.payload_json or "{}")
        except (TypeError, ValueError):
            continue
        if stop is not None and stop(payload):
            break  # events are newest first: nothing older counts
        if match(payload):
            n += 1
    return n


def consecutive_no_verdicts(db: Any, spec_id: str, task) -> int:
    """No-verdict dispositions recorded for this attempt since its last park.

    A park is the human's answer point: the task only runs again once its
    infrastructure gate is approved, and approving does not move the retry
    count. Counting across the park would re-park on the first transient
    failure after the approval, so the newest park record ends the count.
    """
    n = 0
    for p in _classified_events(db, spec_id, task.id):  # newest first
        if p.get("retry") != task.retry_count:
            continue
        if p.get("outcome") != Outcome.NO_VERDICT.value:
            continue
        if p.get("disposition") == "park":
            break
        if p.get("cls") == FailureClass.SHUTDOWN.value:
            continue
        n += 1
    return n


def _newest_classified(db: Any, spec_id: str, task_id: str) -> Optional[tuple]:
    """(payload, created_at) of the newest FAILURE_CLASSIFIED event for
    *task_id*, or None when it has none (DEV-1115)."""
    try:
        events = db.list_events_by_kind(spec_id=spec_id,
                                        kind=EventKind.FAILURE_CLASSIFIED,
                                        limit=500)
    except Exception:
        return None
    for ev in events:  # newest first
        if getattr(ev, "task_id", None) == task_id:
            return _payload(ev), getattr(ev, "created_at", None)
    return None


def _is_fetch_outage_requeue(p: dict, task: Any) -> bool:
    return (p.get("cls") == FailureClass.RUNNER_OUTAGE.value
            and p.get("phase") == "existing_fetch"
            and p.get("disposition") == "requeue"
            and p.get("retry") == getattr(task, "retry_count", None))


def _age_seconds(then: Any, now: datetime) -> Optional[float]:
    if not isinstance(then, datetime):
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (now - then).total_seconds()


def _stable_signature(signature: Any) -> str:
    """A signature with object addresses blanked, so two refusals of the
    same connection compare equal (DEV-1115)."""
    return _HEX_ADDRESS_RE.sub("0x?", str(signature or ""))


def outage_wait_seconds(db: Any, spec_id: str, task: Any,
                        now: Optional[datetime] = None) -> float:
    """Seconds left before a PENDING task whose newest record is an
    existing-fetch outage requeue may run again; 0.0 when it is not
    waiting (DEV-1115).

    The wait runs from the task's own ``updated_at``, which the requeue set,
    so a repeat that was not recorded (see :func:`dispose`) restarts it too.
    """
    newest = _newest_classified(db, spec_id, task.id)
    if newest is None or not _is_fetch_outage_requeue(newest[0], task):
        return 0.0
    delay = outage_backoff_seconds(int(newest[0].get("consecutive") or 0))
    age = _age_seconds(getattr(task, "updated_at", None),
                       now or datetime.now(timezone.utc))
    if age is None:
        return 0.0
    return max(0.0, delay - age)


def _outage_repeat(db: Any, spec: Any, task: Any, failure: Failure,
                   now: datetime) -> tuple[bool, Optional[float]]:
    """For an existing-fetch outage: (record it?, seconds since the record
    it repeats when this one is a summary) (DEV-1115).

    Recorded while the backoff is still growing, whenever the signature
    changes, and once every OUTAGE_SUMMARY_SECONDS; otherwise not.
    """
    newest = _newest_classified(db, spec.id, task.id)
    if newest is None:
        return True, None
    p, at = newest
    if not _is_fetch_outage_requeue(p, task):
        return True, None
    if _stable_signature(p.get("signature")) != _stable_signature(failure.signature):
        return True, None
    if outage_backoff_seconds(int(p.get("consecutive") or 0)) < OUTAGE_BACKOFF_MAX:
        return True, None
    age = _age_seconds(at, now)
    if age is None:
        return True, None
    if age >= OUTAGE_SUMMARY_SECONDS:
        return True, age
    return False, age


def rotation_offset(db: Any, spec_id: str, task) -> int:
    """How many no-verdict dispositions on this attempt asked for a
    different agent — added to retry_count when the rotation picks, so a
    413 or a truncation moves the dispatch without spending the budget."""
    return sum(1 for p in _classified_events(db, spec_id, task.id)
               if p.get("retry") == task.retry_count
               and p.get("outcome") == Outcome.NO_VERDICT.value
               and p.get("rotate"))


# DEV-631: the stable part of a failure, for asking "is this the same problem
# again?". `Failure.signature` is deliberately precise — it carries the first
# line of the detail — which makes it good diagnostics and a poor identity.
# Run 29 produced six verdicts and six distinct signatures while failing the
# same way twice: `edit block #1: SEARCH text not found` and `edit block #5:
# SEARCH text not found. Closest window: 0.81 similarity` are one defect (the
# model cannot place an anchor in a 147K file) wearing two labels. The block
# number and the score are exactly the volatile particulars that must NOT be
# part of an identity. Class, phase and the file it is about are what is left,
# plus the compiler's message for a build failure (DEV-783). The parsers are
# diagnostics.KEY_PATH_RE and diagnostics.diagnostic_identity.
_KEY_PATH_RE = _diagnostics.KEY_PATH_RE
_DIAG_MESSAGE_RE = _diagnostics.DIAG_MESSAGE_RE
_diagnostic_identity = _diagnostics.diagnostic_identity


def coarse_key(failure: Failure) -> str:
    """Identity of a failure for invariance detection: class | phase | path,
    plus the compiler's message for a build failure (DEV-783). A build
    failure that carries its first located diagnostic keys on that diagnostic's
    file and message; the detail's first line stands in only when it does not
    (swift_test's is the bare "SwiftCompile ... failed", the same for every
    error in a file).

    The path is repository-relative (`repo_relative`): run 31's first Mac
    build failure keyed on `…/worktrees/spec_c1e1c9ac-277805d1/Sources/…`,
    a string no second attempt could ever reproduce, so two identical
    failures on the Mac runner never matched and the invariance hand-off
    was unreachable there (DEV-672).
    """
    build = failure.cls is FailureClass.BUILD_FAILURE
    located = failure.located if build else None
    if located:
        path, msg = repo_relative(located[0]), _diagnostics.normalise_message(located[1])
    else:
        m = _KEY_PATH_RE.search(failure.detail or "")
        path = repo_relative(m.group(1)) if m else ""
        msg = _diagnostic_identity(failure.detail) if build else ""
    key = f"{failure.cls.value}|{failure.phase}|{path}"
    if msg:
        key += f"|{msg}"
    return key


def attempt_agent(db: Any, spec_id: str, task: Any) -> str:
    """Which agent produced this task's current attempt.

    Read from the generation ``AGENT_RAN`` event rather than threaded through
    every catch site: the rotation already records its pick there, and a
    dozen extra parameters to carry it to the classifier would be worse.
    """
    try:
        events = db.list_events_by_kind(spec_id=spec_id,
                                        kind=EventKind.AGENT_RAN, limit=100)
    except Exception:
        return ""
    want = getattr(task, "role", None)
    for ev in events:  # newest first
        if getattr(ev, "task_id", None) != getattr(task, "id", None):
            continue
        p = _payload(ev)
        # Run 30: the design review's own AGENT_RAN (role=design_review,
        # agent=reviewer) is recorded against the ARCHITECT's task, so the
        # newest event on the task was the reviewer's and the architect's
        # design-review charge was attributed to `reviewer`. Only the task's
        # own generations say which agent produced the attempt.
        if want and p.get("role") not in (None, "", want):
            continue
        agent = p.get("agent")
        if agent:
            return str(agent)
    return ""


def invariant_agents(db: Any, spec_id: str, task: Any, failure: Failure) -> list[str]:
    """Distinct agents that have already produced this failure's coarse key.

    Two or more means the rotation pulled its one lever — a different model —
    and the outcome did not move. That is a stronger statement than the two
    consecutive identical signatures DEV-631 originally proposed, and it does
    not lose the pattern when an unrelated failure lands between two instances
    of the real one (run 29's retry 3 did exactly that).
    """
    key = coarse_key(failure)
    agents = []
    for p in _classified_events(db, spec_id, getattr(task, "id", "") or ""):
        if p.get("coarse_key") != key:
            continue
        a = p.get("agent")
        if a and a not in agents:
            agents.append(str(a))
    # The failure being disposed has not been recorded yet, so the agent that
    # just produced it is not in the stream. It is the whole point of the
    # count — without it the check needs THREE agents to notice two.
    current = failure.extra.get("agent") or attempt_agent(db, spec_id, task)
    if current and str(current) not in agents:
        agents.append(str(current))
    return agents


def sole_fit_repeats(db: Any, spec_id: str, task: Any, failure: Failure) -> int:
    """How many times this failure's coarse key has been produced on a task
    whose latest attempt was a rotation of one (assignment ``sole_fit``, or
    ``pinned``: AUTONOMOUS_IMPLEMENTER_PIN makes the chain one agent on
    purpose), counting the failure being disposed. 0 when the latest plan is
    neither. DEV-676: with one eligible agent there is no second model to
    pull, so the second identical failure is as final as two agents agreeing.
    """
    try:
        plans = db.list_events_by_kind(spec_id=spec_id, kind=EventKind.ATTEMPT_PLANNED, limit=200)
    except Exception:
        return 0
    task_id = getattr(task, "id", "") or ""
    latest = next((_payload(ev) for ev in plans
                   if getattr(ev, "task_id", None) == task_id), None)
    if not latest or latest.get("assignment") not in ("sole_fit", "pinned"):
        return 0
    key = coarse_key(failure)
    return 1 + sum(1 for p in _classified_events(db, spec_id, task_id)
                   if p.get("coarse_key") == key)


def _record(db: Any, spec: Any, task: Any, failure: Failure, action: str,
            consecutive: int, detail: str = "") -> None:
    msgs: list = sorted(diagnostic_messages(
        failure.feedback or failure.detail or ""))[:DIAGNOSTICS_ON_EVENT]
    payload = {
        "role": failure.role, "outcome": failure.outcome.value,
        "cls": failure.cls.value, "source": failure.source,
        "detail": (failure.detail or "")[:600], "signature": failure.signature,
        "retry": getattr(task, "retry_count", None), "consecutive": consecutive,
        "cap": failure.cap, "disposition": action, "rotate": failure.rotate,
        "exc_type": failure.exc_type, "phase": failure.phase,
        # DEV-631: the identity used for invariance detection, and which agent
        # produced it. Both on EVERY classification, not just the no-verdict
        # classes that happened to carry an agent before — "did changing the
        # model change anything?" is unanswerable without them, which is also
        # what DEV-530's confound needs.
        "coarse_key": coarse_key(failure),
        # DEV-631: the diagnostics of a verdict, so "the same failure again?"
        # (DEV-434's widening, DEV-541's routing to the architect) is
        # answered from this stream rather than by re-parsing gate notes.
        "diagnostics": msgs,
    }
    # DEV-529: the closed-set class, the files and the symbols the
    # diagnostics name — beside the raw text, never instead of it.
    payload["diagnostic_classes"] = diagnostic_classes(msgs)
    payload["cited_files"] = cited_files(
        failure.feedback or failure.detail or "")[:DIAGNOSTICS_ON_EVENT]
    payload["symbols"] = sorted(diagnostic_symbols(msgs))[:DIAGNOSTICS_ON_EVENT]
    if "agent" not in failure.extra or not failure.extra.get("agent"):
        resolved = attempt_agent(db, getattr(spec, "id", ""), task)
        if resolved:
            payload["agent"] = resolved
    if detail:
        payload["disposition_detail"] = detail[:300]
    payload.update({k: v for k, v in failure.extra.items() if v is not None})
    db.record_event(EventKind.FAILURE_CLASSIFIED, spec_id=spec.id,
                    task_id=getattr(task, "id", None), payload=payload)


def record_local_charge(db: Any, spec: Any, task: Any, failure: Failure,
                        detail: str = "") -> None:
    """Record a retry charged by a caller that routes itself (DEV-652).

    A few loops decide their own routing and are right to: the testability
    check and the design review already know the architect must revise, they
    carry their own revision budgets, and when those are spent they fall
    through to the gate rather than terminating. Handing them to `dispose`
    would re-decide a decision they have already made correctly — and would
    let its DESIGN_EXHAUSTED branch end a spec whose LOCAL budget still had a
    round left.

    What they were missing is not routing but the record. Every other charge
    lands in the `failure_classified` stream; theirs did not, so a spec could
    burn its architect budget leaving nothing in the taxonomy DEV-529 asked
    for and nothing for DEV-631's invariant detector to read. This writes
    that row and changes nothing else — the caller still increments and
    requeues itself.

    Call it AFTER the increment, so the recorded ``retry`` is the attempt the
    charge produced, matching what `dispose` records.
    """
    _record(db, spec, task, failure, "charge", 0, detail)


def close_spec_tasks(db: Any, spec_id: str, failed_task_id: Optional[str]) -> list[str]:
    """DEV-532: a terminal spec leaves no task row claiming to be in flight."""
    closed = []
    for t in db.list_tasks_for_spec(spec_id):
        if t.status in _TERMINAL_TASK:
            continue
        if t.id == failed_task_id or t.status in (TaskStatus.RUNNING,
                                                  TaskStatus.BLOCKED_ON_REVIEW):
            db.update_task_status(t.id, TaskStatus.FAILED)
        else:
            db.update_task_status(t.id, TaskStatus.SKIPPED)
        closed.append(t.id)
    return closed


def terminate(db: Any, spec: Any, task: Any, failure: Failure) -> Disposition:
    """The one terminal branch: fail the task, close every other task, fail
    the spec, record why.

    The daemon's structural aborts (no tasks, bad plan, missing workspace)
    end here too (DEV-652): not agent failures, but a spec that ends leaves
    ONE row saying why, and no in-flight task is left open (DEV-532)."""
    logger.error("spec %s: TERMINAL (%s) — %s", spec.id, failure.cls.value,
                 failure.detail.splitlines()[0] if failure.detail else "")
    task_id = getattr(task, "id", None)
    if task_id:
        db.update_task_status(task_id, TaskStatus.FAILED)
    closed = close_spec_tasks(db, spec.id, task_id)
    db.update_spec_status(spec.id, SpecStatus.FAILED)
    _record(db, spec, task, failure, "terminal", 0,
            detail=f"closed {len(closed)} task(s)")
    return Disposition("terminal", failure, f"closed {len(closed)} task(s)")


_GATE_HEADINGS = {
    FailureClass.PARSE_FAILURE: "## Automated parse-failure retry",
    FailureClass.MISSING_OUTPUT: "## Automated missing-output retry (DEV-645)",
    FailureClass.UNAPPLIABLE_EDITS: "## Automated unappliable-edit retry (DEV-581)",
    FailureClass.BUILD_FAILURE: "## Automated build-failure retry (DEV-429)",
    FailureClass.TESTS_FAILED: "## Automated test failure — retry",
    FailureClass.REVIEW_REJECTED: "## Release rejection — retry",
}


def _park(db: Any, spec: Any, task: Any, failure: Failure, consecutive: int) -> Disposition:
    """Too many no-verdicts on one attempt: a human decides whether the
    infrastructure is back. Approve (any notes) re-runs the task; reject
    aborts. Reuses the task-bound CLARIFICATION gate the execution gate
    handler already understands.

    DEV-1115: a RUNNER_CONFIG park says the runner refused the request and
    quotes its answer, because the fix is a change to the runner, not a wait."""
    if failure.cls is FailureClass.RUNNER_CONFIG:
        db.block_task_on_gate(
            spec_id=spec.id, task_id=task.id, gate_type=GateType.CLARIFICATION,
            prompt_md=(
                f"## Configuration gate: the runner refused the "
                f"{failure.role}'s request (DEV-1115)\n\n"
                f"Spec ID: `{spec.id}`\n\n"
                f"The runner is up and answered, but it refused the request "
                f"itself. Waiting will not change that answer, so the "
                f"{failure.role} was parked at once and no retry was charged. "
                f"The runner said:\n\n"
                f"```\n{(failure.detail or '')[:1500]}\n```\n\n"
                f"Fix the runner's configuration (for an unknown repo, register "
                f"it in the file the message names), then approve (with any "
                f"notes) to re-run the {failure.role} at the same attempt, or "
                f"reject to abort the spec."
            ),
        )
        _record(db, spec, task, failure, "park", consecutive)
        logger.error("spec %s: the runner refused the %s's request (%s) — "
                     "parked behind a configuration gate", spec.id,
                     failure.role, (failure.detail or "")[:200])
        return Disposition("park", failure, consecutive=consecutive)
    db.block_task_on_gate(
        spec_id=spec.id, task_id=task.id, gate_type=GateType.CLARIFICATION,
        prompt_md=(
            f"## Infrastructure gate: {failure.cls.value} ×{consecutive} on the "
            f"{failure.role} (DEV-629)\n\n"
            f"Spec ID: `{spec.id}`\n\n"
            f"The {failure.role}'s attempt {task.retry_count} has hit "
            f"{consecutive} consecutive no-verdict failures of class "
            f"`{failure.cls.value}` — nothing it produced was ever judged, so "
            f"no retry was charged. The last one:\n\n"
            f"```\n{(failure.detail or '')[:1500]}\n```\n\n"
            f"Approve (with any notes) once the infrastructure is back to re-run "
            f"the {failure.role} at the same attempt, or reject to abort the spec."
        ),
    )
    _record(db, spec, task, failure, "park", consecutive)
    logger.error("spec %s: %s no-verdict ×%d on %s attempt %d — parked behind an "
                 "infrastructure gate", spec.id, failure.cls.value, consecutive,
                 failure.role, task.retry_count)
    return Disposition("park", failure, consecutive=consecutive)


def dispose(db: Any, spec: Any, task: Any, failure: Failure, hooks: Hooks,
            *, reviewer_task: Any = None) -> Disposition:
    """Act on a classified failure. See the module docstring."""
    # DEV-678: a pass that was in flight when the spec ended (an operator
    # cancel, DEV-583) finishes on its own and everything it concludes is
    # about a spec that no longer exists. Run 33's in-flight implementer
    # tried to charge itself, hit the born-cancelled gate, raised
    # GateAlreadyDecidedError, and the daemon fault that produced was
    # requeued — a PENDING task under a CANCELLED spec. Nothing is recorded:
    # no charge, no requeue, no failure_classified row, no gate.
    ended = spec_is_terminal(db, spec)
    if ended is not None:
        logger.info("spec %s: in-flight %s pass discarded after %s — %s "
                    "(%s) not recorded (DEV-678)", spec.id, failure.role,
                    ended.value, failure.cls.value, failure.source)
        return Disposition("discarded", failure, f"spec {ended.value}")
    outcome = failure.outcome
    if outcome is Outcome.TERMINAL:
        return terminate(db, spec, task, failure)

    if outcome is Outcome.NO_VERDICT:
        consecutive = consecutive_no_verdicts(db, spec.id, task) + 1
        cap = failure.cap
        if cap is not None and consecutive > cap:
            return _park(db, spec, task, failure, consecutive)
        if (cap is None and failure.cls is FailureClass.RUNNER_OUTAGE
                and failure.phase == "existing_fetch"):
            record, since = _outage_repeat(db, spec, task, failure,
                                           datetime.now(timezone.utc))
            if not record:
                db.update_task_status(task.id, TaskStatus.PENDING)
                logger.info("spec %s: runner outage on %s unchanged — requeued "
                            "without a new record (last one %.0f s ago)",
                            spec.id, failure.role, since or 0.0)
                return Disposition("requeue", failure,
                                   "unrecorded repeat (DEV-1115)",
                                   consecutive=consecutive)
            if since is not None:
                failure.extra = {**failure.extra, "summary": True,
                                 "unrecorded_for_s": round(since)}
        action = "rotate" if failure.rotate else "requeue"
        db.update_task_status(task.id, TaskStatus.PENDING)
        _record(db, spec, task, failure, action, consecutive)
        logger.warning("spec %s: no-verdict %s on %s (%s) — %s without charging "
                       "(attempt still %d/%d; %d/%s consecutive)", spec.id,
                       failure.cls.value, failure.role, failure.source, action,
                       task.retry_count, hooks.max_retries(), consecutive,
                       cap if cap is not None else "∞")
        return Disposition(action, failure, consecutive=consecutive)

    # ── verdict ──────────────────────────────────────────────────────────
    charge_role = failure.charge_role or failure.role
    max_retries = hooks.max_retries()

    if charge_role == "architect":
        if task.retry_count >= max_retries:
            return terminate(db, spec, task, Failure(
                FailureClass.DESIGN_EXHAUSTED, "architect", failure.source,
                f"architect budget exhausted ({task.retry_count}/{max_retries}) "
                f"after {failure.cls.value}: {failure.detail}"))
        if failure.feedback:
            try:
                (db.spec_dir(spec.id) / "design_review_feedback.md").write_text(
                    failure.feedback)
            except OSError as e:
                logger.warning("spec %s: could not persist design feedback: %s",
                               spec.id, e)
        db.increment_task_retry(task.id)
        db.update_task_status(task.id, TaskStatus.PENDING)
        _record(db, spec, task, failure, "charge", 0)
        logger.info("spec %s: architect charged for %s (retry %d/%d)", spec.id,
                    failure.cls.value, task.retry_count + 1, max_retries)
        return Disposition("charge", failure)

    if charge_role == "reviewer":
        # A reviewer verdict is charged to the reviewer's own small budget of
        # re-runs; past it the implementer pays, as before (soft FAIL).
        if task.retry_count < hooks.reviewer_parse_retries():
            db.increment_task_retry(task.id)
            db.update_task_status(task.id, TaskStatus.PENDING)
            _record(db, spec, task, failure, "charge", 0)
            return Disposition("charge", failure, "reviewer re-run")
        failure = Failure(FailureClass.TESTS_FAILED, "reviewer", "tests",
                          failure.detail, feedback=failure.feedback,
                          charge_role="implementer", phase=failure.phase)
        charge_role = "implementer"

    # implementer pays (its own failure, or one found at the reviewer stage)
    impl_task = task if task.role == "implementer" else None
    if impl_task is None:
        impls = db.list_tasks_for_spec_by_role(spec.id, "implementer")
        impl_task = impls[0] if impls else None
    if impl_task is None:
        return terminate(db, spec, task, Failure(
            FailureClass.ABORTED, failure.role, failure.source,
            "no implementer task to charge"))
    if reviewer_task is None and task.role == "reviewer":
        reviewer_task = task
    if reviewer_task is None:
        revs = db.list_tasks_for_spec_by_role(spec.id, "reviewer")
        reviewer_task = revs[0] if revs else None

    failure = with_import_root_hint(failure)

    # DEV-631: the rotation's one lever is the model. When two or more distinct
    # agents have produced the same coarse_key, that lever has been pulled and
    # the outcome did not move — the remaining attempts would cost a full
    # generation each to re-prove it. Hand to the escape hatch NOW rather than
    # parking: DEV-433's synthesis is the pipeline's own answer to "the
    # rotation could not do it", it needs no human, and DEV-649 already
    # refuses it when it provably cannot emit its answer. Requires a working
    # hatch — with none, the budget is spent as before rather than cut short.
    invariant: list[str] = []
    if INVARIANT_AGENTS > 0 and hooks.synthesize is not None:
        seen = invariant_agents(db, spec.id, impl_task, failure)
        if len(seen) >= INVARIANT_AGENTS:
            invariant = seen
        elif sole_fit_repeats(db, spec.id, impl_task, failure) >= 2:
            # DEV-676: a rotation of one cannot pull the model lever; two
            # identical failures on the only agent that fits are invariant.
            invariant = seen

    if impl_task.retry_count >= max_retries or invariant:
        # The escape hatch (DEV-433): merge the attempts on disk, test the
        # merge, and either open a release gate or end the spec — for EVERY
        # verdict class, parse failures included.
        if invariant:
            logger.error(
                "spec %s: invariant failure — %s each produced `%s` on the %s; "
                "handing to synthesis at attempt %d/%d instead of spending the "
                "rest of the rotation", spec.id, ", ".join(invariant),
                coarse_key(failure), failure.role, impl_task.retry_count,
                max_retries)
        _record(db, spec, impl_task, failure, "synthesize", 0,
                detail=(f"invariant across {len(invariant)} agents: "
                        f"{', '.join(invariant)}") if invariant else "")
        if hooks.synthesize is None or reviewer_task is None:
            return terminate(db, spec, impl_task, Failure(
                FailureClass.SYNTHESIS_FAILED, "implementer", failure.source,
                f"budget exhausted ({impl_task.retry_count}/{max_retries}) and "
                f"no synthesis available"))
        terminal = hooks.synthesize(db, spec, impl_task, reviewer_task,
                                    failure.feedback or failure.detail)
        if terminal is not None:
            return terminate(db, spec, impl_task, terminal)
        return Disposition("synthesize", failure)

    if not failure.extra.get("gate_carries_notes"):
        # The retry reads its feedback from the newest rejected code_review
        # gate, so a failure the pipeline found itself is written down as one.
        # A person's rejection already is one (DEV-684): a second gate two
        # seconds later, rejected by "the pipeline" with a copy of their
        # notes, doubled the rejection in every count and mirrored as its own
        # issue.
        heading = _GATE_HEADINGS.get(failure.cls, "## Automated retry")
        gate = db.create_gate(spec_id=spec.id, task_id=impl_task.id,
                              gate_type=GateType.CODE_REVIEW, prompt_md=heading)
        db.respond_to_gate(gate.id, "rejected",
                           notes=failure.feedback or failure.detail or heading,
                           responded_by=("pipeline", f"automated_retry:{failure.cls.value}"))
    db.increment_task_retry(impl_task.id)
    db.update_task_status(impl_task.id, TaskStatus.PENDING)
    if reviewer_task is not None and reviewer_task.id != impl_task.id:
        # Re-read the row: the object a runner hands us was fetched before
        # claim_task moved it to RUNNING, so its status is stale, and a
        # reviewer left RUNNING here trips a spurious crash recovery later.
        fresh = db.get_task(reviewer_task.id) or reviewer_task
        if fresh.status not in (TaskStatus.PENDING, TaskStatus.SKIPPED):
            db.update_task_status(reviewer_task.id, TaskStatus.PENDING)
    _record(db, spec, impl_task, failure, "charge", 0)
    logger.info("spec %s: implementer charged for %s (%s) — rotating "
                "(attempt %d/%d)", spec.id, failure.cls.value, failure.source,
                impl_task.retry_count + 1, max_retries)
    return Disposition("charge", failure)
