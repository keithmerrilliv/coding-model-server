"""DEV-980: consequence tiers and the gate policy.

The kernel (`gate_policy`) decides from paths and recorded events; the
daemon side (`policy_gate`) answers a pending plan or release gate only when
every recorded fact allows it. Each refusal below is a case where a person
must still find the gate pending.
"""
import copy

import pytest
import yaml

from coding_model_autonomous import gate_policy as gp
from coding_model_autonomous.models import (
    ArtifactKind, EventKind, GateStatus, GateType, SpecStatus,
)
from coding_model_server.daemon import policy_gate as pg

POLICY_DOC = yaml.safe_load(gp.DEFAULT_POLICY_PATH.read_text())


def _policy(**overrides) -> gp.Policy:
    doc = copy.deepcopy(POLICY_DOC)
    doc.update(overrides)
    return gp.parse_policy(doc)


def _tier(paths, *, repo="electric-sheep", self_target=False, existing=None, policy=None):
    return gp.tier_for_paths(paths, policy or _policy(), repo=repo,
                             self_target=self_target, existing=existing)


class TestShippedPolicyFile:
    def test_it_parses(self):
        policy = gp.load_policy(gp.DEFAULT_POLICY_PATH)
        assert policy.version >= 1
        assert {r.gate for r in policy.rules} == set(gp.POLICY_GATES)

    def test_release_is_answered_only_for_repositories_checked_by_hand(self):
        """Adding a name here is a statement that its remote was checked;
        the reason belongs beside it in the policy file."""
        assert gp.load_policy(gp.DEFAULT_POLICY_PATH).release_repos == ("centipede",)

    def test_no_rule_reaches_the_high_tier(self):
        policy = gp.load_policy(gp.DEFAULT_POLICY_PATH)
        for gate in GateType:
            assert gp.rule_for(policy, gate, gp.HIGH) is None


class TestPolicyFileIsRefusedWhole:
    @pytest.mark.parametrize("gate", ["design_approval", "code_review", "clarification", "nope"])
    def test_a_rule_for_a_gate_that_stays_human(self, gate):
        with pytest.raises(gp.PolicyError, match="not one a policy may answer"):
            _policy(rules=[{"name": "x", "gate": gate, "tiers": ["low"]}])

    def test_a_rule_naming_the_high_tier(self):
        with pytest.raises(gp.PolicyError, match="never answered by policy"):
            _policy(rules=[{"name": "x", "gate": "release_approval", "tiers": ["high"]}])

    @pytest.mark.parametrize("version", [None, 0, "1", True, 1.5])
    def test_a_bad_version(self, version):
        with pytest.raises(gp.PolicyError, match="version"):
            _policy(version=version)

    def test_a_missing_file(self, tmp_path):
        with pytest.raises(gp.PolicyError, match="cannot read"):
            gp.load_policy(tmp_path / "absent.yaml")

    def test_a_rule_name_that_would_garble_the_responder(self):
        with pytest.raises(gp.PolicyError, match="without '@' or ':'"):
            _policy(rules=[{"name": "a@b", "gate": "release_approval", "tiers": ["low"]}])


