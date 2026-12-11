"""Consequence tiers and the gate policy (DEV-980).

Two decisions live here, and nothing else makes them:

* **The tier** of a spec — low, medium or high — from the files it plans to
  write and, before a release answer, the files it is about to deliver.
* **Whether a written rule may answer a gate** of a given type on a given tier,
  and under which rule name and policy version.

The tier is computed from paths, never from anything a model wrote about its
own work: a plan's prose, risk list or success text cannot lower it. What the
rules cannot read is high, so a malformed plan or an unreadable policy file
leaves every gate with a person.

The module is a kernel in the sense of `outcome` and `retry_policy`: pure
functions over plain data, plus two small readers over the event log. The
daemon calls it; it calls nothing in the daemon.
"""
from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

import yaml

from .context import planned_outputs
from .models import EventKind, GateType

LOW, MEDIUM, HIGH = "low", "medium", "high"
TIERS = (LOW, MEDIUM, HIGH)
_RANK = {LOW: 0, MEDIUM: 1, HIGH: 2}

DEFAULT_POLICY_PATH = Path(__file__).with_name("gate_policy.yaml")
POLICY_FILE_ENV = "AUTONOMOUS_GATE_POLICY_FILE"
# The switch for policy ANSWERS. The tier is computed and shown either way.
POLICY_ENABLED_ENV = "AUTONOMOUS_GATE_POLICY"

# The only gates a rule may name. A policy file listing any other gate type is
# refused whole: clarification, design approval and code review stay with a
# person, and a typo must not widen that.
POLICY_GATES = (GateType.PLAN_APPROVAL, GateType.RELEASE_APPROVAL)


class PolicyError(ValueError):
    """The policy file cannot be used. Callers treat this as "no policy"."""


def higher(a: str, b: str) -> str:
    """The higher of two tiers."""
    return a if _RANK[a] >= _RANK[b] else b


def is_lower(a: str, b: str) -> bool:
    return _RANK[a] < _RANK[b]


@dataclass(frozen=True)
class Tier:
    tier: str
    reasons: tuple[str, ...] = ()

    def describe(self) -> str:
        return f"{self.tier} ({'; '.join(self.reasons)})" if self.reasons else self.tier


@dataclass(frozen=True)
class Rule:
    name: str
    gate: GateType
    tiers: tuple[str, ...]


@dataclass(frozen=True)
class Policy:
    version: int
    max_files: int
    high_paths: tuple[str, ...]
    test_paths: tuple[str, ...]
    doc_paths: tuple[str, ...]
    game_repos: tuple[str, ...]
    rules: tuple[Rule, ...]
    release_repos: tuple[str, ...] = ()
    review_first: int = 10
    then_one_in: int = 4
    ceilings: dict = field(default_factory=dict)

    def responder_name(self, rule: Rule) -> str:
        """The name recorded beside responder kind `policy` (DEV-977)."""
        return f"{rule.name}@{self.version}"


# ── Loading ──────────────────────────────────────────────────────────────────

