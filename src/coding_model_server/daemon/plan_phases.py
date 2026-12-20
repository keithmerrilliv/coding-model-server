"""A plan must carry its phases at the top level (DEV-1121).

`_bootstrap_tasks` reads ``plan["phases"]`` and nothing else. A plan whose
``phases`` is missing, empty or not a list aborts there with "plan YAML has no
phases", which happens only after the plan gate has been approved.

On spec_b059bd43 (2026-12-20) the planner indented ``phases:`` under
``constraints:``. Every plan check passed (the DEV-601 path check returns no
problems when it finds no phase paths), a plan_approval gate opened, it was
approved, and the daemon aborted at once. The nesting is easy to miss when a
plan is read by eye, so this check runs before the gate and bounces the plan
back to the planner with the problem named, the same way DEV-426 and DEV-483
bounce theirs.

Malformed YAML is not this check's problem: the other plan checks and
`_bootstrap_tasks` already report it.
"""
from __future__ import annotations

from typing import Any

import yaml

# How deep to look for a misplaced `phases` key. The real case was one level
# down; two more levels cover a plan nested one step further without walking a
# whole document.
_MAX_NESTED_DEPTH = 3


def nested_phases_keys(plan: Any, *, _prefix: str = "", _depth: int = 0) -> list[str]:
    """Dotted paths of every `phases` key below the top level of ``plan``.

    Looks only through mappings (a list of phases is the content, not a place
    a misplaced key would hide), to a depth of ``_MAX_NESTED_DEPTH``.
    """
    found: list[str] = []
    if not isinstance(plan, dict) or _depth >= _MAX_NESTED_DEPTH:
        return found
    for key, value in plan.items():
        if not isinstance(value, dict):
            continue
        here = f"{_prefix}{key}"
        if "phases" in value:
            found.append(f"{here}.phases")
        found.extend(nested_phases_keys(value, _prefix=f"{here}.", _depth=_depth + 1))
    return found


def phases_problems(yaml_text: str) -> list[str]:
    """Problems with the plan's top-level `phases`, or [] if it is a non-empty list."""
    try:
        plan = yaml.safe_load(yaml_text)
    except yaml.YAMLError:
        return []
    if not isinstance(plan, dict):
        return [f"the plan is not a mapping (got {type(plan).__name__}), so it has "
                f"no top-level `phases`"]

    phases = plan.get("phases")
    if isinstance(phases, list) and phases:
        return []

    if "phases" not in plan:
        problem = "the plan has no top-level `phases` key"
    elif phases is None or phases == []:
        problem = "the plan's top-level `phases` is empty"
    else:
        problem = (f"the plan's top-level `phases` is a {type(phases).__name__}, "
                   f"not a list of phases")

    nested = nested_phases_keys(plan)
    if nested:
        where = ", ".join(f"`{p}`" for p in nested)
        problem += (f"; `phases` was found nested at {where}. Move it to the top "
                    f"level of the plan, at the same indentation as `title` and "
                    f"`test_strategy`")
    return [problem]


REJECTION_GUIDANCE = (
    "The plan has no usable `phases`. The pipeline builds its tasks from the "
    "plan's top-level `phases` key only: a list of phase mappings, each with "
    "its role and files. Without it nothing can run, and the spec would fail "
    "after the plan was approved. Re-emit the plan with `phases` at the top "
    "level. Keep every other key as it is."
)