class TestTier:
    def test_self_target_is_high_whatever_the_files(self):
        t = _tier(["tests/test_x.py"], repo="coding-model-server", self_target=True)
        assert t.tier == gp.HIGH and "own repository" in t.reasons[0]

    @pytest.mark.parametrize("path", [
        "Package.swift", "Sources/App/Package.swift", ".github/workflows/ci.yml",
        "package.json", "web/package-lock.json", "App.xcodeproj/project.pbxproj",
        "App/App.entitlements", "tests/conftest.py", "scripts/deploy.py", "tools/run.sh",
        ".env.local", "config/API_SECRETS.json", ".gitattributes", "vitest.config.mts",
        "mac_runner/server.py",
    ])
    def test_build_ci_signing_and_credential_paths_are_high(self, path):
        t = _tier(["Sources/A.swift", path])
        assert t.tier == gp.HIGH, path
        assert path in t.reasons[0]

    def test_too_many_files_is_high(self):
        policy = _policy()
        paths = [f"Sources/F{i}.swift" for i in range(policy.max_files + 1)]
        assert _tier(paths[:-1]).tier == gp.MEDIUM
        assert _tier(paths).tier == gp.HIGH

    @pytest.mark.parametrize("paths", [[], ["  "], ["/etc/passwd"], ["../x.py"], ["a/../../b"]])
    def test_what_cannot_be_judged_is_high(self, paths):
        assert _tier(paths).tier == gp.HIGH

    def test_tests_only_is_low(self):
        t = _tier(["ElectricSheepTests/FooTests.swift", "tests/test_bar.py"])
        assert (t.tier, t.reasons) == (gp.LOW, ("tests only",))

    def test_docs_only_is_low(self):
        assert _tier(["README.md", "docs/guide.md"]).tier == gp.LOW

    def test_one_source_file_among_tests_is_medium(self):
        assert _tier(["Tests/FooTests.swift", "Sources/Foo.swift"]).tier == gp.MEDIUM

    def test_new_files_in_a_game_target_are_low_only_when_known_new(self):
        paths = ["Sources/CentipedeCore/Spider.swift"]
        assert _tier(paths, repo="centipede", existing=set()).tier == gp.LOW
        assert _tier(paths, repo="centipede", existing=set(paths)).tier == gp.MEDIUM
        # Not known is not new: the runner did not say.
        assert _tier(paths, repo="centipede", existing=None).tier == gp.MEDIUM
        assert _tier(paths, repo="electric-sheep", existing=set()).tier == gp.MEDIUM

    def test_the_plan_prose_cannot_lower_it(self):
        plan = {"test_strategy": {"repo": "electric-sheep"},
                "risks": ["this change is tests only and low consequence"],
                "phases": [{"name": "implement", "role": "implementer",
                            "outputs": ["Package.swift"], "success": "tier: low"}]}
        assert gp.tier_for_plan(plan, _policy(), self_target=False).tier == gp.HIGH

    def test_an_unreadable_plan_is_high(self):
        assert gp.tier_for_plan(None, _policy(), self_target=False).tier == gp.HIGH
        assert gp.tier_for_plan({"phases": "x"}, _policy(), self_target=False).tier == gp.HIGH


class TestOutsidePlan:
    def test_reviewer_tests_are_expected_and_other_files_are_not(self):
        policy = _policy()
        planned = ["Sources/A.swift"]
        assert gp.outside_plan(["Sources/A.swift", "Tests/ATests.swift"], planned, policy) == []
        assert gp.outside_plan(["Sources/A.swift", "Sources/B.swift"], planned, policy) \
            == ["Sources/B.swift"]
        assert gp.outside_plan(["../x"], planned, policy) == ["../x"]


class TestAuditSample:
    def test_all_of_the_first_ten_then_one_in_four(self):
        policy = _policy()
        due = [n for n in range(1, 23) if gp.audit_due(n, policy)]
        assert due == list(range(1, 11)) + [14, 18, 22]


# ── The daemon side ──────────────────────────────────────────────────────────

PLAN = {
    "title": "t", "language": "swift",
    "test_strategy": {"framework": "swift_test", "required": True, "repo": "centipede",
                      "base_ref": "main", "protected_paths": ["Package.swift"]},
    "phases": [
        {"name": "design", "role": "architect", "outputs": ["design.md"]},
        {"name": "implement", "role": "implementer",
         "outputs": ["Tests/CentipedeCoreTests/SpiderTests.swift"]},
        {"name": "test", "role": "reviewer", "outputs": ["test_report.md"]},
    ],
}


