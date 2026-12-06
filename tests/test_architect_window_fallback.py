"""The architect's window-only fallback (DEV-1008).

A design whose editable files the 64K architect cannot hold goes to the same
model at 160K, then 192K, instead of being refused (DEV-927). Which architect
runs stays an eval decision: the fallbacks are the same weights, prompt and
reasoning effort, only a longer window with more FFN blocks on the CPU.
"""

import pytest

from coding_model_server.daemon import budgeting
from coding_model_autonomous import context as ctx
from coding_model_autonomous import settings
from coding_model_server.config import Config

FALLBACKS = ("qwen38_architect_160k", "qwen38_architect_192k")


def _budget(editable_chars: int):
    sections = [
        ctx.Section(ctx.SECTION_EDITABLE, [("src/big.py", "x" * editable_chars)],
                    settings.EXISTING_FILES_MAX_CHARS),
        ctx.Section(ctx.SECTION_PROTECTED, [("p.py", "y" * 20_000)],
                    settings.PROTECTED_FILES_MAX_CHARS),
    ]
    return budgeting._prompt_budget("spec_t", "architect", fixed_chars=20_000,
                            completion_tokens=8_000, agent="qwen38_architect",
                            sections=sections, candidates=FALLBACKS)


def test_the_default_fallbacks_are_the_two_long_windows():
    assert settings.ARCHITECT_WINDOW_FALLBACKS == FALLBACKS


def test_the_fallbacks_are_the_same_model_at_the_measured_windows():
    base = Config.AGENTS["qwen38_architect"]
    for name, n_ctx, ffn in (("qwen38_architect_160k", 163840, 60),
                             ("qwen38_architect_192k", 196608, 65)):
        agent = Config.AGENTS[name]
        cfg = agent["model_config"]
        assert (cfg["n_ctx"], cfg["n_cpu_ffn"]) == (n_ctx, ffn)
        diff = {k for k in set(cfg) | set(base["model_config"])
                if cfg.get(k) != base["model_config"].get(k)}
        assert diff == {"n_ctx", "n_cpu_ffn"}
        assert agent["system_prompt"] == base["system_prompt"]
        assert agent.get("chat_template_kwargs") == base.get("chat_template_kwargs")


def test_a_prompt_that_fits_stays_on_the_default_architect():
    assert _budget(60_000).agent == "qwen38_architect"


def test_a_prompt_over_64k_goes_to_160k_then_192k():
    assert _budget(250_000).agent == "qwen38_architect_160k"   # ~83K tokens
    assert _budget(450_000).agent == "qwen38_architect_192k"   # ~150K tokens


def test_beyond_192k_the_refusal_still_stands():
    with pytest.raises(ctx.EditableFileTooLarge):
        _budget(900_000)


def test_a_file_the_size_of_the_pre_split_daemon_reaches_an_architect():
    """orchestrator_daemon.py was ~370K characters before DEV-1007 split it,
    the file that motivated the fallback; a file that size must now reach an
    architect whole instead of being refused."""
    sections = [ctx.Section(ctx.SECTION_EDITABLE,
                            [("src/big_module.py", "x" * 370_000)],
                            settings.EXISTING_FILES_MAX_CHARS)]
    alloc = budgeting._prompt_budget("spec_t", "architect", fixed_chars=20_000,
                             completion_tokens=8_000, agent="qwen38_architect",
                             sections=sections, candidates=FALLBACKS)
    assert alloc.agent in FALLBACKS
    assert not alloc.dropped_any
