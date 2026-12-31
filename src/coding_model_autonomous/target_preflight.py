"""Plan-gate preflight warnings about a spec's target (DEV-1114)."""
from __future__ import annotations

import logging
import re
import subprocess
import tempfile

import yaml

from . import delivery, test_runner

logger = logging.getLogger(__name__)

LS_REMOTE_TIMEOUT_S = 20

_HEX_REF_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_SYMREF_RE = re.compile(r"^ref:\s+refs/heads/(.+)\tHEAD$")


def target_of(yaml_text: str) -> "tuple[str, str, str] | None":
    """(repo, base_ref, framework) from a plan's test_strategy, or None."""
    try:
        plan = yaml.safe_load(yaml_text)
    except yaml.YAMLError:
        return None
    if not isinstance(plan, dict):
        return None
    strategy = plan.get("test_strategy")
    if not isinstance(strategy, dict):
        return None
    repo = strategy.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        return None
    return (repo.strip(), strategy.get("base_ref") or "HEAD",
            strategy.get("framework") or "")


def runner_caveat(repo: str, framework: str) -> str:
    """Caveat when the Mac runner does not know *repo*, else ""."""
    if test_runner._is_self_target_repo(repo):
        return ""
    if test_runner.tested_repository(repo, framework) is not None:
        return ""
    known = test_runner.runner_repos()
    if known is None:
        return ""
    if repo in known:
        return ""
    return (f"the Mac runner does not know the repository '{repo}': add it to "
            "~/.config/coding-model-runner/repos.yml on the Mac")


def _is_branch_name(base_ref: str) -> bool:
    if base_ref == "HEAD" or _HEX_REF_RE.match(base_ref):
        return False
    return True


def delivery_caveats(repo: str, base_ref: str) -> list[str]:
    """Caveats about the delivery remote for *repo*, at most one."""
    url = delivery.delivery_remotes().get(repo)
    if not url:
        return [f"no delivery remote is configured for '{repo}': the finished "
                "work would stay in the spec's workspace "
                "(AUTONOMOUS_DELIVERY_REMOTES)"]
    key = delivery._delivery_key(repo)
    cred_err = delivery._check_delivery_credentials(key)
    if cred_err:
        return [f"the delivery key for '{repo}' cannot be used: {cred_err}"]
    try:
        proc = delivery._git(tempfile.gettempdir(), "ls-remote", "--symref",
                             url, "HEAD", timeout=LS_REMOTE_TIMEOUT_S, key=key)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return [f"the delivery remote for '{repo}' cannot be read: "
                f"{type(exc).__name__}"]
    if proc.returncode != 0:
        tail = delivery._err_tail(proc)
        return [f"the delivery remote for '{repo}' cannot be read: "
                f"{tail or 'git ls-remote failed'}"]
    branch = None
    for line in (proc.stdout or "").splitlines():
        match = _SYMREF_RE.match(line)
        if match:
            branch = match.group(1)
            break
    if branch is None:
        return []
    normalized = base_ref
    while True:
        if normalized.startswith("refs/heads/"):
            normalized = normalized[len("refs/heads/"):]
        elif normalized.startswith("origin/"):
            normalized = normalized[len("origin/"):]
        else:
            break
    if not _is_branch_name(normalized):
        return []
    if normalized == branch:
        return []
    return [f"the remote's default branch is '{branch}' and the spec's base "
            f"is '{base_ref}': delivery starts from the default branch and "
            "may refuse the result as stale"]


def check(yaml_text: str) -> list[str]:
    """Runner then delivery caveats for a plan; never raises."""
    try:
        target = target_of(yaml_text)
        if target is None:
            return []
        repo, base_ref, framework = target
        caveats: list[str] = []
        runner = runner_caveat(repo, framework)
        if runner:
            caveats.append(runner)
        caveats.extend(delivery_caveats(repo, base_ref))
        return [c for c in caveats if c]
    except Exception:
        logger.warning("target preflight check failed", exc_info=True)
        return []


def block(caveats: list[str]) -> str:
    """Render *caveats* as a markdown block for the plan gate."""
    if not caveats:
        return ""
    out = "**Check the target before approving:**\n\n"
    for caveat in caveats:
        out += f"- {caveat}\n"
    return out + "\n"
