"""The agent roster: model configs (with the VRAM and speed measurements
behind each) and the agents that serve them.

Read the roster through ``Config`` (config.py), which binds every name
here: Config is the interface callers read and tests patch.
"""
import os
from pathlib import Path

from .agent_prompts import (
    _ARCHITECT_SYSTEM_PROMPT,
    _IMPLEMENTER_SYSTEM_PROMPT,
    _REVIEWER_SYSTEM_PROMPT,
    _SYNTHESIZER_SYSTEM_PROMPT,
)


# llama-server v1.1.1 (upstream 1579b0254, built with CUDA 13.2 for sm_120,
# no local patch) serves every config below. It is the first tag that knows
# the qwen4 tokenizer (74e7f4465), which Qwen4-35B-A3B needs, and it adds
# --moe-cache-cpu-share, without which an expert cache only slows a cpu_moe
# config down. Each config was measured on v0.7.0 and v1.1.1 back to back on
# 2026-12-04 (DEV-979), on the argv LlamaServerManager builds, with the
# desktop holding about 1.2 GiB (read the free figures as deltas). Decode
# tok/s, short (116-token) prompt / ~22K-token prompt, then MiB free after
# load, all without an expert cache:
#   implementer      61.2 / 60.5   1698    (v0.7.0: 62.6 / 56.3  1528)
#   ornith           67.7 / 65.9   1255    (v0.7.0: 64.5 / 60.3  1258)
#   fast_implementer 57.7 / 42.3   1394    (v0.7.0: 55.7 / 41.9  1397)
#   deep_reviewer    22.0 /  --    5616    (v0.7.0: 19.6 /  --   4747)
#   dense_architect  23.7 / 17.0    845    (v0.7.0: 24.7 / 18.1   431)
#   qwen38_architect 20.8 / 15.7   1622    (v0.7.0: 21.0 / 16.5  1188)
#   glimmer          13.1 / 11.1   1255    (v0.7.0: 13.3 / 11.3  1260)
# Prefill is 2-16% faster on every config. Decode is mixed: the reviewer
# gains 12%, while the two 27B architects lose 1-6%
# and gain ~420 MiB of headroom each (the planner's cushion doubles, DEV-941).
# Greedy output differs from v0.7.0 on eight configs and matches on glimmer.
# The reviewer's long-prompt decode reads "--" because the raw /completion
# bench returns no tokens for flashnext on a 22K source file, a bench artefact
# (DEV-934). Expert caches are set per config below, where one measured faster.


# Root for model weights. Every model config also has its own MODEL_PATH_*
# env override; this only de-personalizes the defaults (DEV-199) — derived
# from the running user's home instead of a hardcoded username, so it
# resolves identically on the deploy box.
_MODELS_ROOT = os.getenv(
    "CODING_MODEL_MODELS_ROOT", str(Path.home() / ".lmstudio" / "models")
)

# The llama-server request fields a model config's `sampling` block may set.
SAMPLING_KEYS = frozenset({"temperature", "top_p", "top_k", "min_p",
                           "presence_penalty", "frequency_penalty"})


# ============================================================================

def _create_model_config(path_env, path_default, n_gpu_layers, n_ctx=32768, n_batch=2048,
                         server_extra_args=None, logit_bias=None, type_k=8, type_v=8,
                         repeat_penalty=1.15, repeat_last_n=256, cpu_moe=False,
                         n_cpu_moe=None, n_cpu_ffn=None, n_ubatch=512, draft=None,
                         escape_in_prompt=None, sampling=None, cache_reuse=None):
    """Helper function to create standardized model configurations.

    Args:
        type_k: GGML type for KV cache keys (8=Q8_0, 2=Q4_0). Default Q8_0.
        type_v: GGML type for KV cache values (8=Q8_0, 2=Q4_0). Default Q8_0.
        repeat_penalty: Penalizes repeated tokens (1.0=off). Lower values help code generation.
        repeat_last_n: Window of recent tokens to apply repeat penalty to (256=windowed, -1=full context).
        cpu_moe: Keep ALL MoE expert weights on CPU. Allows more attention layers on GPU.
        n_cpu_moe: Keep only the first N layers' MoE experts on CPU, rest on GPU
            (llama-server --n-cpu-moe). Overrides cpu_moe when set. Lower N => more
            experts on GPU => faster decode, bounded by VRAM (KV competes for it).
        n_cpu_ffn: Keep only the first N layers' DENSE FFN weights on CPU
            (llama-server --n-cpu-ffn, 0.4.x and later). The dense counterpart
            to n_cpu_moe, but NOT the same trade: MoE experts are sparse, so
            offloading them streams a fraction of what it frees, while dense
            FFN is 100% active every token. What it buys is that attention and
            the KV cache stay on the GPU, so the CPU's share of the work stops
            growing with prompt depth. Set n_gpu_layers to cover every block
            when using it, or the two offloads compound (DEV-742).
        n_ubatch: Physical micro-batch size for prompt processing (default 512).
        draft: Optional speculative-decode draft. Dict with keys:
            path (str, required) — same-tokenizer model file
            n_gpu_layers (int, default 0)
            n_ctx (int, default same as target)
            cpu_moe (bool, default False)
            draft_max (int, default 4)
            draft_min (int, default 1)
            draft_p_min (float, default 0.75)
        sampling: Optional dict of llama-server sampling fields (keys in
            SAMPLING_KEYS) sent with every request to this model, REPLACING
            what the caller asked for. For a publisher's recommended sampling,
            which belongs to the model rather than to the call site: the
            pipeline sends temperature 0.2 to every agent and the eval 0.0.
            A model with a temperature here is sampled even by the eval, so a
            single eval run of it is one draw, not its result (DEV-989).
        cache_reuse: Minimum chunk size for llama-server's --cache-reuse, or
            None to leave the flag off. Set it only on a model whose load does
            not log "cache_reuse is not supported by this context": the hybrid
            models disable it, and the flag then does nothing (DEV-1068).
    """
    config = {
        'path': os.getenv(path_env, path_default),
        'n_gpu_layers': n_gpu_layers,
        'n_ctx': n_ctx,
        'n_batch': n_batch,
        'n_ubatch': n_ubatch,
        'type_k': type_k, 'type_v': type_v,
        'repeat_penalty': repeat_penalty,
        'repeat_last_n': repeat_last_n,
        'cpu_moe': cpu_moe,
        'n_cpu_moe': n_cpu_moe,
        'n_cpu_ffn': n_cpu_ffn,
    }
    if server_extra_args is not None:
        config['server_extra_args'] = server_extra_args
    if logit_bias is not None:
        config['logit_bias'] = logit_bias
    if escape_in_prompt:
        # {literal: replacement} applied to every message's text before the
        # request leaves the server (DEV-934).
        config['escape_in_prompt'] = dict(escape_in_prompt)
    if draft is not None:
        config['draft'] = draft
    if cache_reuse is not None:
        config['cache_reuse'] = cache_reuse
    if sampling:
        # A misspelt key would reach llama-server as an unknown field and be
        # ignored, so the model would quietly run at the caller's sampling.
        unknown = set(sampling) - SAMPLING_KEYS
        if unknown:
            raise ValueError(f"{path_env}: unknown sampling key(s) {sorted(unknown)}; "
                             f"allowed: {sorted(SAMPLING_KEYS)}")
        config['sampling'] = dict(sampling)
    return config



def _create_agent_config(description, system_prompt, model_config, executor=False,
                         system_prompt_native_tools=None,
                         chat_template_kwargs=None):
    """Helper function to create standardized agent configurations.

    ``system_prompt_native_tools`` is an optional alternative system prompt that
    the chat handler swaps in when the request carries an OpenAI ``tools``
    array. Use it to drop marker-format guidance for tools that have been
    migrated to native function-calls (otherwise the marker docs collide with
    the schema and the model emits malformed hybrids).

    ``chat_template_kwargs`` is forwarded to llama-server's Jinja renderer, so
    a hybrid template's conditionals can be set per AGENT rather than per call
    site — most importantly ``{'enable_thinking': False}`` (DEV-556). Two agents
    may then share one GGUF and differ only in whether the template opens a
    reasoning block, which is what makes the thinking-on/off head-to-head a
    plain roster comparison with no model swap.

    Omitted by default: absent the key the payload is byte-identical to what
    the server sent before this existed, so every agent keeps the template's
    own default until one deliberately opts out. Requires ``--jinja`` on the
    model (llama-server ignores it otherwise).
    """
    config = {
        'description': description,
        'system_prompt': system_prompt,
        'model_config': model_config,
    }
    if executor:
        config['executor'] = True
    if system_prompt_native_tools is not None:
        config['system_prompt_native_tools'] = system_prompt_native_tools
    if chat_template_kwargs:
        config['chat_template_kwargs'] = dict(chat_template_kwargs)
    return config


# ============================================================================
# Configuration
# ============================================================================