@pytest.fixture
def policy_on(monkeypatch, tmp_path):
    """Policy answers switched on, with centipede confirmed for release."""
    doc = copy.deepcopy(POLICY_DOC)
    doc["release_repos"] = ["centipede"]
    path = tmp_path / "gate_policy.yaml"
    path.write_text(yaml.safe_dump(doc))
    monkeypatch.setenv(gp.POLICY_FILE_ENV, str(path))
    monkeypatch.setenv(gp.POLICY_ENABLED_ENV, "1")
    monkeypatch.setattr(pg, "_is_self_target_repo", lambda repo: repo == "coding-model-server")
    return path


DECLARING_SPEC = """# demo

## test_strategy

```yaml
framework: swift_test
repo: centipede
base_ref: main
protected_paths:
  - Package.swift
```
"""


def _spec(db, plan=PLAN, *, tier_existing=None):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    spec_dir = db.spec_dir(spec.id)
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "spec.md").write_text(DECLARING_SPEC)
    text = yaml.safe_dump(plan, sort_keys=False)
    db.update_spec_status(spec.id, SpecStatus.PLAN_REVIEW, normalized_yaml=text)
    pg.assign_plan_tier(db, db.get_spec(spec.id), text, tier_existing)
    return db.get_spec(spec.id)


def _plan_gate(db, spec):
    return db.create_gate(spec_id=spec.id, gate_type=GateType.PLAN_APPROVAL,
                          prompt_md="plan", basis=pg.plan_basis())


def _release_gate(db, spec, *, caveats=(), approvals=("human", "human"), files=None, basis="clean"):
    """A spec at its release gate: design and code approved, CODE artifacts
    recorded, the reviewer parked on the gate."""
    for gate_type, kind in zip((GateType.DESIGN_APPROVAL, GateType.CODE_REVIEW), approvals):
        if kind is None:
            continue
        g = db.create_gate(spec_id=spec.id, gate_type=gate_type, prompt_md="x")
        db.respond_to_gate(g.id, "approved", responded_by=(kind, "someone"))
    for path in files if files is not None else ["Tests/CentipedeCoreTests/SpiderTests.swift"]:
        db.create_artifact(spec_id=spec.id, kind=ArtifactKind.CODE, path=path)
    task = db.create_task(spec_id=spec.id, agent="reviewer", role="reviewer", title="r")
    return db.block_task_on_gate(
        spec_id=spec.id, task_id=task.id, gate_type=GateType.RELEASE_APPROVAL, prompt_md="rel",
        basis=pg.release_basis(caveats=list(caveats)) if basis == "clean" else basis)


def _answered_by(db, gate):
    fresh = db.get_gate(gate.id)
    return fresh.status, fresh.responded_by_kind, fresh.responded_by_name


