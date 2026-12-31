"""No model reviews its own code (DEV-1208): Muse Glimmer reviews, and also
writes the first retry."""
import pytest

from coding_model_autonomous import settings
from coding_model_autonomous.models import EventKind
from coding_model_server.config import Config
from coding_model_server.daemon import reviewer_stage


@pytest.fixture
def spec(db):
    return db.create_spec(title="demo", source_md_path="spec.md")


def _ran(db, spec, role, agent, **extra):
    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, payload={"role": role, "agent": agent, **extra})


@pytest.mark.parametrize("author,reviewer", [
    ("implementer", "glimmer_reviewer"),
    ("implementer_128k", "glimmer_reviewer"),
    ("ornith", "glimmer_reviewer"),
    ("glimmer_implementer", "deep_reviewer"),
])
def test_the_author_decides_who_reviews(db, spec, author, reviewer):
    _ran(db, spec, "implementer", author)
    assert reviewer_stage._reviewer_agent(db, spec.id) == reviewer


def test_the_newest_author_counts(db, spec):
    _ran(db, spec, "implementer", "glimmer_implementer")
    _ran(db, spec, "reviewer", "deep_reviewer")
    _ran(db, spec, "implementer", "ornith")
    _ran(db, spec, "testability_check", None)
    assert reviewer_stage._reviewer_agent(db, spec.id) == "glimmer_reviewer"


def test_a_synthesized_attempt_is_the_synthesizers(db, spec):
    _ran(db, spec, "implementer", "glimmer_implementer")
    _ran(db, spec, "synthesizer", "synthesizer")
    assert reviewer_stage._reviewer_agent(db, spec.id) == "glimmer_reviewer"


def test_an_unknown_author_goes_to_the_reviewer(db, spec):
    assert reviewer_stage._reviewer_agent(db, spec.id) == "glimmer_reviewer"
    _ran(db, spec, "implementer", "an_agent_retired_long_ago")
    assert reviewer_stage._reviewer_agent(db, spec.id) == "glimmer_reviewer"


def test_it_follows_the_model_not_the_name(db, spec, monkeypatch):
    """Were the old reviewer put back, it would not review the synthesizer."""
    monkeypatch.setitem(settings.ROLE_TO_AGENT, "reviewer", "deep_reviewer")
    monkeypatch.setattr(settings, "SECOND_REVIEWER_AGENT", "glimmer_reviewer")
    _ran(db, spec, "synthesizer", "synthesizer")
    assert reviewer_stage._reviewer_agent(db, spec.id) == "glimmer_reviewer"


def test_the_two_reviewers_are_different_models():
    path = {a: Config.AGENTS[a]["model_config"]["path"]
            for a in (settings.REVIEWER_AGENT, settings.SECOND_REVIEWER_AGENT)}
    assert len(set(path.values())) == 2
