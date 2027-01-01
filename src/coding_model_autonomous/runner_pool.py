"""Choosing a Mac runner for a test run.

This module is self-contained: it makes no network call, reads no file,
starts no thread and looks at no global state. It takes settings and
already fetched answers in, and gives a decision out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Mapping

__all__ = [
    "Capabilities",
    "Choice",
    "NO_ANSWER",
    "Runner",
    "choose",
    "load_pool",
    "read_capabilities",
    "xcode_mismatch",
]

_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_LEGACY_URL = "http://127.0.0.1:5050"
NO_ANSWER = "no answer"


@dataclass(frozen=True)
class Runner:
    """One Mac runner the orchestrator can send work to.

    The api_key is kept out of repr so that logging a pool never leaks it.
    """

    name: str
    url: str
    api_key: str = field(repr=False, default="")


@dataclass(frozen=True)
class Capabilities:
    """What one runner says about itself.

    ``repos`` and ``frameworks`` of ``None`` mean "unknown", which is not the
    same as an empty set: an unknown runner is fit, an empty one is not.
    """

    repos: frozenset[str] | None
    frameworks: frozenset[str] | None
    on_device: bool
    busy: int
    xcode: str


@dataclass(frozen=True)
class Choice:
    """The decision for one test run."""

    runner: Runner | None
    wait: bool
    reason: str
    skipped: tuple[tuple[str, str], ...]


def _key_var(name: str) -> str:
    return "MAC_RUNNER_API_KEY_" + name.upper().replace("-", "_")


def load_pool(env: Mapping[str, str]) -> list[Runner]:
    """Decide which runners exist and in what order they are preferred.

    ``MAC_RUNNERS`` lists ``name=url`` pairs in order of preference. Without
    it, the two old settings describe a pool of one, so an existing setup
    keeps working unchanged.
    """
    raw = env.get("MAC_RUNNERS", "")
    if not raw.strip():
        return [
            Runner(
                "mac",
                (env.get("MAC_RUNNER_URL") or _LEGACY_URL).rstrip("/"),
                env.get("MAC_RUNNER_API_KEY", ""),
            )
        ]

    runners: list[Runner] = []
    seen: set[str] = set()
    for piece in raw.split(","):
        piece = piece.strip()
        if not piece:
            continue
        if "=" not in piece:
            raise ValueError(f"MAC_RUNNERS: {piece!r} is not a name=url pair")
        name, _, url = piece.partition("=")
        name = name.strip()
        url = url.strip()
        if not _NAME_RE.match(name):
            raise ValueError(f"MAC_RUNNERS: {piece!r} has an invalid runner name")
        if not url:
            raise ValueError(f"MAC_RUNNERS: {piece!r} has an empty url")
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"MAC_RUNNERS: {piece!r} has an unsupported url scheme")
        if name in seen:
            raise ValueError(f"MAC_RUNNERS: {piece!r} lists the name {name} twice")
        seen.add(name)
        runners.append(Runner(name, url.rstrip("/"), env.get(_key_var(name), "")))

    if not runners:
        raise ValueError("MAC_RUNNERS: holds no runner, only separators")
    return runners


def _string_list(info: Mapping[str, object], key: str) -> frozenset[str] | None:
    value = info.get(key)
    if not isinstance(value, list):
        return None
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            return None
        items.append(item)
    return frozenset(items)


def read_capabilities(info: Mapping[str, object] | None) -> Capabilities | None:
    """Decode one runner's version answer.

    A runner that predates a key does not send it, and a value of the wrong
    type is just as good as missing, so the answer is always usable.
    """
    if info is None:
        return None

    busy_raw = info.get("busy")
    busy = 0
    if not isinstance(busy_raw, bool) and isinstance(busy_raw, int) and busy_raw >= 0:
        busy = busy_raw

    xcode_raw = info.get("xcode")
    xcode = xcode_raw if isinstance(xcode_raw, str) else ""

    return Capabilities(
        repos=_string_list(info, "repos"),
        frameworks=_string_list(info, "frameworks"),
        on_device=info.get("device_tests") is True,
        busy=busy,
        xcode=xcode,
    )


def _skip_reason(
    caps: Capabilities | None, repo: str, framework: str, on_device: bool
) -> str | None:
    if caps is None:
        return NO_ANSWER
    if caps.repos is not None and repo not in caps.repos:
        return f"does not know {repo}"
    if caps.frameworks is not None and framework not in caps.frameworks:
        return f"does not run {framework}"
    if on_device and not caps.on_device:
        return "takes no headset runs"
    return None


def choose(
    pool: list[Runner] | tuple[Runner, ...],
    states: Mapping[str, Capabilities | None],
    *,
    repo: str,
    framework: str,
    on_device: bool = False,
    prefer: str | None = None,
) -> Choice:
    """Pick the one runner a test run should go to, and say why.

    Preference is kept across attempts so that a spec stays on its Mac; then
    a free runner in pool order wins; only when every fit runner is busy does
    the run wait for the least loaded one.
    """
    skipped: list[tuple[str, str]] = []
    fit: list[tuple[Runner, Capabilities]] = []
    for runner in pool:
        caps = states.get(runner.name)
        reason = _skip_reason(caps, repo, framework, on_device)
        if reason is None and caps is not None:
            fit.append((runner, caps))
        elif reason is not None:
            skipped.append((runner.name, reason))

    if not fit:
        if not pool or all(why == NO_ANSWER for _, why in skipped):
            return Choice(None, False, "no runner answers", tuple(skipped))
        return Choice(None, False, "no runner is fit", tuple(skipped))

    if prefer is not None:
        for runner, caps in fit:
            if runner.name == prefer:
                return Choice(runner, caps.busy > 0, "kept", tuple(skipped))

    for runner, caps in fit:
        if caps.busy == 0:
            return Choice(runner, False, "first free", tuple(skipped))

    winner, winner_caps = min(fit, key=lambda pair: (pair[1].busy,))
    return Choice(winner, True, "all busy", tuple(skipped))


def xcode_mismatch(states: Mapping[str, Capabilities | None]) -> str:
    """Warn when the runners that answered disagree about their Xcode.

    One version means the tests mean the same thing on both machines; two
    versions mean a green run on one proves nothing about the other.
    """
    seen: list[tuple[str, str]] = []
    for name, caps in states.items():
        if caps is not None and caps.xcode:
            seen.append((name, caps.xcode))
    if len(seen) < 2:
        return ""
    if len({version for _, version in seen}) == 1:
        return ""
    joined = ", ".join(f"{name} {version}" for name, version in seen)
    return f"runners differ in Xcode: {joined}"
