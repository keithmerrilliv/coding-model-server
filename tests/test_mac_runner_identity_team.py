"""DEV-1023: the Mac runner signs with a certificate of the right team.

The identity selector took the team from the "(XXXXXXXXXX)" that ends a
certificate's common name. That is a per-certificate ID; the team is the
certificate subject's OU. It also took the first "Apple Development" identity
the keychain listed, whatever its team or expiry. The selector now reads each
identity's certificate, keeps the wanted team's, and prefers the latest
notAfter.

The `security` calls and the certificate reader are stubbed, so this file
needs neither a Mac nor openssl; the last test reads a real certificate where
openssl exists. Only `mac_runner.environment` is imported at module level.
"""
import logging
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from mac_runner import environment as env

NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)
TEAM = "SX493JL6TF"       # the certificate's OU: the team
SUFFIX = "YHU56PAQP4"     # ends the common name: a per-certificate ID
OTHER = "4VTQS4294B"      # another team's OU
A, B, C, D = "A" * 40, "B" * 40, "C" * 40, "D" * 40
DEV = f"Apple Development: Keith Merrill ({SUFFIX})"


def _identity(sha, ou, days, name=DEV):
    """One identity: its SHA-1, its certificate's OU, days until notAfter
    (None: the certificate cannot be read) and its common name."""
    return {"sha": sha, "ou": ou, "days": days, "name": name}


def _keychain(monkeypatch, identities, valid=None, certificates=True):
    """Stub the keychain. ``identities`` are in keychain order; ``valid`` are
    the SHA-1s `find-identity -v` lists (default: all, in that order);
    ``certificates=False`` makes `find-certificate` fail. Returns the commands
    run and the certificates read."""
    names = {i["sha"]: i["name"] for i in identities}
    valid = [i["sha"] for i in identities] if valid is None else valid
    fields = {i["sha"]: ((None if i["days"] is None else NOW + timedelta(days=i["days"])),
                         i["ou"])
              for i in identities}
    ran, read = [], []

    def lines(shas):
        return "".join(f'  {n + 1}) {sha} "{names[sha]}"\n' for n, sha in enumerate(shas))

    def fake_run(cmd):
        ran.append(cmd)
        if cmd == ["security", "find-identity", "-v", "-p", "codesigning"]:
            return lines(valid) + f"     {len(valid)} valid identities found\n"
        if cmd[:2] == ["security", "find-identity"]:
            return ("\nPolicy: Code Signing\n  Matching identities\n" + lines(list(names))
                    + "\n  Valid identities only\n" + lines(valid))
        if cmd[:2] == ["security", "find-certificate"]:
            if not certificates:
                return None
            return "".join(f"SHA-256 hash: {sha * 2}\nSHA-1 hash: {sha}\n"
                           f"-----BEGIN CERTIFICATE-----\n{sha}\n-----END CERTIFICATE-----\n"
                           for sha in names)
        raise AssertionError(cmd)

    def fake_cert_fields(pem):
        sha = pem.splitlines()[1]
        read.append(sha)
        return fields[sha]

    monkeypatch.setattr(env, "_run", fake_run)
    monkeypatch.setattr(env, "_cert_fields", fake_cert_fields)
    return ran, read


# ── the team ────────────────────────────────────────────────────────────────

def test_the_team_is_the_ou_not_the_common_name_suffix(monkeypatch):
    _keychain(monkeypatch, [_identity(A, TEAM, 300)])
    assert env.find_signing_identity(now=NOW) == (A, TEAM)


def test_no_team_regex_is_left_to_read_the_suffix():
    assert not hasattr(env, "_TEAM_RE")


def test_a_certificate_that_cannot_be_read_gives_no_team(monkeypatch):
    # The identity still signs; the project's own team stands (frameworks.py).
    _keychain(monkeypatch, [_identity(A, TEAM, 300)], certificates=False)
    assert env.find_signing_identity(now=NOW) == (A, None)
    _keychain(monkeypatch, [_identity(A, None, None)])
    assert env.find_signing_identity(now=NOW) == (A, None)


