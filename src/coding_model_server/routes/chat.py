"""The /v1/chat/completions route and its prompt-assembly helpers.

This is the hot path: backpressure admission, agent-config lookup, few-shot
injection, token budgeting, model swap, and streaming vs sync dispatch.
Singletons (llama_server_manager, chat_admission) come from runtime.
"""
import asyncio
import logging
import os
import threading
import time
from contextlib import nullcontext
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from requests import exceptions as http_requests_exceptions
from starlette.background import BackgroundTask

from coding_model_server.config import Config
from coding_model_server.metrics import request_metrics
from coding_model_server.llama_server import (
    InsufficientVramError,
    ModelBusyError,
    UpstreamCancel,
)
from coding_model_server.runtime import chat_admission, llama_server_manager, verify_admin_key
from coding_model_server.schemas import ChatCompletionRequest, ChatMessage
from coding_model_server.spec_requests import HEADER, spec_requests

logger = logging.getLogger(__name__)

router = APIRouter()

# Below this many output tokens a completion is useless to every caller we
# have — the marker/YAML formats can't even open and close. Overflow used to
# clamp the budget to as little as 1 token and let generation proceed: the
# caller got a silently truncated stub, the parser failed, and a full retry
# rotation burned on a request that could never succeed (DEV-195).
MIN_COMPLETION_TOKENS = int(os.getenv("CODING_MODEL_MIN_COMPLETION_TOKENS", "16"))


class PromptTooLargeError(ValueError):
    """The prompt leaves less than a minimally useful output budget."""


def _maybe_inject_few_shot(request: ChatCompletionRequest, agent_config: dict) -> None:
    """Prepend Config.FEW_SHOT to request.messages for short executor convos.

    Skipped when:
    - non-executor agent (architect/reviewer/etc. don't need marker examples)
    - >4 messages (real history is teaching the format already)
    - native tools requested (few-shot teaches markers, conflicts with schema)
    - client supplied its own system message (autonomous flows use strict
      <<<YAML>>>/<<<DESIGN>>>/<<<FILE:>>> formats; marker examples collide)
    """
    client_has_system = (
        bool(request.messages) and request.messages[0].role == "system"
    )
    if not (agent_config.get('executor') and Config.FEW_SHOT
            and len(request.messages) <= 4 and not request.tools
            and not client_has_system):
        return
    few_shot_msgs = [ChatMessage(role=m['role'], content=m['content']) for m in Config.FEW_SHOT]
    request.messages = few_shot_msgs + list(request.messages)