def _strings(value, what: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise PolicyError(f"{what} must be a list of non-empty strings")
    return tuple(v.strip() for v in value)


def parse_policy(data) -> Policy:
    """Validate a parsed policy document. Raises PolicyError on anything odd:
    a policy is a grant of authority, so nothing in it is guessed."""
    if not isinstance(data, dict):
        raise PolicyError("policy must be a mapping")
    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise PolicyError("version must be a positive integer")
    tiers = data.get("tiers") or {}
    if not isinstance(tiers, dict):
        raise PolicyError("tiers must be a mapping")
    max_files = tiers.get("max_files")
    if not isinstance(max_files, int) or isinstance(max_files, bool) or max_files < 1:
        raise PolicyError("tiers.max_files must be a positive integer")

    rules: list[Rule] = []
    seen: set[str] = set()
    allowed = {g.value: g for g in POLICY_GATES}
    raw_rules = data.get("rules") or []
    if not isinstance(raw_rules, list):
        raise PolicyError("rules must be a list")
    for raw in raw_rules:
        if not isinstance(raw, dict):
            raise PolicyError("each rule must be a mapping")
        name, gate = raw.get("name"), raw.get("gate")
        if not isinstance(name, str) or not name.strip() or "@" in name or ":" in name:
            raise PolicyError(f"rule name {name!r} must be a non-empty string without '@' or ':'")
        if name in seen:
            raise PolicyError(f"rule name {name!r} is used twice")
        seen.add(name)
        if gate not in allowed:
            raise PolicyError(f"rule {name!r}: gate {gate!r} is not one a policy may answer "
                              f"({', '.join(allowed)})")
        rule_tiers = _strings(raw.get("tiers"), f"rule {name!r}: tiers")
        if not rule_tiers or any(t not in (LOW, MEDIUM) for t in rule_tiers):
            raise PolicyError(f"rule {name!r}: tiers must be drawn from low and medium; "
                              f"the high tier is never answered by policy")
        rules.append(Rule(name=name.strip(), gate=allowed[gate], tiers=rule_tiers))

    audit = data.get("audit") or {}
    review_first = audit.get("review_first", 10)
    then_one_in = audit.get("then_one_in", 4)
    for label, n in (("audit.review_first", review_first), ("audit.then_one_in", then_one_in)):
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            raise PolicyError(f"{label} must be a positive integer")

    ceilings = data.get("ceilings") or {}
    if not isinstance(ceilings, dict) or any(k not in (LOW, MEDIUM) for k in ceilings):
        raise PolicyError("ceilings must map low and medium to a ceiling or null")
    for tier_name, value in ceilings.items():
        if value is None:
            continue
        if not isinstance(value, dict) or not value or set(value) - {"tokens", "model_minutes"} \
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0
                       for v in value.values()):
            raise PolicyError(f"ceilings.{tier_name} must be null or positive "
                              f"tokens and/or model_minutes")

    return Policy(
        version=version, max_files=max_files,
        high_paths=_strings(tiers.get("high_paths"), "tiers.high_paths"),
        test_paths=_strings(tiers.get("test_paths"), "tiers.test_paths"),
        doc_paths=_strings(tiers.get("doc_paths"), "tiers.doc_paths"),
        game_repos=_strings(tiers.get("game_repos"), "tiers.game_repos"),
        release_repos=_strings(data.get("release_repos"), "release_repos"),
        rules=tuple(rules), review_first=review_first, then_one_in=then_one_in,
        ceilings=dict(ceilings))


def load_policy(path: "Path | str | None" = None) -> Policy:
    """Read the policy file. Raises PolicyError if it is missing or invalid."""
    target = Path(path or os.environ.get(POLICY_FILE_ENV) or DEFAULT_POLICY_PATH)
    try:
        data = yaml.safe_load(target.read_text())
    except (OSError, yaml.YAMLError) as e:
        raise PolicyError(f"cannot read gate policy {target}: {e}") from e
    return parse_policy(data)


def policy_answers_enabled() -> bool:
    return os.environ.get(POLICY_ENABLED_ENV, "").strip().lower() in ("1", "true", "yes", "on")


# ── The tier ─────────────────────────────────────────────────────────────────

def _matches(path: str, patterns: Iterable[str], *, fold: bool = False) -> Optional[str]:
    """The first pattern *path* matches. `*` crosses `/`, and a leading `**/`
    also matches at the repository root."""
    subject = path.lower() if fold else path
    for pat in patterns:
        p = pat.lower() if fold else pat
        if fnmatch.fnmatchcase(subject, p) or (
                p.startswith("**/") and fnmatch.fnmatchcase(subject, p[3:])):
            return pat
    return None


def _normalise(path: str) -> Optional[str]:
    """A repository-relative path, or None for one that is absolute or climbs
    out — which no tier rule should be asked to judge."""
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if not p or p.startswith("/") or ".." in p.split("/"):
        return None
    return p


def tier_for_paths(paths: Iterable[str], policy: Policy, *, repo: Optional[str],
                   self_target: bool, existing: "Optional[set[str]]" = None) -> Tier:
    """The consequence tier of writing *paths* into *repo*.

    *existing* is the subset of *paths* known to exist at base_ref, or None
    when that could not be established. Unknown counts as "may exist": the
    only rule that reads it is the one that makes a plan LOW for creating
    files only, and it must not fire on a guess.
    """
    raw = [p for p in paths if isinstance(p, str) and p.strip()]
    if not raw:
        return Tier(HIGH, ("no planned files could be read",))
    clean: list[str] = []
    for p in raw:
        n = _normalise(p)
        if n is None:
            return Tier(HIGH, (f"path {p!r} is absolute or leaves the repository",))
        clean.append(n)
    clean = list(dict.fromkeys(clean))

    high: list[str] = []
    if self_target:
        high.append("the target is this pipeline's own repository")
    sensitive = [(p, pat) for p in clean
                 if (pat := _matches(p, policy.high_paths, fold=True)) is not None]
    if sensitive:
        shown = ", ".join(f"{p} [{pat}]" for p, pat in sensitive[:4])
        more = f" and {len(sensitive) - 4} more" if len(sensitive) > 4 else ""
        high.append(f"touches build, signing, CI or credential paths: {shown}{more}")
    if len(clean) > policy.max_files:
        high.append(f"{len(clean)} files, more than {policy.max_files}")
    if high:
        return Tier(HIGH, tuple(high))

    if all(_matches(p, policy.test_paths) for p in clean):
        return Tier(LOW, ("tests only",))
    if all(_matches(p, policy.doc_paths) for p in clean):
        return Tier(LOW, ("documentation only",))
    if repo and repo in policy.game_repos and existing is not None \
            and not (set(clean) & {_normalise(e) or e for e in existing}):
        return Tier(LOW, (f"new files only, in game target {repo}",))
    return Tier(MEDIUM, ("changes existing source outside the low-tier families",))


