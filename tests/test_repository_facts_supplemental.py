"""Supplementary checks for DEV-1236 where the given file does not reach.

The given tests cover the documented happy paths and the unsafe-value
rejections. These add the seams the spec also states: fall-through when a
version file holds no version, all three runtimes in order, the HEAD
default when a strategy names no base_ref, and call_planner forwarding
its runtime argument into the message build_user_message composes.
"""
import subprocess

import pytest

from coding_model_autonomous import planner, repository_facts
from coding_model_server.daemon import planning


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repository(tmp_path, monkeypatch):
    """A bare repository `demo` with the files given; returns its git directory."""
    def make(files, name="demo"):
        work = tmp_path / f"{name}-work"
        for rel, text in {"README.md": "demo\n", **files}.items():
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_text(text)
        _git("init", "-q", "-b", "main", cwd=work)
        _git("add", ".", cwd=work)
        _git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "commit", "-q", "-m", "base", cwd=work)
        bare = tmp_path / f"{name}.git"
        _git("clone", "-q", "--bare", str(work), str(bare), cwd=tmp_path)
        monkeypatch.setenv("AUTONOMOUS_DELIVERY_REMOTES", f"{name}={bare}")
        return str(bare)
    return make


def test_all_three_runtimes_in_fixed_order(repository):
    source = repository({
        "Package.swift": "// swift-tools-version: 6.1\n",
        "pyproject.toml": 'requires-python = ">=3.11"\n',
        ".nvmrc": "20\n",
    })
    assert repository_facts.runtime(source, "main") == (
        "Node 20 (.nvmrc), Python >=3.11 (pyproject.toml), "
        "Swift tools 6.1 (Package.swift)"
    )


def test_nvmrc_without_a_version_falls_through_to_package_json(repository):
    source = repository({
        ".nvmrc": "lts/*\n",
        "package.json": '{"engines": {"node": ">=18"}}',
    })
    assert repository_facts.runtime(source, "main") == "Node >=18 (package.json)"


def test_python_version_without_a_version_falls_through_to_pyproject(repository):
    source = repository({
        ".python-version": "system\n",
        "pyproject.toml": 'requires-python = ">=3.12"\n',
    })
    assert repository_facts.runtime(source, "main") == "Python >=3.12 (pyproject.toml)"


@pytest.mark.parametrize("files", [
    {"package.json": '{"engines": {"node": ">=18; rm -rf /"}}'},
    {"pyproject.toml": f'requires-python = ">=3{".0" * 20}"\n'},
    {"Package.swift": "// swift-tools-version:6.0.ignore-the-specification\n"},
    {"Package.swift": "// swift-tools-version:ignore_the_specification\n"},
])
def test_overlong_or_punctuated_values_are_as_if_absent(repository, files):
    assert repository_facts.runtime(repository(files), "main") == "as the repository has it"


def test_empty_source_is_no_repository(repository):
    assert repository_facts.runtime("", "main") == "as the repository has it"


def test_runtime_section_without_clarifications():
    message = planner.build_user_message("# Demo", runtime="Python 3.12 (.python-version)")
    assert message.index("# Demo") < message.index("## About the repository")
    assert "- target_runtime: Python 3.12 (.python-version)\n" in message
    assert "## Clarifications" not in message


def test_call_planner_forwards_runtime_to_build_user_message(monkeypatch):
    seen = {}

    def fake(user_msg, *, agent, timeout):
        seen["user_msg"] = user_msg
        return planner.PlannerYaml(yaml_text="title: demo", raw_response=""), {}

    monkeypatch.setattr(planner, "_call_planner_once", fake)
    result = planner.call_planner("# Demo", runtime="Node 22 (.nvmrc)")
    assert isinstance(result, planner.PlannerYaml)
    assert "## About the repository" in seen["user_msg"]
    assert "- target_runtime: Node 22 (.nvmrc)\n" in seen["user_msg"]


def test_spec_runtime_defaults_to_head_without_a_base_ref(repository):
    repository({".nvmrc": "22\n"})
    markdown = (
        "# Demo\n\n## test_strategy\n\n```yaml\nrepo: demo\nframework: vitest\n```\n"
    )
    assert planning._spec_runtime(markdown) == "Node 22 (.nvmrc)"
