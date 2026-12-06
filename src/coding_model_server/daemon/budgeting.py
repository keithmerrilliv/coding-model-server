"""Prompt budgets: each role's window, reasoning reserve and the fit check that picks the agent.

Moved out of orchestrator_daemon.py (DEV-1007).
"""
from __future__ import annotations

import logging
from coding_model_autonomous import (
    Database,
)
from coding_model_autonomous.models import Spec
from coding_model_autonomous import (
    settings,
)
from coding_model_autonomous.retry_policy import (
    rotation as _implementer_rotation,
    record_reroute,)
from coding_model_autonomous import context as _context

logger = logging.getLogger("orchestrator")


# DEV-630: an agent name the config does not know used to get no window and
# no reasoning reserve silently, which switches the DEV-633 fit check off for
# that dispatch. Warn by name — once per name, the lookup runs per dispatch.
_UNKNOWN_AGENTS_WARNED: set = set()


def _agent_model_config(agent: str, what: str) -> "dict | None":
    """*agent*'s model_config, or None (with one warning) when the config
    has no such agent."""
    from coding_model_server.config import Config
    name = Config.AGENT_ALIASES.get(agent, agent)
    try:
        return Config.AGENTS[name]["model_config"]
    except Exception as exc:
        if agent not in _UNKNOWN_AGENTS_WARNED:
            _UNKNOWN_AGENTS_WARNED.add(agent)
            logger.warning("allocator: agent %r is not in the config (%s: %s) "
                           "— its %s is unknown and the DEV-633 prompt fit "
                           "check is NOT armed for dispatches to it (DEV-630)",
                           agent, type(exc).__name__, exc, what)
        return None


def _agent_ctx_limit(agent: "str | None") -> "int | None":
    """Context window (n_ctx) for *agent*, or None when unknown."""
    if not agent:
        return None
    cfg = _agent_model_config(agent, "context window")
    if cfg is None:
        return None
    try:
        return int(cfg["n_ctx"])
    except Exception as exc:
        logger.warning("allocator: agent %r has no readable n_ctx (%s) — the "
                       "DEV-633 prompt fit check is NOT armed for it (DEV-630)",
                       agent, exc)
        return None


_REASONING_BUDGET_ARG = "--reasoning-budget"


def _agent_reasoning_reserve(agent: "str | None") -> int:
    """Tokens *agent*'s server spends reasoning BEFORE the completion.

    DEV-616 caps Qwen3.8's reasoning with ``--reasoning-budget``; those
    tokens live in the same window as the prompt and the completion, so the
    allocator reserves them alongside max_tokens. An agent without the flag
    reserves nothing — the same sum as before this existed.
    """
    if not agent:
        return 0
    cfg = _agent_model_config(agent, "reasoning reserve")
    if cfg is None:
        return 0
    args = list(cfg.get("server_extra_args") or [])
    if _REASONING_BUDGET_ARG not in args:
        return 0  # no flag: nothing to reserve, the ordinary case
    try:
        return int(args[args.index(_REASONING_BUDGET_ARG) + 1])
    except Exception as exc:
        logger.warning("allocator: agent %r carries %s but its value could "
                       "not be read (%s) — no reasoning reserve is taken "
                       "(DEV-630)", agent, _REASONING_BUDGET_ARG, exc)
        return 0


def _prompt_budget(spec_id: str, role: str, *, fixed_chars: int,
                   completion_tokens: int, agent: "str | None",
                   sections: "list[_context.Section] | tuple" = (),
                   candidates: "list[str] | tuple" = (),
                   ) -> "_context.Allocation":
    """The one sum (DEV-633): every section against the destination window.

    ``fixed_chars`` is what the prompt costs with the file sections empty —
    the caller measures it by building the message that way, so the figure
    is exact rather than another estimate.
    """
    # No pick means call_agent will resolve the role's default, so budget
    # against THAT window — an unresolved agent has no window and would skip
    # the sum entirely.
    agent = agent or settings.role_to_agent(role)
    return _context.plan_dispatch(
        spec_id, role=role, sections=sections, fixed_chars=fixed_chars,
        completion_tokens=completion_tokens, agent=agent,
        candidates=candidates, window_of=_agent_ctx_limit,
        reserve_of=_agent_reasoning_reserve)


def _message_chars(messages: list) -> int:
    return sum(len(m.get("content") or "") for m in messages
               if isinstance(m, dict))


def _attempt_chars(attempt: dict) -> str:
    """A synthesis attempt's cost in the prompt, as a string the allocator can
    measure. Only the length is ever read — the content is rebuilt by
    ``build_synthesis_message`` from the attempt dict itself."""
    n = len(attempt.get("test_summary") or "")
    n += sum(len(c) + len(path) for path, c
             in (attempt.get("files") or {}).items())
    return " " * n


def _note_budget(tally: "dict | None", alloc: "_context.Allocation",
                 completion_tokens: int) -> None:
    """Record what the largest call of this attempt needed from a window, in
    the allocator's units: its prompt estimate plus the completion reserve.
    The next attempt's choose_agent judges fit from this, so the agent it
    plans is one the allocator will accept (DEV-843)."""
    if tally is None:
        return
    needed = alloc.prompt_tokens + completion_tokens
    tally["budget_needed_tokens"] = max(tally.get("budget_needed_tokens", 0),
                                        needed)


def _ctx_capable_agent(spec_id: str, agent: "str | None", messages: list,
                       completion_tokens: int,
                       tally: "dict | None" = None) -> "str | None":
    """DEV-624's fit check, now the allocator's (DEV-633).

    For the dispatch sites whose prompt has no droppable file section — the
    manifest and per-file calls, the synthesis repair — the whole prompt is
    fixed, so the only lever is which window it goes to. The architect's
    complexity recommendation and the retry rotation are both context-blind:
    run 19 rotated a 152K-token prompt onto moe_implementer's 116K window,
    and run 21 v2's architect recommended fast_implementer (64K) for a 75K
    prompt. Escalate to the first rotation agent that holds prompt +
    completion + reasoning; when none does, :class:`PromptTooLarge` reaches
    the caller and parks the task, instead of the old "dispatch to the
    largest and let the server answer with a 413" — five wasted round-trips
    to learn what the sum already said.
    """
    alloc = _prompt_budget(spec_id, "implementer",
                           fixed_chars=_message_chars(messages),
                           completion_tokens=completion_tokens, agent=agent,
                           candidates=_implementer_rotation())
    _note_budget(tally, alloc, completion_tokens)
    return alloc.agent


def _note_reroute(db: Database, spec: Spec, task, planned: "str | None",
                  dispatched: "str | None") -> None:
    """The fit check moved the dispatch: amend the attempt's record so the
    agent on ATTEMPT_PLANNED is the one that ran (DEV-676). Instrumentation —
    a failure here changes nothing about the dispatch, and says so."""
    if not dispatched or task is None:
        return
    try:
        payload = record_reroute(db, spec.id, task, dispatched)
        if payload is not None:
            db.update_task_agent(task.id, dispatched)
            logger.info("spec %s: attempt %d rerouted — %s", spec.id,
                        task.retry_count, payload["rationale"])
    except Exception as exc:
        logger.warning("spec %s: reroute not recorded (%s: %s) — ATTEMPT_PLANNED "
                       "still names the planned agent for attempt %d (DEV-676)",
                       spec.id, type(exc).__name__, exc, task.retry_count)
