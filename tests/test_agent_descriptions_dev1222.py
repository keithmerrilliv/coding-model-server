"""DEV-1222: an agent's description gives the settings its model really runs with.

They used to be typed into the text for the RTX 5080. The move to the R9700
replaced the settings and not the text, so the dashboard and the chat client
went on showing the old card's numbers.
"""
import json
import os
import re
import subprocess
import sys

import pytest

from coding_model_server.roster import AGENTS, settings_in_force


def _descriptions(card):
    """The roster as it is on *card*: the card is read when the module is imported."""
    out = subprocess.run(
        [sys.executable, "-c",
         "import json; from coding_model_server.roster import AGENTS; "
         "print(json.dumps({k: a['description'] for k, a in AGENTS.items()}))"],
        capture_output=True, text=True, check=True,
        env={**os.environ, "MODEL_CARD": card, "PYTHONPATH": os.pathsep.join(sys.path)})
    return json.loads(out.stdout)


def test_the_text_follows_the_card():
    old, new = _descriptions("rtx5080"), _descriptions("r9700")
    assert "KV Q4_0, feed-forward of 38 layers on the CPU" in old["qwen38_architect"]
    assert "KV Q8_0, whole on the card" in new["qwen38_architect"]
    assert "experts of 26 layers on the CPU" in old["implementer"]
    assert "64K window, KV Q8_0, whole on the card, speculative decoding" in new["implementer"]
    assert "all experts on the CPU" in old["deep_reviewer"]
    assert "experts of 36 layers on the CPU" in new["deep_reviewer"]


@pytest.mark.parametrize("name", sorted(AGENTS))
def test_no_setting_is_typed_into_a_description(name):
    text = AGENTS[name]["description"]
    typed = text.removesuffix(f" ({settings_in_force(AGENTS[name])})")
    assert typed != text, "the settings are missing"
    assert not re.search(r"n_cpu|ngl|cpu_moe|ctx|tok/s|Q8_0|Q4_0|\d+K\b|temp ", typed), typed


def test_an_unknown_cache_type_and_a_split_one_are_still_named():
    model = {**AGENTS["implementer"]["model_config"], "type_k": 8, "type_v": 30}
    assert "KV Q8_0/30" in settings_in_force({"model_config": model})