class TestPlanGate:
    def test_a_low_tier_plan_is_approved_and_recorded_as_policy(self, db, policy_on):
        spec = _spec(db)
        gate = _plan_gate(db, spec)
        assert pg.maybe_answer(db, spec, gate) is True
        version = gp.load_policy().version
        assert _answered_by(db, gate) == (GateStatus.APPROVED, "policy", f"plan_low@{version}")
        responded = db.list_events_by_kind(spec_id=spec.id, kind=EventKind.GATE_RESPONDED)[0]
        assert responded.payload["responded_by"] == {"kind": "policy", "name": f"plan_low@{version}"}

    def test_nothing_is_answered_with_the_switch_off(self, db, policy_on, monkeypatch):
        monkeypatch.delenv(gp.POLICY_ENABLED_ENV)
        spec = _spec(db)
        gate = _plan_gate(db, spec)
        assert pg.maybe_answer(db, spec, gate) is False
        assert db.get_gate(gate.id).status is GateStatus.PENDING

    def test_a_medium_tier_plan_waits_for_a_person(self, db, policy_on):
        plan = copy.deepcopy(PLAN)
        plan["phases"][1]["outputs"] = ["Sources/CentipedeCore/Game.swift"]
        spec = _spec(db, plan)
        assert gp.effective_tier(db, spec.id).tier == gp.MEDIUM
        gate = _plan_gate(db, spec)
        assert pg.maybe_answer(db, spec, gate) is False

    @pytest.mark.parametrize("change,why", [
        ({"required": False}, "does not require tests"),
        ({"device_destination": "platform=visionOS"}, "device run"),
    ])
    def test_a_plan_that_waives_tests_or_wants_a_device_waits(self, db, policy_on, change, why):
        plan = copy.deepcopy(PLAN)
        plan["test_strategy"].update(change)
        spec = _spec(db, plan)
        gate = _plan_gate(db, spec)
        assert pg.maybe_answer(db, spec, gate) is False
        assert why in pg.decide(db, spec, gate)[1]

    def test_a_gate_opened_without_a_basis_waits(self, db, policy_on):
        spec = _spec(db)
        gate = db.create_gate(spec_id=spec.id, gate_type=GateType.PLAN_APPROVAL, prompt_md="p")
        assert pg.maybe_answer(db, spec, gate) is False

    def test_a_spec_with_no_tier_waits(self, db, policy_on):
        spec = db.create_spec(title="old", source_md_path="spec.md")
        db.update_spec_status(spec.id, SpecStatus.PLAN_REVIEW,
                              normalized_yaml=yaml.safe_dump(PLAN))
        gate = _plan_gate(db, db.get_spec(spec.id))
        assert pg.maybe_answer(db, db.get_spec(spec.id), gate) is False

    def test_an_unusable_policy_file_leaves_every_gate_pending(self, db, policy_on):
        spec = _spec(db)
        gate = _plan_gate(db, spec)
        policy_on.write_text("version: nope\n")
        assert pg.maybe_answer(db, spec, gate) is False
        assert db.get_gate(gate.id).status is GateStatus.PENDING


