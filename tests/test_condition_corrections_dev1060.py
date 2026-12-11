"""DEV-1060: a design-gate condition must win over the design text it corrects.

spec_e078e6df's design said 26 calls plus a 27th; the approval said 25 plus
the 26th. The prompt showed the condition first, under "do not redesign or
re-litigate", then the unedited design, and the implementer wrote 27.
"""
from __future__ import annotations

from coding_model_autonomous import messages
from coding_model_autonomous.parsers import ManifestEntry

DESIGN = "## Criterion Seams\n\nC3b: call cycleForward() 26 times, then a 27th."
NOTES = "C3b: 25 calls in the setup and the 26th as the act."


def _user(msgs):
    return msgs[-1]["content"]


def test_the_conditions_say_which_side_wins():
    text = _user(messages.build_implementer_message("spec", DESIGN, approval_conditions=NOTES))
    assert "the condition is right" in text
    assert "re-litigate" not in text


def test_the_conditions_are_repeated_after_the_design():
    text = _user(messages.build_implementer_message("spec", DESIGN, approval_conditions=NOTES))
    assert text.count(NOTES) == 2
    design_at = text.index(DESIGN)
    assert text.index(NOTES) < design_at < text.rindex(NOTES)
    assert "## Corrections to the design above" in text[design_at:]


def test_the_per_file_message_repeats_them_inside_the_shared_prefix():
    manifest = [ManifestEntry(path="a.py", purpose="a"), ManifestEntry(path="b.py", purpose="b")]
    a, b = (_user(messages.build_per_file_message(
        "spec", DESIGN, manifest, target, "", approval_conditions=NOTES))
        for target in manifest)
    assert a.count(NOTES) == 2
    shared = 0
    while shared < min(len(a), len(b)) and a[shared] == b[shared]:
        shared += 1
    assert a.rindex(NOTES) + len(NOTES) <= shared


def test_a_prompt_without_conditions_is_unchanged():
    text = _user(messages.build_implementer_message("spec", DESIGN))
    assert "Corrections to the design" not in text
    assert "Reviewer conditions" not in text
