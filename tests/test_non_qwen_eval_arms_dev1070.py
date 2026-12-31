"""DEV-1070, DEV-1208: gpt-oss-120b, Gemma 4 31B, Muse Glimmer 1.5 and
Cascade 3 are eval-only arms under the three production prompts.

Every production role runs a Qwen-family model, the reviewer included. These
arms exist so a model from another maker can be scored beside the Qwen model
that holds each role; nothing in the pipeline may pick one.
"""
import importlib.util
from pathlib import Path

import pytest

from coding_model_autonomous.retry_policy import (
    ALLOWED_IMPLEMENTER_AGENTS, TIER_TO_IMPLEMENTER, _IMPLEMENTER_ROTATION)
from coding_model_autonomous import settings
from coding_model_server.config import Config
from coding_model_server.llama_server import LlamaServerManager

ARMS = {
    "gptoss": ("gpt-oss-120b", "cpu_moe"),
    "gemma4": ("gemma-4-31B-it", "n_cpu_ffn"),
    "glimmer": ("Muse-Glimmer-1.5-30B", "n_cpu_ffn"),
    "cascade": ("Nemotron-Labs-Cascade-3-30B-A3B", "n_cpu_moe"),
}
# Arms the pipeline does use, on their result: Muse Glimmer writes retries
# (DEV-1211) and reviews (DEV-1208).
PROMOTED = {"glimmer_implementer", "glimmer_reviewer"}
ROLE_OF = {"reviewer": "deep_reviewer", "implementer": "implementer",
           "architect": "qwen38_architect"}


def _argv(model_config):
    return LlamaServerManager()._build_server_args("/bin/llama-server", model_config)


@pytest.mark.parametrize("model", ARMS)
@pytest.mark.parametrize("role", ROLE_OF)
def test_each_arm_carries_the_production_prompt_of_its_role(model, role):
    arm = Config.AGENTS[f"{model}_{role}"]
    assert arm["system_prompt"] == Config.AGENTS[ROLE_OF[role]]["system_prompt"]
    assert ARMS[model][0] in arm["model_config"]["path"]
    assert ("eval-only" in arm["description"]) == (f"{model}_{role}" not in PROMOTED)


@pytest.mark.parametrize("model", ARMS)
def test_the_three_arms_of_a_model_share_one_server_child(model):
    configs = [Config.AGENTS[f"{model}_{role}"]["model_config"] for role in ROLE_OF]
    assert configs[0] is configs[1] is configs[2]


def test_the_pipeline_can_never_pick_an_arm():
    picked = (set(_IMPLEMENTER_ROTATION) | set(ALLOWED_IMPLEMENTER_AGENTS)
              | set(TIER_TO_IMPLEMENTER.values()) | {settings.REVIEWER_AGENT}
              | set(getattr(settings, "ARCHITECT_WINDOW_FALLBACKS", ()))
              | set(Config.AGENT_ALIASES) | set(Config.AGENT_ALIASES.values()))
    for model in ARMS:
        for role in ROLE_OF:
            assert (f"{model}_{role}" in picked) == (f"{model}_{role}" in PROMOTED)
    first = set(ALLOWED_IMPLEMENTER_AGENTS) | set(TIER_TO_IMPLEMENTER.values())
    assert not PROMOTED & first        # retries only


@pytest.mark.parametrize("model", ARMS)
def test_reasoning_is_split_off_by_the_server_not_by_think_tags(model):
    """The tag stripping the Qwen configs rely on would leave their reasoning
    in the answer: three write no think tags, and Cascade's template opens the
    tag in the prompt."""
    cmd = _argv(Config.AGENTS[f"{model}_reviewer"]["model_config"])
    assert cmd[cmd.index("--reasoning-format") + 1] == "auto"
    assert "--jinja" in cmd


def test_gptoss_keeps_every_expert_on_the_cpu():
    cfg = Config.AGENTS["gptoss_reviewer"]["model_config"]
    assert cfg["cpu_moe"] is True and cfg["n_cpu_moe"] is None
    assert cfg["n_ctx"] == Config.AGENTS["deep_reviewer"]["model_config"]["n_ctx"]


def test_gemma_loads_its_draft_file_and_the_measured_rung():
    cfg = Config.AGENTS["gemma4_reviewer"]["model_config"]
    cmd = _argv(cfg)
    assert cmd[cmd.index("--n-cpu-ffn") + 1] == "50"
    assert cmd[cmd.index("--spec-type") + 1] == "draft-mtp"
    assert cmd[cmd.index("--spec-draft-model") + 1].endswith("mtp-gemma-4-31B-it.gguf")


def test_the_benchmark_script_builds_an_argv_for_every_roster_model(monkeypatch):
    """It looked up a flag DEV-1068 removed, and raised before spawning."""
    path = Path(__file__).resolve().parent.parent / "scripts" / "benchmark_roster_builds.py"
    monkeypatch.syspath_prepend(str(path.parent))    # it imports its sibling _llama_bench
    spec = importlib.util.spec_from_file_location("benchmark_roster_builds", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for agent in Config.AGENTS.values():
        cmd = module.production_argv("/bin/llama-server", agent["model_config"])
        assert cmd[0] == "/bin/llama-server"
