"""MODEL_CARD picks the settings measured on the card that is fitted (DEV-1209)."""
import json
import os
import subprocess
import sys

import pytest

SCRIPT = """
import json
from coding_model_server.config import Config
from coding_model_server.llama_server import LlamaServerManager
build = LlamaServerManager()._build_server_args
print(json.dumps({name: build("/bin/llama-server", a["model_config"]) for name, a in Config.AGENTS.items()}))
print(json.dumps([Config.AGENTS[a]["model_config"] is Config.AGENTS[b]["model_config"] for a, b in
                  (("deep_reviewer", "synthesizer"), ("glimmer_implementer", "glimmer_reviewer"))]))
"""


def _roster(card):
    env = {k: v for k, v in os.environ.items() if k != "MODEL_CARD"}
    if card:
        env["MODEL_CARD"] = card
    return subprocess.run([sys.executable, "-W", "ignore", "-c", SCRIPT], env=env,
                          capture_output=True, text=True)


@pytest.fixture(scope="module")
def args():
    return {c: json.loads(_roster(c).stdout.splitlines()[0]) for c in ("rtx5080", "r9700")}


def _value(argv, flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


WHOLE = ("implementer", "implementer_128k", "implementer_192k", "ornith", "ornith_128k", "ornith_192k",
         "glimmer_implementer", "dense_architect", "qwen38_architect", "qwen38_architect_160k",
         "qwen38_architect_192k")


@pytest.mark.parametrize("agent", WHOLE)
def test_the_r9700_holds_the_whole_model(args, agent):
    old, new = args["rtx5080"][agent], args["r9700"][agent]
    offload = {"--n-cpu-moe", "--n-cpu-ffn", "--cpu-moe"}
    assert offload & set(old)
    assert "--cpu-moe" not in new
    assert all(_value(new, f) in (None, "0") for f in ("--n-cpu-moe", "--n-cpu-ffn"))
    assert _value(new, "--cache-type-k") == _value(new, "--cache-type-v") == "q8_0"
    # the model, its window and its sampling do not depend on the card
    for flag in ("-m", "-c", "--reasoning-budget"):
        assert _value(new, flag) == _value(old, flag)


@pytest.mark.parametrize("agent,kind,ahead", [
    ("implementer", "draft-mtp", "3"), ("implementer_128k", "draft-mtp", "3"),
    ("glimmer_implementer", "draft-dflash2", "4"), ("glimmer_reviewer", "draft-dflash2", "4"),
])
def test_the_coders_guess_ahead_on_the_r9700_only(args, agent, kind, ahead):
    """DEV-1214. The other arguments of the model stay as they were."""
    old, new = args["rtx5080"][agent], args["r9700"][agent]
    assert "--spec-type" not in old
    assert _value(new, "--spec-type") == f"{kind},ngram-mod"
    assert _value(new, "--spec-draft-n-max") == ahead
    # At 128K the draft model leaves too little room; the model's own head is used.
    assert ("--spec-draft-model" in new) == (agent != "implementer_128k")
    assert ("-ngld" in new) == ("--spec-draft-model" in new)
    assert new.count("--jinja") == 1
    assert _value(new, "--reasoning-format") == _value(old, "--reasoning-format")


def test_the_largest_window_has_no_room_for_it(args):
    assert "--spec-type" not in args["r9700"]["implementer_192k"]


def test_the_reviewer_keeps_part_of_its_experts_on_the_cpu(args):
    new = args["r9700"]["deep_reviewer"]
    assert _value(new, "--n-cpu-moe") == "36"
    assert "--cpu-moe" not in new and "--moe-cache-mib" not in new
    assert args["rtx5080"]["deep_reviewer"].count("--moe-cache-mib") == 1


@pytest.mark.parametrize("card", ["rtx5080", "r9700"])
def test_agents_on_one_model_still_share_one_process(card):
    assert json.loads(_roster(card).stdout.splitlines()[1]) == [True, True]


def test_the_default_is_the_5080_and_an_unknown_card_stops_the_server(args):
    assert json.loads(_roster(None).stdout.splitlines()[0]) == args["rtx5080"]
    bad = _roster("rx580")
    assert bad.returncode and "known cards are rtx5080 and r9700" in bad.stderr