class TestReleaseGate:
    def test_a_clean_low_tier_release_is_approved(self, db, policy_on):
        spec = _spec(db)
        gate = _release_gate(db, spec)
        assert pg.maybe_answer(db, spec, gate) is True
        status, kind, name = _answered_by(db, gate)
        assert (status, kind) == (GateStatus.APPROVED, "policy")
        assert name.startswith("release_low_medium@")

    def test_a_caveat_keeps_it_with_a_person(self, db, policy_on):
        spec = _spec(db)
        gate = _release_gate(db, spec, caveats=["device leg did not run"])
        assert pg.maybe_answer(db, spec, gate) is False
        assert "device leg did not run" in pg.decide(db, spec, gate)[1]

    @pytest.mark.parametrize("basis", [None, {"kind": "synthesis", "caveats": []},
                                       {"kind": "adjudication", "caveats": []}])
    def test_adjudication_synthesis_and_unstated_gates_wait(self, db, policy_on, basis):
        spec = _spec(db)
        gate = _release_gate(db, spec, basis=basis)
        assert pg.maybe_answer(db, spec, gate) is False

    def test_a_repository_not_confirmed_for_release_waits(self, db, policy_on):
        plan = copy.deepcopy(PLAN)
        plan["test_strategy"]["repo"] = "electric-sheep"
        plan["phases"][1]["outputs"] = ["ElectricSheepTests/FooTests.swift"]
        spec = _spec(db, plan)
        gate = _release_gate(db, spec, files=["ElectricSheepTests/FooTests.swift"])
        assert pg.maybe_answer(db, spec, gate) is False
        assert "release_repos" in pg.decide(db, spec, gate)[1]

    @pytest.mark.parametrize("approvals", [("script", "human"), ("human", "unknown"),
                                           ("human", None), (None, "human")])
    def test_design_and_code_must_have_been_approved_by_a_person(self, db, policy_on, approvals):
        spec = _spec(db)
        gate = _release_gate(db, spec, approvals=approvals)
        assert pg.maybe_answer(db, spec, gate) is False

    def test_a_session_counts_as_a_person(self, db, policy_on):
        spec = _spec(db)
        gate = _release_gate(db, spec, approvals=("session", "session"))
        assert pg.maybe_answer(db, spec, gate) is True

    def test_a_file_outside_the_plan_keeps_it_with_a_person(self, db, policy_on):
        spec = _spec(db)
        gate = _release_gate(db, spec, files=["Tests/CentipedeCoreTests/SpiderTests.swift",
                                              "Sources/CentipedeCore/Extra.swift"])
        assert pg.maybe_answer(db, spec, gate) is False
        assert "outside the plan" in pg.decide(db, spec, gate)[1]

    def test_the_delivered_files_raise_the_tier(self, db, policy_on):
        """The plan was tests-only; the run delivered a test-tree conftest,
        which runs code on the test machine."""
        plan = copy.deepcopy(PLAN)
        plan["phases"][1]["outputs"] = ["tests/test_a.py"]
        spec = _spec(db, plan)
        assert gp.effective_tier(db, spec.id).tier == gp.LOW
        gate = _release_gate(db, spec, files=["tests/test_a.py", "tests/conftest.py"])
        assert pg.maybe_answer(db, spec, gate) is False
        assert gp.effective_tier(db, spec.id).tier == gp.HIGH

    def test_a_medium_tier_release_is_approved(self, db, policy_on):
        plan = copy.deepcopy(PLAN)
        plan["phases"][1]["outputs"] = ["Sources/CentipedeCore/Game.swift"]
        spec = _spec(db, plan)
        gate = _release_gate(db, spec, files=["Sources/CentipedeCore/Game.swift",
                                              "Tests/CentipedeCoreTests/GameTests.swift"])
        assert pg.maybe_answer(db, spec, gate) is True

    def test_self_target_is_never_released_by_policy(self, db, policy_on):
        plan = copy.deepcopy(PLAN)
        plan["test_strategy"]["repo"] = "coding-model-server"
        plan["phases"][1]["outputs"] = ["tests/test_a.py"]
        doc = yaml.safe_load(policy_on.read_text())
        doc["release_repos"].append("coding-model-server")
        policy_on.write_text(yaml.safe_dump(doc))
        spec = _spec(db, plan)
        assert gp.effective_tier(db, spec.id).tier == gp.HIGH
        gate = _release_gate(db, spec, files=["tests/test_a.py"])
        assert pg.maybe_answer(db, spec, gate) is False


class TestRaisingTheTier:
    def test_a_person_can_raise_it_and_the_policy_then_waits(self, db, policy_on):
        spec = _spec(db)
        pg.raise_tier(db, spec.id, gp.HIGH, ("human", "keith"), "touches the save format")
        tier = gp.effective_tier(db, spec.id)
        assert (tier.tier, tier.reasons) == (gp.HIGH, ("touches the save format",))
        assert pg.maybe_answer(db, spec, _plan_gate(db, spec)) is False

    def test_it_cannot_be_lowered(self, db, policy_on):
        plan = copy.deepcopy(PLAN)
        plan["phases"][1]["outputs"] = ["Sources/CentipedeCore/Game.swift"]
        spec = _spec(db, plan)
        with pytest.raises(ValueError, match="never lowered"):
            pg.raise_tier(db, spec.id, gp.LOW, ("human", "keith"))
        assert gp.effective_tier(db, spec.id).tier == gp.MEDIUM
        assert gp.computed_tier(db, spec.id) == gp.MEDIUM


