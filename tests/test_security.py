"""Tasks 21-23: enrolment key, sign-in lockout, agent "My requests" isolation."""
import re
from datetime import timedelta

from fastapi.testclient import TestClient

from helpdesk.app import create_app
from helpdesk.config import load_config
from helpdesk.db import iso, now
from test_helpdesk import app, csrf_of, login  # noqa: F401


def post_login(c, who, pw):
    tok = csrf_of(c, "/login")
    return c.post("/login", data={"login": who, "password": pw, "next": "/", "csrf": tok}, follow_redirects=False)


# ---- 21 ------------------------------------------------------------------------------------

def test_default_enrollment_key_is_never_accepted(tmp_path):
    cfg = load_config(tmp_path / "none.toml", overrides={"server": {"data_dir": str(tmp_path / "d")},
                                                          "agent": {"enrollment_key": "change-me"}})
    a = create_app(cfg, start_workers=False)
    c = TestClient(a)
    assert c.post("/api/agent/enroll", json={"enrollment_key": "change-me", "hostname": "X"}).status_code == 403
    assert c.post("/api/agent/enroll", json={"enrollment_key": "", "hostname": "X"}).status_code == 403
    key = cfg.enrollment_key
    assert len(key) >= 24 and (tmp_path / "d" / "enrollment.key").read_text().strip() == key
    assert c.post("/api/agent/enroll", json={"enrollment_key": key, "hostname": "X"}).status_code == 200
    # stable across restarts
    assert load_config(tmp_path / "none.toml", overrides={"server": {"data_dir": str(tmp_path / "d")}}
                       ).enrollment_key == key


def test_admin_sees_key_technician_does_not(app):  # noqa: F811
    s = app.state.services
    s.cfg.raw["agent"]["enrollment_key"] = ""
    key = s.cfg.enrollment_key
    c = TestClient(app)
    login(c, "admin@firma.bg")
    assert key in c.get("/admin/devices").text
    c2 = TestClient(app)
    login(c2, "tech@firma.bg")
    page = c2.get("/admin/devices")
    assert page.status_code == 200 and key not in page.text


# ---- 22 ------------------------------------------------------------------------------------

def test_account_lockout_after_failures(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    for _ in range(5):
        r = post_login(c, "ivan@firma.bg", "wrong")
        assert r.headers["location"].startswith("/login")
    # now even the right password is refused - and via a different spelling of the same account
    for who in ("ivan@firma.bg", "IVAN", "CORP\\ivan"):
        r = post_login(c, who, "pw")
        assert r.headers["location"].startswith("/login"), who
    # once the window has passed, the right password works again
    s.db.run("UPDATE login_failures SET created_at=?", (iso(now() - timedelta(minutes=16)),))
    r = post_login(c, "ivan@firma.bg", "pw")
    assert r.headers["location"] == "/"
    assert not s.db.one("SELECT 1 FROM login_failures WHERE key LIKE 'acct:%'")


def test_lockout_message_shown(app):  # noqa: F811
    c = TestClient(app)
    for _ in range(5):
        post_login(c, "ivan@firma.bg", "wrong")
    post_login(c, "ivan@firma.bg", "pw")
    assert "Твърде много неуспешни опита" in c.get("/login").text


def test_ip_limit_across_accounts(app):  # noqa: F811
    c = TestClient(app)
    for i in range(20):
        post_login(c, f"nobody{i}@firma.bg", "x")
    r = post_login(c, "admin@firma.bg", "pw")  # right password, but this IP is blocked
    assert r.headers["location"].startswith("/login")


def test_success_resets_account_counter(app):  # noqa: F811
    c = TestClient(app)
    for _ in range(4):
        post_login(c, "ivan@firma.bg", "wrong")
    assert post_login(c, "ivan@firma.bg", "pw").headers["location"] == "/"
    c2 = TestClient(app)
    for _ in range(4):
        post_login(c2, "ivan@firma.bg", "wrong")
    assert post_login(c2, "ivan@firma.bg", "pw").headers["location"] == "/"


def test_email_code_request_limit(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    for _ in range(8):
        tok = csrf_of(c, "/login")
        c.post("/login/code", data={"email": "ivan@firma.bg", "csrf": tok})
    assert s.db.one("SELECT COUNT(*) n FROM outbox WHERE subject LIKE '%Код за вход%'")["n"] == 5


def test_email_code_guessing_locked(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    tok = csrf_of(c, "/login")
    c.post("/login/code", data={"email": "ivan@firma.bg", "csrf": tok})
    code = re.search(r"(\d{6})", s.db.one("SELECT body FROM outbox WHERE subject LIKE '%Код%'")["body"]).group(1)
    for _ in range(5):
        c.post("/login/verify", data={"email": "ivan@firma.bg", "code": "000000", "csrf": tok})
    r = c.post("/login/verify", data={"email": "ivan@firma.bg", "code": code, "csrf": tok}, follow_redirects=False)
    assert "code_for" in r.headers["location"]  # refused even with the right code


# ---- 23 ------------------------------------------------------------------------------------

def test_agent_my_tickets_need_profile_secret(app):  # noqa: F811
    c = TestClient(app)
    tok = c.post("/api/agent/enroll", json={"enrollment_key": "k", "hostname": "PC1"}).json()["device_token"]
    h = {"Authorization": f"Bearer {tok}"}
    secret = "s" * 32
    c.post("/api/agent/tickets", headers=h, data={"subject": "моята", "username": "CORP\\ivan", "user_token": secret})
    # ivan's ticket from the web is not tied to the agent profile
    s = app.state.services
    s.tickets.create(requester_id=s.auth.find_by_username("ivan")["id"], subject="от уеб")

    def lst(headers):
        return c.get("/api/agent/tickets", headers=headers, params={"username": "ivan"}).json()["tickets"]

    assert [t["subject"] for t in lst({**h, "X-User-Token": secret})] == ["моята"]
    assert lst(h) == []                                   # username alone: nothing
    assert lst({**h, "X-User-Token": "x" * 32}) == []     # wrong secret: nothing
    # another person on another PC pretending to be ivan sees only what they created themselves
    tok2 = c.post("/api/agent/enroll", json={"enrollment_key": "k", "hostname": "PC2"}).json()["device_token"]
    h2 = {"Authorization": f"Bearer {tok2}"}
    other = "o" * 32
    c.post("/api/agent/tickets", headers=h2, data={"subject": "фалшива", "username": "ivan", "user_token": other})
    assert [t["subject"] for t in lst({**h2, "X-User-Token": other})] == ["фалшива"]