# ── Shared model configs ──
# FAST: Lightweight Q4_K_M for quick implementation tasks.
# Migrated 2026-04-30 from llama_cpp (ngl=26, 262K Q4_0 KV) to llama_server
# + cpu_moe. Headroom from cpu_moe redirected to KV-quant upgrade per
# feedback_kv_quant_preference: traded 262K Q4_0 → 196K Q8_0.
#
# 2026-05-04: ub reduced 4096 → 3584. At ub=4096 llama-server projected
# 15,312 MiB needed / 14,933 free post-dense_architect-swap → cudaMalloc
# OOM, ~400 MiB short. ub=3584 saves ~819 MiB compute buffer (1.6 MiB/
# ub × 512), giving ~400 MiB safety margin against fragmentation. Cost:
# ~12% prefill batch reduction; on a "fast" implementer that already
# rotates first in the chain, prefill speed isn't the binding factor —
# OOM-free swap is.
# Expert-offload tuned 2026-06-03: --cpu-moe (all experts on CPU) was decode-
# bound on the AVX2 CPU. Trading 192K->64K context frees VRAM to push 24 of 48
# expert layers onto the RTX 5080 via n_cpu_moe=26 — measured +59% decode
# (37 -> ~59 tok/s) at 64K with ~1.5 GB VRAM headroom (-ncmoe 24 = +70% but
# only 0.85 GB free). See project_llama_server_build_perf.
_MOE_30B_FAST = _create_model_config(
    'MODEL_PATH_30B_FAST',
    f'{_MODELS_ROOT}/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF/Qwen3-Coder-30B-A3B-Instruct-Q4_K_M.gguf',
    49, 65536, 3584,
    server_extra_args=['--chat-template', 'chatml'],
    logit_bias=[[151657, -100.0], [151658, -100.0]],
    cpu_moe=True, n_cpu_moe=26, n_ubatch=3584,
    cache_reuse=256,
)

# Retired 2026-12-28 (DEV-1043): _MOE_80B_Q8 (Qwen3-Coder-Next Q8_0, 80B/3B at
# 256K) backed `deep_implementer`, the only implementer past 64K. Qwen4 and
# Ornith at 128K and 192K hold all but the largest prompts at a similar decode
# rate, on models that pass more of the golden set: 40 of 87 for this one
# against 48 for `implementer` on 2026-12-09, and 0 of 6 on the two cases whose
# files need the larger window.

# Retired 2026-07-14: _MOE_480B_LITE (the 480B at IQ1_M, ~1.7 bpw) backed a
# `lite_architect` agent that existed to be the *fast* architect. It wasn't.
# Measured A/B against ULTRA (median of 3, llama.cpp's own timings):
#   architect      Q2_K_XL  180.3 GB   6.38 tok/s decode   14,456 MiB VRAM
#   lite_architect IQ1_M    149.7 GB   6.80 tok/s decode   14,206 MiB VRAM
# Decode here is bandwidth-bound on 35B active experts crossing DDR5, so a
# 17% smaller model should have decoded ~20% faster. It managed 6.6% — the
# IQ1 kernel ate two thirds of the win (REPACK covers Q4_0/Q4_K/IQ4_NL, not
# IQ1_M). Paying a 2.7 -> 1.7 bpw quality cliff, on the one agent whose whole
# job is reasoning quality, to buy 0.42 tok/s that no human perceives.
# The GGUF is still on disk; restore this block and the agent entry if you
# ever want the 30 GB of RAM headroom back (180.3 GB leaves only ~8 GB free).
# The real lever is fewer ACTIVE params, not fewer bits — but NOT via the
# 397B-A17B this once pointed at: that model was already retired for quality
# (DEV-93), and the only local copy is IQ1_M anyway. The fewer-active-params
# model that actually won is dense_architect (Qwen3.6-27B); see DEV-93 and the
# note on _MOE_480B_ULTRA for where that lever really lives.

# Retired 2026-07-14 (DEV-99): _MOE_480B_ULTRA (Qwen3-Coder-480B-A35B Q2_K_XL,
# ~180 GB on disk, 35B active) backed the interactive `architect`. It LOST the
# quality eval this note (and DEV-93) always flagged as the open question:
# dense_architect (Qwen3.6-27B) beat it 4-2 (0 ties) on 6 architect-shaped
# design / decomposition / trade-off / failure-analysis tasks, blind and
# counterbalanced, judged by Claude via the Claude Agent SDK (DEV-98). Every
# verdict held under order-swap. The 480B's only 2 wins were the most
# multi-part prompts, and the judge scored those on COVERAGE, not reasoning —
# the 27B ran out of a fixed 1400-token eval budget while comparable on core
# correctness/insight. So the 480B bought slower, VRAM-hungrier completeness
# under a tight budget, not better design. `architect` now points at
# _DENSE_27B: ~1.7x decode (6.3 -> 10.8 tok/s, DEV-95), 1/10th the VRAM
# (168 -> 16.8 GB, ~150 GB RAM reclaimed), 4x the context (32K -> 128K).
#
# Do NOT re-point `architect` back at the 480B without a fresh eval that beats
# this one: both signals we have favor the 27B — this head-to-head, and
# SWE-bench Verified (Qwen3.6-27B 77.2 vs the retired 397B's 76.2, commit
# d2dd54a7). The GGUF is still on disk and scripts/download_models.py still
# lists it; to restore, re-add the agent entry and this config:
#   _MOE_480B_ULTRA = _create_model_config(
#       'MODEL_PATH_480B_ULTRA',
#       '.../Qwen3-Coder-480B-A35B-Instruct-UD-Q2_K_XL-00001-of-00004.gguf',
#       63, 32768, 4096,
#       server_extra_args=['--chat-template', 'chatml', '--swa-full'],
#       logit_bias=[[151657, -100.0], [151658, -100.0]],
#       cpu_moe=True, n_ubatch=4096)
# Restore caveats that cost time to learn:
#   * KV layout: native ctx 262144 is unreachable on a 16 GB GPU (8 KV heads x
#     62 layers x 64 head_dim => 33 GB Q8_0 at 256K); 32K was the largest ctx
#     where Q8_0 KV still fit (feedback_kv_quant_preference).
#   * Spec-decode does NOT help it: a Coder-30B-A3B Q4_K_M draft regressed
#     decode ~18% via CPU mem-BW contention (2026-05-03, DEV-96).
#   * The 397B-A17B is NOT a faster substitute (DEV-93): retired for quality,
#     and the only local copy is IQ1_M (no REPACK path, lands below 76.2).

# ── Qwen3.8-Flash-Next: the reviewer rung (deep_reviewer, synthesizer) ──

# QWEN3.8-FLASH-NEXT UD-Q4_K_XL — the reviewer rung since DEV-935 (2026-10-21),
# replacing Qwen3.5-122B-A10B Q4_K_M, which it beat 4-1-1 (DEV-930) and
# 5-2-1 of 8 with every task judged (DEV-934) on the blind reviewer eval, at
# about twice the tokens and 1.6x the wall per review; Keith took quality
# over cost. 125B MoE (512 experts, 10 used, 640-wide) plus a 51B n-gram
# embedding table, 6B active per token; arch qwen4exp, 48 blocks,
# full_attention_interval=4 so 12 blocks keep a KV cache (2 KV heads) and 36
# hold DeltaNet state; 262144 native context. Served by llama-server v1.1.1
# (the qwen4exp fix #29751 and its MTP #29761 arrived in v0.7.0).
# Licence is qwen-community-1.0, not Apache; Keith accepted it 2026-10-21 for
# this non-commercial use.
#
# Rung: all blocks on the GPU with the experts on the CPU, at a 128K window
# and Q8_0 KV (12 KV blocks of 2 heads, so the window is cheap). Measured
# 2026-10-21 on v0.7.0: 11,166 MiB used, 4,674 free after a short generation
# (v0.5.0: 12,267 used, 3,572 free), 111 GB mmapped from page cache in under
# a minute, 24.4 tok/s on the short prompt against the 122B's 20.6, and the
# same wall at depth through the chat path (76 s vs 72 s on a 25K-token
# prompt). The native 256K window is affordable here if a prompt ever needs
# it. MTP: the repo ships separate draft files (MTP/*.gguf); not wired until
# draft-mtp for qwen4exp is confirmed on this build, so that speed is a floor.
#
# Known fault, DEV-930 (cause found 2026-10-21; mitigations DEV-934): with
# thinking on, the model emits EOS inside its <think> block when it is about
# to write a think-tag token as quoted text, so only prompts that mention
# <think> or </think> trigger it (this repo's own source does). The Qwen
# tokenizer makes each tag one USER_DEFINED token whatever parse_special
# says; v0.5.0 and v0.7.0 each failed 6 of 15 diagnostic calls in different
# cells, de-fanging the input rescued 3 of 4, and thinking off never failed.
# Both mitigations serve: escape_in_prompt below rewrites the two tags in
# every prompt, and the server retries a reasoning-only completion once with
# enable_thinking off (llama_server.proxy_sync). The DEV-934 eval ran 8 of 8
# with neither a 502 nor a fallback.
# Expert cache (DEV-979, v1.1.1): 3,456 MiB of the hottest experts on
# the GPU, with 95% of cache misses computed on the CPU. Measured
# back to back, 512-token decode from a cold cache: 19.9 tok/s without it,
# 22.3 with 1,728 MiB, 25.0 with 3,456 MiB (2,099 MiB free after load), all
# at a 0.95 CPU share. moe-cache-tune.py predicted 25.5 warm at 3,456.
_MOE_FLASHNEXT = _create_model_config(
    'MODEL_PATH_FLASHNEXT',
    f'{_MODELS_ROOT}/unsloth/Qwen3.8-Flash-Next-GGUF/UD-Q4_K_XL/Qwen3.8-Flash-Next-UD-Q4_K_XL-00001-of-00004.gguf',
    49, 131072, 2048,
    server_extra_args=['--jinja', '--reasoning-format', 'none',
                       '--moe-cache-mib', '3456', '--moe-cache-cpu-share', '0.95'],
    cpu_moe=True, n_ubatch=2048,
    escape_in_prompt={'<think>': '< think >', '</think>': '< /think >'},
)