# ── which identity ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("order", [(A, B), (B, A)])
def test_the_newer_of_two_certificates_of_one_team_is_chosen(monkeypatch, order):
    days = {A: 20, B: 340}
    _keychain(monkeypatch, [_identity(sha, TEAM, days[sha]) for sha in order])
    assert env.find_signing_identity(now=NOW) == (B, TEAM)
    assert env.find_signing_identity(team=TEAM, now=NOW) == (B, TEAM)


def test_another_teams_identity_is_never_chosen_for_a_team(monkeypatch):
    # The other team's certificate is listed first and expires later.
    _keychain(monkeypatch, [_identity(C, OTHER, 900), _identity(A, TEAM, 20)])
    assert env.find_signing_identity(team=TEAM, now=NOW) == (A, TEAM)
    assert env.find_signing_identity(team=OTHER, now=NOW) == (C, OTHER)


def test_no_identity_of_the_team_is_ad_hoc_and_says_so(monkeypatch, caplog):
    _keychain(monkeypatch, [_identity(C, OTHER, 900)])
    with caplog.at_level(logging.WARNING, logger="mac_runner.environment"):
        assert env.find_signing_identity(team=TEAM, now=NOW) == ("-", None)
    assert f"no valid code-signing identity for team {TEAM}" in caplog.text


def test_a_common_name_suffix_does_not_pass_for_the_team(monkeypatch):
    name = f"Apple Development: Someone Else ({TEAM})"
    _keychain(monkeypatch, [_identity(C, OTHER, 300, name=name)])
    assert env.find_signing_identity(team=TEAM, now=NOW) == ("-", None)
    assert env.find_signing_identity(now=NOW) == (C, OTHER)


def test_an_unread_certificate_is_not_taken_for_a_team(monkeypatch):
    _keychain(monkeypatch, [_identity(A, TEAM, 300)], certificates=False)
    assert env.find_signing_identity(team=TEAM, now=NOW) == ("-", None)


def test_an_expired_certificate_is_skipped(monkeypatch):
    # Listed as valid by a keychain that has not noticed yet.
    _keychain(monkeypatch, [_identity(A, TEAM, -1), _identity(B, TEAM, 5)])
    assert env.find_signing_identity(now=NOW) == (B, TEAM)
    _keychain(monkeypatch, [_identity(A, TEAM, -1)])
    assert env.find_signing_identity(now=NOW) == ("-", None)
    assert env.find_signing_identity(team=TEAM, now=NOW) == ("-", None)


def test_an_identity_the_keychain_does_not_call_valid_is_never_chosen(monkeypatch):
    # `find-identity -v` leaves out an expired, not yet valid or revoked
    # certificate, however far off its notAfter is.
    _keychain(monkeypatch, [_identity(A, TEAM, 900), _identity(B, TEAM, 20)], valid=[B])
    assert env.find_signing_identity(team=TEAM, now=NOW) == (B, TEAM)
    _keychain(monkeypatch, [_identity(A, TEAM, 900)], valid=[])
    assert env.find_signing_identity(team=TEAM, now=NOW) == ("-", None)


def test_the_certificate_type_decides_before_the_expiry(monkeypatch):
    _keychain(monkeypatch, [
        _identity(D, TEAM, 900, name=f"Apple Distribution: Keith Merrill ({TEAM})"),
        _identity(A, TEAM, 20),
    ])
    assert env.find_signing_identity(team=TEAM, now=NOW) == (A, TEAM)


def test_a_certificate_with_a_known_expiry_is_preferred_to_an_unread_one(monkeypatch):
    _keychain(monkeypatch, [_identity(A, None, None), _identity(B, TEAM, 20)])
    assert env.find_signing_identity(now=NOW) == (B, TEAM)


def test_an_identity_listed_twice_is_one_candidate(monkeypatch):
    # The same identity in two keychains: two lines, one certificate read.
    _, read = _keychain(monkeypatch, [_identity(A, TEAM, 300)], valid=[A, A, A, A])
    assert env.find_signing_identity(team=TEAM, now=NOW) == (A, TEAM)
    assert read == [A]


