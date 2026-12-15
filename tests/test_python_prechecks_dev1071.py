"""DEV-1071: a repository import with a stand-in definition in its `except`."""
from pathlib import Path

from coding_model_autonomous import languages
from coding_model_autonomous.languages import python_prechecks as pp

PKGS = frozenset({"coding_model_autonomous"})

# spec_87747f8c retry 3: the attempt the reviewer passed with both stubs in it.
ARCHIVED = '''\
import logging

try:
    from .executor import _count_declarations, artifact_path
except ImportError:
    # Fallback for environments where executor module isn't available yet
    def _count_declarations(content: str) -> int:
        return len([l for l in content.splitlines() if l.strip()])

    def artifact_path(spec_dir, rel_path):
        return spec_dir / rel_path


try:
    from .models import ArtifactKind
except ImportError:
    class ArtifactKind(str):
        CODE = "code"

logger = logging.getLogger("orchestrator.workspace")
'''


def _hits(source: str, path: str = "src/coding_model_autonomous/workspace.py"):
    return pp.standin_imports([(path, source)], PKGS)


def test_the_archived_attempt_is_flagged_once_per_stand_in():
    hits = _hits(ARCHIVED)
    assert [(v.line, v.kind) for v in hits] == [
        (7, pp.KIND_STANDIN_IMPORT), (10, pp.KIND_STANDIN_IMPORT),
        (17, pp.KIND_STANDIN_IMPORT)]
    assert "`ArtifactKind`" in hits[2].message
    assert "from .models import ArtifactKind" in hits[2].message


def test_an_absolute_import_of_a_repository_package_is_a_repository_import():
    src = ("try:\n    from coding_model_autonomous.models import Spec\n"
           "except ModuleNotFoundError:\n    Spec = dict\n")
    assert len(_hits(src)) == 1


def test_an_optional_third_party_dependency_is_not_flagged():
    src = ("try:\n    from rich.console import Console\n"
           "except ImportError:\n    class Console:\n        pass\n")
    assert _hits(src) == []


def test_a_literal_in_the_handler_is_not_a_stand_in():
    src = ("try:\n    from .models import Spec\n    from .settings import LIMIT\n"
           "except ImportError:\n    Spec = None\n    LIMIT = 8000\n")
    assert _hits(src) == []


def test_a_fallback_import_path_is_not_a_stand_in():
    src = ("try:\n    from .models import Spec\n"
           "except ImportError:\n    from models import Spec\n")
    assert _hits(src) == []


def test_a_handler_for_another_exception_is_not_read():
    src = ("try:\n    from .models import Spec\n"
           "except KeyError:\n    class Spec:\n        pass\n")
    assert _hits(src) == []


def test_a_file_that_does_not_parse_is_left_to_the_test_run():
    assert _hits("try:\n  from .models import (\n") == []


def test_packages_come_from_the_file_set_and_skip_container_directories():
    assert pp.repository_packages(
        ["src/coding_model_autonomous/workspace.py", "tests/test_x.py",
         "README.md"]) == {"coding_model_autonomous", "workspace", "test_x"}


def test_the_pack_reports_it_in_the_build_failure_shape():
    path = "src/coding_model_autonomous/workspace.py"
    result = languages.pack_for_framework("pytest").run_prechecks(
        [(path, ARCHIVED)], [], {})
    assert result.failed()
    assert result.report().splitlines()[0].startswith(f"{path}:7:1: error: ")
    assert result.event_payload()[0]["kind"] == pp.KIND_STANDIN_IMPORT
    assert result.summary()


def test_this_repository_has_no_stand_in_imports():
    """The check cannot see which lines an attempt wrote, so a stand-in the
    repository already carried would be charged to whoever edits that file."""
    root = Path(__file__).resolve().parents[1]
    files = [(str(p.relative_to(root)), p.read_text(encoding="utf-8"))
             for d in ("src", "scripts", "tests", "mac_runner")
             for p in sorted((root / d).rglob("*.py"))]
    result = pp.run_python_prechecks(files, [])
    assert [v.error_line() for v in result.violations] == []