# ── Qwen3.6 family (replaces Qwen3.5-35B implementer + 122B/397B architects) ──

# Qwen3.6-35B-A3B UD-Q4_K_M — the `implementer` model until 2026-12-08, when
# Qwen4-35B-A3B took the slot (DEV-1033); since then the eval-only `qwen36`.
# Where the notes below say `implementer`, they mean this model in that slot.
# Direct successor to Qwen3.5-35B-A3B (same
# MoE shape: 3B active, 35B total). Unsloth Dynamic 2.0 quant. 22.1 GB.
# Released 2026-04-16. cpu_moe puts experts on CPU, attention on GPU.
# Measurements (2026-04-24):
#   ngl=48 ctx=131K Q4_0 ub=2048 → 6,026 MiB used, 9,784 free (initial)
#   ngl=48 ctx=262K Q8_0 ub=4096 → 12,585 MiB used, 3,225 free (1st tune)
#   ngl=48 ctx=262K Q8_0 ub=5120 → 14,260 MiB used, 1,550 free (2nd tune)
#   ngl=48 ctx=262K Q8_0 ub=6144 → OOM at compute buffer alloc (CUDA -6)
#   ngl=48 ctx=262K Q8_0 ub=5632 → estimated 15,094 used / 716 free (3rd)
#   ngl=48 ctx=262K Q8_0 ub=4608 → estimated 14,427 used / 1,376 free
# Compute buffer scales 1.63 MiB/ub-unit observed 4096→5120. Pushing
# beyond ub=5632 exhausts the headroom margin; ub=6144 confirmed OOM.
#
# 2026-05-04: ub reduced 5632 → 4608. The 716 MiB free at ub=5632 sat
# below the 1,200 MiB safety floor and risked transient OOM during
# model-swap (observed in spec_fa78ca9c retry-4 deep_reviewer→implementer
# swap). ub=4608 buys ~1,670 MiB compute-buffer savings → ~1.4 GiB free,
# finally above the safety floor. Trade: ~18% prefill batch reduction.
# Expert-offload tuned 2026-06-03: 262K->64K ctx + n_cpu_moe=26 (22 of 48
# expert layers on the RTX 5080): measured +30% decode (51->66 tok/s) at 64K,
# ~1.7 GB VRAM free. See project_llama_server_build_perf.
# Re-tuned 2026-06-05 after llama-server upgrade d132f22->5343f45 (CUDA 12.8):
# the new binary is ~2.7 GB more VRAM-efficient, so n_cpu_moe=26 measured 4.4 GB
# free on 5343f45. Swept n_cpu_moe on the new binary (decode tok/s @ peak free):
#   26->68.7@4431 | 22->76.3@2575 | 20->77.8@1646 | 19->81.0@1182 | 18->83.4@719 | <=14 OOM.
# n_cpu_moe=22 is the knee: +11% decode vs 26 with 2.5 GB free (well above the
# ~1.4 GB swap floor). 21/20 add ~0 decode; 19/18 add +18/+21% but drop under the
# swap floor and risk the spec_fa78ca9c-style swap OOM.
# WAS 18 (user override 2026-06-05), on the reading that it bought +21% decode.
#
# CHANGED TO 20 (2026-07-13). Two things forced it:
#
# 1. At 18 the implementer left only ~496-570 MiB free — under _VRAM_MARGIN_MIB
#    (500), so _check_vram_or_raise refused every RELOAD. The first load in a
#    process is exempt (nothing recorded yet) and records the footprint; every
#    load after that 503'd. Since the watchdog reaps the child after IDLE_TIMEOUT,
#    the server bricked itself after ~30 min idle until restarted by hand. This
#    was not the "occasional swap-OOM retry" the note above anticipated.
# 2. The +21% was an artifact. Decode drifts up ~15% over a session (65->75 tok/s),
#    and sweeps walk N descending, so N=18 was always measured LAST, at peak warmth.
#    Order-balanced paired runs put 18-vs-20 at ~2% decode, not the 6.7% the
#    2026-06-05 sweep reported. scripts/sweep_cpu_moe.py now warms up and takes a
#    median over --reps to stop this recurring.
#
# 20 costs ~2% decode and leaves ~1500 MiB free — clears the VRAM guard AND the
# ~1.4 GB swap floor. See [[project_llama_server_child_lifecycle]].
#
# ngl 48 -> 41 (2026-07-14). The model has 40 blocks, not 48, so llama.cpp was
# silently clamping: no behaviour change, but the config, its description, and
# the README all advertised a layer count this model does not have. 41 is the
# honest spelling of "all 40 blocks + the output layer" — llama.cpp counts
# output as the 41st, the same convention as architect's ngl=63 over 62 blocks.
# NOT 40: that would leave the output layer on CPU, and it runs every token.
#
# Re-swept 2026-07-14 after DEV-94 removed the reload cliff (median of 3, warm-up
# discarded, production argv). STAYS AT 20 — the guard fix did not buy this model
# anything:
#   n_cpu_moe=24 -> 73.52 tok/s @ 3,696 MiB free
#             22 -> 77.54          @ 2,770
#             20 -> 80.73          @ 1,842   <- stays
#             18 -> 84.75          @   914
#             16 -> fails to load (SIGABRT) — the hard ceiling
# 18 is +5% decode but leaves 914 MiB, under the ~1,400 MiB swap floor, and that
# floor is not what DEV-94 fixed: it exists because of a real swap-time OOM
# (spec_fa78ca9c), which is transient contention during teardown->start, not the
# reload arithmetic. So 20 remains the honest pick for THIS model.
#
# Correction to the 2026-07-13 note above, for anyone reading it as evidence:
# at 18 this model measures 914 MiB free, not the 496-570 recorded there. On
# today's numbers the old guard would NOT have refused the reload, so that
# note's account of the brick does not reproduce as written. The brick was
# real (see DEV-94); the free-VRAM figure attached to it was not reliable.
#
# CHANGED TO 22 (2026-10-22, DEV-940). The 1,842 MiB free of the 07-14 sweep
# was gone: on llama-server v0.7.0 with the desktop holding ~1,170 MiB
# (Sunshine, a Chrome GPU process, the compositor) the rung at 20 measured
# 497 and 584 MiB free after load on two spawns, under or at the 500 MiB
# _VRAM_MARGIN_MIB that admits a RELOAD, which is the DEV-742 brick one
# desktop process away. Levers measured standalone the same night, same
# session, production argv, 64K window, free MiB after load / decode tok/s
# short / ~22K / prefill tok/s long:
#   ub 4608, moe 20 (was)   584   76.9 / 72.5 / 3,520
#   ub 4096, moe 20         736   78.2 / 72.2 / 3,101   (ubatch buys 152, not
#                                                        the ~830 the 05-04 note
#                                                        extrapolated; -12% prefill)
#   ub 4608, moe 21       1,048   75.5 / 70.7 / 3,437
#   ub 4608, moe 22       1,512   73.6 / 68.6 / 3,389   <- now
#   ub 4096, moe 21       1,200   75.2 / 70.8 / 3,156
# 22 is the one lever that clears the ~1,400 MiB swap floor on its own, at
# about 5% decode. 21 would do for the reload margin alone; the floor is the
# swap-time OOM (spec_fa78ca9c), so it wins. A larger window (DEV-937, 96K)
# was measured the same night and declined: 812 free at Q8_0 KV at this
# setting, and the 64K agents fit two thirds of implementer prompts as is.
_MOE_35B = _create_model_config(
    'MODEL_PATH_35B',
    f'{_MODELS_ROOT}/unsloth/Qwen3.6-35B-A3B-GGUF/Qwen3.6-35B-A3B-UD-Q4_K_M.gguf',
    41, 65536, 4608,
    server_extra_args=['--jinja', '--reasoning-format', 'none'],
    type_k=8, type_v=8,
    cpu_moe=True, n_cpu_moe=22, n_ubatch=4608,
    repeat_penalty=1.05,
)

