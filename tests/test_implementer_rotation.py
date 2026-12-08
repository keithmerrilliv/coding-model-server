"""The implementer rotation, and what each slot in it runs.

Retries walk the rotation cheapest-first; attempt 0 is chosen by tier or
recommendation, and `ornith` can never make it (DEV-931). `moe_implementer`
runs Ornith-1.5-122B since DEV-979, at the settings its eval measured.
"""
from coding_model_server.config import Config
from coding_model_autonomous.executor import (
    ALLOWED_IMPLEMENTER_AGENTS, TIER_TO_IMPLEMENTER,
)
from coding_model_autonomous.retry_policy import _IMPLEMENTER_ROTATION


def test_the_rotation_is_ordered_by_what_an_attempt_costs():
    """The walk is failure-triggered, so every slot ahead of the one that
    delivers is paid in full: the 35B decoders take the early retries, the
    122B (about 16 tok/s, reasoning to 8192 tokens) the last one before the
    window fallback."""
    assert _IMPLEMENTER_ROTATION == [
        "implementer", "fast_implementer", "ornith", "moe_implementer",
        "deep_implementer"]


def test_every_rotation_agent_is_registered_with_a_readable_window():
    """DEV-676's eligible_agents skips any agent whose window it cannot read,
    which silently mis-routes it."""
    for agent in _IMPLEMENTER_ROTATION:
        assert int(Config.AGENTS[agent]["model_config"]["n_ctx"]) > 0


def test_a_failed_first_attempt_is_retried_on_the_cheap_agents_first():
    from coding_model_autonomous import retry_policy as rp
    assert [rp._rotation_pick("implementer", n) for n in (1, 2, 3, 4)] == [
        "fast_implementer", "ornith", "moe_implementer", "deep_implementer"]
    for first in ("fast_implementer", "moe_implementer"):
        walk = [rp._rotation_pick(first, n) for n in (1, 2, 3, 4)]
        assert walk[0] == "implementer"
        assert walk[-1] == "deep_implementer"


def test_escalation_for_size_reaches_the_cheapest_window_that_fits():
    """The rotation is also plan_dispatch's candidate order: a prompt too big
    for the chosen agent goes to the first candidate that holds it. With the
    live windows that is moe_implementer's 128K, ahead of anything slower."""
    from coding_model_autonomous import context as ctx
    windows = {a: int(Config.AGENTS[a]["model_config"]["n_ctx"])
               for a in _IMPLEMENTER_ROTATION}
    files = [(f"src/f{i}.py", "x" * 10_000) for i in range(24)]   # 80K tokens
    alloc = ctx.plan_dispatch(
        "spec_t", role="implementer", fixed_chars=0, completion_tokens=8_000,
        agent="implementer", candidates=_IMPLEMENTER_ROTATION,
        window_of=windows.get,
        sections=[ctx.Section(ctx.SECTION_EDITABLE, files, 400_000)])
    assert alloc.agent == "moe_implementer"
    assert not alloc.dropped_any


def test_deep_is_the_window_fallback_not_a_retry_slot():
    """DEV-821: deep_implementer delivered 0 of 38 attempts (DEV-720), so it is
    last in the chain and no complexity tier defaults to it. It stays in the
    rotation because its 256K window is the only fit for some prompts."""
    from coding_model_autonomous import retry_policy as rp
    assert _IMPLEMENTER_ROTATION[-1] == "deep_implementer"
    assert "deep_implementer" not in TIER_TO_IMPLEMENTER.values()
    windows = {"implementer": 65536, "ornith": 65536,
               "moe_implementer": 131072, "fast_implementer": 65536,
               "deep_implementer": 262144}
    assert rp.eligible_agents(200_000, windows.get) == ["deep_implementer"]
    assert rp._rotation_pick("implementer", 1,
                             eligible=["deep_implementer"]) == "deep_implementer"


