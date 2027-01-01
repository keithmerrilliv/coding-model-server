"""Who gets the card next.

One model fits on the card, and a request that finds another one there is told
to ask again shortly. Without an order, whoever asks at the right moment wins,
and with many specs at work one request can lose for an hour (DEV-1237). This
keeps the order: what each waiting model is called, since when somebody asks
for it, and when it was last asked for. It starts nothing and stops nothing.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Hashable, Optional

# A waiter asks every 5 seconds. One that missed this many asks has gone away.
FORGET_S = 20.0
# A loaded model takes requests without regard to the queue for this long, so
# that several that waited for it run on one load. Longer than one interval.
JOIN_S = 15.0
# How long others may have waited before a loaded model takes nothing new. A
# swap costs 20 to 60 seconds, which a much shorter wait would not be worth.
PATIENCE_S = 90.0


@dataclass
class _Waiter:
    agent: str
    since: float
    asked: float


class CardQueue:
    """The waiting models of one card. Not thread-safe: the caller holds its swap lock."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._waiting: dict[Hashable, _Waiter] = {}
        self._loaded_at: Optional[float] = None

    def turned_away(self, model: Hashable, agent: Optional[str]) -> None:
        """*model* could not be had just now. It keeps the place of its first ask."""
        now = self._clock()
        self._drop_the_gone(now)
        waiter = self._waiting.setdefault(model, _Waiter(agent or "?", now, now))
        waiter.asked = now

    def loaded(self, model: Hashable) -> None:
        """*model* is on the card now, and waits no longer."""
        self._waiting.pop(model, None)
        self._loaded_at = self._clock()

    def ahead_for_a_swap(self, model: Hashable) -> Optional[str]:
        """The agent that has waited longer than *model* for the card, if any."""
        first = self._longest(other_than=None)
        return first.agent if first and self._waiting.get(model) is not first else None

    def ahead_of_the_loaded(self, model: Hashable) -> Optional[str]:
        """The agent for whose sake the loaded *model* takes no new request, if any."""
        now = self._clock()
        if self._loaded_at is not None and now - self._loaded_at < JOIN_S:
            return None
        first = self._longest(other_than=model)
        return first.agent if first and now - first.since >= PATIENCE_S else None

    def waiting(self) -> list[dict]:
        """Who waits, the longest first, for the status page. Needs no lock:
        it works on a copy and changes nothing."""
        now = self._clock()
        return [{"agent": w.agent, "seconds": int(now - w.since)}
                for w in sorted(list(self._waiting.values()), key=lambda w: w.since)
                if now - w.asked <= FORGET_S]

    def _longest(self, other_than: Optional[Hashable]) -> Optional[_Waiter]:
        self._drop_the_gone(self._clock())
        return min((w for model, w in self._waiting.items() if model != other_than),
                   key=lambda w: w.since, default=None)

    def _drop_the_gone(self, now: float) -> None:
        for model in [m for m, w in self._waiting.items() if now - w.asked > FORGET_S]:
            del self._waiting[model]