# ORNITH-1.5-35B-A3B Q4_K_M (DEV-929) — eval-only challenger to `implementer`.
# Official GGUF from ornith-ai (MIT), arch qwen35moe: the same 3B/35B shape
# as _MOE_35B (40 blocks, 256 experts / 8 active), so it takes the incumbent's
# rung unchanged and the model is the only variable in the A/B. Ornith-1.0 was
# retired on the DEV-90 eval (a wash, edge to implementer; note above); 1.5
# claims a far wider gap and gets the same blind, Claude-judged test. If the
# load lands under the ~1.4 GB reload floor on v0.5.0, re-sweep n_cpu_moe
# before judging anything.
_MOE_ORNITH = _create_model_config(
    'MODEL_PATH_ORNITH',
    f'{_MODELS_ROOT}/ornith-ai/Ornith-1.5-35B-A3B-GGUF/Ornith-1.5-35B-Q4_K_M.gguf',
    41, 65536, 4608,
    # --reasoning-budget (DEV-931): the 1.5's template has no reasoning_effort,
    # only enable_thinking, and on DEV-929's moe_offload task it reasoned to the
    # 8,000-token cap four times running at temp 0 with an identical tail, so
    # the request was a 502 (DEV-617). The forced </think> at 4096 is DEV-616's
    # treatment of the 3.8; the daemon's allocator reserves the figure.
    server_extra_args=['--jinja', '--reasoning-format', 'none',
                       '--reasoning-budget', '4096'],
    type_k=8, type_v=8,
    cpu_moe=True, n_cpu_moe=20, n_ubatch=4608,
    # The publisher's sampling (DEV-989): the 35B card's "temperature=0.6,
    # top_p=0.95, top_k=20", completed by the family's precise-coding recipe
    # on the 122B card (min_p 0.0, presence_penalty 0.0, repetition_penalty
    # 1.0). Without it the model ran at the pipeline's temperature 0.2,
    # llama.cpp's min_p 0.05 and repeat_penalty 1.05.
    repeat_penalty=1.0,
    sampling={'temperature': 0.6, 'top_p': 0.95, 'top_k': 20, 'min_p': 0.0,
              'presence_penalty': 0.0},
    # Ornith-1.5's tokenizer is Qwen3.5's, so <think>/</think> are single
    # tokens (248068/248069) that a quoted tag closes early, and its native
    # <tool_call>/</tool_call> (248058/248059) replace the pipeline's markers.
    # Both showed on the 122B in DEV-979; the remedies are Flash-Next's DEV-934
    # escape and the Qwen3 rungs' token ban.
    escape_in_prompt={'<think>': '< think >', '</think>': '< /think >'},
    logit_bias=[[248058, -100.0], [248059, -100.0]],
)


# QWEN4-35B-A3B UD-Q4_K_M — the `implementer` since 2026-12-08 (DEV-1033,
# Keith's call). On golden set v1 (DEV-978) it scored 46% (37/81, interval
# 35-56%) against 41% (33/81) for Qwen3.6-35B-A3B on the same 27 cases, at a
# median 1.1 model minutes a replay against 2.7: no worse, at well under half
# the model time, which is the DEV-978 rule for taking a slot. DEV-979 had
# measured it at UD-Q4_K_XL on the 8-task blind eval (4-3-1 over the
# incumbent at 1.6x the tokens and 2.7x the wall time) and retired it on
# 2026-12-06 before that instrument existed; the full pipeline has not been
# re-measured at this quantisation. Apache-2.0, arch qwen4exp: 35B/3B MoE (41
# blocks, 256 experts / 8 used) plus an 11.5 GB per-layer token table (shard
# 2, kept on the CPU like Flash-Next's); the MTP head is not wired. Its
# template takes reasoning_effort xhigh, high (default), low or off and
# answers HTTP 500 to `medium`, so this agent passes none.
# Rung, measured on this file on v1.1.1, 2026-12-08, desktop ~0.4 GiB
# (scripts/sweep_cpu_moe.py, then a 20K-token prompt): each layer of experts
# on the GPU costs 464 MiB and buys little decode. n_cpu_moe 26 -> 2,687 MiB
# free idle and 2,229 at the lowest point of a 20K-token answer, 43 tok/s on a
# short prompt and 40 at 20K, prefill ~2,960 tok/s. 24 idles at 1,759 MiB but
# dips to 1,301 under that prompt, below the 1,400 swap floor, for +3% decode,
# so the idle figure alone would have picked a rung that does not hold. 22
# idles at 831. All experts on the CPU decodes at 41 tok/s. 26 is also where
# DEV-979's sweep of the larger UD-Q4_K_XL landed.
# Sampling is the card's thinking-mode recipe (DEV-989's rule: a publisher's
# sampling belongs to the model): temperature 1.0, top_p 0.95, top_k 20,
# min_p 0.0, presence_penalty 0.0, repetition_penalty 1.0. The DEV-979 arm ran
# at the caller's temperature and repeat_penalty 1.05.
# The tokenizer keeps Qwen3.5's ids: <think>/</think> are single tokens
# (248068/248069), so the DEV-934 escape applies, and the native
# <tool_call>/</tool_call> (248058/248059) are banned as on the other rungs.
# --reasoning-budget (DEV-1040): without it the model could think until the
# output cap, which thinking and answer share. The answer was then cut off, or
# never started and came from the thinking-off fallback, where this model loops.
_MOE_QWEN4 = _create_model_config(
    'MODEL_PATH_QWEN4',
    f'{_MODELS_ROOT}/unsloth/Qwen4-35B-A3B-GGUF/UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf',
    41, 65536, 4608,
    server_extra_args=['--jinja', '--reasoning-format', 'none',
                       '--reasoning-budget', '8192'],
    type_k=8, type_v=8,
    cpu_moe=True, n_cpu_moe=26, n_ubatch=4608,
    repeat_penalty=1.0,
    sampling={'temperature': 1.0, 'top_p': 0.95, 'top_k': 20, 'min_p': 0.0,
              'presence_penalty': 0.0},
    escape_in_prompt={'<think>': '< think >', '</think>': '< /think >'},
    logit_bias=[[248058, -100.0], [248059, -100.0]],
)

# Flint 1.1 (DEV-1033) was an eval-only challenger here from 2026-12-08 and
# was retired on 2026-12-10 under eval/DECISION_RULE.md: 25 of 81 on golden
# set v1 at 64K, and 2 of 8 at 128K with its card's 32,768 output tokens,
# where every real failure was an edit that would not apply. Its config and
# the probes behind it are in git history (dbf017b) and on the ticket.
# Ornith-1.5 is back ON EVAL as _MOE_ORNITH below (DEV-929). The 1.0 record:
# Retired 2026-07-14: _MOE_ORNITH (Ornith-1.0-35B Q4_K_M, DeepReinforce, MIT)
# backed an `ornith` agent added ON EVAL in DEV-88 to test the lab's self-
# reported SWE-bench 75.6 / Terminal-Bench 64.2 claims against `implementer`.
# It was a Qwen3.5 fine-tune of the same 3B/35B shape (40 blocks, 16 heads, 2
# KV, 256 experts / 8 active), architecturally IDENTICAL to _MOE_35B.
#
# Speed was a wash (DEV-95): 80.9 vs implementer's 75.5 tok/s decode was pure
# file-size (0.9 GB smaller), no architectural edge. Quality was the only open
# question, and DEV-90 answered it with the blind, counterbalanced eval:
#   Gemini (external judge, 5/8 tasks before its free tier rate-capped): 5 ties.
#   deep_reviewer (local Qwen3.5 judge — if biased, biased TOWARD ornith):
#     implementer 2, ornith 1, tie 5.
# No task where both judges agreed ornith won. An ornith-friendly judge still
# favored implementer 2-1 on the decisive tasks. Verdict: a wash, edge to
# implementer. A model that does not beat the incumbent is not worth a roster
# slot or 21.2 GB — the same call as lite_architect. See DEV-90.
#
# The GGUF is still on disk and scripts/download_models.py still lists it.
# To re-eval (e.g. once DEV-98's Claude judge lands), restore this block plus
# the `ornith` agent entry from this commit; the offload sweep that picked
# n_cpu_moe=18 (86.80 tok/s @ 1,544 MiB free) is in the DEV-90 removal commit.

