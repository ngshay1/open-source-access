"""HTTPS certificates (#5): local CA, server certificate, renewal, app wiring."""

import datetime as dt
import ipaddress
import os
import stat

import httpx
import pytest
from cryptography import x509
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError
from fastapi.testclient import TestClient

from app import cli, tls
from app.config import Settings
from app.main import create_app

LAN = {"127.0.0.1", "::1", "192.168.1.253", "192.0.2.2"}  # 192.0.2.2 is not a private address


def load(path):
    return x509.load_pem_x509_certificate(path.read_bytes())


def verifier(files, *, now=None):
    builder = PolicyBuilder().store(Store([load(files.ca_cert)]))
    return builder.time(now or dt.datetime.now(dt.timezone.utc))


def accepts(files, name):
    """Would a browser that trusts our CA accept the server certificate for `name`?"""
    try:
        subject = x509.IPAddress(ipaddress.ip_address(name))
    except ValueError:
        subject = x509.DNSName(name)
    try:
        verifier(files).build_server_verifier(subject).verify(load(files.cert), [])
        return True
    except VerificationError:
        return False


def test_certificates_cover_this_machine(tmp_path):
    files = tls.ensure_certificates(tmp_path, ["ai.office.lan"], addresses=LAN)
    host = tls._hostname()
    for name in ["localhost", host, f"{host}.local", "ai.office.lan", "192.168.1.253", "127.0.0.1"]:
        assert accepts(files, name), name
    assert not accepts(files, "192.0.2.2")       # public/test address: left out
    assert not accepts(files, "other.lan")        # not on the certificate
    if os.name != "nt":  # Unix permission bits
        for key in (files.key, files.ca_key):
            assert stat.S_IMODE(key.stat().st_mode) == 0o600


def test_ca_cannot_sign_for_real_websites(tmp_path):
    files = tls.ensure_certificates(tmp_path, [], addresses=LAN)
    # Even with the CA key, a certificate for a public name is rejected by name constraints.
    tls.create_server_cert(files, ["www.google.com"], ["8.8.8.8"])
    assert not accepts(files, "www.google.com")
    assert not accepts(files, "8.8.8.8")
    nc = load(files.ca_cert).extensions.get_extension_for_class(x509.NameConstraints)
    assert nc.critical


def test_renewal_rules(tmp_path):
    files = tls.ensure_certificates(tmp_path, [], addresses=LAN)
    first = files.cert.read_bytes()
    tls.ensure_certificates(tmp_path, [], addresses=LAN)
    assert files.cert.read_bytes() == first                      # nothing changed: kept

    tls.ensure_certificates(tmp_path, [], addresses=LAN | {"10.0.0.5"})
    assert files.cert.read_bytes() != first                      # new IP address: re-issued
    assert accepts(files, "10.0.0.5")

    ca_before = files.ca_cert.read_bytes()
    second = files.cert.read_bytes()
    tls.SERVER_DAYS, saved = 10, tls.SERVER_DAYS
    try:
        tls.create_server_cert(files, *tls.wanted_names([], LAN | {"10.0.0.5"})[:2])
        short = files.cert.read_bytes()
    finally:
        tls.SERVER_DAYS = saved
    tls.ensure_certificates(tmp_path, [], addresses=LAN | {"10.0.0.5"})
    assert files.cert.read_bytes() not in (short, second)          # close to expiry: renewed
    assert files.ca_cert.read_bytes() == ca_before                 # the CA itself is kept


def test_new_ca(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HTTPS", "on")
    assert cli.main(["tls"]) == 0
    files = tls.files_for(tmp_path)
    before = load(files.ca_cert).fingerprint(tls.hashes.SHA256())
    out = capsys.readouterr().out
    assert "Valid until" in out and "/ca.crt" in out
    assert cli.main(["tls", "--new-ca"]) == 0
    assert load(files.ca_cert).fingerprint(tls.hashes.SHA256()) != before
    assert accepts(files, "localhost")                             # server cert re-signed by the new CA
    assert "install the new ca.crt" in capsys.readouterr().out


def settings(tmp_path, https):
    return Settings(llm_base_url="http://fake/v1", llm_api_key="", default_model="m", host="0.0.0.0",
                    port=8443, data_dir=tmp_path, auth_mode="local", session_hours=1,
                    max_concurrent_generations=1, queue_timeout_seconds=5, system_prompt="t", https=https)


def test_app_over_https(tmp_path):
    tls.ensure_certificates(tmp_path, [], addresses=LAN)
    c = TestClient(create_app(settings(tmp_path, True)), base_url="https://testserver")
    assert c.get("/api/config").json()["https"] is True
    r = c.get("/ca.crt")
    assert r.status_code == 200 and b"BEGIN CERTIFICATE" in r.content
    assert "BEGIN PRIVATE KEY" not in r.text                     # never the key
    r = c.post("/api/auth/setup", json={"username": "boss", "password": "bosspass1"})
    cookie = r.headers["set-cookie"].lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=strict" in cookie
    info = c.get("/api/admin/system").json()["https"]
    assert info["enabled"] and "localhost" in info["names"] and len(info["ca_fingerprint"]) == 95


def test_app_without_https(tmp_path):
    c = TestClient(create_app(settings(tmp_path, False)))
    assert c.get("/ca.crt").status_code == 404
    r = c.post("/api/auth/setup", json={"username": "boss", "password": "bosspass1"})
    assert "secure" not in r.headers["set-cookie"].lower()
    assert c.get("/api/admin/system").json()["https"] == {"enabled": False}


@pytest.mark.parametrize("https,host,expect", [
    (True, "0.0.0.0", "HTTPS certificate valid until"),
    (False, "0.0.0.0", "Office-network access without HTTPS"),
])
def test_doctor_reports_https(tmp_path, https, host, expect):
    import asyncio

    from app import doctor

    if https:
        tls.ensure_certificates(tmp_path, [], addresses=LAN)
    s = settings(tmp_path, https)
    s = type(s)(**{**s.__dict__, "host": host, "port": 1})
    down = httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("x")))
    report = asyncio.run(doctor.run_checks(s, transport=down, generate=False))
    assert any(title.startswith(expect) for _, title, _ in report.lines), report.render()
