"""The implementer rotation, and what each slot in it runs.

Retries walk the rotation cheapest-first; attempt 0 is chosen by tier or
recommendation, and `ornith` can never make it (DEV-931).
"""
import pytest

from coding_model_server.config import Config
from coding_model_server.daemon import budgeting
from coding_model_autonomous import context as ctx, retry_policy as rp, settings
from coding_model_autonomous.executor import (
    ALLOWED_IMPLEMENTER_AGENTS, TIER_TO_IMPLEMENTER,
)
from coding_model_autonomous.retry_policy import _IMPLEMENTER_ROTATION


def test_the_rotation_is_ordered_by_what_the_next_attempt_would_pass():
    """The walk is failure-triggered, so every slot ahead of the one that
    delivers is paid in full."""
    assert _IMPLEMENTER_ROTATION == ["implementer", "glimmer_implementer", "ornith"]


def test_every_rotation_agent_is_registered_with_a_readable_window():
    """DEV-676's eligible_agents skips any agent whose window it cannot read,
    which silently mis-routes it."""
    for agent in _IMPLEMENTER_ROTATION:
        assert int(Config.AGENTS[agent]["model_config"]["n_ctx"]) > 0


def test_every_retry_changes_model():
    assert [rp._rotation_pick("implementer", n) for n in range(6)] == [
        "implementer", "glimmer_implementer", "ornith"] * 2


def test_every_tier_starts_on_the_implementer():
    """DEV-1211: fast_implementer started the low tier, and delivered 30 of 38
    live specs on that attempt against the implementer's 25 of 27."""
    assert set(TIER_TO_IMPLEMENTER) == {"low", "medium", "high", "extreme"}
    assert set(TIER_TO_IMPLEMENTER.values()) == {"implementer"}


@pytest.mark.parametrize("tokens,agent,goes_to", [
    (30_000, "implementer", "implementer"),
    (80_000, "implementer", "implementer_128k"),
    (80_000, "fast_implementer", "implementer_128k"),   # no larger window of its own
    (80_000, "ornith", "ornith_128k"),
    (80_000, "glimmer_implementer", "glimmer_implementer"),     # holds 128K itself
    (150_000, "glimmer_implementer", "implementer_192k"),
    (150_000, "implementer", "implementer_192k"),
    (150_000, "ornith_128k", "ornith_192k"),
])
def test_a_prompt_too_big_goes_to_the_same_model_at_a_larger_window(tokens, agent, goes_to):
    """With the live windows, through the allocator the daemon uses."""
    alloc = budgeting._prompt_budget(
        "spec_t", "implementer", fixed_chars=0, completion_tokens=16_000, agent=agent,
        candidates=rp.dispatch_candidates(agent),
        sections=[ctx.Section(ctx.SECTION_EDITABLE,
                              [("src/f.py", "x" * tokens * ctx.CHARS_PER_TOKEN)], 900_000)])
    assert alloc.agent == goes_to
    assert not alloc.dropped_any


def test_a_prompt_no_window_holds_is_cut_to_the_largest_one():
    """The four largest prompts on record (spec_3c21a1ea, up to 144K tokens)."""
    files = [(f"src/f{i}.py", "x" * 30_000) for i in range(30)]     # 300K tokens
    alloc = budgeting._prompt_budget(
        "spec_t", "implementer", fixed_chars=3_000, completion_tokens=16_000,
        agent="implementer", candidates=rp.dispatch_candidates("implementer"),
        sections=[ctx.Section(ctx.SECTION_PROTECTED, files, 900_000)])
    assert alloc.agent == "implementer_192k" and alloc.fits and alloc.dropped_any


def test_a_pinned_run_is_not_moved_to_a_larger_window(monkeypatch):
    """The replay pins an agent and steps the window itself, so that the row
    says which one answered (DEV-1036)."""
    monkeypatch.setattr(rp, "IMPLEMENTER_PIN", "implementer")
    assert rp.dispatch_candidates("implementer") == ["implementer"]
    assert rp.eligible_agents(90_000, budgeting._agent_ctx_limit) is None


def test_ornith_is_retry_only():
    """Membership in ALLOWED_IMPLEMENTER_AGENTS or TIER_TO_IMPLEMENTER would put
    it on attempt 0, the only attempt comparable across runs (DEV-431)."""
    assert "ornith" not in ALLOWED_IMPLEMENTER_AGENTS
    assert "ornith" not in TIER_TO_IMPLEMENTER.values()