def test_the_generic_name_goes_with_the_ou(monkeypatch):
    _keychain(monkeypatch, [_identity(A, TEAM, 20), _identity(B, TEAM, 340)])
    assert env.find_signing_identity(prefer_hash=False, team=TEAM, now=NOW) == (
        "Apple Development", TEAM)
    _keychain(monkeypatch, [_identity(A, TEAM, 300, name="Custom Signer: Keith (ABCDEFGHIJ)")])
    assert env.find_signing_identity(prefer_hash=False, now=NOW) == ("Custom Signer", TEAM)


def test_no_identity_is_ad_hoc_as_before(monkeypatch):
    _keychain(monkeypatch, [])
    assert env.find_signing_identity(now=NOW) == ("-", None)
    monkeypatch.setattr(env, "_run", lambda cmd: None)
    assert env.find_signing_identity(now=NOW) == ("-", None)
    assert env.find_signing_identity(team=TEAM, now=NOW) == ("-", None)


# ── what a run is told ──────────────────────────────────────────────────────

def test_a_mac_run_is_given_the_ou_as_its_team(monkeypatch):
    _keychain(monkeypatch, [_identity(A, TEAM, 300)])
    resolved = env.resolve_environment({"scheme": "App"})
    assert resolved["signing_identity"] == A
    assert resolved["development_team"] == TEAM
    assert resolved["signing_style"] == "Manual"


def test_the_runners_team_chooses_the_certificate(monkeypatch):
    _keychain(monkeypatch, [_identity(C, OTHER, 900), _identity(A, TEAM, 20),
                            _identity(B, TEAM, 340)])
    resolved = env.resolve_environment({"scheme": "App"}, team=TEAM)
    assert resolved["signing_identity"] == B
    assert resolved["development_team"] == TEAM


def test_the_plans_own_team_comes_before_the_runners(monkeypatch):
    _keychain(monkeypatch, [_identity(A, TEAM, 300), _identity(C, OTHER, 300)])
    resolved = env.resolve_environment({"scheme": "App", "development_team": OTHER},
                                       team=TEAM)
    assert resolved["signing_identity"] == C
    assert resolved["development_team"] == OTHER


@pytest.mark.parametrize("plans", [
    [],                                  # no certificate of the plan's team
    [_identity(C, OTHER, -1)],           # expired
    [_identity(C, None, None)],          # there, but it cannot be read
], ids=["absent", "expired", "unread"])
def test_a_plans_team_that_cannot_sign_gives_way_to_the_runners(monkeypatch, caplog, plans):
    # The runner's certificate is the one known to work: a wrong team in a
    # plan does not cost the run its signature.
    _keychain(monkeypatch, plans + [_identity(A, TEAM, 20), _identity(B, TEAM, 340)])
    with caplog.at_level(logging.WARNING):
        resolved = env.resolve_environment({"scheme": "App", "development_team": OTHER},
                                           team=TEAM)
    assert resolved["signing_identity"] == B
    assert resolved["development_team"] == TEAM
    assert any(OTHER in m and TEAM in m for m in caplog.messages)


def test_a_plans_team_that_cannot_sign_is_ad_hoc_when_the_runner_has_nothing_either(monkeypatch):
    _keychain(monkeypatch, [_identity(D, "THIRDTEAM0", 300)])
    for team in (TEAM, OTHER, None):
        resolved = env.resolve_environment({"scheme": "App", "development_team": OTHER},
                                           team=team)
        assert resolved["signing_identity"] == "-"


def test_no_certificate_for_the_team_falls_back_to_ad_hoc(monkeypatch):
    _keychain(monkeypatch, [_identity(C, OTHER, 900)])
    resolved = env.resolve_environment({"scheme": "App"}, team=TEAM)
    assert resolved["signing_identity"] == "-"
    assert "development_team" not in resolved


def test_with_no_team_known_the_selector_is_asked_as_before(monkeypatch):
    # Callers and tests that stand in for the selector take prefer_hash alone.
    monkeypatch.setattr(env, "find_signing_identity",
                        lambda prefer_hash=True: (A, TEAM))
    resolved = env.resolve_environment({"scheme": "App"})
    assert (resolved["signing_identity"], resolved["development_team"]) == (A, TEAM)


