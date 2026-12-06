"""Runtime configuration for mac_runner.

Env vars are loaded from ~/.config/coding-model-runner/.env (override via
CODING_MODEL_RUNNER_ENV_FILE). The registered-repo map lives at
~/.config/coding-model-runner/repos.yml.
"""
from __future__ import annotations

import os
from pathlib import Path

import yaml

CONFIG_DIR = Path.home() / ".config" / "coding-model-runner"
ENV_FILE = Path(os.environ.get("CODING_MODEL_RUNNER_ENV_FILE", CONFIG_DIR / ".env"))
REPOS_FILE = Path(os.environ.get("CODING_MODEL_RUNNER_REPOS_FILE", CONFIG_DIR / "repos.yml"))


def _load_env_file(path: Path) -> None:
    """Load KEY=VALUE lines into os.environ without overwriting existing keys."""
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env_file(ENV_FILE)


class Config:
    HOST = os.getenv("CODING_MODEL_RUNNER_HOST", "127.0.0.1")
    PORT = int(os.getenv("CODING_MODEL_RUNNER_PORT", "5050"))
    API_KEY = os.getenv("CODING_MODEL_RUNNER_API_KEY", "")
    ALLOW_UNAUTH = os.getenv("CODING_MODEL_RUNNER_ALLOW_UNAUTH", "").lower() in ("1", "true", "yes")
    # This runner IS the Mac in the pipeline's provenance model: every file it
    # serves is meant to come from the Mac's clone, and every build from the
    # Mac's toolchain. Run on the Linux host it answers the same loopback port
    # the Mac's reverse tunnel publishes there, so the orchestrator reads a
    # Linux clone while every log line still says "Mac runner" — the DEV-674 /
    # DEV-701 class of defect, with nothing to see.
    #
    # That deployment is a real stopgap, not a mistake: zooshly carries a
    # `coding-model-runner-shim` unit for serving reads while the tunnel is
    # down. What made it dangerous was being indistinguishable from the Mac.
    # So it now has to be declared rather than merely started — main() refuses
    # off Darwin unless this is set.
    ALLOW_NON_DARWIN = os.getenv(
        "CODING_MODEL_RUNNER_ALLOW_NON_DARWIN", "").lower() in ("1", "true", "yes")
    WORKTREE_ROOT = Path(os.getenv(
        "CODING_MODEL_RUNNER_WORKTREE_ROOT",
        str(Path.home() / "Library" / "Caches" / "coding-model-runner" / "worktrees"),
    ))
    DERIVED_DATA = Path(os.getenv(
        "CODING_MODEL_RUNNER_DERIVED_DATA",
        str(Path.home() / "Library" / "Caches" / "coding-model-runner" / "DerivedData"),
    ))
    REPOS_FILE = REPOS_FILE
    # Wrap swift/xcodebuild in sandbox-exec so LLM-authored build/test code
    # can't read credential material or write outside its build dirs
    # (DEV-126). On by default; set CODING_MODEL_RUNNER_SANDBOX=0 to disable
    # (e.g. while debugging a build the profile breaks). Scoped per framework:
    # frameworks in frameworks.VM_REQUIRED (app-hosted XCTest — DEV-403)
    # cannot run under sandbox-exec and are contained in an ephemeral tart VM
    # instead (DEV-422, see VM below).
    SANDBOX = os.getenv("CODING_MODEL_RUNNER_SANDBOX", "1").lower() not in (
        "0", "false", "no")

    # VM containment for frameworks sandbox-exec cannot hold (DEV-417/DEV-422).
    # On by default when SANDBOX is on; requires tart + sshpass installed and
    # VM_IMAGE already pulled (`tart pull <image>`, tens of GB, once). Set
    # CODING_MODEL_RUNNER_VM=0 to restore the previous behavior — those
    # frameworks then run UNSANDBOXED on the host and the server warns loudly
    # on every such run (DEV-403).
    VM = os.getenv("CODING_MODEL_RUNNER_VM", "1").lower() not in (
        "0", "false", "no")
    VM_IMAGE = os.getenv("CODING_MODEL_RUNNER_VM_IMAGE",
                         "ghcr.io/cirruslabs/macos-tahoe-xcode:26.5")
    # The cirruslabs images ship an auto-logged-in "admin" account. The guest
    # is NAT-local and destroyed after every run, so these credentials guard
    # nothing durable; override only for a custom base image.
    VM_SSH_USER = os.getenv("CODING_MODEL_RUNNER_VM_SSH_USER", "admin")
    VM_SSH_PASSWORD = os.getenv("CODING_MODEL_RUNNER_VM_SSH_PASSWORD", "admin")
    # Spike-measured boot-to-ssh is ~19 s; the generous default absorbs a
    # cold host and first-boot Spotlight churn.
    VM_BOOT_TIMEOUT = int(os.getenv("CODING_MODEL_RUNNER_VM_BOOT_TIMEOUT", "300"))
    # Warm SwiftPM clone cache pushed into the guest before resolution
    # (DEV-721). The guest is minted per run, so its package cache is cold
    # every time and the whole graph is re-fetched over guest egress that
    # measures ~15x slower than the host's. Copying a warm cache IN is the
    # cheap half of that problem; host->guest rsync runs at ~120 MB/s.
    #
    # Empty (the default) disables it and the guest resolves from the network
    # exactly as before. A path here is READ from, never written back: nothing
    # the guest produces reaches the host, so DEV-422 containment is unchanged.
    VM_PACKAGE_CACHE = os.getenv("CODING_MODEL_RUNNER_VM_PACKAGE_CACHE", "")
    # Device leg (DEV-850): an `on_device` request runs xcodebuild_test on the
    # physical device attached to this Mac, with Metal API validation on. That
    # run executes model-written, app-hosted test code on the HOST with no
    # containment at all: sandbox-exec cannot hold app-hosted XCTest (DEV-403)
    # and a VM cannot see a USB device. It is acceptable only because the
    # pipeline's device request carries only files a human approved at the
    # code-review gate; the reviewer's tests, written after that gate, run on
    # the sandboxed macOS leg only. Off by default, so a runner has to be
    # opted in by hand; with it off, every device request is refused without
    # running.
    DEVICE_TESTS = os.getenv("CODING_MODEL_RUNNER_DEVICE_TESTS", "0").lower() in (
        "1", "true", "yes")
    SANDBOX_PROFILE = Path(os.getenv(
        "CODING_MODEL_RUNNER_SANDBOX_PROFILE",
        str(Path(__file__).parent / "sandbox.sb"),
    ))

    # Keychain the sandbox may read so codesign can reach the signing
    # identity's private key (DEV-398). Unset means no keychain is readable and
    # signed builds cannot work inside the sandbox. Point this at a DEDICATED
    # keychain containing only the signing certificate — the login keychain
    # holds every saved password on the machine and would be exposed wholesale
    # to LLM-authored test code. Create one with:
    #   security create-keychain -p '' build.keychain
    #   security import <cert>.p12 -k build.keychain -T /usr/bin/codesign
    #   security unlock-keychain -p '' build.keychain
    #   security list-keychains -d user -s build.keychain login.keychain-db
    SIGNING_KEYCHAIN = os.getenv("CODING_MODEL_RUNNER_SIGNING_KEYCHAIN", "")

    # Password for SIGNING_KEYCHAIN so the runner can unlock it at startup.
    # Keychains lock on every reboot, and a headless runner has no GUI to
    # answer codesign's prompt — signing then fails with
    # errSecInternalComponent and an error naming a missing certificate
    # instead of the locked keychain (DEV-415/DEV-416).
    SIGNING_KEYCHAIN_PASSWORD = os.getenv(
        "CODING_MODEL_RUNNER_SIGNING_KEYCHAIN_PASSWORD", "")

    # Team whose signing certificate the runner watches for expiry (DEV-977):
    # the certificate subject's OU, e.g. SX493JL6TF for Electric Sheep. Empty
    # watches the latest-expiring code-signing identity of any team.
    SIGNING_TEAM = os.getenv("CODING_MODEL_RUNNER_SIGNING_TEAM", "")

    @classmethod
    def repos(cls) -> dict[str, Path]:
        """Load symbolic-name → absolute-path map from repos.yml."""
        if not cls.REPOS_FILE.is_file():
            return {}
        data = yaml.safe_load(cls.REPOS_FILE.read_text()) or {}
        out: dict[str, Path] = {}
        for name, entry in (data.get("repos") or {}).items():
            if not isinstance(entry, dict) or "path" not in entry:
                continue
            out[name] = Path(entry["path"]).expanduser().resolve()
        return out
