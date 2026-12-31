"""The daemon's side of the gate policy (DEV-980).

`gate_policy` decides; this module gathers what it decides from and acts on
the answer. Three entry points:

* `assign_plan_tier` — when a plan is accepted, compute and record its tier.
* `maybe_answer` — when the daemon finds a plan or release gate pending,
  answer it if a rule covers it. Called from the two places that would
  otherwise return "waiting on the human".
* `raise_tier` — a person raising a spec's tier.

Every refusal to answer is silent in the store and leaves the gate exactly
as a person would have found it: the policy can only ever add an approval.
"""
from __future__ import annotations

import logging
from typing import Optional

import yaml

from coding_model_autonomous import gate_policy
from coding_model_autonomous.db import Database, GateAlreadyDecidedError
from coding_model_autonomous.gate_policy import Policy, PolicyError, Tier
from coding_model_autonomous.models import ArtifactKind, GateStatus, GateType, Spec
from coding_model_autonomous.test_runner import _is_self_target_repo
from coding_model_autonomous.test_strategy import parse_spec_test_strategy
from coding_model_server.daemon import core

logger = logging.getLogger(__name__)

# What a release gate must have been opened on for a rule to answer it: the
# suite ran and passed, the reviewer's verdict was PASS, and the opener
# attached no caveat. An adjudication gate, a synthesis gate and any gate with
# a caveat exist precisely because someone has to read them.
RELEASE_BASIS_CLEAN = "tests_and_review_passed"
PLAN_BASIS = "plan_validated"

_policy_problem_logged: Optional[str] = None


def _policy() -> Optional[Policy]:
    """The policy file, or None when it cannot be used (logged once per
    distinct problem, not once per tick)."""
    global _policy_problem_logged
    try:
        policy = gate_policy.load_policy()
    except PolicyError as e:
        if _policy_problem_logged != str(e):
            logger.error("gate policy unusable — every gate stays with a person: %s", e)
            _policy_problem_logged = str(e)
        return None
    _policy_problem_logged = None
    return policy


def release_basis(*, caveats: "list[str]") -> dict:
    """The basis of a release gate opened on a green suite and a PASS verdict."""
    return {"kind": RELEASE_BASIS_CLEAN, "caveats": [c for c in caveats if c]}


def plan_basis(*, caveats: "list[str] | None" = None) -> dict:
    return {"kind": PLAN_BASIS, "caveats": [c for c in (caveats or []) if c]}


def assign_plan_tier(db: Database, spec: Spec, yaml_text: str,
                     existing: "Optional[set[str]]") -> Optional[Tier]:
    """Compute the accepted plan's tier and record it. Returns None when the
    policy file is unusable: the gate then shows no tier and no rule fires."""
    policy = _policy()
    if policy is None:
        return None
    try:
        plan = yaml.safe_load(yaml_text)
    except yaml.YAMLError:
        plan = None
    repo = gate_policy.plan_repo(plan) if isinstance(plan, dict) else None
    tier = gate_policy.tier_for_plan(
        plan, policy, self_target=_is_self_target_repo(repo or ""), existing=existing)
    gate_policy.record_tier(db, spec.id, tier, source="plan", policy=policy)
    logger.info("spec %s: consequence tier %s", spec.id, tier.describe())
    return tier


def tier_block(tier: Optional[Tier]) -> str:
    """The lines a plan gate shows about the tier."""
    if tier is None:
        return ""
    return (f"**Consequence tier: {tier.tier.upper()}** — {'; '.join(tier.reasons)}. "
            f"You may raise it (`coding-model-autonomous tier <spec> <tier>`); "
            f"it cannot be lowered.\n\n")


def raise_tier(db: Database, spec_id: str, tier: str, by: "tuple[str, str]",
               reason: str = "") -> Tier:
    """Record a person's higher tier (see gate_policy.raise_tier)."""
    return gate_policy.raise_tier(db, spec_id, tier, by, reason, policy=_policy())


# Who must have approved the design and the code for a release to be
# answered by policy: a person, or a session a person is running. A script,
# an earlier policy answer or a responder the record cannot name does not
# count, so a policy release always rests on two approvals someone gave.
_HUMAN_KINDS = ("human", "session")


def _unattended_approvals(db: Database, spec_id: str) -> list[str]:
    out = []
    for gate_type in (GateType.DESIGN_APPROVAL, GateType.CODE_REVIEW):
        approved = [g for g in db.list_gates_for_spec(spec_id, gate_type)
                    if g.reviewer_decision == "approved"]
        if not approved:
            out.append(f"no approved {gate_type.value} gate")
        out.extend(f"{gate_type.value} approved by {g.responded_by_kind or 'nobody recorded'}"
                   for g in approved if g.responded_by_kind not in _HUMAN_KINDS)
    return out


def _release_problem(db: Database, spec: Spec, policy: Policy) -> Optional[str]:
    """Why this spec's release is not a rule's to answer, whatever its tier."""
    repo = gate_policy.plan_repo(core._load_plan(spec))
    if repo not in policy.release_repos:
        return (f"repository {repo!r} is not in the policy's release_repos, so a push "
                f"to it is not confirmed to be without consequence")
    unattended = _unattended_approvals(db, spec.id)
    if unattended:
        return "; ".join(unattended)
    delivered = [a.path for a in db.list_artifacts(spec.id, kind=ArtifactKind.CODE)]
    stray = gate_policy.outside_plan(delivered, core._planned_implement_outputs(spec), policy)
    if stray:
        return "writes outside the plan: " + ", ".join(stray[:5])
    return None