def test_ornith_is_retry_only():
    """Membership in ALLOWED_IMPLEMENTER_AGENTS or TIER_TO_IMPLEMENTER would put
    it on attempt 0, the only attempt comparable across runs (DEV-431)."""
    assert "ornith" not in ALLOWED_IMPLEMENTER_AGENTS
    assert "ornith" not in TIER_TO_IMPLEMENTER.values()


def test_moe_implementer_runs_ornith_122b_as_measured():
    """DEV-979 decided the slot on these settings: repeat_penalty 1.05, an 8192
    reasoning budget, the think-tag escape and the <tool_call> ban. The card's
    sampling was measured and not adopted, so there is no sampling block."""
    agent = Config.AGENTS["moe_implementer"]
    cfg = agent["model_config"]
    assert "Ornith-1.5-122B" in cfg["path"]
    assert cfg["n_ctx"] == 131072
    assert cfg["repeat_penalty"] == 1.05
    args = cfg["server_extra_args"]
    assert args[args.index("--reasoning-budget") + 1] == "8192"
    assert cfg["escape_in_prompt"] == {"<think>": "< think >",
                                       "</think>": "< /think >"}
    assert [248058, -100.0] in cfg["logit_bias"]
    assert not cfg.get("sampling")
    assert "extreme" in TIER_TO_IMPLEMENTER and \
        TIER_TO_IMPLEMENTER["extreme"] == "moe_implementer"


def test_retired_arms_are_gone():
    """DEV-979 retired MiniMax M2.5, its eval-only arms and Muse-Glimmer; their
    GGUFs were deleted, so a name that survived would fail at load. (Qwen4
    returned in DEV-1033 with a fresh download and took the implementer slot.)"""
    for gone in ("ornith122", "ornith122_card", "glimmer_implementer"):
        assert gone not in Config.AGENTS
        assert gone not in _IMPLEMENTER_ROTATION
    for cfg in (a["model_config"] for a in Config.AGENTS.values()):
        assert "MiniMax" not in cfg["path"]
        assert "Glimmer" not in cfg["path"]


def test_the_eval_only_arms_can_be_named_but_never_picked():
    """DEV-1033: flint, and qwen36 (the implementer's model until Qwen4 took
    the slot), are served by name and reachable by no tier, recommendation or
    retry."""
    for arm in ("qwen36", "flint"):
        assert arm in Config.AGENTS
        assert arm not in _IMPLEMENTER_ROTATION
        assert arm not in ALLOWED_IMPLEMENTER_AGENTS
        assert arm not in TIER_TO_IMPLEMENTER.values()
        cfg = Config.AGENTS[arm]["model_config"]
        # qwen36 keeps the incumbent's window, so the same golden cases are
        # eligible. flint has 128K since 2026-12-09: at 64K with a 16,000-token
        # cap, 24 of its 56 golden-set failures were answers cut off or empty,
        # so it is re-measured at its card's 32,768 output tokens and needs
        # the window to hold them.
        incumbent = Config.AGENTS["implementer"]["model_config"]["n_ctx"]
        assert cfg["n_ctx"] == (131072 if arm == "flint" else incumbent)
        assert Config.AGENTS[arm]["system_prompt"] == Config.AGENTS["implementer"]["system_prompt"]
        assert "chat_template_kwargs" not in Config.AGENTS[arm]


def test_qwen4_holds_the_implementer_slot():
    """DEV-1033, Keith's call on the golden-set result: `implementer` is
    Qwen4-35B-A3B, and the name it was measured under is gone, so one model
    has one name."""
    cfg = Config.AGENTS["implementer"]["model_config"]
    assert "Qwen4-35B-A3B" in cfg["path"]
    assert cfg["n_cpu_moe"] == 26          # the measured rung, 2,229 MiB free under a 20K prompt
    assert "qwen4" not in Config.AGENTS and "qwen4" not in Config.AGENT_ALIASES
    assert "Qwen3.6-35B-A3B" in Config.AGENTS["qwen36"]["model_config"]["path"]
    # its template answers HTTP 500 to reasoning_effort=medium, so it passes none
    assert "chat_template_kwargs" not in Config.AGENTS["implementer"]
    assert TIER_TO_IMPLEMENTER["medium"] == TIER_TO_IMPLEMENTER["high"] == "implementer"
    assert _IMPLEMENTER_ROTATION[0] == "implementer"


