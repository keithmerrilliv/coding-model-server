"""The Mac runner warns before its signing certificate expires (DEV-977 item 4).

The team certificate expired on 2026-11-28 and nothing said so (DEV-856). The
runner reads its code-signing identities' certificates and reports the
latest-expiring one for the configured team; /health carries a warning inside
30 days. Real certificates are made with the system openssl; only the two
`security` calls are stubbed.
"""
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from mac_runner import environment as env
from mac_runner import server

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)


def _cert(tmp_path, name, ou, days):
    """A self-signed certificate valid from now for ``days`` (negative: already
    expired, via -not_after where supported)."""
    key, crt = tmp_path / f"{name}.key", tmp_path / f"{name}.pem"
    end = (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y%m%d%H%M%SZ")
    start = (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y%m%d%H%M%SZ")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
         "-out", str(crt), "-subj", f"/CN=Apple Development: K ({name})/OU={ou}/O=K",
         "-not_before", start, "-not_after", end],
        check=True, capture_output=True)
    return crt.read_text()


def _stub_security(monkeypatch, certs, identities=None):
    """certs: {sha: pem}; identities: shas listed by find-identity (default all)."""
    identities = list(certs) if identities is None else identities
    listing = "".join(f'  {i + 1}) {sha} "Apple Development: K (X)"\n'
                      for i, sha in enumerate(identities))
    pems = "".join(f"SHA-1 hash: {sha}\n{pem}" for sha, pem in certs.items())

    def fake_run(cmd):
        if cmd[:2] == ["security", "find-identity"]:
            return listing
        if cmd[:2] == ["security", "find-certificate"]:
            return pems
        raise AssertionError(cmd)
    monkeypatch.setattr(env, "_run", fake_run)


def _status(team="SX493JL6TF", days_from_real_now=0):
    return env.signing_certificate_status(team, now=datetime.now(timezone.utc)
                                          + timedelta(days=days_from_real_now))


def test_a_certificate_far_from_expiry_is_ok(monkeypatch, tmp_path):
    _stub_security(monkeypatch, {"A" * 40: _cert(tmp_path, "YHU56PAQP4", "SX493JL6TF", 300)})
    s = _status()
    assert s["state"] == "ok" and 298 <= s["days_left"] <= 300
    assert env.signing_warning(s) is None


def test_inside_thirty_days_warns_with_the_days_left(monkeypatch, tmp_path):
    _stub_security(monkeypatch, {"A" * 40: _cert(tmp_path, "YHU56PAQP4", "SX493JL6TF", 12)})
    s = _status()
    assert s["state"] == "expiring"
    assert env.signing_warning(s) == f"signing certificate expires in {s['days_left']} days"


def test_an_expired_certificate_says_so(monkeypatch, tmp_path):
    _stub_security(monkeypatch, {"A" * 40: _cert(tmp_path, "YHU56PAQP4", "SX493JL6TF", 5)})
    s = _status(days_from_real_now=10)
    assert s["state"] == "expired"
    assert env.signing_warning(s) == "signing certificate has expired"


def test_the_latest_expiring_certificate_of_the_team_counts(monkeypatch, tmp_path):
    _stub_security(monkeypatch, {
        "A" * 40: _cert(tmp_path, "OLD0000001", "SX493JL6TF", 3),
        "B" * 40: _cert(tmp_path, "NEW0000002", "SX493JL6TF", 360),
        "C" * 40: _cert(tmp_path, "OTHERTEAM1", "4VTQS4294B", 900),
    })
    s = _status()
    assert s["state"] == "ok" and s["sha1"] == "B" * 40


def test_the_team_is_the_ou_not_the_common_name_suffix(monkeypatch, tmp_path):
    # Only another team's certificate: the CN suffix must not pass for the team.
    _stub_security(monkeypatch, {"C" * 40: _cert(tmp_path, "SX493JL6TF", "4VTQS4294B", 300)})
    s = _status()
    assert s["state"] == "missing"
    assert env.signing_warning(s) == "no signing certificate for the configured team"


def test_a_certificate_without_an_identity_is_ignored(monkeypatch, tmp_path):
    # A CA certificate in the keychain has no private key, so no identity.
    _stub_security(monkeypatch, {"D" * 40: _cert(tmp_path, "ROOTCA0001", "SX493JL6TF", 300)},
                   identities=[])
    assert _status()["state"] == "missing"


def test_an_unreadable_keychain_is_unknown_and_does_not_warn(monkeypatch):
    monkeypatch.setattr(env, "_run", lambda cmd: None)
    s = env.signing_certificate_status("SX493JL6TF", now=NOW)
    assert s["state"] == "unknown"
    assert env.signing_warning(s) is None


def test_health_carries_the_warning_and_stays_ok(monkeypatch):
    import asyncio
    monkeypatch.setattr(server, "_signing_status",
                        lambda: {"state": "expiring", "days_left": 9, "team": "SX493JL6TF",
                                 "sha1": "A" * 40, "not_after": "x"})
    out = asyncio.run(server.health())
    assert out == {"status": "ok", "warnings": ["signing certificate expires in 9 days"]}


def test_health_without_a_warning_is_bare(monkeypatch):
    import asyncio
    monkeypatch.setattr(server, "_signing_status", lambda: {"state": "ok", "days_left": 200})
    assert asyncio.run(server.health()) == {"status": "ok"}
