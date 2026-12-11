"""A spec's spend and its ceiling (DEV-973).

Every other budget in the pipeline bounds one call or one counter. This one
bounds the whole spec, in the two units the event log totals reliably: tokens
and model minutes. Time spent waiting at a gate is not spend.

Pure functions over the event log. The daemon checks the ceiling between
tasks (`daemon/spend_gate`), never during a call.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Optional

from .models import EventKind

TOKENS_ENV = "AUTONOMOUS_SPEND_CEILING_TOKENS"
MINUTES_ENV = "AUTONOMOUS_SPEND_CEILING_MODEL_MINUTES"


@dataclass(frozen=True)
class Spend:
    calls: int
    tokens: int
    model_minutes: float


@dataclass(frozen=True)
class Ceiling:
    """Either limit may be absent; a ceiling with neither is no ceiling."""
    tokens: Optional[int] = None
    model_minutes: Optional[float] = None
    source: str = ""

    def __bool__(self) -> bool:
        return self.tokens is not None or self.model_minutes is not None

    def describe(self) -> str:
        parts = []
        if self.tokens is not None:
            parts.append(f"{self.tokens:,} tokens")
        if self.model_minutes is not None:
            parts.append(f"{self.model_minutes:g} model minutes")
        return " or ".join(parts) or "none"


def spend_of(db, spec_id: str) -> Spend:
    """What the spec's model calls have cost so far."""
    calls, tokens, duration_ms = db.model_call_totals(spec_id)
    return Spend(calls=calls, tokens=tokens, model_minutes=duration_ms / 60000)


def _positive(value, cast):
    try:
        number = cast(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def ceiling_from_mapping(data, source: str) -> Ceiling:
    """A ceiling from `{tokens, model_minutes}`; anything unreadable is absent."""
    if not isinstance(data, dict):
        return Ceiling()
    return Ceiling(tokens=_positive(data.get("tokens"), int),
                   model_minutes=_positive(data.get("model_minutes"), float),
                   source=source)


def env_ceiling() -> Ceiling:
    return Ceiling(tokens=_positive(os.environ.get(TOKENS_ENV), int),
                   model_minutes=_positive(os.environ.get(MINUTES_ENV), float),
                   source="environment")


def ceiling_for(db, spec_id: str, *, tier_default: Optional[dict] = None) -> Ceiling:
    """The ceiling in force: the latest one set on the spec, else the
    environment's, else the default for the spec's tier. An empty Ceiling
    means the spec has none, which is the behaviour before DEV-973."""
    events = db.list_events_by_kind(spec_id=spec_id, kind=EventKind.SPEND_CEILING_SET, limit=1)
    if events:
        return ceiling_from_mapping(events[0].payload or {}, "set on the spec")
    return env_ceiling() or ceiling_from_mapping(tier_default, "tier default")


def set_ceiling(db, spec_id: str, ceiling: Ceiling, by: "tuple[str, str]", reason: str = "",
                gate_id: "str | None" = None) -> None:
    """Record the spec's ceiling. *gate_id* names the spend-ceiling gate whose
    approval this raise answers, so the approval is applied exactly once
    (``raised_by_gate``) while the gate keeps the answer it was given."""
    payload = {"tokens": ceiling.tokens, "model_minutes": ceiling.model_minutes,
               "by": {"kind": by[0], "name": by[1]}, "reason": reason}
    if gate_id:
        payload["gate_id"] = gate_id
    db.record_event(EventKind.SPEND_CEILING_SET, spec_id=spec_id, payload=payload)


def raised_by_gate(db, spec_id: str, gate_id: str) -> bool:
    """Whether the ceiling has already been raised on this gate's approval."""
    events = db.list_events_by_kind(spec_id=spec_id, kind=EventKind.SPEND_CEILING_SET,
                                    limit=1000)
    return any((e.payload or {}).get("gate_id") == gate_id for e in events)


def crossed(spend: Spend, ceiling: Ceiling) -> Optional[str]:
    """Which limit the spend has reached, in words, or None."""
    if ceiling.tokens is not None and spend.tokens >= ceiling.tokens:
        return f"{spend.tokens:,} tokens spent, ceiling {ceiling.tokens:,}"
    if ceiling.model_minutes is not None and spend.model_minutes >= ceiling.model_minutes:
        return (f"{spend.model_minutes:.1f} model minutes spent, "
                f"ceiling {ceiling.model_minutes:g}")
    return None


_NOTE_RE = re.compile(r"\b(tokens|minutes)\s*[=:]\s*([0-9][0-9_,]*(?:\.[0-9]+)?)", re.IGNORECASE)


def raised_ceiling(notes: Optional[str], spend: Spend, previous: Ceiling) -> Ceiling:
    """The ceiling after a person approves going on.

    Notes may name the new limits (`tokens=400000 minutes=90`). A limit the
    notes do not name grows by its previous size on top of what is already
    spent, so an approval always buys a real further allowance and never an
    unbounded one.
    """
    named = {k.lower(): float(v.replace(",", "").replace("_", ""))
             for k, v in _NOTE_RE.findall(notes or "")}
    tokens = previous.tokens
    if "tokens" in named:
        tokens = int(named["tokens"])
    elif tokens is not None:
        tokens = spend.tokens + tokens
    minutes = previous.model_minutes
    if "minutes" in named:
        minutes = named["minutes"]
    elif minutes is not None:
        minutes = round(spend.model_minutes + minutes, 1)
    return Ceiling(tokens=tokens, model_minutes=minutes, source="raised at the ceiling gate")
