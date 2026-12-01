import re
import string

from fastapi.testclient import TestClient

from catalog_keys import keys
from helpdesk.i18n_en import EN
from test_helpdesk import app, csrf_of, login  # noqa: F401  (fixture + helpers)

CYR = re.compile("[А-Яа-я]")


def fields(s: str) -> set[str]:
    return {f for _, f, _, _ in string.Formatter().parse(s) if f}


def test_catalog_complete_and_placeholders_match():
    used = keys()
    missing = sorted(k for k in used if k not in EN)
    assert not missing, f"missing English texts: {missing}"
    for bg, en in EN.items():
        assert fields(bg) == fields(en), (bg, en)
        assert not CYR.search(en), en


def test_agent_catalog_complete():
    from pathlib import Path
    from helpdesk_agent.i18n import EN as AGENT_EN
    src = (Path(__file__).resolve().parent.parent / "helpdesk_agent" / "agent.py").read_text(encoding="utf-8")
    used = {m.replace("\\n", "\n") for m in re.findall(r"""\b_\(\s*["']([^"']*)["']""", src) if CYR.search(m)}
    assert not sorted(k for k in used if k not in AGENT_EN)


def visible_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|pre|textarea)[^>]*>.*?</\1>", "", html)
    html = re.sub(r"(?s)<[^>]+>", " ", html)
    return html


def test_english_pages_have_no_bulgarian_ui(app):  # noqa: F811
    s = app.state.services
    # data stays as entered, so use Latin data for this check
    ivan = s.auth.find_by_email("ivan@firma.bg")
    s.db.run("UPDATE users SET name='Ivan', department='Sales' WHERE id=?", (ivan["id"],))
    for u in ("admin@firma.bg", "tech@firma.bg"):
        s.db.run("UPDATE users SET name='Staff' WHERE email=?", (u,))
    t = s.tickets.create(requester_id=ivan["id"], subject="Printer", description="x", category="Принтер",
                         device_snapshot={"hostname": "PC1", "ip": "1.2.3.4", "ram_gb": 8, "ram_used_pct": 40,
                                          "uptime_h": 3})
    tech = s.auth.find_by_email("tech@firma.bg")
    s.tickets.add_comment(t["id"], tech, "hello")
    s.tickets.change_status(t["id"], tech, "waiting")
    c = TestClient(app)
    login(c, "admin@firma.bg")
    c.get("/lang/en?next=/")
    for path in ["/tickets?status=active", "/tickets?status=", f"/tickets/{t['id']}", "/dashboard", "/admin/users",
                 "/admin/outbox", "/admin/devices", "/tickets/new"]:
        r = c.get(path)
        assert r.status_code == 200, path
        text = visible_text(r.text)
        if path == "/admin/outbox":  # mail bodies/subjects there are data in the recipient's language
            text = text.split("Test incoming mail")[1]
        bad = CYR.findall(text.replace("Български", ""))  # language names are shown in their own language
        assert not bad, (path, re.findall(r"[^\s<>]*[А-Яа-я][^\s<>]*", text)[:10])
    # the choice is remembered on the account
    assert s.auth.find_by_email("admin@firma.bg")["lang"] == "en"


def test_language_switch_before_login_and_mail_language(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    c.get("/lang/en?next=/login")
    assert "Sign in with a password" in c.get("/login").text
    login(c, "ivan@firma.bg")
    assert s.auth.find_by_email("ivan@firma.bg")["lang"] == "en"  # carried over at sign-in
    tok = csrf_of(c)
    c.post("/tickets/new", data={"subject": "Mouse broken", "category": "Хардуер", "priority": "P3", "csrf": tok})
    mail = s.db.one("SELECT * FROM outbox WHERE to_addr='ivan@firma.bg' ORDER BY id DESC")
    assert "Ticket received" in mail["subject"] and "Hardware" in mail["body"]
    # a Bulgarian user still gets Bulgarian mail
    s.tickets.create(requester_id=s.auth.find_by_email("tech@firma.bg")["id"], subject="x")
    mail = s.db.one("SELECT * FROM outbox WHERE to_addr='tech@firma.bg' ORDER BY id DESC")
    assert "Заявката е приета" in mail["subject"]


def test_agent_api_language(app):  # noqa: F811
    c = TestClient(app)
    token = c.post("/api/agent/enroll", json={"enrollment_key": "k", "hostname": "PC1"}).json()["device_token"]
    h = {"Authorization": f"Bearer {token}"}
    cfg = c.get("/api/agent/config", headers=h, params={"lang": "en"}).json()
    assert "Hardware" in cfg["category_labels"] and cfg["categories"][0] == "Хардуер"
    assert any(p["name"] == "Normal" for p in cfg["priorities"])
    ut = "u" * 32
    c.post("/api/agent/tickets", headers=h, data={"subject": "x", "username": "CORP\\bob", "lang": "en",
                                                   "category": "Хардуер", "user_token": ut})
    lst = c.get("/api/agent/tickets", headers={**h, "X-User-Token": ut},
                params={"username": "bob", "lang": "en"}).json()["tickets"]
    assert lst[0]["status_label"] == "New"
    assert app.state.services.auth.find_by_username("bob")["lang"] == "en"
