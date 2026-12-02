import json
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from helpdesk.app import create_app
from helpdesk.config import load_config
from helpdesk.db import iso, now


@pytest.fixture
def app(tmp_path):
    cfg = load_config(tmp_path / "none.toml", overrides={
        "server": {"data_dir": str(tmp_path / "data")},
        "agent": {"enrollment_key": "k"},
        "auth": {"self_register_domains": ["firma.bg"]},
        "attachments": {"antivirus": "off"},  # Defender is tested separately (slow)
    })
    a = create_app(cfg, start_workers=False)
    s = a.state.services
    s.auth.create_user(name="Админ", email="admin@firma.bg", role="admin", password="pw")
    s.auth.create_user(name="Техник", email="tech@firma.bg", role="agent", password="pw")
    s.auth.create_user(name="Иван", email="ivan@firma.bg", username="ivan", password="pw")
    return a


def login(client, who, pw="pw"):
    page = client.get("/login").text
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = client.post("/login", data={"login": who, "password": pw, "next": "/", "csrf": tok}, follow_redirects=False)
    assert r.status_code == 303
    return tok


def csrf_of(client, path="/tickets/new"):
    return re.search(r'name="csrf" value="([^"]+)"', client.get(path).text).group(1)


def test_requester_flow_and_isolation(app):
    s = app.state.services
    c = TestClient(app)
    login(c, "ivan@firma.bg")
    tok = csrf_of(c)
    r = c.post("/tickets/new", data={"subject": "Не печата", "description": "x", "category": "Принтер",
                                     "priority": "P1", "csrf": tok}, follow_redirects=False)
    assert r.status_code == 303
    t = s.tickets.get(1)
    assert t["priority"] == "P2"  # requesters cannot pick P1
    assert t["status"] == "new" and t["source"] == "web"
    assert s.db.one("SELECT COUNT(*) n FROM outbox WHERE to_addr='ivan@firma.bg'")["n"] == 1

    # another requester cannot see it
    s.auth.create_user(name="Мария", email="maria@firma.bg", password="pw")
    c2 = TestClient(app)
    login(c2, "maria@firma.bg")
    assert c2.get("/tickets/1").status_code == 404
    assert c2.get("/dashboard").status_code == 403


def test_csrf_required(app):
    c = TestClient(app)
    login(c, "ivan@firma.bg")
    r = c.post("/tickets/new", data={"subject": "x", "csrf": "bad"})
    assert r.status_code == 400


def test_sla_first_response_pause_and_breach(app):
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    tech = s.auth.find_by_email("tech@firma.bg")
    t = s.tickets.create(requester_id=ivan["id"], subject="a", priority="P2")
    assert s.tickets.assign(t["id"], tech, tech["id"])
    assert s.tickets.get(t["id"])["status"] == "open"
    s.tickets.add_comment(t["id"], tech, "поемам")
    assert s.tickets.get(t["id"])["first_response_at"]

    # waiting pauses: resolve_due moves forward by the paused time
    s.tickets.change_status(t["id"], tech, "waiting")
    s.db.run("UPDATE tickets SET paused_since=? WHERE id=?", (iso(now() - timedelta(hours=2)), t["id"]))
    before = s.tickets.get(t["id"])["resolve_due"]
    s.tickets.add_comment(t["id"], ivan, "ето отговор")  # requester reply reopens
    after = s.tickets.get(t["id"])
    assert after["status"] == "open"
    assert after["resolve_due"] > before and after["paused_seconds"] >= 7200

    # breach detection + notification
    s.db.run("UPDATE tickets SET resolve_due=? WHERE id=?", (iso(now() - timedelta(minutes=1)), t["id"]))
    assert s.tickets.check_sla() == 1
    assert s.tickets.get(t["id"])["resolve_breached"] == 1
    assert s.tickets.check_sla() == 0
    assert s.db.one("SELECT COUNT(*) n FROM outbox WHERE subject LIKE '%SLA%'")["n"] >= 1


def test_priority_change_recomputes_due(app):
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    tech = s.auth.find_by_email("tech@firma.bg")
    t = s.tickets.create(requester_id=ivan["id"], subject="a", priority="P4")
    s.tickets.set_priority(t["id"], tech, "P1")
    t2 = s.tickets.get(t["id"])
    assert t2["resolve_due"] < t["resolve_due"]


def test_requester_resolve_close_reopen(app):
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    tech = s.auth.find_by_email("tech@firma.bg")
    t = s.tickets.create(requester_id=ivan["id"], subject="a")
    assert not s.tickets.change_status(t["id"], ivan, "resolved")  # requester can't resolve
    s.tickets.change_status(t["id"], tech, "resolved")
    assert s.tickets.get(t["id"])["resolved_at"]
    assert s.tickets.change_status(t["id"], ivan, "open")
    assert s.tickets.get(t["id"])["resolved_at"] is None
    s.tickets.change_status(t["id"], tech, "resolved")
    s.db.run("UPDATE tickets SET resolved_at=? WHERE id=?", (iso(now() - timedelta(days=4)), t["id"]))
    assert s.tickets.auto_close() == 1
    assert s.tickets.get(t["id"])["status"] == "closed"


