"""DEV-823: the rotation fit check estimates the next prompt per CALL, not per attempt.

Run 61 (spec_360d8d96): fast_implementer's attempt 0 was five manifest-mode
calls, 71,399 prompt tokens in SUM. The fit check read that as one prompt,
added the 16,000 completion budget, ruled out every 64K agent and left
the two larger windows; `_rotation_pick` then skipped the first and sent
retry 1 to deep_implementer. The retry's own budget line said ~18,357 prompt tokens —
it fit everywhere.
"""

from coding_model_autonomous import executor
from coding_model_autonomous import retry_policy as rp
from coding_model_autonomous.models import EventKind

WINDOWS = {"implementer": 65536, "ornith": 65536,
           "fast_implementer": 65536, "glimmer_implementer": 131072}
COMPLETION = 16000
RUN61_CALLS = [9_100, 18_357, 14_600, 14_742, 14_600]      # sums to 71,399


def _record(db, payload):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id,
                    payload={"role": "implementer", **payload})
    return spec.id


# ── the tally keeps the largest call ─────────────────────────────────────────

def test_the_tally_keeps_the_sum_and_the_largest_call():
    tally: dict = {}
    for n in RUN61_CALLS:
        executor.accumulate_agent_fields(tally, {"agent": "fast_implementer",
                                                 "prompt_tokens": n})
    assert sum(RUN61_CALLS) == 71_399
    assert tally["prompt_tokens"] == 71_399          # cost per attempt: unchanged
    assert tally["max_call_prompt_tokens"] == 18_357
    assert tally["calls"] == 5
    assert executor.agent_event_fields(tally)["max_call_prompt_tokens"] == 18_357


# ── the estimate reads it ────────────────────────────────────────────────────

def test_a_manifest_attempt_is_estimated_by_its_largest_call(db):
    spec_id = _record(db, {"prompt_tokens": 71_399, "calls": 5,
                           "max_call_prompt_tokens": 18_357})
    assert rp.previous_prompt_tokens(db, spec_id, "implementer") == 18_357


def test_a_multi_call_event_without_the_figure_cannot_tell(db):
    """Recorded before DEV-823: the sum is the only number, and it is wrong."""
    spec_id = _record(db, {"prompt_tokens": 71_399, "calls": 5})
    assert rp.previous_prompt_tokens(db, spec_id, "implementer") is None


def test_a_single_call_event_is_unchanged(db):
    spec_id = _record(db, {"prompt_tokens": 40_000})
    assert rp.previous_prompt_tokens(db, spec_id, "implementer") == 40_000


# ── run 61, end to end ───────────────────────────────────────────────────────

def test_run61_retry_now_fits_every_agent_and_rotates_normally():
    eligible = rp.eligible_agents(18_357 + COMPLETION, WINDOWS.get)
    assert eligible == rp._IMPLEMENTER_ROTATION
    assert rp._rotation_pick("implementer", 1, eligible=eligible) == "glimmer_implementer"


def test_run61_as_it_was_now_picks_the_first_fit_not_the_last(monkeypatch):
    """Even with the inflated estimate, the first agent that fits goes first.
    The chain then had a 128K agent ahead of deep_implementer; `wide` stands
    in for it."""
    monkeypatch.setattr(rp, "_IMPLEMENTER_ROTATION", [
        "implementer", "fast_implementer", "ornith", "wide", "deep_implementer"])
    windows = {**WINDOWS, "wide": 131072, "deep_implementer": 262144}
    eligible = rp.eligible_agents(71_399 + COMPLETION, windows.get)
    assert eligible == ["wide", "deep_implementer"]
    assert rp._rotation_pick("fast_implementer", 1, eligible=eligible) == "wide"


def test_an_eligible_initial_agent_keeps_the_old_offset(monkeypatch):
    """Control: when attempt 0's agent still fits, retry 1 is the next one."""
    monkeypatch.setattr(rp, "_IMPLEMENTER_ROTATION", ["implementer", "fast_implementer", "ornith"])
    eligible = list(WINDOWS)
    assert rp._rotation_pick("implementer", 1, eligible=eligible) == "fast_implementer"
    assert rp._rotation_pick("fast_implementer", 1, eligible=eligible) == "implementer"


def test_a_prompt_past_64k_still_changes_model_on_every_retry():
    """The 64K agents drop out and their own larger windows take their places,
    so the walk goes on: Qwen4, Muse Glimmer, Ornith, and past 128K Qwen4 and
    Ornith (DEV-1043)."""
    windows = {**WINDOWS, "implementer_128k": 131072, "implementer_192k": 196608,
               "ornith_128k": 131072, "ornith_192k": 196608}
    assert rp.eligible_agents(90_000, windows.get) == [
        "implementer_128k", "glimmer_implementer", "ornith_128k"]
    eligible = rp.eligible_agents(150_000, windows.get)
    assert eligible == ["implementer_192k", "ornith_192k"]
    assert [rp._rotation_pick("implementer", n, eligible=eligible) for n in (1, 2, 3)] \
        == ["ornith_192k", "implementer_192k", "ornith_192k"]
    assert rp.eligible_agents(200_000, windows.get) is None
