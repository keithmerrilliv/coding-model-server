"""DEV-1083: a file's lone struct is not charged for state the design adds to a class.

spec_fdde0836 (Electric Sheep, DEV-1080) added `let session: Int` to the class
`ImmersiveRenderLoop`. Its file also declares one struct,
`HallucinationCompositorConfig`, and the single-value-type shortcut (DEV-828)
charged the new state to that struct: one architect round lost to a type the
design never touched.
"""

from coding_model_autonomous.design_testability import (
    KIND_UNDECLARED_MUTABILITY,
    check_declared_mutability,
)

PATH = "ElectricSheep/ImmersiveRenderLoop.swift"

# The shape of the real file at Electric Sheep main eaf521f, cut down.
RENDER_LOOP = """#if os(visionOS)
import SwiftUI
import CompositorServices

struct HallucinationCompositorConfig: CompositorLayerConfiguration {
    func makeConfiguration(
        capabilities: LayerRenderer.Capabilities,
        configuration: inout LayerRenderer.Configuration
    ) { }
}

nonisolated final class ImmersiveRenderLoop: @unchecked Sendable {
    let layerRenderer: LayerRenderer
}
#endif
"""

STRUCT_ONLY = """import SwiftUI

struct HallucinationCompositorConfig: CompositorLayerConfiguration {
    func makeConfiguration() { }
}
"""

# A File Structure line in the words that arm the check. spec_fdde0836's
# rejected first design is not archived; its passing second design wrote
# "+session prop", which the add-state wording does not match.
FS_LINE = "ImmersiveRenderLoop.swift  # modified: adds a stored `session` property"


def _design(fs_line, body=""):
    return ("## File Structure\n\n```\nElectricSheep/\n"
            f"  {fs_line}\n```\n\n## Data Models\n\n" + body + "\n")


def _kinds(md, source):
    return {f.kind for f in check_declared_mutability(md, {PATH: source})}


def test_state_added_beside_a_class_is_not_charged_to_the_lone_struct():
    assert KIND_UNDECLARED_MUTABILITY not in _kinds(_design(FS_LINE), RENDER_LOOP)


def test_the_lone_struct_is_still_charged_when_the_design_names_it():
    md = _design("ImmersiveRenderLoop.swift  # add a stored `foveation` flag to "
                 "HallucinationCompositorConfig")
    assert KIND_UNDECLARED_MUTABILITY in _kinds(md, RENDER_LOOP)


def test_the_lone_struct_is_still_charged_when_data_models_declares_it():
    md = _design(FS_LINE, "- `HallucinationCompositorConfig`: gains `var foveation: Bool`\n")
    assert KIND_UNDECLARED_MUTABILITY in _kinds(md, RENDER_LOOP)


def test_a_file_whose_only_type_is_a_struct_keeps_the_shortcut():
    """DEV-828's shortcut stands where there is truly nowhere else for the state."""
    assert KIND_UNDECLARED_MUTABILITY in _kinds(_design(FS_LINE), STRUCT_ONLY)


def test_an_attributed_class_counts_as_a_reference_type():
    src = STRUCT_ONLY + "\n@MainActor\n@Observable final class Holder {\n}\n"
    assert KIND_UNDECLARED_MUTABILITY not in _kinds(_design(FS_LINE), src)


def test_an_actor_counts_as_a_reference_type():
    src = STRUCT_ONLY + "\nactor Holder {\n}\n"
    assert KIND_UNDECLARED_MUTABILITY not in _kinds(_design(FS_LINE), src)


def test_a_nested_class_does_not_count():
    """Only a top-level class is somewhere else for the file's new state to go."""
    src = ("struct HallucinationCompositorConfig {\n"
           "    final class Cache { }\n"
           "}\n")
    assert KIND_UNDECLARED_MUTABILITY in _kinds(_design(FS_LINE), src)