def test_the_hardest_tier_starts_on_the_implementer():
    """DEV-1056 retired `moe_implementer` (Ornith-1.5-122B), the old `extreme`
    pick: on golden set v1 it passed no case `implementer` fails, at about
    four times the model time. The tier stays, so a design that names it still
    gets an agent."""
    assert TIER_TO_IMPLEMENTER["extreme"] == "implementer"
    assert "moe_implementer" not in Config.AGENTS
    assert "moe_implementer" not in _IMPLEMENTER_ROTATION
    assert "moe_implementer" not in ALLOWED_IMPLEMENTER_AGENTS
    for cfg in (a["model_config"] for a in Config.AGENTS.values()):
        assert "Ornith-1.5-122B" not in cfg["path"]


def test_retired_arms_are_gone():
    """DEV-979 retired MiniMax M2.5, its eval-only arms and Muse-Glimmer; their
    GGUFs were deleted, so a name that survived would fail at load. (Qwen4
    returned in DEV-1033 with a fresh download and took the implementer slot;
    Glimmer returned as version 1.5, eval-only, in DEV-1208.)"""
    for gone in ("ornith122", "ornith122_card"):
        assert gone not in Config.AGENTS
        assert gone not in _IMPLEMENTER_ROTATION
    for cfg in (a["model_config"] for a in Config.AGENTS.values()):
        assert "MiniMax" not in cfg["path"]
        assert "Muse-Glimmer-30B" not in cfg["path"]


def test_the_eval_only_arms_can_be_named_but_never_picked():
    """DEV-1033: qwen36 (the implementer's model until Qwen4 took the slot) is
    served by name and reachable by no tier, recommendation or retry. So is
    fast_implementer since DEV-1211."""
    for arm in ("qwen36", "fast_implementer"):
        assert arm in Config.AGENTS
        assert arm not in _IMPLEMENTER_ROTATION
        assert arm not in ALLOWED_IMPLEMENTER_AGENTS
        assert arm not in TIER_TO_IMPLEMENTER.values()
        cfg = Config.AGENTS[arm]["model_config"]
        # Both keep the incumbent's window, so the same golden cases are eligible.
        assert cfg["n_ctx"] == Config.AGENTS["implementer"]["model_config"]["n_ctx"]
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


def test_flint_is_retired():
    """DEV-1033, Keith on 2026-12-10: the arm lost on golden set v1 at both
    windows, so no agent or model config names it."""
    assert "flint" not in Config.AGENTS and "flint" not in Config.AGENT_ALIASES
    for cfg in (a["model_config"] for a in Config.AGENTS.values()):
        assert "flint" not in cfg["path"].lower()


def test_qwen4_bans_its_own_tool_call_tokens_and_escapes_think_tags():
    qwen4 = Config.AGENTS["implementer"]["model_config"]
    assert qwen4["logit_bias"] == [[248058, -100.0], [248059, -100.0]]
    assert qwen4["escape_in_prompt"] == {"<think>": "< think >", "</think>": "< /think >"}


# ── implementer window tiers (DEV-1036) ──────────────────────────────────────

def test_the_window_tiers_are_the_same_model_at_a_larger_window():
    """A tier differs from its 64K agent in the window and the expert offload
    that makes room for it, and in nothing else, so a case answered on a tier
    is still that agent's answer."""
    assert settings.IMPLEMENTER_WINDOW_TIERS == {
        "implementer": ("implementer_128k", "implementer_192k"),
        "glimmer_implementer": ("glimmer_implementer",),
        "ornith": ("ornith_128k", "ornith_192k"),
    }
    assert Config.AGENTS["glimmer_implementer"]["model_config"]["n_ctx"] == 131072
    for base_name, tiers in settings.IMPLEMENTER_WINDOW_TIERS.items():
        if tiers == (base_name,):
            continue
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


def test_the_window_tiers_are_reached_only_by_size():
    """Never a first pick, a recommendation or a slot in the walk: a prompt that
    fits 64K is answered faster there."""
    for name in (t for base, tiers in settings.IMPLEMENTER_WINDOW_TIERS.items()
                 for t in tiers if t != base):
        assert name in Config.AGENTS
        assert name not in _IMPLEMENTER_ROTATION
        assert name not in ALLOWED_IMPLEMENTER_AGENTS
        assert name not in TIER_TO_IMPLEMENTER.values()
        assert name not in settings.ARCHITECT_WINDOW_FALLBACKS
