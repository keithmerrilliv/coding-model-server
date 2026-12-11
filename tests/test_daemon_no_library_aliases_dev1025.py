"""DEV-1025: the daemon modules call the library by its own names.

After the DEV-1007 split twelve module-level aliases remained, such as
`_detect_build_failure = _diagnostics.detect_build_failure`. Each was a second
name for one function: a test that patched the alias missed every caller that
used the library's name.
"""
import ast

from daemon_sources import DAEMON_SOURCES


def _aliases(path):
    """Module-level `name = other` and `name = module.attr` assignments."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)):
            continue
        if isinstance(node.value, (ast.Name, ast.Attribute)):
            yield f"{path.name}:{node.lineno} {node.targets[0].id} = {ast.unparse(node.value)}"


def test_no_daemon_module_renames_a_library_name():
    found = [a for path in DAEMON_SOURCES for a in _aliases(path)]
    assert found == [], "call the library name directly:\n" + "\n".join(found)
