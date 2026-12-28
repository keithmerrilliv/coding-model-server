"""Per-framework command builders for the mac runner."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger("mac_runner.frameworks")

# Per-framework default timeouts (seconds). Cold xcodebuild can be slow;
# swift test is faster but still heavier than pytest.
#
# The VM path spends this budget on boot, worktree sync and package resolution
# before the test starts (vm.py sets its deadline at dispatch, not at the test
# step). A resolve that times out alone costs RESOLVE_TIMEOUT, and one such run
# came within 77s of the old 900s ceiling with 823.4s elapsed, so a passing test
# was a few seconds of overhead away from being reported as a timeout.
#
# DEV-752 considered doubling this and did NOT. Run 44 looked like a cold MLX
# resolve; the Mac's phase timings showed a foreground game starving the VM,
# with both healthy passes finishing in ~107s. A bigger ceiling would only let
# a starved run burn twice as long before saying so, which is the opposite of
# what that ticket wants. The budget is adequate; what was missing is a
# dispatch that fails fast and names the right subsystem.
#
# MUST AGREE with test_runner.DEFAULT_TIMEOUTS on the caller: the effective
# budget is the minimum of the two (test_timeouts_agree_across_hosts).
DEFAULT_TIMEOUTS: dict[str, int] = {
    "swift_test": 300,
    "xcodebuild_test": 1200,
}


class FrameworkError(ValueError):
    pass


# Frameworks that cannot run under the sandbox-exec wrapper and are contained
# in an ephemeral tart VM instead (DEV-422). App-hosted XCTest hangs for the
# full test-launch timeout ("The test runner hung before establishing
# connection", ~350s) under sandbox-exec even with a deny-nothing
# (allow default) profile — the wrapper's presence is the differentiator, not
# its policy and not the host app's entitlements (DEV-403, verified on
# hardware; stripping com.apple.security.app-sandbox changed nothing). Do not
# "fix" this by tuning sandbox.sb — no profile works. The VM (vm.py) is the
# DEV-417 containment mechanism; with CODING_MODEL_RUNNER_VM=0 these run
# unsandboxed on the host and the server logs it loudly.
VM_REQUIRED = frozenset({"xcodebuild_test"})


# ``confined`` below: does something outside the command hold the whole run (our
# sandbox-exec wrapper, or the VM)? Only then may the toolchain's own sandbox go.
# Without either it is the one layer left around model-written manifests and
# macros, so it stays on (DEV-801).


def build_swift_test_cmd(worktree: Path, *, confined: bool = False,
                         **opts: Any) -> list[str]:
    cmd = ["swift", "test", "--parallel"]
    if confined:
        # Stops SwiftPM applying ITS OWN sandbox to manifest evaluation. macOS
        # cannot nest sandboxes: under our sandbox-exec wrapper SwiftPM's inner
        # sandbox_apply fails with EPERM and the run dies before compiling
        # anything (DEV-294). Our profile still confines the whole process tree.
        cmd.append("--disable-sandbox")
    if filt := opts.get("filter"):
        cmd.extend(["--filter", filt])
    for sel in _selectors(opts.get("skip_filter")):
        cmd.extend(["--skip", sel])
    return cmd


def _selectors(raw: Any) -> list[str]:
    """One selector or a comma/space separated list, normalised. [] when unset."""
    if not raw:
        return []
    return [s for s in str(raw).replace(",", " ").split() if s]


def _only_testing_args(opts: dict[str, Any]) -> list[str]:
    """Translate `filter` into xcodebuild's -only-testing: selectors.

    Without this, `xcodebuild test -scheme X` runs EVERY test target in the
    scheme. Every Xcode app template ships a UI-test target alongside the unit
    tests, and a UI test needs to launch the app against a window server — under
    the runner it dies with "Early unexpected exit ... Test crashed with signal
    kill before establishing connection", failing the whole run no matter how
    good the unit tests are (DEV-394). `filter` was already accepted by the
    server and honoured for `swift test`, but silently ignored here.

    Accepts one selector or a comma/space separated list, each either a bare
    target ("ElectricSheepTests") or a narrower path
    ("ElectricSheepTests/ForcingStrategyTests/testMaskZeroesNonTopK").
    """
    args: list[str] = []
    for sel in _selectors(opts.get("filter")):
        args.extend(["-only-testing:" + sel])
    # DEV-713: exclusion is the only way to quarantine a known-flaky test.
    # DEV-603 measured DtypeContainmentTests a1/a2 failing on ~half of
    # Electric Sheep runs with no relation to the code under test, sometimes
    # aborting the suite — and with only -only-testing: available, the
    # pipeline had no way to stop charging that coin flip to the implementer.
    # Declared per spec rather than hardcoded, so it is visible at the plan
    # gate and dies with the ticket that justified it.
    for sel in _selectors(opts.get("skip_filter")):
        args.extend(["-skip-testing:" + sel])
    return args


def build_xcodebuild_test_cmd(worktree: Path, derived_data: Path, *,
                              confined: bool = False, **opts: Any) -> list[str]:
    scheme = opts.get("scheme")
    if not scheme:
        raise FrameworkError("xcodebuild_test requires 'scheme'")
    destination = opts.get("destination", "platform=macOS")
    configuration = opts.get("configuration", "Debug")
    cmd = [
        "xcodebuild", "test",
        "-scheme", scheme,
        "-destination", destination,
        "-configuration", configuration,
        "-derivedDataPath", str(derived_data),
        # Same cache the resolve pre-step populated. Without this the build
        # would look in DerivedData's default SourcePackages, find nothing
        # resolved, and -disableAutomaticPackageResolution would leave it
        # unable to recover (DEV-721).
        *_cloned_packages_selector(opts),
        # Resolution happens in a separate, UNSANDBOXED pre-step (see
        # build_resolve_cmd / DEV-294) because SwiftPM sandboxes manifest
        # evaluation itself and macOS cannot nest sandboxes. Disabling it here
        # keeps the sandboxed step from trying again and failing with EPERM.
        "-disableAutomaticPackageResolution",
    ]
    if confined:
        # The SECOND place the toolchain sandboxes itself: swift-frontend runs
        # macro plugins under sandbox-exec, which nests exactly like SwiftPM's
        # manifest sandbox and fails the same way —
        #   External macro implementation type '...' could not be found;
        #   'swift-plugin-server' produced malformed response
        # with sandbox_apply EPERM underneath. Any dependency using a macro
        # (mlx-swift's @TaskLocal here) breaks the build. $(inherited) so a
        # project's own OTHER_SWIFT_FLAGS survive being overridden here.
        cmd.append("OTHER_SWIFT_FLAGS=$(inherited) -disable-sandbox")
    # Signing. The binary MUST be signed: on Apple Silicon the kernel refuses
    # to exec unsigned arm64 code, so CODE_SIGNING_ALLOWED=NO got the xctest
    # host SIGKILLed on launch and made Gatekeeper raise the "is damaged ...
    # move it to the Trash" dialog on the runner's desktop (DEV-395).
    # environment.resolve_environment supplies a real identity when the Mac
    # holds one — required to install on a physical device — and otherwise
    # ad-hoc "-", which satisfies the kernel with no certificate or keychain.
    if opts.get("signing_mode") == "project":
        # A physical device (DEV-853): the project's own signing settings,
        # untouched, and Xcode may fetch the profiles the device needs.
        cmd.append("-allowProvisioningUpdates")
        cmd.extend(_project_selector(opts))
        cmd.extend(_only_testing_args(opts))
        return cmd
    identity = opts.get("signing_identity") or "-"
    style = opts.get("signing_style") or "Manual"
    cmd += [
        "CODE_SIGNING_ALLOWED=YES",
        "CODE_SIGNING_REQUIRED=NO",
        f"CODE_SIGN_IDENTITY={identity}",
        f"CODE_SIGN_STYLE={style}",
    ]
    team = opts.get("development_team")
    if identity == "-":
        # Ad-hoc needs no team and no profile. Clearing them stops the project's
        # own committed values from demanding a provisioning round trip.
        cmd += ["CODE_SIGN_ENTITLEMENTS=", "DEVELOPMENT_TEAM=",
                "PROVISIONING_PROFILE_SPECIFIER="]
    elif team:
        # A real certificate ALWAYS needs its team, Manual style included:
        # without it every target fails with "Signing for <t> requires a
        # development team." Clearing the team here is what broke the previous
        # attempt. -allowProvisioningUpdates is added only for Automatic, since
        # that is the flag that sends Xcode looking for an Apple ID.
        cmd.append(f"DEVELOPMENT_TEAM={team}")
        if style == "Automatic":
            cmd.append("-allowProvisioningUpdates")
    else:
        # Real identity but no team parsed from it — let the project's own
        # settings stand rather than clearing them to something unsignable.
        logger.warning("signing identity %r has no team; leaving project "
                       "signing settings untouched", identity)
    cmd.extend(_project_selector(opts))
    cmd.extend(_only_testing_args(opts))
    return cmd


def _project_selector(opts: dict[str, Any]) -> list[str]:
    """-workspace/-project flags, or nothing to let xcodebuild auto-detect."""
    if ws := opts.get("workspace"):
        return ["-workspace", ws]
    if project := opts.get("project"):
        return ["-project", project]
    return []


def _cloned_packages_selector(opts: dict[str, Any]) -> list[str]:
    """-clonedSourcePackagesDirPath, or nothing for xcodebuild's default.

    Set only on the VM path, where the caller pushes a warm cache to this
    location so resolution reads from disk instead of re-fetching the graph
    over slow guest egress (DEV-721). The resolve pre-step and the build must
    agree on the path or the build finds nothing resolved.
    """
    if cloned := opts.get("cloned_packages"):
        return ["-clonedSourcePackagesDirPath", str(cloned)]
    return []


def build_resolve_cmd(framework: str, worktree: Path, derived_data: Path,
                      **opts: Any) -> "list[str] | None":
    """Command that resolves package dependencies, to run OUTSIDE the sandbox.

    DEV-294: the runner wraps builds in sandbox-exec (DEV-126), but SwiftPM
    spawns its own sandbox-exec to evaluate Package.swift manifests. macOS does
    not permit nesting — the inner sandbox_apply returns EPERM — so every
    xcodebuild against a project with SwiftPM dependencies died during
    "Resolve Package Graph", before compiling a line. That is all three
    registered repos.

    Splitting the work is what makes both halves possible:

      * resolution runs unsandboxed, so SwiftPM's own manifest sandbox applies
        normally. Manifest evaluation IS code execution, so it matters that it
        stays confined by something — here it is SwiftPM's sandbox rather than
        ours.
      * the build/test step, which runs the LLM-authored patch, stays inside
        our profile. That is the code DEV-126 exists to contain, and it is
        unaffected by this change.

    Returns None when the framework needs no separate resolve step.
    """
    if framework == "xcodebuild_test":
        scheme = opts.get("scheme")
        if not scheme:
            raise FrameworkError("xcodebuild_test requires 'scheme'")
        return [
            "xcodebuild", "-resolvePackageDependencies",
            "-scheme", scheme,
            "-derivedDataPath", str(derived_data),
            *_cloned_packages_selector(opts),
            *_project_selector(opts),
        ]
    if framework == "swift_test":
        # SwiftPM never nests (--disable-sandbox under our wrapper), so the
        # build resolves inline. No pre-step needed.
        return None
    return None


def build_cmd(framework: str, worktree: Path, derived_data: Path, *,
              confined: bool = False, **opts: Any) -> list[str]:
    if framework == "swift_test":
        return build_swift_test_cmd(worktree, confined=confined, **opts)
    if framework == "xcodebuild_test":
        return build_xcodebuild_test_cmd(
            worktree, derived_data, confined=confined, **opts)
    raise FrameworkError(f"unsupported framework: {framework}")


SANDBOX_EXEC = "/usr/bin/sandbox-exec"


def wrap_sandbox(cmd: list[str], *, profile: Path, worktree: Path,
                 derived_data: Path, home: "Path | None" = None,
                 signing_keychain: "Path | str | None" = None) -> list[str]:
    """Prefix *cmd* with a sandbox-exec invocation of *profile* (DEV-126).

    The profile confines LLM-authored build/test code: credential paths are
    unreadable and $HOME is read-only outside the worktree / DerivedData /
    build caches. Parameters are passed with -D so custom worktree and
    DerivedData locations stay writable.

    signing_keychain re-allows read access to exactly one keychain so codesign,
    which runs inside this sandbox, can reach the signing identity's private
    key (DEV-398). Leave it unset to keep every keychain unreadable; the
    profile's allow rule then matches nothing. Prefer a dedicated keychain
    holding only the signing certificate over the login keychain.
    """
    home = home or Path.home()
    # An empty value must not expand to a real path — "" would let the
    # subpath rule match everything. A path that cannot exist matches nothing.
    keychain = str(signing_keychain) if signing_keychain else "/nonexistent/no-signing-keychain"
    return [
        SANDBOX_EXEC, "-f", str(profile),
        "-D", f"HOME={home}",
        "-D", f"WORKTREE={worktree}",
        "-D", f"DERIVED_DATA={derived_data}",
        "-D", f"SIGNING_KEYCHAIN={keychain}",
        *cmd,
    ]