class TestAuditSuspension:
    def test_one_disagreement_sends_the_tier_back_to_people(self, db, policy_on):
        first = _spec(db)
        gate = _plan_gate(db, first)
        assert pg.maybe_answer(db, first, gate) is True
        gp.record_audit(db, db.get_gate(gate.id), verdict="disagree",
                        by=("human", "keith"), tier=gp.LOW, notes="should have asked")
        second = _spec(db)
        assert pg.maybe_answer(db, second, _plan_gate(db, second)) is False
        assert gp.suspended_tiers(db, gp.load_policy()) == {gp.LOW}

    def test_a_new_policy_version_lifts_it(self, db, policy_on):
        first = _spec(db)
        gate = _plan_gate(db, first)
        pg.maybe_answer(db, first, gate)
        gp.record_audit(db, db.get_gate(gate.id), verdict="disagree",
                        by=("human", "keith"), tier=gp.LOW)
        doc = yaml.safe_load(policy_on.read_text())
        doc["version"] += 1
        policy_on.write_text(yaml.safe_dump(doc))
        second = _spec(db)
        assert pg.maybe_answer(db, second, _plan_gate(db, second)) is True

    def test_agreement_suspends_nothing(self, db, policy_on):
        first = _spec(db)
        gate = _plan_gate(db, first)
        pg.maybe_answer(db, first, gate)
        gp.record_audit(db, db.get_gate(gate.id), verdict="agree", by=("human", "keith"),
                        tier=gp.LOW)
        assert gp.suspended_tiers(db, gp.load_policy()) == set()


class TestThePolicyResponderIsFencedInTheStore:
    @pytest.mark.parametrize("gate_type", [GateType.CLARIFICATION, GateType.DESIGN_APPROVAL,
                                           GateType.CODE_REVIEW])
    def test_it_cannot_answer_a_gate_that_stays_human(self, db, gate_type):
        spec = db.create_spec(title="demo", source_md_path="spec.md")
        gate = db.create_gate(spec_id=spec.id, gate_type=gate_type, prompt_md="x")
        with pytest.raises(ValueError, match="may only approve"):
            db.respond_to_gate(gate.id, "approved", responded_by=("policy", "x@1"))
        assert db.get_gate(gate.id).status is GateStatus.PENDING

    def test_it_cannot_reject(self, db):
        spec = db.create_spec(title="demo", source_md_path="spec.md")
        gate = db.create_gate(spec_id=spec.id, gate_type=GateType.RELEASE_APPROVAL, prompt_md="x")
        with pytest.raises(ValueError, match="may only approve"):
            db.respond_to_gate(gate.id, "rejected", responded_by=("policy", "x@1"))


class TestTierRoutes:
    @pytest.fixture
    def routes(self, db, monkeypatch):
        import coding_model_server.routes.autonomous as routes
        monkeypatch.setattr(routes, "get_autonomous_db", lambda: db)
        return routes

    def _raise(self, routes, spec_id, tier, kind="human"):
        from coding_model_autonomous.models import RaiseTierRequest, Responder
        return routes.raise_spec_tier(spec_id, RaiseTierRequest(
            tier=tier, reason="because", responded_by=Responder(kind=kind, name="keith")), "person")

    def test_show_then_raise(self, db, policy_on, routes):
        spec = _spec(db)
        assert routes.get_spec_tier(spec.id)["tier"] == gp.LOW
        assert self._raise(routes, spec.id, "high")["tier"] == gp.HIGH
        shown = routes.get_spec_tier(spec.id)
        assert (shown["tier"], shown["computed"], shown["reasons"]) == (gp.HIGH, gp.LOW, ["because"])

    def test_lowering_is_refused(self, db, policy_on, routes):
        from fastapi import HTTPException
        spec = _spec(db)
        self._raise(routes, spec.id, "high")
        with pytest.raises(HTTPException) as e:
            self._raise(routes, spec.id, "medium")
        assert e.value.status_code == 409

    def test_no_caller_may_answer_a_gate_as_policy(self, db, routes):
        from fastapi import HTTPException
        from coding_model_autonomous.models import GateRespondRequest, Responder
        spec = db.create_spec(title="demo", source_md_path="spec.md")
        gate = db.create_gate(spec_id=spec.id, gate_type=GateType.RELEASE_APPROVAL, prompt_md="x")
        with pytest.raises(HTTPException) as e:
            routes.respond_to_gate(gate.id, GateRespondRequest(
                decision="approved", responded_by=Responder(kind="policy", name="x@1")), "person")
        assert e.value.status_code == 400
        assert db.get_gate(gate.id).status is GateStatus.PENDING


