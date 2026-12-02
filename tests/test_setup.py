"""First-run setup in the browser (simplified installation)."""
import re

from fastapi.testclient import TestClient

from helpdesk.app import create_app
from helpdesk.config import load_config


def fresh_app(tmp_path):
    cfg = load_config(tmp_path / "none.toml", overrides={"server": {"data_dir": str(tmp_path / "data")},
                                                          "attachments": {"antivirus": "off"}})
    return create_app(cfg, start_workers=False), cfg


def test_setup_creates_first_admin_with_token(tmp_path):
    app, cfg = fresh_app(tmp_path)
    token_file = cfg.data_dir / "setup-token.txt"
    token = token_file.read_text().strip()
    c = TestClient(app)  # client host is "testclient" (not localhost) -> token needed
    r = c.get("/tickets", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/setup")
    page = c.get("/setup").text
    assert 'name="token"' in page and 'name="password2"' not in page  # no form without the token
    csrf = re.search(r'name="csrf" value="([^"]+)"', c.get(f"/setup?token={token}").text).group(1)
    bad = c.post("/setup", data={"csrf": csrf, "token": "wrong", "name": "X", "email": "x@firma.bg",
                                 "password": "1234567890", "password2": "1234567890"})
    assert "Невалиден ключ" in bad.text
    assert not app.state.services.db.one("SELECT 1 FROM users")
    page = c.get(f"/setup?token={token}").text
    assert 'name="password2"' in page
    short = c.post("/setup", data={"csrf": csrf, "token": token, "name": "Админ", "email": "it@firma.bg",
                                   "password": "short", "password2": "short"})
    assert "поне 10 знака" in short.text
    r = c.post("/setup", data={"csrf": csrf, "token": token, "name": "Админ", "email": "IT@firma.bg",
                               "password": "Много-сигурна-1", "password2": "Много-сигурна-1", "lang": "bg"},
               follow_redirects=False)
    assert r.headers["location"] == "/admin/settings"
    u = app.state.services.auth.find_by_email("it@firma.bg")
    assert u["role"] == "admin" and u["source"] == "local"
    assert not token_file.exists()
    assert c.get("/admin/settings").status_code == 200  # signed in
    # setup is closed for good
    assert c.get("/setup", follow_redirects=False).headers["location"] == "/login"
    other = TestClient(app)
    assert other.get("/tickets", follow_redirects=False).headers["location"].startswith("/login")


def test_existing_installation_never_shows_setup(tmp_path):
    app, cfg = fresh_app(tmp_path)
    app.state.services.auth.create_user(name="A", email="a@firma.bg", role="admin", password="x" * 12)
    c = TestClient(app)
    assert c.get("/tickets", follow_redirects=False).headers["location"].startswith("/login")
    assert c.get("/healthz").status_code == 200
    # a restarted server with an admin creates no token
    app2, _ = fresh_app(tmp_path)
    assert not (cfg.data_dir / "setup-token.txt").exists()


def test_import_pfx(tmp_path):
    import datetime as dt

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    from helpdesk.cli import main
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "helpdesk.firma.local")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now + dt.timedelta(days=30))
            .sign(key, hashes.SHA256()))
    pfx = tmp_path / "ca.pfx"
    pfx.write_bytes(pkcs12.serialize_key_and_certificates(
        b"hd", key, cert, None, serialization.BestAvailableEncryption(b"secret")))
    cfgfile = tmp_path / "config.toml"
    cfgfile.write_text("[server]\n", encoding="utf-8")
    main(["-c", str(cfgfile), "import-pfx", str(pfx), "--password", "secret"])
    crt = (tmp_path / "data" / "tls" / "helpdesk.crt").read_bytes()
    assert x509.load_pem_x509_certificate(crt).subject == name
    assert b"PRIVATE KEY" in (tmp_path / "data" / "tls" / "helpdesk.key").read_bytes()