def test_a_device_run_still_signs_as_the_project_says(monkeypatch):
    # DEV-853: no discovery, and no team forced, on a physical device.
    ran, _ = _keychain(monkeypatch, [_identity(A, TEAM, 300)])
    resolved = env.resolve_environment(
        {"scheme": "App", "destination": "platform=visionOS,id=00008112-001A2B3C0123456E"},
        team=TEAM)
    assert resolved["signing_mode"] == "project"
    assert "signing_identity" not in resolved and "development_team" not in resolved
    assert ran == []


def test_an_identity_the_plan_names_is_left_alone(monkeypatch):
    ran, _ = _keychain(monkeypatch, [_identity(A, TEAM, 300)])
    resolved = env.resolve_environment({"scheme": "App", "signing_identity": "-"}, team=TEAM)
    assert resolved["signing_identity"] == "-" and ran == []


def test_xcodebuild_is_told_the_ou(monkeypatch):
    # Needs the whole runner package; where only the edited files are
    # importable this one test is skipped.
    frameworks = pytest.importorskip("mac_runner.frameworks")
    _keychain(monkeypatch, [_identity(A, TEAM, 300)])
    resolved = env.resolve_environment({"scheme": "App"}, team=TEAM)
    cmd = frameworks.build_cmd("xcodebuild_test", Path("/w"), Path("/dd"), **resolved)
    assert f"DEVELOPMENT_TEAM={TEAM}" in cmd
    assert f"CODE_SIGN_IDENTITY={A}" in cmd
    assert f"DEVELOPMENT_TEAM={SUFFIX}" not in cmd

    # The same command for a plan whose team has no certificate here.
    resolved = env.resolve_environment({"scheme": "App", "development_team": OTHER}, team=TEAM)
    cmd = frameworks.build_cmd("xcodebuild_test", Path("/w"), Path("/dd"), **resolved)
    assert f"DEVELOPMENT_TEAM={TEAM}" in cmd and f"DEVELOPMENT_TEAM={OTHER}" not in cmd
    assert f"CODE_SIGN_IDENTITY={A}" in cmd


# ── the expiry watch reads the same certificates ────────────────────────────

def test_the_expiry_watch_reports_the_teams_latest_certificate(monkeypatch):
    _keychain(monkeypatch, [_identity(A, TEAM, 3), _identity(B, TEAM, 360),
                            _identity(C, OTHER, 900)])
    status = env.signing_certificate_status(TEAM, now=NOW)
    assert (status["state"], status["sha1"], status["days_left"]) == ("ok", B, 360)
    assert env.signing_certificate_status("NOSUCHTEAM", now=NOW)["state"] == "missing"


def test_the_expiry_watch_is_unknown_when_the_keychain_cannot_be_read(monkeypatch):
    _keychain(monkeypatch, [_identity(A, TEAM, 300)], certificates=False)
    assert env.signing_certificate_status(TEAM, now=NOW) == {"state": "unknown", "team": TEAM}


# ── a real certificate ──────────────────────────────────────────────────────

@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
def test_a_real_certificates_ou_is_the_team(monkeypatch, tmp_path):
    key, crt = tmp_path / "id.key", tmp_path / "id.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
         "-out", str(crt), "-days", "300",
         "-subj", f"/CN=Apple Development: Keith Merrill ({SUFFIX})/OU={TEAM}/O=Keith Merrill"],
        check=True, capture_output=True)

    def fake_run(cmd):
        if cmd[:2] == ["security", "find-identity"]:
            return f'  1) {A} "{DEV}"\n     1 valid identities found\n'
        if cmd[:2] == ["security", "find-certificate"]:
            return f"SHA-1 hash: {A}\n{crt.read_text()}"
        raise AssertionError(cmd)
    monkeypatch.setattr(env, "_run", fake_run)
    assert env.find_signing_identity() == (A, TEAM)
    assert env.resolve_environment({"scheme": "App"})["development_team"] == TEAM
