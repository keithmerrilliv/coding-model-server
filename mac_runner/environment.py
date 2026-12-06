"""Discovery of what this particular Mac can offer a test run.

Kept separate from frameworks.py so the command builders stay pure and
testable: this module shells out, frameworks.py only formats arguments.

Two things are discovered, and they are related — a physical device will only
accept a properly signed build, so device testing implies a real identity:

  * a code-signing identity, preferred over the ad-hoc "-" fallback (DEV-395)
  * an attached physical device, preferred over a simulator (DEV-396)
"""
from __future__ import annotations

import logging
import re
import subprocess
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger("mac_runner.environment")

_DISCOVERY_TIMEOUT = 20

# Ordered best-first. A distribution cert can sign a local test build, but a
# development cert is the right tool and avoids burning a distribution profile.
_IDENTITY_PREFERENCE = (
    "Apple Development",
    "Mac Developer",
    "iPhone Developer",
    "Developer ID Application",
    "Apple Distribution",
)

# "  1) A1B2C3 "Apple Development: Keith Merrill (TEAMID)""
_IDENTITY_RE = re.compile(r'^\s*\d+\)\s+([0-9A-F]{40})\s+"(.+)"\s*$', re.M)
# Trailing "(TEAMID)" inside the identity's common name.
_TEAM_RE = re.compile(r"\(([A-Z0-9]{10})\)\s*$")


def _run(cmd: list[str]) -> Optional[str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=_DISCOVERY_TIMEOUT)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
        logger.warning("discovery command %s failed: %s", cmd[0], e)
        return None
    if r.returncode != 0:
        logger.info("discovery command %s exited %d", cmd[0], r.returncode)
    return (r.stdout or "") + (r.stderr or "")


def find_signing_identity(*, prefer_hash: bool = True) -> tuple[str, Optional[str]]:
    """Return (identity, team) to hand xcodebuild.

    With prefer_hash (the default, for CODE_SIGN_STYLE=Manual) the certificate's
    SHA-1 is returned rather than its name. Names are not reliable here: under
    Manual style Xcode resolves a generic "Apple Development" to the legacy
    platform-specific type and then fails with

        No signing certificate "Mac Development" found: No "Mac Development"
        signing certificate matching team ID "..." with a private key was found

    even though a modern unified "Apple Development" cert for that team is
    sitting in the keychain. A SHA-1 names one exact certificate, so there is
    nothing left to resolve. Automatic style wants the generic name instead,
    because Xcode picks the certificate itself.

    Falls back to ("-", None) — ad-hoc — when the Mac holds no usable
    certificate. Ad-hoc still satisfies the Apple Silicon kernel, so a build
    runs either way; a real identity additionally allows device install.
    """
    out = _run(["security", "find-identity", "-v", "-p", "codesigning"])
    if not out:
        return "-", None

    found = _IDENTITY_RE.findall(out)
    if not found:
        logger.info("no code-signing identity in keychain — ad-hoc signing")
        return "-", None

    if prefer_hash:
        for wanted in _IDENTITY_PREFERENCE:
            for sha, name in found:
                if name.startswith(wanted):
                    team = m.group(1) if (m := _TEAM_RE.search(name)) else None
                    logger.info("using certificate %s (%s, team=%s)",
                                sha, name, team)
                    return sha, team
        sha, name = found[0]
        team = m.group(1) if (m := _TEAM_RE.search(name)) else None
        logger.info("using certificate %s (%s, team=%s)", sha, name, team)
        return sha, team

    for wanted in _IDENTITY_PREFERENCE:
        for _sha, name in found:
            if name.startswith(wanted):
                team = m.group(1) if (m := _TEAM_RE.search(name)) else None
                # Return the GENERIC name ("Apple Development"), not the
                # fully-qualified common name. Xcode projects default to
                # automatic signing, and handing xcodebuild a specific
                # certificate fails every target in the graph with
                # "<target> has conflicting provisioning settings. <target> is
                # automatically signed, but code signing identity ... has been
                # manually specified" — including every SwiftPM dependency.
                # The generic form is what automatic signing expects.
                logger.info("using signing identity %r (from %r, team=%s)",
                            wanted, name, team)
                return wanted, team

    name = found[0][1]
    team = m.group(1) if (m := _TEAM_RE.search(name)) else None
    generic = name.split(":", 1)[0].strip() or name
    logger.info("using signing identity %r (from %r, team=%s)",
                generic, name, team)
    return generic, team