def test_email_code_login(app):
    s = app.state.services
    c = TestClient(app)
    tok = csrf_of(c, "/login")
    c.post("/login/code", data={"email": "new.person@firma.bg", "csrf": tok})
    mail = s.db.one("SELECT body FROM outbox WHERE to_addr='new.person@firma.bg'")
    code = re.search(r"(\d{6})", mail["body"]).group(1)
    r = c.post("/login/verify", data={"email": "new.person@firma.bg", "code": code, "csrf": tok},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert c.get("/tickets").status_code == 200
    # unknown domain gets no code, code is single use
    c3 = TestClient(app)
    tok3 = csrf_of(c3, "/login")
    c3.post("/login/code", data={"email": "x@evil.com", "csrf": tok3})
    assert not s.db.one("SELECT 1 FROM outbox WHERE to_addr='x@evil.com'")
    assert s.auth.verify_code("new.person@firma.bg", code) is None


def test_email_intake_new_and_reply(app):
    s = app.state.services
    raw = ("From: Петър <petar@firma.bg>\r\nTo: helpdesk@localhost\r\nSubject: Не работи VPN\r\n"
           "Message-ID: <a1@x>\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nVPN дава грешка.").encode()
    res = s.intake.handle_message(raw)
    assert res.startswith("ticket:")
    tid = int(res.split(":")[1])
    t = s.tickets.get(tid)
    assert t["source"] == "email" and t["subject"] == "Не работи VPN"
    assert s.intake.handle_message(raw) == "duplicate"
    reply = (f"From: petar@firma.bg\r\nSubject: RE: [{t['number']}] Заявката е приета\r\nMessage-ID: <a2@x>\r\n"
             "Content-Type: text/plain; charset=utf-8\r\n\r\nОще не работи.\r\n\r\nOn Mon wrote:\r\n> old").encode()
    assert s.intake.handle_message(reply) == f"comment:{tid}"
    comments = s.tickets.comments(tid, True)
    assert comments[-1]["body"] == "Още не работи."
    auto = (b"From: x@firma.bg\r\nSubject: Out of office\r\nAuto-Submitted: auto-replied\r\nMessage-ID: <a3@x>\r\n\r\nx")
    assert s.intake.handle_message(auto) == "ignored"


def test_agent_api(app):
    s = app.state.services
    c = TestClient(app)
    assert c.post("/api/agent/enroll", json={"enrollment_key": "bad", "hostname": "PC1"}).status_code == 403
    r = c.post("/api/agent/enroll", json={"enrollment_key": "k", "hostname": "PC1", "info": {"os": "Win11"}})
    token = r.json()["device_token"]
    h = {"Authorization": f"Bearer {token}"}
    assert c.get("/api/agent/config", headers=h).json()["categories"]
    info = {"hostname": "PC1", "user": "CORP\\ivan", "ip": "10.0.0.5", "os": "Windows 11"}
    ivan_token = "i" * 32
    r = c.post("/api/agent/tickets", headers=h, data={
        "subject": "Мониторът мига", "username": "CORP\\ivan", "display_name": "Иван", "info": json.dumps(info),
        "user_token": ivan_token},
        files={"screenshot": ("s.png", b"\x89PNG\r\n\x1a\nfake", "image/png")})
    assert r.status_code == 200, r.text
    t = s.tickets.get(r.json()["id"])
    assert t["source"] == "agent" and t["requester_id"] == s.auth.find_by_username("ivan")["id"]
    assert len(s.tickets.attachments(t["id"])) == 1
    lst = c.get("/api/agent/tickets", headers={**h, "X-User-Token": ivan_token},
                params={"username": "CORP\\ivan"}).json()["tickets"]
    assert lst[0]["number"] == t["number"]
    assert c.get("/api/agent/config", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_staff_pages_render(app):
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    t = s.tickets.create(requester_id=ivan["id"], subject="тест", device_snapshot={"hostname": "PC1", "ip": "1.2.3.4"})
    c = TestClient(app)
    login(c, "admin@firma.bg")
    for path in ["/tickets?status=active", f"/tickets/{t['id']}", "/dashboard", "/dashboard?days=7",
                 "/admin/users", "/admin/outbox", "/admin/devices", "/tickets/new", "/tickets?status=breached"]:
        assert c.get(path).status_code == 200, path
    tok = csrf_of(c)
    c.post(f"/tickets/{t['id']}/take", data={"csrf": tok})
    t2 = s.tickets.get(t["id"])
    assert t2["status"] == "in_progress" and t2["first_response_at"]