class TestAuditListAndRoutes:
    @pytest.fixture
    def routes(self, db, monkeypatch):
        import coding_model_server.routes.autonomous as routes
        monkeypatch.setattr(routes, "get_autonomous_db", lambda: db)
        return routes

    def _answered(self, db, n):
        gates = []
        for _ in range(n):
            spec = _spec(db)
            gate = _plan_gate(db, spec)
            assert pg.maybe_answer(db, spec, gate) is True
            gates.append(gate)
        return gates

    def test_every_policy_answer_is_listed_and_the_sample_marked(self, db, policy_on, routes):
        gates = self._answered(db, 14)
        out = routes.list_policy_answers()
        assert [a["gate_id"] for a in out["answers"]] == [g.id for g in gates]
        assert [a["ordinal"] for a in out["answers"] if a["review_due"]] == list(range(1, 11)) + [14]
        assert out["summary"] == {"answers": 14, "review_due": 11, "reviewed": 0,
                                  "outstanding": 11, "agree": 0, "disagree": 0}
        assert all(a["tier"] == gp.LOW and a["rule"].startswith("plan_low@") for a in out["answers"])

    def test_a_review_is_recorded_and_a_disagreement_suspends(self, db, policy_on, routes):
        from coding_model_autonomous.models import AuditGateRequest, Responder
        first, second = self._answered(db, 2)
        keith = Responder(kind="human", name="keith")
        routes.audit_gate(first.id, AuditGateRequest(verdict="agree", responded_by=keith), "person")
        out = routes.audit_gate(second.id, AuditGateRequest(
            verdict="disagree", notes="plan dropped a criterion", responded_by=keith), "person")
        assert out["suspended_tiers"] == [gp.LOW]
        listed = routes.list_policy_answers()
        assert [a["verdict"] for a in listed["answers"]] == ["agree", "disagree"]
        assert listed["answers"][1]["notes"] == "plan dropped a criterion"
        assert listed["summary"]["disagree"] == 1 and listed["summary"]["outstanding"] == 0
        # The approval it reviews stands; only later gates go back to people.
        assert db.get_gate(second.id).status is GateStatus.APPROVED

    def test_only_a_policy_answer_can_be_audited_and_only_by_a_person(self, db, policy_on, routes):
        from fastapi import HTTPException
        from coding_model_autonomous.models import AuditGateRequest, Responder
        spec = _spec(db)
        human_gate = _plan_gate(db, spec)
        db.respond_to_gate(human_gate.id, "approved", responded_by=("human", "keith"))
        with pytest.raises(HTTPException) as e:
            routes.audit_gate(human_gate.id, AuditGateRequest(
                verdict="agree", responded_by=Responder(kind="human", name="keith")), "person")
        assert e.value.status_code == 409
        (policy_gate_,) = self._answered(db, 1)
        with pytest.raises(HTTPException) as e:
            routes.audit_gate(policy_gate_.id, AuditGateRequest(
                verdict="agree", responded_by=Responder(kind="script", name="x")), "person")
        assert e.value.status_code == 400

    def test_the_policy_view_says_what_would_happen_and_answers_nothing(self, db, policy_on, routes):
        spec = _spec(db)
        gate = _plan_gate(db, spec)
        view = routes.gate_policy_view(gate.id)
        assert (view["covered"], view["rule"]) == (True, "plan_low")
        assert db.get_gate(gate.id).status is GateStatus.PENDING
        design = db.create_gate(spec_id=spec.id, gate_type=GateType.DESIGN_APPROVAL, prompt_md="d")
        view = routes.gate_policy_view(design.id)
        assert view["covered"] is False and "always a person's" in view["why"]