# Qwen3.6-27B Q4_K_M — DENSE 27B model, ~16.8 GB. Released 2026-04-22.
# 65 blocks (GGUF qwen35.block_count), hybrid: full_attention_interval=4, so
# only ~16 of them keep a growing KV cache and the other 49 hold constant SSM
# state. Dense (no cpu_moe possible). 16 GB VRAM forces partial GPU offload.
# Pushed ngl 20→36→40 across two iterations.
# Measured 2026-04-24 at ngl=36: 13,513 MiB used, 2,297 free.
#
# MTP wired 2026-06-05: model -> unsloth/Qwen3.6-27B-MTP-GGUF (Q4_K_M with the
# native multi-token-prediction head embedded, +0.29 GB) + `--spec-type
# draft-mtp --spec-draft-n-max 2`. The dense 27B decodes slowly (29 of its 65
# layers ran on CPU at the old ngl=36); MTP ~doubles it. Measured on build 5343f45 with the prod
# global flags (lookup-cache + cache-reuse, no conflict): baseline 8.3 tok/s
# -> MTP 14.1 tok/s decode = ~1.7x, ~85% draft acceptance on structured output.
# ngl=36 (was 40->38->36): 1,754 free / 13.5 tok/s decode. ngl=40 OOM-tight
# (714 free); ngl=38 (1,287 free) CRASHED the autonomous architect-revision
# pass — design-review (#3) swaps back to q36 AND the larger r1 prompt
# (design + review feedback ~4.6K tok) OOM'd the prefill compute buffer
# (SIGABRT rc=-6; spec_b956e1c9, 2026-06-13 — see [[project_model_swap_oom]]).
# 36 restores the headroom that pass needs (~−0.6 tok/s decode is worth it).
#
# DEV-707, 2026-09-16 — ngl 36→46 and n_ctx 131072→65536, Keith's call. The
# window is the ONLY thing tradeable for layers on a 16 GB card whose weights
# are 15.93 GiB, and halving it buys ten. Measured on the live box, same
# 400-token architect-style prose generation each time:
#   ngl=36 @ 131072   13.69 tok/s decode @ 1,488 MiB free   (the old default)
#   ngl=41 @ 131072   16.24                @   191 MiB free
#   ngl=46 @  65536   18.72                @   884 MiB free   <- this config
#   ngl=53 @  32768   25.27                @   554 MiB free (b/ub 1024)
# At realistic depth (a 52,818-token prompt) it is 8.27 → 11.33 tok/s, and the
# prefill compute buffer survived that prompt with 684 MiB still free — the
# case the ngl=38 note above did NOT have. Two-point fit: ~259 MiB per layer,
# ~31 KiB per context token (so the 131K KV was ~4.0 GB).
# The ngl=38 crash above happened at 1,287 MiB free, which is MORE headroom
# than this config has; the difference is that its 2 GB of reclaimed KV is not
# available to the prefill buffer. If an architect revision pass SIGABRTs,
# back off to ngl=44 (~1.4 GB free) before blaming anything else.
# Quality lossless (verified tokens == base model). Used by dense_architect.
# See [[project_mtp_test_scope]] / [[project_llama_server_upgrade]].
# DEV-744, 2026-09-19 — ngl 46 -> 66 with n_cpu_ffn=33, on llama-server
# v0.4.1. This SUPERSEDES the DEV-707 note above, whose premise ("the window
# is the ONLY thing tradeable for layers") was true only of --n-gpu-layers.
#
# ngl=46 put 19 of 65 blocks entirely on the CPU: their FFN, their attention
# weights, their KV cache AND their attention compute. Attention cost scales
# with context; FFN cost does not. So the old rung paid more the deeper the
# prompt went, and --n-cpu-ffn moves ONLY the FFN, leaving attention and KV
# resident. ngl=66 covers every block (65) plus output, so -ncffn carries the
# whole offload by itself — do not lower ngl here expecting more headroom,
# the two offloads would compound and 24/27 both OOM'd in the sweep.
#
# Measured (DEV-742, standalone, same box, same argv, one run per arm):
#     depth        ngl=46      ncffn=33
#      28 tok      18.30       21.58
#     ~26K         15.06       22.33   <- production band, +48%
#     ~51K         10.70       21.93
#   free MiB          851         951   (production's old rung: 884)
# The old rung falls 42% across that range; this one is flat. A repeat
# reproduced deep decode to 0.14% with byte-identical MTP draft counts
# (temp 0 through the MTP path is deterministic), and adding
# --slot-save-path changed nothing, so the win survives production's argv.
#
# 131072 was ALSO affordable here: ncffn=52 holds the full window on 1,404
# MiB free at 15.96 t/s deep, against 8.03 for the old ngl=36/131072 rung.
# Keith chose speed over window 2026-09-19 because architect prompts are
# median 8,518 tokens and have not exceeded 23,826 since 09-16 — the window
# is not the current constraint. Revisit if prompt sizes grow; it is a
# two-value change, not a rebuild.
_DENSE_27B = _create_model_config(
    'MODEL_PATH_27B',
    f'{_MODELS_ROOT}/unsloth/Qwen3.6-27B-MTP-GGUF/Qwen3.6-27B-Q4_K_M.gguf',
    66, 65536, 2048,
    n_cpu_ffn=33,
    server_extra_args=['--jinja', '--reasoning-format', 'none',
                       '--spec-type', 'draft-mtp', '--spec-draft-n-max', '2'],
    type_k=2, type_v=2,
    n_ubatch=2048,
)

# QWEN3.8-27B UD-Q4_K_M (DEV-928) — the production architect since
# 2026-10-21, the planner stays _DENSE_27B (DEV-735). Same qwen35 hybrid arch and block count as _DENSE_27B, MTP
# head embedded in the GGUF (nextn_predict_layers=1), so the draft-mtp wiring
# is identical. Three earlier challenges (DEV-615, DEV-702) ended 3-3 / 5-1 /
# 3-3 against dense_architect and DEV-839 retired the agent on telemetry;
# the fourth, at reasoning_effort=medium, won 4-2 with no ties at cost
# parity (DEV-928), and Keith moved the design phase onto it.
#
# What this config changes: reasoning_effort=medium through the chat template.
# Every prior arm ran the template default (xhigh), and DEV-616 recorded what
# that buys on a 27B: unbounded rumination, then tool-call stubs once
# --reasoning-budget bites. The budget stays so a failure is visible rather
# than an empty answer.
#
# Rung: the incumbent's DEV-744 shape (ngl=66 covers all 65 blocks plus
# output, --n-cpu-ffn 33 carries the whole offload), not DEV-740's ngl=46.
# On llama-server v0.5.0 the ngl=46 rung loaded at 463 MiB free (2026-10-20
# probe), under the ~1.4 GB reload floor and under the 714 MiB at which the
# 3.6 SIGABRT'd in production; v0.4.x had measured it at 843. Same block
# count and a smaller file than the 3.6, so the 3.6's rung is the obvious
# match. Measured on v0.5.0, 2026-10-20, 65536 ctx Q4_0 KV, after a short
# probe generation:
#   ngl=46 (DEV-740 rung)       463 MiB free
#   ngl=66, n_cpu_ffn=33        555 MiB free   (the 3.6 reads ~950 here)
#   ngl=66, n_cpu_ffn=38      1,273 MiB free   <- this config
#   (v0.7.0, 2026-10-21, desktop 1,108: 1,202 free, 68 MiB heavier)
# The 3.8's footprint is ~400 MiB heavier than the 3.6's at the same rung,
# so it pays five more blocks of FFN on the CPU for the reload floor.
_DENSE_27B_38 = _create_model_config(
    'MODEL_PATH_27B_38',
    f'{_MODELS_ROOT}/unsloth/Qwen3.8-27B-GGUF/Qwen3.8-27B-UD-Q4_K_M.gguf',
    66, 65536, 2048,
    n_cpu_ffn=38,
    server_extra_args=['--jinja', '--reasoning-format', 'none',
                       '--spec-type', 'draft-mtp', '--spec-draft-n-max', '2',
                       '--reasoning-budget', '4096'],
    type_k=2, type_v=2,
    n_ubatch=2048,
)

# The same Qwen3.8-27B at long windows, for the architect's window-only fallback
# (DEV-1008): a design whose editable files do not fit 64K goes to 160K, then
# 192K, instead of being refused (DEV-927). The model's native window is
# 262144, so no rope scaling. More FFN blocks on the CPU pay for the KV.
# Measured 2026-12-06 on v1.1.1 with a 97,455-token prompt (orchestrator_daemon.py):
#   163840, n_cpu_ffn 56: 1,315 MiB free after load, 1,221 after the prompt (under the floor)
#   163840, n_cpu_ffn 60: 2,017 / 1,923 free; prefill 1,099 tok/s (89 s); decode 12.3 tok/s at depth
#   196608, n_cpu_ffn 60:   927 /   833 free (under the floor)
#   196608, n_cpu_ffn 65: 1,859 / 1,777 free; prefill 1,068 tok/s (91 s); decode 11.2 tok/s at depth
# A second request on the same prefix re-processed 5 tokens in ~2 s, so the
# architect's tool rounds pay the prefill once. Flash-Next at 262144 was
# measured too and did not fit (OOM with its 3,456 MiB expert cache).
_DENSE_27B_38_160K = {**_DENSE_27B_38, 'n_ctx': 163840, 'n_cpu_ffn': 60}
_DENSE_27B_38_192K = {**_DENSE_27B_38, 'n_ctx': 196608, 'n_cpu_ffn': 65}

# ── Non-Qwen eval arms (DEV-1070) ──
# Every production role runs a Qwen-family model, the reviewer included, so a
# review is a second opinion from the family that wrote the code. These two
# are the candidates from other makers that fit this machine. Eval-only.
#
# Both run with --reasoning-format auto, unlike every config above: neither
# writes think tags (gpt-oss speaks harmony channels, Gemma its own channel
# markers), so the tag stripping the Qwen configs rely on would leave their
# reasoning in the answer. With auto, llama-server returns the reasoning as
# reasoning_content and the answer alone as content.
#
# gpt-oss-120b UD-Q4_K_XL (OpenAI, Apache 2.0): 117B MoE, 5.1B active, 63 GB
# in two shards. All blocks on the GPU and every expert on the CPU, at a 128K
# window. Measured 2026-12-14 on v1.1.1 (~/Dev/workspaces/dev1070/probe.py):
#   cpu_moe (all 36 layers)   6,217 MiB used, 9,683 free; 24.1 tok/s short,
#                             19.6 tok/s after a 10K-token prompt (prefill 666 tok/s)
#   n_cpu_moe 34              6,509 free, 24.0 tok/s
#   n_cpu_moe 32              3,273 free, 25.1 tok/s
#   n_cpu_moe 30 and below    does not load (a layer's experts are ~1.6 GB)
# Moving experts to the GPU buys nothing, so they all stay on the CPU and one
# config serves every arm. Not tried: --moe-cache-mib, a 64K window.
_MOE_GPTOSS = _create_model_config(
    'MODEL_PATH_GPTOSS',
    f'{_MODELS_ROOT}/unsloth/gpt-oss-120b-GGUF/UD-Q4_K_XL/gpt-oss-120b-UD-Q4_K_XL-00001-of-00002.gguf',
    99, 131072, 2048,
    server_extra_args=['--jinja', '--reasoning-format', 'auto'],
    cpu_moe=True, n_ubatch=2048,
)