# "Keith's Vision Pro (2.0) (00008112-001A2B3C0123456E)" under "== Devices =="
_DEVICE_RE = re.compile(r"^(.*?)\s+\(([\d.]+)\)\s+\(([0-9A-Za-z-]{8,})\)\s*$")

# Which xcodebuild platform name each spec platform maps to for a real device.
_DEVICE_PLATFORM = {
    "ios": "iOS",
    "ios simulator": "iOS",
    "xros": "visionOS",
    "visionos": "visionOS",
    "visionos simulator": "visionOS",
    "tvos": "tvOS",
    "watchos": "watchOS",
}


def _platform_of(destination: str) -> str:
    for part in destination.split(","):
        k, _, v = part.partition("=")
        if k.strip().lower() == "platform":
            return v.strip().lower()
    return ""


def find_attached_device(destination: str) -> Optional[tuple[str, str, str]]:
    """Find a physical device matching `destination`'s platform.

    Returns (name, platform, udid) or None. macOS destinations return None:
    "the device" for a macOS test IS this Mac, so the default destination is
    already correct and there is nothing to prefer.
    """
    platform = _platform_of(destination)
    if not platform or platform.startswith("macos"):
        return None

    target = _DEVICE_PLATFORM.get(platform)
    if target is None:
        return None

    out = _run(["xcrun", "xctrace", "list", "devices"])
    if not out:
        return None

    # Physical hardware is listed under "== Devices ==" and stops at the next
    # section header; simulators live under their own heading and must not be
    # picked up here — preferring one over the other is the whole point.
    in_devices = False
    for line in out.splitlines():
        stripped = line.strip()
        if stripped.startswith("=="):
            in_devices = stripped.lower().startswith("== devices")
            continue
        if not in_devices or not stripped:
            continue
        m = _DEVICE_RE.match(stripped)
        if not m:
            continue
        name, _version, udid = m.groups()
        # This Mac appears in the Devices list too; it is not a target here.
        if "mac" in name.lower() and target != "macOS":
            continue
        logger.info("attached %s device: %s (%s)", target, name, udid)
        return name, target, udid

    logger.info("no attached %s device — using the requested destination", target)
    return None


def resolve_environment(opts: dict) -> dict:
    """Overlay discovered signing/destination onto a run's options.

    Explicit values from the plan always win: if the spec pinned a
    destination id or named an identity, that intent is respected.
    """
    resolved = dict(opts)

    # Destination first: whether we are targeting hardware decides how to sign.
    destination = resolved.get("destination") or "platform=macOS"
    targeting_device = "id=" in destination
    if not targeting_device:
        device = find_attached_device(destination)
        if device is not None:
            name, platform, udid = device
            resolved["destination"] = f"platform={platform},id={udid}"
            resolved["destination_device"] = name
            targeting_device = True

    if resolved.get("signing_identity"):
        return resolved

    if targeting_device:
        # A physical device signs exactly as the project says: its own team,
        # style and identity, with Xcode allowed to fetch profiles. Nothing
        # discovered here can improve on that. The trailing "(XXXXXXXXXX)" in
        # an "Apple Development: Name (...)" certificate is the developer's
        # personal ID, not a team, so forcing it as DEVELOPMENT_TEAM fails
        # every target with 'No Account for Team' (DEV-853).
        resolved["signing_mode"] = "project"
        return resolved

    # Manual style takes the SHA-1: an exact certificate, no name resolution.
    identity, team = find_signing_identity(prefer_hash=True)
    resolved["signing_identity"] = identity
    # Manual signing needs a team: omitting it fails every target with
    # "Signing for <target> requires a development team."
    if team and not resolved.get("development_team"):
        resolved["development_team"] = team

    # MANUAL style with the real certificate. Both other options put UI on
    # the runner's screen, which defeats a headless runner:
    #   unsigned  -> "is damaged ... move it to the Trash"  (DEV-395)
    #   ad-hoc    -> "unidentified developer, open anyway?" (DEV-397)
    # A build signed by a real Apple Development cert is trusted on the Mac
    # that owns that cert, so nothing is prompted. Manual style is what
    # keeps Xcode out of provisioning — Automatic is what produced
    # "No Accounts: Add a new account in Accounts settings" on a Mac with
    # no Apple ID in Xcode. A macOS test bundle needs no profile, so the
    # certificate alone is sufficient.
    resolved["signing_style"] = "Manual"
    if identity == "-":
        logger.warning(
            "no code-signing identity in the keychain — falling back to "
            "ad-hoc, which will raise an 'unidentified developer' prompt "
            "on this Mac's screen")
    return resolved