def _stable_budget_figure(clamped_max: int) -> int:
    """Round the advertised budget DOWN to a coarse bucket (DEV-409).

    The exact clamp shifts with every prompt's length, and the figure is
    interpolated into the system prompt — so consecutive agent calls were
    never byte-identical and llama-server's prefix cache died at the first
    differing token, re-prefilling everything after it. Coarse floor-rounded
    buckets keep the text stable across similar-sized calls. Floor, never
    ceiling: the text must not promise more tokens than the real clamp
    (which still governs max_tokens exactly).
    """
    if clamped_max < 512:
        return clamped_max
    granularity = 4096 if clamped_max >= 8192 else 512
    return (clamped_max // granularity) * granularity


def _guidance_token_cost(guidance: str, tokenize_fn=None,
                         req_id: str = "req_unknown") -> int:
    """Token cost of the budget guidance appended to the prompt.

    The guidance is only built *after* the clamp runs (it needs the clamped
    figure to interpolate), so its cost has to be reserved up front or the
    clamp hands those tokens to the output and the prompt overruns n_ctx.
    The interpolated number shifts the length by a token or two — measure
    with a worst-case value so the reserve is never short. The trailing +1
    covers the newline that joins it to the prompt.

    ``guidance`` is whichever variant this caller will actually get — the two
    differ in length, so reserving for the wrong one under-counts.
    """
    text = guidance.format(available_tokens=999999)
    if tokenize_fn is not None:
        try:
            return tokenize_fn(text) + 1
        except Exception as e:
            logger.warning(
                "[%s] tokenize round-trip failed for budget guidance (%s)"
                " — falling back to chars/2.5", req_id, e,
            )
    return int(len(text) / 2.5) + 1


def _estimate_and_clamp_tokens(system_prompt: str, messages: List[ChatMessage],
                               n_ctx: int, max_tokens: int,
                               tokenize_fn=None, reserve: int = 0,
                               req_id: str = "req_unknown") -> tuple[int, int]:
    """Estimate prompt tokens and return (est_prompt_tokens, clamped_max_output).

    ``reserve`` is tokens the caller will append to the prompt *after* this
    returns (the budget guidance). They are counted against n_ctx here; the
    clamp leaves no headroom of its own, so anything unreserved is handed to
    the output and overruns the window.

    Two paths:
    - If ``tokenize_fn`` is supplied (a callable str → int that round-trips
      to llama-server's /tokenize endpoint), we ask the model's actual
      tokenizer. This is exact for the message contents and cached for
      stable prefixes (system prompt, few-shot). A small per-turn fudge
      covers chat-template wrappers we can't probe directly.
    - On any /tokenize failure, OR when the manager isn't given, fall back
      to chars/2.5 — closer to reality on code/CJK than chars/3.5. The
      estimator is intentionally pessimistic; underestimating overshoots
      the budget and silently truncates mid-stream.

    Raises PromptTooLargeError (→ HTTP 413) when the prompt leaves less
    output room than the caller could possibly use — either what they asked
    for or MIN_COMPLETION_TOKENS, whichever is smaller (DEV-195).
    """
    if tokenize_fn is not None:
        try:
            content_tokens = (
                (tokenize_fn(system_prompt) if system_prompt else 0)
                + sum(tokenize_fn(m.content or '') for m in messages)
            )
            # Per-turn template overhead — chatml uses <|im_start|>{role}\n
            # ... <|im_end|>\n which is ~7 tokens per turn including the
            # system turn. Round up; a few extra is cheaper than overflow.
            template_overhead = 8 * (len(messages) + 1)
            est = content_tokens + template_overhead + reserve
            _require_output_budget(est, n_ctx, max_tokens)
            return est, min(max_tokens, n_ctx - est)
        except Exception as e:
            if isinstance(e, PromptTooLargeError):
                raise
            logger.warning(
                "[%s] tokenize round-trip failed (%s) — falling back to chars/2.5",
                req_id, e,
            )
    est_prompt_chars = (
        len(system_prompt)
        + sum(len(m.content or '') for m in messages)
    )
    est_prompt_tokens = int(est_prompt_chars / 2.5) + reserve
    _require_output_budget(est_prompt_tokens, n_ctx, max_tokens)
    return est_prompt_tokens, min(max_tokens, n_ctx - est_prompt_tokens)


def _require_output_budget(est_prompt_tokens: int, n_ctx: int,
                           max_tokens: int) -> None:
    """413 instead of a silently useless completion budget.

    The floor is min(requested max_tokens, MIN_COMPLETION_TOKENS): a caller
    who explicitly asked for fewer tokens than the default floor is served
    if we can deliver what they asked for. The error text deliberately
    contains "exceed context window" — the interactive client's
    _is_context_error matcher keys on that phrase and responds by trimming
    history and retrying, which is exactly the right recovery.
    """
    available = n_ctx - est_prompt_tokens
    needed = min(max_tokens, MIN_COMPLETION_TOKENS)
    if available < needed:
        raise PromptTooLargeError(
            f"prompt (~{est_prompt_tokens} tokens incl. template overhead) "
            f"would exceed context window: n_ctx={n_ctx} leaves "
            f"{max(available, 0)} tokens for output, below the minimum "
            f"useful completion of {needed}. Trim the history or use an "
            f"agent with a larger n_ctx."
        )


def _compute_budget(effective_system: str,
                    messages: List[ChatMessage], n_ctx: int, max_tokens: int,
                    guidance_text: str, tokenize_fn, req_id: str) -> tuple[int, int]:
    """Reserve the guidance cost and estimate+clamp the prompt budget.

    Bundles the two tokenize-driven steps so the whole thing can run in one
    ``asyncio.to_thread`` hop. Each ``tokenize_fn`` call is a synchronous
    ``requests.post`` to llama-server's /tokenize; on the event-loop thread they
    jittered every concurrent stream and could stall up to 5s when the child was
    busy (DEV-113). Pure string formatting stays on the caller.
    """
    guidance_reserve = _guidance_token_cost(guidance_text, tokenize_fn, req_id)
    return _estimate_and_clamp_tokens(
        effective_system, messages, n_ctx, max_tokens,
        tokenize_fn=tokenize_fn, reserve=guidance_reserve, req_id=req_id,
    )


def _once(fn):
    """Wrap ``fn`` so repeated (or concurrent) calls run it exactly once.

    The stream-teardown release is attached to two hooks that can both fire
    for the same request; without this guard a double release would free a
    slot some other request still holds.
    """
    lock = threading.Lock()
    called = False

    def call():
        nonlocal called
        with lock:
            if called:
                return
            called = True
        fn()

    return call


def _watch_for_error_chunk(inner, seen_error):
    """Pass chunks through, flagging in-band SSE error frames (DEV-168).

    proxy_stream reports upstream failures as ``data: {"error": ...}``
    inside a 200 response, so without this the metrics layer files them as
    successes — the error sparkline misses exactly the failures that matter.
    """
    for chunk in inner:
        if not seen_error[0] and chunk.startswith('data: {"error"'):
            seen_error[0] = True
        yield chunk


def _release_slot_on_stream_finish(inner, release_once):
    """Wrap a streaming chat-completion generator so ``release_once`` fires
    when the stream terminates — normal EOF, exception, or client disconnect
    (which closes the iterator and raises GeneratorExit through the for-loop).

    This alone is not enough: a sync generator that is never iterated never
    enters the ``try``, and close() on an unstarted generator skips the
    ``finally`` entirely. A client disconnect already queued when the
    response starts cancels the stream before its first iteration — exactly
    what a client timeout during a loop-blocking swap produces — so the
    caller ALSO attaches ``release_once`` as the response's background task,
    which Starlette runs on the cancelled path (DEV-117).
    """
    try:
        for chunk in inner:
            yield chunk
    finally:
        release_once()


def _spec_was_cancelled(raw_request: Request, spec_id: str) -> HTTPException:
    """409, which the orchestrator does not try again."""
    raw_request.state.error_category = "4xx_spec_cancelled"
    return HTTPException(status_code=409, detail=f"spec {spec_id} was cancelled")


@router.post("/v1/chat/completions", dependencies=[Depends(verify_admin_key)])
async def chat_completions(request: ChatCompletionRequest, raw_request: Request):
    """Handle chat completion requests (OpenAI-compatible)"""
    # Tag this request for the metrics middleware so the dashboard can
    # split per-endpoint KPIs by agent (architect vs reviewer vs … all
    # have very different latency profiles; one averaged line is useless).
    raw_request.state.metric_subkey = request.model
    # DEV-504: the in-flight row carries the agent from the first instant.
    _token = getattr(raw_request.state, "metrics_token", None)
    if _token is not None:
        request_metrics.retag(_token, subkey=request.model)
    req_id = getattr(raw_request.state, "req_id", "req_unknown")

    # A cancelled spec gets no model, also when its request was waiting for the
    # card: each round of that wait is a new request.
    spec_id = raw_request.headers.get(HEADER)
    if spec_id and spec_requests.is_cancelled(spec_id):
        raise _spec_was_cancelled(raw_request, spec_id)

    # Backpressure: reject early if we're already at capacity. Done before
    # any expensive setup so a retry storm doesn't spend cycles building
    # prompts only to block on the manager lock.
    try:
        chat_admission.admit_or_503()
    except HTTPException:
        raw_request.state.error_category = "5xx_overload"
        raise
    # `slot_held` tracks whether we still own the admission slot at function
    # exit. Streaming responses transfer ownership to the wrapper generator
    # so the slot is released only when the stream finishes.
    slot_held = True
    # `reservation_held` tracks the manager's in-flight slot, reserved inside
    # ensure_running under _swap_lock (DEV-116). Like the admission slot, the
    # streaming path hands it to the stream-teardown hook.
    reservation_held = False
    try:
        model_name = Config.resolve_agent(request.model)
        if model_name not in Config.AGENTS:
            raw_request.state.error_category = "4xx_unknown_model"
            raise HTTPException(
                status_code=404,
                detail=f"Model '{request.model}' not found. Available models: {', '.join(Config.AGENTS.keys())}"
            )

        agent_config = Config.AGENTS[model_name]
        # Swap in the tools-aware system prompt when the request supplies a
        # tools array AND the agent has a variant defined. Marker docs in the
        # default prompt collide with the OpenAI tools schema and produce
        # malformed marker/native hybrids if both arrive together.
        if request.tools and agent_config.get('system_prompt_native_tools'):
            system_prompt = agent_config['system_prompt_native_tools']
        else:
            system_prompt = agent_config['system_prompt']

        _maybe_inject_few_shot(request, agent_config)
        # Jinja template variables (DEV-556). The agent carries the default so
        # the roster holds the decision — an entry can pin enable_thinking off
        # for a GGUF another entry serves with it on — and an explicit request
        # value wins, so a caller can override per call without a second entry. Both
        # unset sends nothing, which is what every request did before this.
        chat_template_kwargs = (request.chat_template_kwargs
                                or agent_config.get('chat_template_kwargs'))
        model_config = agent_config['model_config']
        # `_build_openai_messages` drops the agent system prompt whenever the
        # client supplies its own, so the budget guidance is folded into the
        # caller's system message below instead.
        client_has_system = (
            bool(request.messages) and request.messages[0].role == "system"
        )
        # ensure_running holds _swap_lock across a SIGTERM wait, a VRAM-release
        # poll, and a /health loop that time.sleeps — up to ~140s of blocking
        # work. On the event-loop thread that freezes the whole process:
        # /health times out, the dashboard hangs, and every other in-flight SSE
        # stream stalls mid-token. Offload it like proxy_sync below.
        #
        # reserve_slot=True closes the TOCTOU between "the right model is up"
        # and the proxy actually POSTing to it: without the reservation,
        # another agent's ensure_running in that gap saw no active requests
        # and swapped the child, so this request's stream silently received
        # the other model's output (DEV-116).
        # agent_id is the RESOLVED name (DEV-156): aliases used to give the
        # same underlying agent several VRAM-footprint records, so a good
        # measurement under one name never corrected a bad one under another.
        await asyncio.to_thread(
            llama_server_manager.ensure_running, model_config,
            agent_id=model_name, reserve_slot=True,
        )
        reservation_held = True

        n_ctx = model_config.get('n_ctx', 32768)
        # Estimate what actually reaches llama-server. When the client sends
        # its own system message, _build_openai_messages drops the agent
        # prompt off the wire, so it is not counted here.
        effective_system = "" if client_has_system else system_prompt
        # The budget guidance ships either way, but it can't ride the agent
        # system prompt when that prompt is about to be dropped — which is the
        # case for every programmatic caller (the whole autonomous pipeline).
        # Those callers got no guidance at all until this branch existed, i.e.
        # the agents whose truncation the budget machinery exists to prevent
        # were the only ones never told to budget. A second system message is
        # not an option (strict Jinja templates reject it — see
        # _build_openai_messages), so the core block is folded into the
        # caller's own system message below, after the clamp resolves.
        guidance_text = (
            Config.TOKEN_BUDGET_GUIDANCE_CORE if client_has_system
            else Config.TOKEN_BUDGET_GUIDANCE
        )
        # Both steps round-trip to /tokenize (synchronous requests.post); run
        # them off the event loop so concurrent streams don't jitter (DEV-113).
        est_prompt_tokens, clamped_max = await asyncio.to_thread(
            _compute_budget,
            effective_system, request.messages, n_ctx,
            request.max_tokens, guidance_text, llama_server_manager.tokenize, req_id,
        )
        budget_guidance = guidance_text.format(
            available_tokens=_stable_budget_figure(clamped_max))
        if client_has_system:
            # Append, so the caller's task prompt still leads and the marker
            # formats it depends on (<<<YAML>>>, <<<DESIGN>>>, <<<FILE:>>>)
            # keep their position. Still exactly one system message on the wire.
            # A null system message is valid, and is not the text "None".
            caller_system = request.messages[0].content
            request.messages[0].content = (
                f"{caller_system}\n{budget_guidance}" if caller_system else budget_guidance
            )
            augmented_system = system_prompt  # dropped downstream; kept for clarity
        else:
            augmented_system = f"{system_prompt}\n{budget_guidance}"

        logger.info(
            "[%s] chat_completions agent=%s stream=%s est_prompt=%d budget=%d n_ctx=%d",
            req_id, request.model, request.stream,
            est_prompt_tokens, clamped_max, n_ctx
        )

        if request.stream:
            upstream_cancel = UpstreamCancel()
            inner = llama_server_manager.proxy_stream(
                request.messages, augmented_system, request.model,
                clamped_max, request.temperature, model_config=model_config,
                est_prompt_tokens=est_prompt_tokens,
                tools=request.tools, tool_choice=request.tool_choice,
                parallel_tool_calls=request.parallel_tool_calls,
                chat_template_kwargs=chat_template_kwargs,
                req_id=req_id, reserved=True,
                upstream_cancel=upstream_cancel)

            stream_finished = threading.Event()
            # The middleware's sample would be header latency, not generation
            # time; defer to the teardown below (DEV-168).
            raw_request.state.defer_metrics = True
            seen_error = [False]
            stream_started = time.perf_counter()

            def _finish_stream():
                stream_finished.set()
                chat_admission.release()
                llama_server_manager.release_slot()
                # The real sample: full generation duration, and a 502 when
                # the stream carried an in-band error frame.
                try:
                    if _token is not None:
                        request_metrics.end(_token)
                    request_metrics.record(
                        "POST", "/v1/chat/completions", request.model,
                        (time.perf_counter() - stream_started) * 1000.0,
                        502 if seen_error[0] else 200,
                        "5xx_stream_error" if seen_error[0] else None,
                    )
                except Exception:
                    logger.exception("[%s] stream metrics record failed", req_id)

            async def _watch_disconnect():
                # DEV-158: the proxy worker thread blocks in a socket read
                # between SSE lines — during a long prefill that's minutes
                # with no bytes — so a client disconnect used to leave the
                # GPU finishing the whole generation for a dead client while
                # the in-flight count 503'd other agents. Poll the ASGI
                # disconnect state and cut the upstream socket promptly.
                try:
                    while not stream_finished.is_set():
                        if await raw_request.is_disconnected():
                            logger.info(
                                "[%s] client disconnected — closing upstream "
                                "llama-server stream", req_id,
                            )
                            upstream_cancel.close()
                            return
                        await asyncio.sleep(1.0)
                except asyncio.CancelledError:
                    pass

            asyncio.get_running_loop().create_task(_watch_disconnect())

            # Hand the admission slot AND the manager's in-flight reservation
            # to the stream teardown: one idempotent release, two hooks. The
            # wrapper's finally covers every path on a generator that
            # started; the background task covers a stream cancelled before
            # its first iteration, where the finally never runs and the slot
            # would leak until restart (DEV-117).
            release_once = _once(_finish_stream)
            slot_held = False
            reservation_held = False
            return StreamingResponse(
                _release_slot_on_stream_finish(
                    _watch_for_error_chunk(inner, seen_error), release_once),
                media_type="text/event-stream",
                background=BackgroundTask(release_once),
            )
        cancel = UpstreamCancel() if spec_id else None
        loop = asyncio.get_event_loop()
        try:
            with spec_requests.running(spec_id, cancel) if spec_id and cancel else nullcontext():
                return await loop.run_in_executor(
                    None,
                    lambda: llama_server_manager.proxy_sync(
                        request.messages, augmented_system, request.model,
                        clamped_max, request.temperature, model_config=model_config,
                        tools=request.tools, tool_choice=request.tool_choice,
                        parallel_tool_calls=request.parallel_tool_calls,
                        chat_template_kwargs=chat_template_kwargs,
                        req_id=req_id, reserved=True, upstream_cancel=cancel)
                )
        except http_requests_exceptions.ConnectionError:
            if spec_id and cancel and cancel.closed:
                logger.info("[%s] spec %s was cancelled: its request has ended", req_id, spec_id)
                raise _spec_was_cancelled(raw_request, spec_id) from None
            raise

    except HTTPException:
        raise
    except PromptTooLargeError as e:
        # The request could only ever produce a truncated stub (DEV-195).
        # 413 with an actionable message beats letting the parser fail
        # downstream and burning a retry rotation on a doomed request.
        logger.warning("[%s] prompt too large: %s", req_id, e)
        raw_request.state.error_category = "4xx_prompt_too_large"
        raise HTTPException(status_code=413, detail=str(e))
    except InsufficientVramError as e:
        # Pre-flight check refused the swap. Tell the client to back off
        # rather than triggering a CUDA crash loop the way 2026-05-04 did.
        logger.warning("[%s] insufficient VRAM for swap: %s", req_id, e)
        raw_request.state.error_category = "5xx_insufficient_vram"
        raise HTTPException(
            status_code=503,
            detail=str(e),
            headers={"Retry-After": "30"},
        )
    except ModelBusyError as e:
        # A swap was needed but another agent's request is mid-flight against
        # the live child. Refusing the swap protects that in-flight stream;
        # tell the client to back off and retry — same contract as the VRAM
        # refusal above. The in-flight request drains in seconds.
        logger.info("[%s] model busy, deferring swap: %s", req_id, e)
        raw_request.state.error_category = "5xx_model_busy"
        raise HTTPException(
            status_code=503,
            detail=str(e),
            headers={"Retry-After": "5"},
        )
    except FileNotFoundError as e:
        logger.error("[%s] Model file error: %s", req_id, e)
        raw_request.state.error_category = "5xx_model_missing"
        raise HTTPException(status_code=503, detail=str(e))
    except http_requests_exceptions.ConnectionError as e:
        # llama-server child died or refused the connection. The proxy
        # already tried whatever recovery it can do; surface the failure
        # category so the dashboard's error breakdown can split this from
        # generic 5xxs.
        logger.error("[%s] llama-server connection error: %s", req_id, e)
        raw_request.state.error_category = "5xx_proxy_disconnected"
        raise HTTPException(status_code=502, detail="llama-server unavailable")
    except Exception as e:
        logger.error("[%s] Error in chat_completions: %s", req_id, e, exc_info=True)
        raw_request.state.error_category = "5xx_internal"
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        # Sync path + early-exit error paths release here. The streaming
        # path sets both flags False after handing its slots to the stream
        # teardown hook, so this becomes a no-op.
        if reservation_held:
            llama_server_manager.release_slot()
        if slot_held:
            chat_admission.release()