# Gemma 4 31B UD-Q4_K_XL (Google, Apache 2.0): 31B dense, 18.8 GB, with a
# separate multi-token-prediction draft file. Dense, so it takes the 27B
# architects' shape: every block on the GPU and --n-cpu-ffn carrying the
# offload, 64K window, Q4_0 KV. Measured 2026-12-14 on v1.1.1:
#   n_cpu_ffn 30, no draft    does not load
#   n_cpu_ffn 40, no draft    1,441 MiB free,  7.0 tok/s
#   n_cpu_ffn 42, MTP           249 free,     19.0 tok/s
#   n_cpu_ffn 46, MTP         1,073 free,     17.6 tok/s
#   n_cpu_ffn 50, MTP         1,871 free,     16.6 tok/s  <- this config
#                             (14.8 tok/s after a 13K-token prompt, prefill 1,127 tok/s)
# The draft more than doubles decode and costs ~1.2 GB, so the rung is the
# first with the draft that clears the ~1.4 GB reload floor. A 128K window was
# not measured; a review prompt over 64K does not fit this arm.
_DENSE_GEMMA4 = _create_model_config(
    'MODEL_PATH_GEMMA4',
    f'{_MODELS_ROOT}/unsloth/gemma-4-31B-it-GGUF/gemma-4-31B-it-UD-Q4_K_XL.gguf',
    99, 65536, 2048,
    n_cpu_ffn=50,
    server_extra_args=['--jinja', '--reasoning-format', 'auto',
                       '--spec-type', 'draft-mtp', '--spec-draft-n-max', '2',
                       '--spec-draft-model',
                       os.getenv('MODEL_PATH_GEMMA4_MTP',
                                 f'{_MODELS_ROOT}/unsloth/gemma-4-31B-it-GGUF/mtp-gemma-4-31B-it.gguf')],
    type_k=2, type_v=2,
    n_ubatch=2048,
)

# Muse Glimmer 1.5 30B UD-Q4_K_XL (Meta, Apache 2.0): 30B dense, 15.7 GB, 52
# blocks of which 13 keep a full KV cache (2 KV heads) and 39 a 2,048-token
# window, so a 128K context costs little. `glimmer_implementer` writes retries
# (DEV-1211) and `glimmer_reviewer` reviews (DEV-1208); the architect role is
# eval-only. Every block on
# the GPU, --n-cpu-ffn carrying the offload. Measured 2026-12-29 on v1.1.1 at
# a 64K window, free MiB after load / decode after a 27K-token prompt:
#   n_cpu_ffn 20   3,173 / 11.7      n_cpu_ffn 12   1,461 / 16.7
#   n_cpu_ffn 16   2,317 / 14.0      n_cpu_ffn  8     605 / 20.5
# At 128K, 14 left 1,161 free while answering, under the 1,400 MiB floor, so
# 16. (Reviewer eval of 2026-12-29 ran at 14.)
# Sampling and effort are the card's; its default effort is xhigh, and `high`
# is the lower of the two it recommends for code. Version 1.0 failed with 502s
# when it wrote our markers as tool calls (DEV-727, DEV-747). The 1.5 template
# breaks up control sequences in the prompt; three production prompts parsed.
# The DFlash draft file is used on the R9700 only (end of this file): llama.cpp
# has open crash reports with it on CUDA.
_DENSE_GLIMMER = _create_model_config(
    'MODEL_PATH_GLIMMER15',
    f'{_MODELS_ROOT}/unsloth/Muse-Glimmer-1.5-30B-GGUF/Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf',
    99, 131072, 2048,
    n_cpu_ffn=16,
    server_extra_args=['--jinja', '--reasoning-format', 'auto',
                       '--reasoning-budget', '8192'],
    n_ubatch=2048,
    repeat_penalty=1.0,
    sampling={'temperature': 1.0, 'top_p': 0.95, 'top_k': 64, 'min_p': 0.0},
)

# Nemotron-Labs Cascade 3 30B-A3B Q4_K_M (NVIDIA, OpenMDW 1.1): 32B MoE, 3B
# active, 24.7 GB, Mamba hybrid. Eval-only (DEV-1208). Measured 2026-12-29 on
# v1.1.1 at 64K, free MiB after load / decode after a 29K-token prompt:
#   n_cpu_moe 36   3,089 / 38.0      n_cpu_moe 28     351 / 46.1
#   n_cpu_moe 32   2,253 / 40.1      n_cpu_moe 24   does not load
# Reasoning budget: it used all of 8,192 tokens on each of three production
# prompts. Cut off there without a message it once gave no answer at all, and
# an answer of 8,000 tokens then ran into the 16,000 cap. So the budget is
# half that, with a message that says to write the answer. The message also
# made the difference on an edit; with thinking off, that edit came as 17
# rambling blocks. Sampling is the card's.
_MOE_CASCADE = _create_model_config(
    'MODEL_PATH_CASCADE3',
    f'{_MODELS_ROOT}/bartowski/Nemotron-Labs-Cascade-3-30B-A3B-GGUF/Nemotron-Labs-Cascade-3-30B-A3B-Q4_K_M.gguf',
    99, 65536, 4096,
    server_extra_args=['--jinja', '--reasoning-format', 'auto',
                       '--reasoning-budget', '4096', '--reasoning-budget-message',
                       '\n\nI have thought about this enough. I will now write the '
                       'complete final answer in the required format.\n'],
    cpu_moe=True, n_cpu_moe=32, n_ubatch=4096,
    repeat_penalty=1.0,
    sampling={'temperature': 1.0, 'top_p': 0.95, 'min_p': 0.0},
)

# Implementer window tiers (DEV-1036): the same model, prompt, sampling and
# reasoning budget as the 64K agent, with a larger window paid for by keeping
# more expert layers on the CPU. A prompt too large for the 64K agent goes to
# them (settings.IMPLEMENTER_WINDOW_TIERS): in the golden-set replay from the
# start, and in the pipeline since DEV-1043.
# Both files' trained windows cover 192K (Qwen4 1,048,576; Ornith 262,144).
# Measured 2026-12-08 on v1.1.1, desktop ~0.4 GiB, with a prompt that nearly
# fills the window (107,861 tokens at 128K, 173,763 at 192K;
# ~/Dev/workspaces/dev1036/window_bench.py). "Free" is the lowest free VRAM
# seen while answering, which is the figure to judge on (DEV-1033): the idle
# figure reads about 460 MiB higher on Qwen4 and 185 on Ornith. Floor 1,400.
#   Qwen4   128K  n_cpu_moe 28: 1,301 free (under)   29: 1,580   30: 2,230  <- 30
#   Qwen4   192K  n_cpu_moe 32: 1,299 free (under)   33: 1,860
#   Ornith  128K  n_cpu_moe 23: 1,746 free           24: 2,177   25: 2,609  <- 24
#   Ornith  192K  n_cpu_moe 26: 1,849 free           27: 2,281              <- 27
# Decode at that depth, with the CPU otherwise idle: Qwen4 29.9 tok/s at
# 128K and 24.2 at 192K (40 at a 20K-token prompt on the 64K agent); Ornith
# 40.1 and 32.1. Prefill 2,600 to 3,100 tok/s, so a full 192K prompt
# takes about 65 s before the first token. Qwen4 at 128K takes the rung with
# the 64K agent's margin (2,229), not the tightest that clears the floor: one
# layer bought no measurable decode. The 192K rungs are one layer above the
# first that cleared the floor: on 2026-12-28, with the desktop at ~1.1 GiB, 33
# and 26 fell to 1,323 and 1,383 MiB on a 115K-token prompt (DEV-1043).
_MOE_QWEN4_128K = {**_MOE_QWEN4, 'n_ctx': 131072, 'n_cpu_moe': 30}
_MOE_QWEN4_192K = {**_MOE_QWEN4, 'n_ctx': 196608, 'n_cpu_moe': 34}
_MOE_ORNITH_128K = {**_MOE_ORNITH, 'n_ctx': 131072, 'n_cpu_moe': 24}
_MOE_ORNITH_192K = {**_MOE_ORNITH, 'n_ctx': 196608, 'n_cpu_moe': 27}