# What the spec itself must say before a rule may approve its plan. A key the
# spec leaves out is the planner's choice, and then a person reads the plan.
_SPEC_MUST_DECLARE = ("repo", "framework", "base_ref", "protected_paths")


def _spec_text(db: Database, spec: Spec) -> str:
    try:
        return (db.spec_dir(spec.id) / spec.source_md_path).read_text()
    except OSError:
        return ""


def _plan_problem(yaml_text: Optional[str], spec_md: str) -> Optional[str]:
    """Why this plan is not a rule's to approve, whatever its tier: it waives
    its tests, asks for a run on an attached device, or rests on a target or a
    protection the planner chose (DEV-1052)."""
    try:
        plan = yaml.safe_load(yaml_text or "")
    except yaml.YAMLError:
        return "the plan could not be read"
    strategy = plan.get("test_strategy") if isinstance(plan, dict) else None
    if not isinstance(strategy, dict):
        return "the plan has no test strategy"
    if strategy.get("required") is not True:
        return "the plan does not require tests"
    if strategy.get("device_destination"):
        return "the plan asks for a device run"
    declared = parse_spec_test_strategy(spec_md).keys
    chosen = [k for k in _SPEC_MUST_DECLARE if k not in declared]
    if chosen:
        return "the spec does not declare " + ", ".join(chosen)
    return None


def _release_tier(db: Database, spec: Spec, policy: Policy, recorded: Tier) -> Tier:
    """The tier a release answer is decided on: the recorded one, raised by
    what the spec actually wrote. The plan said which files it would touch;
    this reads which files exist to be delivered, so a run that wrote outside
    its plan cannot ride the plan's tier."""
    plan = core._load_plan(spec)
    repo = gate_policy.plan_repo(plan)
    paths = [a.path for a in db.list_artifacts(spec.id, kind=ArtifactKind.CODE)]
    delivered = gate_policy.tier_for_paths(
        paths, policy, repo=repo, self_target=_is_self_target_repo(repo or ""),
        existing=None)
    # `existing=None` cannot make a delivery LOW for creating files only, so
    # a plan that earned LOW that way keeps it unless the files say otherwise.
    if delivered.tier == gate_policy.MEDIUM and recorded.tier == gate_policy.LOW \
            and set(paths) <= set(core._planned_implement_outputs(spec)):
        return recorded
    if gate_policy.is_lower(recorded.tier, delivered.tier):
        gate_policy.record_tier(db, spec.id, delivered, source="release", policy=policy)
        logger.info("spec %s: tier raised to %s from the delivered files",
                    spec.id, delivered.describe())
        return delivered
    return recorded


def decide(db: Database, spec: Spec, gate) -> "tuple[Optional[gate_policy.Rule], str]":
    """Whether a rule answers *gate*, and why not when none does. Pure of
    side effects except the release-time tier raise."""
    if gate.gate_type not in gate_policy.POLICY_GATES:
        return None, f"{gate.gate_type.value} gates are always a person's"
    policy = _policy()
    if policy is None:
        return None, "the policy file is unusable"
    basis = db.gate_basis(gate.id)
    wanted = PLAN_BASIS if gate.gate_type is GateType.PLAN_APPROVAL else RELEASE_BASIS_CLEAN
    if not basis or basis.get("kind") != wanted:
        return None, "the gate was not opened on a basis a rule covers"
    if basis.get("caveats"):
        return None, "the gate carries caveats: " + ", ".join(map(str, basis["caveats"]))
    tier = gate_policy.effective_tier(db, spec.id)
    if tier is None:
        return None, "the spec has no tier"
    if gate.gate_type is GateType.RELEASE_APPROVAL:
        problem = _release_problem(db, spec, policy)
        if problem:
            return None, problem
        tier = _release_tier(db, spec, policy, tier)
    else:
        problem = _plan_problem(spec.normalized_yaml, _spec_text(db, spec))
        if problem:
            return None, problem
    rule = gate_policy.rule_for(policy, gate.gate_type, tier.tier)
    if rule is None:
        return None, f"no rule answers {gate.gate_type.value} on the {tier.tier} tier"
    if tier.tier in gate_policy.suspended_tiers(db, policy):
        return None, (f"the audit recorded a disagreement on the {tier.tier} tier under "
                      f"policy version {policy.version}")
    return rule, f"{tier.tier} tier"


def maybe_answer(db: Database, spec: Spec, gate) -> bool:
    """Approve a pending *gate* under the policy, if a rule covers it.
    Returns True when this call answered it."""
    if gate.status is not GateStatus.PENDING or not gate_policy.policy_answers_enabled():
        return False
    rule, why = decide(db, spec, gate)
    if rule is None:
        return False
    policy = _policy()
    if policy is None:
        return False
    name = policy.responder_name(rule)
    try:
        db.respond_to_gate(
            gate.id, "approved",
            notes=f"Approved by gate policy rule `{rule.name}` (version {policy.version}): {why}.",
            responded_by=("policy", name))
    except GateAlreadyDecidedError:
        return False  # a person answered between the read and the write
    logger.info("spec %s: %s gate %s approved by policy:%s (%s)",
                spec.id, gate.gate_type.value, gate.id, name, why)
    return True
