"""DEV-1113: missing_equatable ignores a static call or read through a type.

spec_22667c13 (DEV-1108, Electric Sheep) declared `IntensityCurve`, a caseless
enum used as a namespace, and asserted `IntensityCurve.strength(…) == 0`. The
compared value is the Float that `strength` returns; no `IntensityCurve`
value can exist. The check flagged it, and the architect spent a round
writing notes for the check instead of the code.

Two causes, both fixed: a type named only as the receiver of a static member
counted as compared, and a member declared `var x: Float = IntensityCurve.…`
resolved to a type text that included the initialiser.
"""

from coding_model_autonomous import design_testability as dt

# Trimmed from spec_22667c13's design, with every Equatable line removed and
# C3 changed to compare two static-call results, as the ticket reproduces it.
NAMESPACE_DESIGN = """# Architecture: per-distortion intensity curve

## Overview
A namespace enum maps a slider position to a strength. Language: Swift.

## Components
| Component | Role |
|---|---|
| `IntensityCurve` (new file) | Namespace enum: `defaultSlider`, `top(for:)`, `strength(slider:for:)`. |
| `HallucinationEngine` | Holds the slider. |

## File Structure
~~~
ElectricSheep/IntensityCurve.swift          NEW
ElectricSheep/HallucinationEngine.swift     MODIFIED
ElectricSheepTests/IntensityCurveTests.swift NEW
~~~

## Data Models

### `enum IntensityCurve` (uninhabited namespace)

- `static let defaultSlider: Float = 0.5`
- `static func top(for type: HallucinationType) -> Float`
- `static func strength(slider: Float, for type: HallucinationType) -> Float`

### `HallucinationEngine`

- `var intensitySlider: Float = IntensityCurve.defaultSlider { didSet { apply() } }`
- `var forcingIntensity: Float = IntensityCurve.strength(slider: IntensityCurve.defaultSlider, for: .factualErrors)`

## Acceptance Criteria Checklist

- [ ] C1: `strength` at slider 0 is 0.
- [ ] C3: `strength` at slider 0.5 is a quarter of `top`.
- [ ] C4a: a slider below 0 clamps to 0.
- [ ] C5: a new engine starts at the default slider and its strength.

## Criterion Seams

- **C1** | setup: `(none)` | act: `` let s = IntensityCurve.strength(slider: 0, for: HallucinationType.factualErrors) `` | assert: `` s == 0 ``
- **C3** | setup: `(none)` | act: `` let x = 1 `` | assert: `` IntensityCurve.strength(slider: 0.5, for: .factualErrors) == IntensityCurve.top(for: .factualErrors) * 0.25 ``
- **C4a** | setup: `(none)` | act: `` let below = IntensityCurve.strength(slider: -1, for: HallucinationType.factualErrors) `` | assert: `` below == 0 && abs(below - IntensityCurve.top(for: .factualErrors)) < 1 ``
- **C5** | setup: `let engine = HallucinationEngine()` | act: `` let e = IntensityCurve.strength(slider: IntensityCurve.defaultSlider, for: .factualErrors) `` | assert: `` engine.intensitySlider == IntensityCurve.defaultSlider && abs(engine.forcingIntensity - e) < 1e-6 ``
"""


def _equatable(design_md: str) -> list:
    return [f for f in dt.check_design_testability(design_md)
            if f.kind == dt.KIND_MISSING_EQUATABLE]


def test_the_spec_22667c13_reproduction_raises_no_equatable_finding():
    assert dt.parse_checklist(NAMESPACE_DESIGN), "the check must reach the seams"
    assert _equatable(NAMESPACE_DESIGN) == []


def test_static_members_lists_static_funcs_and_lets():
    assert dt.static_members(NAMESPACE_DESIGN) == frozenset(
        {"defaultSlider", "top", "strength"})


def test_a_name_that_is_also_a_case_is_not_static():
    md = "static let miss = 1\nenum HitOutcome { case hit, miss }"
    assert dt.static_members(md) == frozenset()


def test_a_static_call_or_read_is_not_a_comparison_of_the_type():
    types = {"IntensityCurve"}
    statics = frozenset({"strength", "top", "defaultSlider"})
    assert dt._compared_types(
        "`IntensityCurve.strength(slider: 0, for: .a) == 0`",
        types, {}, statics) == set()
    assert dt._compared_types(
        "`x == IntensityCurve.defaultSlider`", types, {}, statics) == set()
    assert dt._compared_types(
        "`IntensityCurve . top(for: .a) == 1`", types, {}, statics) == set()


def test_a_bare_mention_still_counts():
    """Negative controls: an instance, an initialiser, a generic argument,
    an enum case, and a static mention beside a bare one all still count."""
    types = {"IntensityCurve"}
    statics = frozenset({"strength"})
    for span in ("`a == IntensityCurve(level: 1)`",
                 "`xs == [IntensityCurve]()`",
                 "`r == IntensityCurve.low`",
                 "`IntensityCurve.strength(1) == 0 && c == IntensityCurve(1)`"):
        assert dt._compared_types(span, types, {}, statics) == types, span


def test_without_statics_the_old_reading_holds():
    """Callers that pass no statics keep the previous behaviour."""
    assert dt._compared_types(
        "`IntensityCurve.strength(slider: 0, for: .a) == 0`",
        {"IntensityCurve"}, {}) == {"IntensityCurve"}


def test_declared_member_types_stop_at_the_initialiser():
    members = dt.declared_members(NAMESPACE_DESIGN)
    assert members["intensitySlider"] == "Float"
    assert members["forcingIntensity"] == "Float"


def test_a_real_comparison_of_the_namespace_type_still_fires():
    """If an assert compares the type itself, the finding stays."""
    md = NAMESPACE_DESIGN.replace(
        "assert: `` s == 0 ``", "assert: `` IntensityCurve(raw: 1) == nil ``")
    found = {f.criterion.split(":")[0].strip("* ") for f in _equatable(md)}
    assert any(c.startswith("C1") for c in found), found