# ── Agent definitions ──
# 'executor': True means few-shot + fallback extraction are enabled.
AGENTS = {
    'implementer': _create_agent_config(
        'Implementer — Qwen4-35B-A3B UD-Q4_K_M (3B/35B MoE, 64K ctx Q8_0, ngl=41 n_cpu_moe=26 ~40 tok/s, publisher sampling temp 1.0 top_k 20, default since DEV-1033)',
        _IMPLEMENTER_SYSTEM_PROMPT,
        _MOE_QWEN4,
        executor=True
    ),
    # Same prompt and executor wiring as `implementer`, deliberately, so the
    # model was the only variable in DEV-929's eval (Ornith-1.0 lost DEV-90's).
    # Retry-only (DEV-931): in _IMPLEMENTER_ROTATION after implementer,
    # not in ALLOWED_IMPLEMENTER_AGENTS or TIER_TO_IMPLEMENTER; retry_policy
    # says why. Being in AGENTS arms the DEV-676 window fit check for it.
    'ornith': _create_agent_config(
        'Implementer — Ornith-1.5-35B-A3B Q4_K_M (3B/35B MoE, 64K ctx Q8_0, ngl=41 n_cpu_moe=20, --reasoning-budget 4096, publisher sampling temp 0.6 top_k 20, retry-only since DEV-931)',
        _IMPLEMENTER_SYSTEM_PROMPT,
        _MOE_ORNITH,
        executor=True
    ),
    # Eval-only since DEV-1211 (retry_policy says why). Served by name; no tier,
    # recommendation or retry reaches it.
    'fast_implementer': _create_agent_config(
        'Implementer — Coder-30B Q4_K_M (3B/30B MoE, 64K ctx Q8_0, ngl=49 n_cpu_moe=26), eval-only since DEV-1211',
        _IMPLEMENTER_SYSTEM_PROMPT,
        _MOE_30B_FAST,
        executor=True
    ),
    # The reviewer from DEV-935 to DEV-1208; no role uses it now. Its model still
    # serves the synthesizer below. reasoning_effort=medium as in DEV-928 and the
    # DEV-930/934 eval arm: the 3.8 line overthinks at the template default.
    'deep_reviewer': _create_agent_config(
        'Reviewer — Qwen3.8-Flash-Next UD-Q4_K_XL (6B/125B+51B MoE, 128K ctx Q8_0, ngl=49 cpu_moe, expert cache 3456 MiB at 0.95 CPU share, reasoning_effort=medium), the reviewer until DEV-1208, eval-only',
        _REVIEWER_SYSTEM_PROMPT,
        _MOE_FLASHNEXT,
        executor=True,
        chat_template_kwargs={'reasoning_effort': 'medium'},
    ),
    # Synthesis and its repair round (DEV-406) have their own entry so that a
    # reviewer repoint does not silently change the synthesizer, and usage
    # telemetry can tell the two roles apart (DEV-900). It shares
    # _MOE_FLASHNEXT with deep_reviewer, so both run in one llama-server
    # child and a switch between them is no swap. It moved with the reviewer
    # (DEV-935) on a synthesis-shaped parse check, not a replay eval;
    # DEV-902's replay eval still decides the slot on its own merits.
    'synthesizer': _create_agent_config(
        'Synthesizer — Qwen3.8-Flash-Next UD-Q4_K_XL (6B/125B+51B MoE, 128K ctx Q8_0, ngl=49 cpu_moe, expert cache 3456 MiB at 0.95 CPU share, reasoning_effort=medium, same model as deep_reviewer)',
        _SYNTHESIZER_SYSTEM_PROMPT,
        _MOE_FLASHNEXT,
        executor=True,
        chat_template_kwargs={'reasoning_effort': 'medium'},
    ),
    # Eval-only arms (DEV-1033): in AGENTS so the golden-set replay can name
    # them, and in no rotation, allowed list or tier, so the pipeline never
    # picks them. Same prompt, executor wiring and 64K window as `implementer`,
    # so the model and its sampling are the only variables and the same golden
    # cases are eligible. `qwen36` is the model `implementer` ran until
    # 2026-12-08, kept so a later batch can time it beside its successor.
    'qwen36': _create_agent_config(
        'Implementer — Qwen3.6-35B-A3B UD-Q4_K_M (3B/35B MoE, 64K ctx Q8_0, ngl=41 n_cpu_moe=22, the implementer until DEV-1033, eval-only since)',
        _IMPLEMENTER_SYSTEM_PROMPT,
        _MOE_35B,
        executor=True
    ),
    # Window tiers (DEV-1036), reached only when a prompt does not fit the 64K
    # agent. In no rotation, tier or allowed list; settings.IMPLEMENTER_WINDOW_TIERS
    # lists them.
    'implementer_128k': _create_agent_config(
        'Implementer — Qwen4-35B-A3B at 128K (n_cpu_moe=30), window tier for implementer (DEV-1036)',
        _IMPLEMENTER_SYSTEM_PROMPT,
        _MOE_QWEN4_128K,
        executor=True
    ),
    'implementer_192k': _create_agent_config(
        'Implementer — Qwen4-35B-A3B at 192K (n_cpu_moe=34), window tier for implementer (DEV-1036)',
        _IMPLEMENTER_SYSTEM_PROMPT,
        _MOE_QWEN4_192K,
        executor=True
    ),
    'ornith_128k': _create_agent_config(
        'Implementer — Ornith-1.5-35B-A3B at 128K (n_cpu_moe=24), window tier for ornith (DEV-1036)',
        _IMPLEMENTER_SYSTEM_PROMPT,
        _MOE_ORNITH_128K,
        executor=True
    ),
    'ornith_192k': _create_agent_config(
        'Implementer — Ornith-1.5-35B-A3B at 192K (n_cpu_moe=27), window tier for ornith (DEV-1036)',
        _IMPLEMENTER_SYSTEM_PROMPT,
        _MOE_ORNITH_192K,
        executor=True
    ),
    # Non-Qwen eval arms (DEV-1070): each candidate under the three production
    # prompts, so it can be scored beside the Qwen model that holds each role.
    # In no rotation, tier, allowed list or fallback, so the pipeline never
    # picks them. The three arms of a model share one config, and so one
    # llama-server child.
    'gptoss_reviewer': _create_agent_config(
        'Reviewer — gpt-oss-120b UD-Q4_K_XL (5.1B/117B MoE, 128K ctx Q8_0, cpu_moe), eval-only (DEV-1070)',
        _REVIEWER_SYSTEM_PROMPT,
        _MOE_GPTOSS,
        executor=True
    ),
    'gptoss_implementer': _create_agent_config(
        'Implementer — gpt-oss-120b UD-Q4_K_XL (5.1B/117B MoE, 128K ctx Q8_0, cpu_moe), eval-only (DEV-1070)',
        _IMPLEMENTER_SYSTEM_PROMPT,
        _MOE_GPTOSS,
        executor=True
    ),
    'gptoss_architect': _create_agent_config(
        'Architect — gpt-oss-120b UD-Q4_K_XL (5.1B/117B MoE, 128K ctx Q8_0, cpu_moe), eval-only (DEV-1070)',
        _ARCHITECT_SYSTEM_PROMPT,
        _MOE_GPTOSS,
        executor=True
    ),
    'gemma4_reviewer': _create_agent_config(
        'Reviewer — Gemma 4 31B UD-Q4_K_XL (31B dense + MTP draft, 64K Q4_0 ctx, n_cpu_ffn=50), eval-only (DEV-1070)',
        _REVIEWER_SYSTEM_PROMPT,
        _DENSE_GEMMA4,
        executor=True
    ),
    'gemma4_implementer': _create_agent_config(
        'Implementer — Gemma 4 31B UD-Q4_K_XL (31B dense + MTP draft, 64K Q4_0 ctx, n_cpu_ffn=50), eval-only (DEV-1070)',
        _IMPLEMENTER_SYSTEM_PROMPT,
        _DENSE_GEMMA4,
        executor=True
    ),
    'gemma4_architect': _create_agent_config(
        'Architect — Gemma 4 31B UD-Q4_K_XL (31B dense + MTP draft, 64K Q4_0 ctx, n_cpu_ffn=50), eval-only (DEV-1070)',
        _ARCHITECT_SYSTEM_PROMPT,
        _DENSE_GEMMA4,
        executor=True
    ),
    'glimmer_reviewer': _create_agent_config(
        'Reviewer — Muse Glimmer 1.5 30B UD-Q4_K_XL (30B dense, 128K ctx Q8_0, n_cpu_ffn=16, reasoning_effort=high), the reviewer since DEV-1208',
        _REVIEWER_SYSTEM_PROMPT,
        _DENSE_GLIMMER,
        executor=True,
        chat_template_kwargs={'reasoning_effort': 'high'},
    ),
    'glimmer_implementer': _create_agent_config(
        'Implementer — Muse Glimmer 1.5 30B UD-Q4_K_XL (30B dense, 128K ctx Q8_0, n_cpu_ffn=16, reasoning_effort=high), retries only (DEV-1211)',
        _IMPLEMENTER_SYSTEM_PROMPT,
        _DENSE_GLIMMER,
        executor=True,
        chat_template_kwargs={'reasoning_effort': 'high'},
    ),
    'glimmer_architect': _create_agent_config(
        'Architect — Muse Glimmer 1.5 30B UD-Q4_K_XL (30B dense, 128K ctx Q8_0, n_cpu_ffn=16, reasoning_effort=high), eval-only (DEV-1208)',
        _ARCHITECT_SYSTEM_PROMPT,
        _DENSE_GLIMMER,
        executor=True,
        chat_template_kwargs={'reasoning_effort': 'high'},
    ),
    'cascade_reviewer': _create_agent_config(
        'Reviewer — Nemotron Cascade 3 30B-A3B Q4_K_M (3B/32B MoE, 64K ctx Q8_0, n_cpu_moe=32), eval-only (DEV-1208)',
        _REVIEWER_SYSTEM_PROMPT,
        _MOE_CASCADE,
        executor=True
    ),
    'cascade_implementer': _create_agent_config(
        'Implementer — Nemotron Cascade 3 30B-A3B Q4_K_M (3B/32B MoE, 64K ctx Q8_0, n_cpu_moe=32), eval-only (DEV-1208)',
        _IMPLEMENTER_SYSTEM_PROMPT,
        _MOE_CASCADE,
        executor=True
    ),
    'cascade_architect': _create_agent_config(
        'Architect — Nemotron Cascade 3 30B-A3B Q4_K_M (3B/32B MoE, 64K ctx Q8_0, n_cpu_moe=32), eval-only (DEV-1208)',
        _ARCHITECT_SYSTEM_PROMPT,
        _MOE_CASCADE,
        executor=True
    ),
    # ── Qwen3.6 agents (replaced retired Qwen3.5 architect tier) ──
    'dense_architect': _create_agent_config(
        'Architect — Qwen3.6-27B MTP Q4_K_M (27B dense, 64K Q4_0 ctx, ngl=66 n_cpu_ffn=33 + MTP spec-decode, default planner; the design phase moved to qwen38_architect in DEV-928)',
        _ARCHITECT_SYSTEM_PROMPT,
        _DENSE_27B,
        executor=True
    ),
    # The design-phase architect (AUTONOMOUS_ARCHITECT_AGENT in production .env,
    # DEV-928). Same prompt as dense_architect: the model and its reasoning_effort
    # are the only differences, so the planner and the architect read one rulebook.
    'qwen38_architect': _create_agent_config(
        'Architect — Qwen3.8-27B UD-Q4_K_M (27B dense + MTP, 64K Q4_0 ctx, ngl=66 n_cpu_ffn=38, reasoning_effort=medium, the design-phase architect since DEV-928)',
        _ARCHITECT_SYSTEM_PROMPT,
        _DENSE_27B_38,
        executor=True,
        chat_template_kwargs={'reasoning_effort': 'medium'},
    ),
    # Window-only fallbacks for the architect (DEV-1008): the same model and
    # prompt as qwen38_architect, reached only when a design prompt does not
    # fit 64K. Not in any rotation; settings.ARCHITECT_WINDOW_FALLBACKS lists them.
    'qwen38_architect_160k': _create_agent_config(
        'Architect — Qwen3.8-27B at 160K (n_cpu_ffn=60), window fallback for qwen38_architect (DEV-1008)',
        _ARCHITECT_SYSTEM_PROMPT,
        _DENSE_27B_38_160K,
        executor=True,
        chat_template_kwargs={'reasoning_effort': 'medium'},
    ),
    'qwen38_architect_192k': _create_agent_config(
        'Architect — Qwen3.8-27B at 192K (n_cpu_ffn=65), window fallback for qwen38_architect (DEV-1008)',
        _ARCHITECT_SYSTEM_PROMPT,
        _DENSE_27B_38_192K,
        executor=True,
        chat_template_kwargs={'reasoning_effort': 'medium'},
    ),
}