# ── signing certificate expiry (DEV-977 item 4, DEV-856) ────────────────────
# The team's signing certificate expired on 2026-11-28 and nothing said so
# until device runs had failed for days. The runner now reads the code-signing
# identities' certificates at startup and on /health, and warns inside
# EXPIRY_WARN_DAYS. The team is the certificate subject's OU: the "(XXXXXXXXXX)"
# at the end of the common name is a per-certificate ID, not the team.

EXPIRY_WARN_DAYS = 30
# Any listed identity, valid or not: "  2) <SHA-1> "<name>" (CSSMERR_TP_CERT_EXPIRED)"
_ANY_IDENTITY_RE = re.compile(r'^\s*\d+\)\s+([0-9A-F]{40})\s+"', re.M)
_PEM_BLOCK_RE = re.compile(
    r"SHA-1 hash:\s*([0-9A-F]{40})\s*\n(-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----)",
    re.S)
_OU_RE = re.compile(r"(?:^|,)\s*OU\s*=\s*([^,/]+)")


def _cert_fields(pem: str) -> "tuple[datetime | None, str | None]":
    """(notAfter, subject OU) of one PEM certificate, via the system openssl."""
    try:
        r = subprocess.run(["openssl", "x509", "-noout", "-enddate", "-subject",
                            "-nameopt", "RFC2253"],
                           input=pem, capture_output=True, text=True,
                           timeout=_DISCOVERY_TIMEOUT)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
        logger.warning("openssl failed reading a certificate: %s", e)
        return None, None
    if r.returncode != 0:
        return None, None
    not_after = ou = None
    for line in r.stdout.splitlines():
        if line.startswith("notAfter="):
            try:
                not_after = datetime.strptime(line[len("notAfter="):].strip(),
                                              "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        elif line.startswith("subject="):
            m = _OU_RE.search(line[len("subject="):])
            ou = m.group(1).strip() if m else None
    return not_after, ou


def signing_certificate_status(team: "str | None" = None,
                               keychain: "str | None" = None,
                               now: "datetime | None" = None) -> dict:
    """How long the runner can still sign: the latest-expiring code-signing
    identity (for ``team`` when given), and whether that is inside
    EXPIRY_WARN_DAYS.

    ``state`` is ``ok``, ``expiring`` (inside the window), ``expired``,
    ``missing`` (no identity for the team) or ``unknown`` (the keychain or
    openssl could not be read), with ``days_left`` and ``not_after`` when known.
    """
    now = now or datetime.now(timezone.utc)
    where = [keychain] if keychain else []
    listing = _run(["security", "find-identity", "-p", "codesigning", *where])
    pems = _run(["security", "find-certificate", "-a", "-Z", "-p", *where])
    if listing is None or pems is None:
        return {"state": "unknown", "team": team}
    identities = set(_ANY_IDENTITY_RE.findall(listing))
    best: "tuple[datetime, str] | None" = None
    for sha, pem in _PEM_BLOCK_RE.findall(pems):
        if sha not in identities:
            continue  # CA and intermediate certificates have no private key
        not_after, ou = _cert_fields(pem)
        if not_after is None or (team and ou != team):
            continue
        if best is None or not_after > best[0]:
            best = (not_after, sha)
    if best is None:
        return {"state": "missing", "team": team}
    not_after, sha = best
    days_left = (not_after - now).total_seconds() / 86400
    state = ("expired" if days_left <= 0
             else "expiring" if days_left <= EXPIRY_WARN_DAYS else "ok")
    return {"state": state, "team": team, "sha1": sha,
            "not_after": not_after.isoformat(), "days_left": int(days_left)}


def signing_warning(status: dict) -> "str | None":
    """One line for /health, or None when there is nothing to warn about. It
    names no team or certificate: /health is unauthenticated (DEV-170)."""
    state = status.get("state")
    if state == "expiring":
        return f"signing certificate expires in {status['days_left']} days"
    if state == "expired":
        return "signing certificate has expired"
    if state == "missing":
        return "no signing certificate for the configured team"
    return None
