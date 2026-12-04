"""DEV-989: a model config's `sampling` block is the model's sampling, whoever calls.

The pipeline sends temperature 0.2 to every agent and the eval sends 0.0, so a
publisher's recommendation can only hold if the payload builder puts the
model's values over the caller's.
"""
import pytest

from coding_model_server import roster
from coding_model_server.config import Config
from coding_model_server.llama_server import LlamaServerManager

MSGS = [{"role": "user", "content": "hi"}]


def _payload(model_config, temperature=0.2):
    return LlamaServerManager._build_request_payload(
        MSGS, 64, temperature, False, model_config, None, None, None)


def test_a_sampling_block_replaces_the_callers_temperature_and_adds_its_fields():
    mc = {"sampling": {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "min_p": 0.0}}
    p = _payload(mc, temperature=0.0)
    assert (p["temperature"], p["top_p"], p["top_k"], p["min_p"]) == (0.6, 0.95, 20, 0.0)


def test_without_a_block_the_payload_is_what_it_was():
    p = _payload({"repeat_penalty": 1.05}, temperature=0.2)
    assert p["temperature"] == 0.2
    assert not {"top_p", "top_k", "min_p", "presence_penalty"} & set(p)


def test_an_unknown_sampling_key_is_refused_at_load():
    with pytest.raises(ValueError, match="top-p"):
        roster._create_model_config("MODEL_PATH_X", "/x.gguf", 1, sampling={"top-p": 0.9})


def test_ornith_runs_at_its_publishers_recommendation():
    mc = Config.AGENTS["ornith"]["model_config"]
    p = _payload(mc, temperature=0.2)
    assert {k: p[k] for k in ("temperature", "top_p", "top_k", "min_p",
                              "presence_penalty", "repeat_penalty")} == {
        "temperature": 0.6, "top_p": 0.95, "top_k": 20, "min_p": 0.0,
        "presence_penalty": 0.0, "repeat_penalty": 1.0}
    assert p["logit_bias"] == [[248058, -100.0], [248059, -100.0]]
    assert mc["escape_in_prompt"] == {"<think>": "< think >", "</think>": "< /think >"}


def test_every_sampling_block_in_the_roster_uses_known_keys():
    """A config built by copying another (as ornith122_card is) skips
    _create_model_config's check, so the roster is checked as loaded."""
    for agent, cfg in Config.AGENTS.items():
        keys = set(cfg["model_config"].get("sampling") or {})
        assert keys <= roster.SAMPLING_KEYS, (agent, keys - roster.SAMPLING_KEYS)


def test_ornith122_card_differs_from_ornith122_only_in_sampling():
    """The two DEV-979 arms load the same model the same way, so the server
    keeps one child for both and the comparison is the sampling alone."""
    probe = Config.AGENTS["ornith122"]["model_config"]
    card = Config.AGENTS["ornith122_card"]["model_config"]
    diff = {k for k in set(probe) | set(card) if probe.get(k) != card.get(k)}
    assert diff == {"sampling", "repeat_penalty"}
    p = _payload(card, temperature=0.0)
    assert (p["temperature"], p["top_k"], p["repeat_penalty"]) == (0.6, 20, 1.0)