# Names that resolve to an agent on lookup; not listed in /v1/models.
# scripts/agent_usage.py reports which are still requested (DEV-839), and an
# alias nothing requests is retired. Deliberately no `architect`: two agents
# play that role (dense_architect plans, qwen38_architect designs), so a bare
# `architect` would pick one of them silently.
AGENT_ALIASES: dict[str, str] = {}


# ── Settings for the Radeon AI PRO R9700 ──
# Every figure above is for the RTX 5080 (16 GB, CUDA). These replace a few of
# them when MODEL_CARD=r9700 (32 GB, Vulkan). Measured 2026-12-30 (DEV-1209) on
# llama.cpp 2bbde6cd1 (Mesa 26.2.4), with the desktop holding 733 MiB. Decode
# tok/s on a short prompt / after 27K tokens, prefill tok/s there, then the most
# memory used of 32,624 MiB:
#   implementer            53.7 / 45.3   3,540   24,518
#   implementer_192k       52.3 / 49.2   3,534   27,049
#   glimmer_implementer    35.8 / 35.0   1,172   17,133
#   ornith                 60.3 / 63.2   4,234   22,352
#   ornith_192k            62.4 / 61.7   4,065   24,652
#   qwen38_architect       68.4 / 63.3   1,039   19,202
#   qwen38_architect_192k  68.1 / 63.0   1,037   24,599
#   dense_architect        67.9 / 69.2   1,006   19,812
#   deep_reviewer          16.1 / 15.5     335   29,284
# All but the reviewer are whole on the card, and the architects' KV cache is
# Q8_0 instead of Q4_0. The reviewer keeps 36 of its 48 layers' experts on the
# CPU and no expert cache: Vulkan holds no single buffer of 4 GiB, which caps
# that cache at about 11.5 GiB, and the largest that loads read a long prompt
# at 254 tok/s and decoded at 15.9 / 14.0.
#
# Speculative decoding (DEV-1214), on five real coder prompts (seven for Muse
# Glimmer, two of them reviews), at production sampling. Decode tok/s without,
# with the publisher's draft model, and with text reuse (ngram-mod) on top:
#   implementer          55    90    103    (draft-mtp, 3 tokens ahead)
#   glimmer_implementer  35    76     85    (draft-dflash2, 4 tokens ahead)
# Looking further ahead was slower for both. It costs 2.4 and 4.9 GiB, and 6%
# and 2% of prefill. ornith has no draft model.
#
# The larger windows of `implementer` have less room, and a card that overflows
# does not fail: it spills into system memory and slows down. Most memory used on
# an uncached prompt that fills the window, MiB, and prefill tok/s:
#   128K, 108K tokens   none 27,319 / 3,092   built-in head 29,357 / 2,824
#                       draft model 31,585 / 2,825
#   192K, 164K tokens   none 30,692 / 3,000   draft model 32,490 + 5 GiB / 1,198
# The floor is about 500 MiB free of the card's 32,624, the desktop's share
# counted as used (Keith, 2026-12-31: the desktop is on the processor's own
# graphics, so the 1,400 MiB kept free on the 5080 is not needed here). So 128K
# keeps the draft model, and 192K uses none.
_REVIEWER_ARGS_WITHOUT_CACHE = ['--jinja', '--reasoning-format', 'none']


def _with_draft(config, kind, path, ahead):
    """*config*'s arguments plus speculative decoding with the draft model at *path*."""
    return [*config['server_extra_args'], '--spec-type', f'{kind},ngram-mod',
            '--spec-draft-model', path, '-ngld', '99',
            '--spec-draft-n-max', str(ahead)]


_QWEN4_ARGS_WITH_DRAFT = _with_draft(_MOE_QWEN4, 'draft-mtp', os.getenv(
    'MODEL_PATH_QWEN4_MTP',
    f'{_MODELS_ROOT}/unsloth/Qwen4-35B-A3B-GGUF/MTP/mtp-Qwen4-35B-A3B-Q8_0.gguf'), 3)
_GLIMMER_ARGS_WITH_DRAFT = _with_draft(_DENSE_GLIMMER, 'draft-dflash2', os.getenv(
    'MODEL_PATH_GLIMMER15_DFLASH',
    f'{_MODELS_ROOT}/unsloth/Muse-Glimmer-1.5-30B-GGUF/dflash/dflash-Muse-Glimmer-1.5-30B-Q8_0.gguf'), 4)

_FOR_R9700 = (
    (_MOE_QWEN4, {'n_cpu_moe': 0, 'server_extra_args': _QWEN4_ARGS_WITH_DRAFT}),
    (_MOE_QWEN4_128K, {'n_cpu_moe': 0, 'server_extra_args': _QWEN4_ARGS_WITH_DRAFT}),
    (_MOE_QWEN4_192K, {'n_cpu_moe': 0}),
    (_MOE_ORNITH, {'n_cpu_moe': 0}),
    (_MOE_ORNITH_128K, {'n_cpu_moe': 0}),
    (_MOE_ORNITH_192K, {'n_cpu_moe': 0}),
    (_DENSE_GLIMMER, {'n_cpu_ffn': 0, 'server_extra_args': _GLIMMER_ARGS_WITH_DRAFT}),
    (_DENSE_27B, {'n_cpu_ffn': 0, 'type_k': 8, 'type_v': 8}),
    (_DENSE_27B_38, {'n_cpu_ffn': 0, 'type_k': 8, 'type_v': 8}),
    (_DENSE_27B_38_160K, {'n_cpu_ffn': 0, 'type_k': 8, 'type_v': 8}),
    (_DENSE_27B_38_192K, {'n_cpu_ffn': 0, 'type_k': 8, 'type_v': 8}),
    (_MOE_FLASHNEXT, {'cpu_moe': False, 'n_cpu_moe': 36,
                      'server_extra_args': _REVIEWER_ARGS_WITHOUT_CACHE}),
)

MODEL_CARD = os.getenv('MODEL_CARD', 'rtx5080')

# Added to llama-server's environment. llama.cpp spreads a model over every card
# it finds, and a card's number changes with what else is fitted, so the driver
# is told to show it one card, by PCI ID ("!" hides the others). With that card
# missing it would show them all, so llama_server refuses to start a model then.
CARD_PCI_ID: str | None = None
CARD_ENV: dict[str, str] = {}
if MODEL_CARD == 'r9700':
    CARD_PCI_ID = '1002:7551'
    CARD_ENV['MESA_VK_DEVICE_SELECT'] = f'{CARD_PCI_ID}!'
    # In place: agents that share a config share one llama-server process, and
    # that is decided by the config being the same object.
    for _config, _changes in _FOR_R9700:
        _config.update(_changes)
elif MODEL_CARD != 'rtx5080':
    raise ValueError(f"MODEL_CARD={MODEL_CARD!r}: known cards are rtx5080 and r9700")