def test_flint_reasons_inside_a_budget_and_is_told_when_it_ends():
    """Unbounded, Flint reasoned through the implementer's whole 16,000-token
    output cap without answering; a bare budget cut it mid-draft and it
    answered four times over. The closing message is what made one answer."""
    args = Config.AGENTS["flint"]["model_config"]["server_extra_args"]
    assert args[args.index("--reasoning-budget") + 1] == "8192"
    message = args[args.index("--reasoning-budget-message") + 1]
    assert "final answer once" in message
    # Qwen4 answered the same case in under 2,000 tokens with no budget
    assert "--reasoning-budget" not in Config.AGENTS["implementer"]["model_config"]["server_extra_args"]


def test_qwen4_and_flint_ban_their_own_tool_call_tokens_and_escape_think_tags():
    """The two tokenizers number the tags differently, and Flint's template
    deletes a quoted think tag unless the escape reaches it first."""
    escape = {"<think>": "< think >", "</think>": "< /think >"}
    qwen4 = Config.AGENTS["implementer"]["model_config"]
    flint = Config.AGENTS["flint"]["model_config"]
    assert qwen4["logit_bias"] == [[248058, -100.0], [248059, -100.0]]
    assert flint["logit_bias"] == [[150010, -100.0], [150011, -100.0]]
    assert qwen4["escape_in_prompt"] == escape and flint["escape_in_prompt"] == escape


# ── implementer window tiers (DEV-1036) ──────────────────────────────────────

def test_the_window_tiers_are_the_same_model_at_a_larger_window():
    """A tier differs from its 64K agent in the window and the expert offload
    that makes room for it, and in nothing else, so a case answered on a tier
    is still that agent's answer."""
    from coding_model_server.roster import IMPLEMENTER_WINDOW_TIERS
    assert IMPLEMENTER_WINDOW_TIERS == {
        "implementer": ["implementer_128k", "implementer_192k"],
        "ornith": ["ornith_128k", "ornith_192k"],
    }
    for base_name, tiers in IMPLEMENTER_WINDOW_TIERS.items():
        base = Config.AGENTS[base_name]
        windows = [base["model_config"]["n_ctx"]]
        for name in tiers:
            agent = Config.AGENTS[name]
            cfg = agent["model_config"]
            diff = {k for k in set(cfg) | set(base["model_config"])
                    if cfg.get(k) != base["model_config"].get(k)}
            assert diff == {"n_ctx", "n_cpu_moe"}, (name, diff)
            # a larger window is paid for by keeping more experts on the CPU
            assert cfg["n_cpu_moe"] > base["model_config"]["n_cpu_moe"]
            assert agent["system_prompt"] == base["system_prompt"]
            assert agent.get("chat_template_kwargs") == base.get("chat_template_kwargs")
            windows.append(cfg["n_ctx"])
        assert windows == [65536, 131072, 196608]


def test_the_window_tiers_are_for_the_replay_only():
    """Keith's call (DEV-1036): live routing is unchanged, so a prompt too
    large for a 64K agent still goes to deep_implementer or moe_implementer."""
    from coding_model_autonomous import settings
    from coding_model_server.roster import IMPLEMENTER_WINDOW_TIERS
    for name in (t for tiers in IMPLEMENTER_WINDOW_TIERS.values() for t in tiers):
        assert name in Config.AGENTS
        assert name not in _IMPLEMENTER_ROTATION
        assert name not in ALLOWED_IMPLEMENTER_AGENTS
        assert name not in TIER_TO_IMPLEMENTER.values()
        assert name not in settings.ARCHITECT_WINDOW_FALLBACKS
