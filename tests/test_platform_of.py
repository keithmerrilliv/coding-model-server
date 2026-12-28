"""A destination names its platform wherever in it the platform stands (DEV-1167)."""
import pytest

from mac_runner.environment import _platform_of


@pytest.mark.parametrize("destination,platform", [
    ("platform=iOS,id=X", "ios"),
    ("id=X,platform=iOS", "ios"),
    ("platform=visionOS Simulator,name=Apple Vision Pro", "visionos simulator"),
    ("platform=macOS", "macos"),
    ("id=X", ""),
])
def test_platform_of(destination, platform):
    assert _platform_of(destination) == platform