def outside_plan(delivered: Iterable[str], planned: Iterable[str],
                 policy: Policy) -> list[str]:
    """Delivered files the plan never declared, other than test files. The
    reviewer writes tests after the code-review gate, so those are expected;
    anything else means the run wrote outside what the plan was tiered on."""
    declared = {n for p in planned if (n := _normalise(p)) is not None}
    out = []
    for p in delivered:
        n = _normalise(p)
        if n is None or (n not in declared and not _matches(n, policy.test_paths)):
            out.append(p)
    return sorted(set(out))


def plan_repo(plan: dict) -> Optional[str]:
    """The repository a plan targets, as the test strategy names it."""
    if not isinstance(plan, dict):
        return None
    for key in ("test_strategy", "output_location"):
        section = plan.get(key)
        if isinstance(section, dict) and isinstance(section.get("repo"), str) \
                and section["repo"].strip():
            return section["repo"].strip()
    return None


def tier_for_plan(plan, policy: Policy, *, self_target: bool,
                  existing: "Optional[set[str]]" = None) -> Tier:
    """The tier of an accepted plan, from its implement phase's outputs."""
    if not isinstance(plan, dict):
        return Tier(HIGH, ("the plan could not be read",))
    return tier_for_paths(planned_outputs(plan), policy, repo=plan_repo(plan),
                          self_target=self_target, existing=existing)


# ── The decision ─────────────────────────────────────────────────────────────

def rule_for(policy: Policy, gate_type: GateType, tier: str) -> Optional[Rule]:
    """The rule that may answer a *gate_type* gate on *tier*, if any."""
    if tier not in (LOW, MEDIUM):
        return None
    for rule in policy.rules:
        if rule.gate == gate_type and tier in rule.tiers:
            return rule
    return None


# ── The record (event log) ───────────────────────────────────────────────────
#
# A spec's tier is the highest TIER_ASSIGNED event it has. Assignments only
# ever raise it: the daemon records the computed tier at plan time and again
# at release, and a person may record a higher one. There is no event that
# lowers a tier, so no reader has to decide whether one is legitimate.

def record_tier(db, spec_id: str, tier: Tier, *, source: str, policy: Optional[Policy],
                by: "tuple[str, str]" = ("pipeline", "gate_policy")) -> None:
    db.record_event(
        EventKind.TIER_ASSIGNED, spec_id=spec_id,
        payload={"tier": tier.tier, "reasons": list(tier.reasons), "source": source,
                 "policy_version": policy.version if policy is not None else None,
                 "by": {"kind": by[0], "name": by[1]}})


def raise_tier(db, spec_id: str, tier: str, by: "tuple[str, str]",
               reason: str = "", policy: Optional[Policy] = None) -> Tier:
    """Record a person's higher tier. Raises ValueError for an unknown tier
    or one below what the spec already has: a tier is raised, never lowered."""
    if tier not in TIERS:
        raise ValueError(f"tier must be one of {', '.join(TIERS)}")
    current = effective_tier(db, spec_id)
    if current is not None and is_lower(tier, current.tier):
        raise ValueError(f"spec {spec_id} is {current.tier}; a tier can be raised, "
                         f"never lowered")
    assigned = Tier(tier, (reason.strip() or f"raised by {by[1]}",))
    record_tier(db, spec_id, assigned, source="raised", policy=policy, by=by)
    return assigned


