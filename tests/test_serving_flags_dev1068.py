"""DEV-1068: no model is started with a serving flag llama-server turns off.

Every load used to carry three flags that did nothing for most of the roster.
`--lookup-cache-dynamic` named a file llama-server never wrote. `--cache-reuse
256` was logged as "not supported by this context" by every hybrid model, and
`--swa-full` as "not supported by this model" by every model the roster loads
(journal, 2026-11-25 to 2026-12-14). Only the two Qwen3-Coder models keep
`--cache-reuse`, and they now ask for it in their own config.
"""
from coding_model_server.config import Config
from coding_model_server.llama_server import LlamaServerManager

# The roster's models that log no "cache_reuse is not supported" on load.
KEEPS_CACHE_REUSE = {"deep_implementer", "fast_implementer"}


def _argv(model_config):
    return LlamaServerManager()._build_server_args("/bin/llama-server", model_config)


def _value_after(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def test_the_lookup_cache_flag_is_gone():
    assert "--lookup-cache-dynamic" not in _argv({"path": "/m.gguf"})


def test_cache_reuse_is_off_unless_the_model_asks():
    assert "--cache-reuse" not in _argv({"path": "/m.gguf"})


def test_cache_reuse_is_passed_when_the_model_asks():
    cmd = _argv({"path": "/m.gguf", "cache_reuse": 256})
    assert _value_after(cmd, "--cache-reuse") == "256"


def test_the_prompt_cache_stays_for_every_model():
    """Prefix reuse on a retry comes from llama-server's own prompt cache."""
    cmd = _argv({"path": "/m.gguf"})
    assert int(_value_after(cmd, "--cache-ram")) == LlamaServerManager.CACHE_RAM_MIB


def test_cache_reuse_is_part_of_the_runtime_signature():
    """Two configs that differ only in cache_reuse are different runtimes."""
    sig = LlamaServerManager._runtime_signature
    assert sig({"path": "/m.gguf"}) != sig({"path": "/m.gguf", "cache_reuse": 256})


def test_no_roster_model_passes_swa_full():
    passing = [agent for agent, cfg in Config.AGENTS.items()
               if "--swa-full" in _argv(cfg["model_config"])]
    assert passing == []


def test_only_the_coder_models_pass_cache_reuse():
    passing = {agent for agent, cfg in Config.AGENTS.items()
               if "--cache-reuse" in _argv(cfg["model_config"])}
    assert passing == KEEPS_CACHE_REUSE


def test_no_roster_model_passes_the_lookup_cache():
    assert not any("--lookup-cache-dynamic" in _argv(cfg["model_config"])
                   for cfg in Config.AGENTS.values())