def effective_tier(db, spec_id: str) -> Optional[Tier]:
    """The spec's tier: the highest assigned, with that assignment's reasons.
    None when no tier was ever assigned (a spec planned before DEV-980)."""
    best: Optional[Tier] = None
    for event in db.list_events_by_kind(spec_id=spec_id, kind=EventKind.TIER_ASSIGNED, limit=200):
        payload = event.payload or {}
        tier = payload.get("tier")
        if tier not in TIERS:
            continue
        if best is None or is_lower(best.tier, tier):
            best = Tier(tier, tuple(str(r) for r in payload.get("reasons") or ()))
    return best


def computed_tier(db, spec_id: str) -> Optional[str]:
    """The highest tier the pipeline itself computed — the floor a person's
    assignment may not go below."""
    best: Optional[str] = None
    for event in db.list_events_by_kind(spec_id=spec_id, kind=EventKind.TIER_ASSIGNED, limit=200):
        payload = event.payload or {}
        if (payload.get("by") or {}).get("kind") != "pipeline":
            continue
        tier = payload.get("tier")
        if tier in TIERS and (best is None or is_lower(best, tier)):
            best = tier
    return best


# ── The sampled audit ────────────────────────────────────────────────────────

def record_audit(db, gate, *, verdict: str, by: "tuple[str, str]", notes: str = "",
                 tier: Optional[str] = None) -> None:
    """Record one after-the-fact review of a policy answer."""
    if verdict not in ("agree", "disagree"):
        raise ValueError(f"verdict must be 'agree' or 'disagree', got {verdict!r}")
    rule, _, version = (gate.responded_by_name or "").partition("@")
    db.record_event(
        EventKind.POLICY_AUDITED, spec_id=gate.spec_id, gate_id=gate.id,
        payload={"gate_id": gate.id, "gate_type": gate.gate_type.value,
                 "verdict": verdict, "tier": tier, "rule": rule,
                 "policy_version": int(version) if version.isdigit() else None,
                 "by": {"kind": by[0], "name": by[1]}, "notes": notes})


def suspended_tiers(db, policy: Policy) -> set[str]:
    """Tiers the audit has sent back to human answers under this policy
    version: one recorded disagreement is enough, and only a new version of
    the policy file lifts it. A disagreement that names no tier suspends
    both, since nothing says which one it was about."""
    out: set[str] = set()
    for event in db.list_events_of_kind(EventKind.POLICY_AUDITED):
        payload = event.payload or {}
        if payload.get("verdict") != "disagree" or payload.get("policy_version") != policy.version:
            continue
        tier = payload.get("tier")
        out |= {tier} if tier in (LOW, MEDIUM) else {LOW, MEDIUM}
    return out


def audit_due(ordinal: int, policy: Policy) -> bool:
    """Whether the *ordinal*-th policy answer (1-based, oldest first) is in
    the review sample: all of the first few, then every n-th after them."""
    if ordinal <= policy.review_first:
        return True
    return (ordinal - policy.review_first) % policy.then_one_in == 0


def policy_answers(db, policy: Policy) -> list[dict]:
    """Every policy answer, oldest first, with its place in the review sample
    and the review it has had. This is the audit's whole list: nothing a
    policy approved is left off it."""
    verdicts: dict[str, dict] = {}
    for event in reversed(db.list_events_of_kind(EventKind.POLICY_AUDITED)):
        payload = event.payload or {}
        if payload.get("gate_id"):
            verdicts[payload["gate_id"]] = payload  # the latest review wins
    out = []
    for ordinal, gate in enumerate(db.list_gates_answered_by("policy"), start=1):
        tier = effective_tier(db, gate.spec_id)
        review = verdicts.get(gate.id)
        out.append({
            "ordinal": ordinal, "gate_id": gate.id, "spec_id": gate.spec_id,
            "gate_type": gate.gate_type.value, "rule": gate.responded_by_name,
            "responded_at": gate.responded_at.isoformat() if gate.responded_at else None,
            "tier": tier.tier if tier else None,
            "review_due": audit_due(ordinal, policy),
            "verdict": review.get("verdict") if review else None,
            "reviewed_by": (review.get("by") or {}).get("name") if review else None,
            "notes": review.get("notes") if review else None,
        })
    return out


def audit_summary(answers: list[dict]) -> dict:
    due = [a for a in answers if a["review_due"]]
    return {"answers": len(answers), "review_due": len(due),
            "reviewed": sum(1 for a in answers if a["verdict"]),
            "outstanding": sum(1 for a in due if not a["verdict"]),
            "agree": sum(1 for a in answers if a["verdict"] == "agree"),
            "disagree": sum(1 for a in answers if a["verdict"] == "disagree")}
