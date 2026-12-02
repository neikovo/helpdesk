"""Tasks 10 (HTTPS), 16 (Excel), 17 (ticket column filters), 18 (dashboard filters), 25 (audit log),
26 (categories) and 35 (user column filters)."""
import io
from datetime import timedelta

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from helpdesk.db import iso, now
from test_helpdesk import app, csrf_of, login  # noqa: F401


def admin(app):  # noqa: F811
    c = TestClient(app)
    login(c, "admin@firma.bg")
    return c


# ---- 26 ------------------------------------------------------------------------------------

def test_categories_rename_add_reorder_delete(app):  # noqa: F811
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    t = s.tickets.create(requester_id=ivan["id"], subject="x", category="Принтер")
    c = admin(app)
    tok = csrf_of(c, "/admin/categories")
    cats = s.cfg.categories
    olds = cats + [""]
    bgs = ["Принтери и скенери" if x == "Принтер" else x for x in cats] + ["Видеонаблюдение"]
    ens = ["Printers" if x == "Принтер" else x for x in cats] + ["CCTV"]
    bgs.insert(0, bgs.pop(bgs.index("Друго")))  # move "Друго" to the top
    olds.insert(0, olds.pop(olds.index("Друго")))
    ens.insert(0, ens.pop(cats.index("Друго")))
    c.post("/admin/categories", data={"csrf": tok, "old": olds, "bg": bgs, "en": ens})
    assert s.cfg.categories[0] == "Друго" and "Видеонаблюдение" in s.cfg.categories
    assert s.tickets.get(t["id"])["category"] == "Принтери и скенери"  # renamed on existing tickets too
    # survives a restart
    from helpdesk.app import Services
    assert "Видеонаблюдение" in Services(s.cfg).cfg.categories
    # delete with tickets needs a target
    r = c.post("/admin/categories/delete", data={"csrf": tok, "name": "Принтери и скенери"})
    assert "Изберете" in r.text and "Принтери и скенери" in s.cfg.categories
    c.post("/admin/categories/delete", data={"csrf": tok, "name": "Принтери и скенери", "move_to": "Хардуер"})
    assert "Принтери и скенери" not in s.cfg.categories
    assert s.tickets.get(t["id"])["category"] == "Хардуер"
    assert any(r["action"] == "categories" for r in s.audit.search())


# ---- 25 ------------------------------------------------------------------------------------

def test_audit_log_records_admin_actions(app):  # noqa: F811
    s = app.state.services
    bad = TestClient(app)
    tok = csrf_of(bad, "/login")
    bad.post("/login", data={"login": "admin@firma.bg", "password": "nope", "csrf": tok})
    c = admin(app)
    tech = s.auth.find_by_email("tech@firma.bg")
    tok = csrf_of(c, "/admin/users")
    c.post(f"/admin/users/{tech['id']}", data={"role": "agent", "active": "1", "level": "2", "password": "new-pw",
                                               "csrf": tok})
    c.post("/admin/settings/notify", data={"new_ticket_staff": "high", "csrf": tok})
    rows = s.audit.search()
    actions = [r["action"] for r in rows]
    for a in ("login_failed", "login", "user_update", "user_password", "settings"):
        assert a in actions, a
    upd = next(r for r in rows if r["action"] == "user_update")
    assert "level: 1 → 2" in upd["details"]
    assert all("new-pw" not in (r["details"] + r["target"]) for r in rows)  # never the password itself
    page = c.get("/admin/audit?action=user_update").text
    assert "level: 1 → 2" in page and "неуспешен вход" not in page.split("<tbody>")[1]
    # technicians cannot see it
    t = TestClient(app)
    login(t, "tech@firma.bg", "new-pw")
    assert t.get("/admin/audit").status_code == 403


# ---- 17 ------------------------------------------------------------------------------------

def test_ticket_column_filters(app):  # noqa: F811
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    s.db.run("UPDATE users SET department='Счетоводство' WHERE id=?", (ivan["id"],))
    a = s.tickets.create(requester_id=ivan["id"], subject="Принтерът не печата", priority="P2")
    b = s.tickets.create(requester_id=s.auth.find_by_email("tech@firma.bg")["id"], subject="VPN", priority="P4")
    s.db.run("UPDATE tickets SET created_at=?, resolve_breached=1 WHERE id=?", (iso(now() - timedelta(days=10)), b["id"]))
    c = admin(app)

    def nums(qs):
        html = c.get("/tickets?" + qs).text
        return {t for t in (a["number"], b["number"]) if t in html}

    assert nums("c_subject=принтер") == {a["number"]}
    assert nums("c_requester=Счетоводство") == {a["number"]}
    assert nums(f"c_number={b['id']}") == {b["number"]}
    assert nums("priority=P4") == {b["number"]}
    assert nums("c_sla=breached") == {b["number"]}
    assert nums("c_sla=ok") == {a["number"]}
    d = (now() - timedelta(days=3)).date().isoformat()
    assert nums(f"c_from={d}") == {a["number"]}
    assert nums(f"c_to={d}") == {b["number"]}
    # filters survive sorting links
    html = c.get("/tickets?c_subject=VPN&sort=created&dir=desc").text
    assert "c_subject=VPN" in html


# ---- 35 ------------------------------------------------------------------------------------

def test_user_column_filters(app):  # noqa: F811
    s = app.state.services
    s.db.run("UPDATE users SET department='ЧР' WHERE email='ivan@firma.bg'")
    jr = s.auth.create_user(name="Младши Техник", email="jr@firma.bg", role="agent")
    s.db.run("UPDATE users SET level=2, active=0 WHERE id=?", (jr,))
    c = admin(app)

    def names(qs):
        body = c.get("/admin/users?" + qs).text.split("<tbody>")[1]
        return {n for n in ("Иван", "Техник", "Админ", "Младши Техник") if f"<b>{n}</b>" in body}

    assert names("c_dept=ЧР") == {"Иван"}
    assert names("c_role=agent") == {"Техник", "Младши Техник"}
    assert names("c_role=level2") == {"Младши Техник"}
    assert names("c_active=0") == {"Младши Техник"}
    assert names("c_account=tech@") == {"Техник"}
    assert names("c_name=иван") == {"Иван"}


# ---- 18 ------------------------------------------------------------------------------------

def test_dashboard_filters_activity_and_requester(app):  # noqa: F811
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    tech = s.auth.find_by_email("tech@firma.bg")
    adm = s.auth.find_by_email("admin@firma.bg")
    t1 = s.tickets.create(requester_id=ivan["id"], subject="едно")
    s.tickets.create(requester_id=adm["id"], subject="две")
    s.tickets.assign(t1["id"], tech, tech["id"])
    s.tickets.add_comment(t1["id"], tech, "работя")
    s.tickets.change_status(t1["id"], tech, "resolved")
    d = s.reports.dashboard(assignee_id=tech["id"])
    assert d["created_n"] == 1 and d["activity"]["resolved"] == 1 and d["activity"]["replies"] == 1
    assert d["activity"]["tickets"][0]["id"] == t1["id"]
    d = s.reports.dashboard(requester_id=adm["id"])
    assert d["created_n"] == 1 and [t["subject"] for t in d["requester_tickets"]] == ["две"]
    old = (now() - timedelta(days=60)).date()
    d = s.reports.dashboard(date_from=old, date_to=old + timedelta(days=1))
    assert d["created_n"] == 0
    c = admin(app)
    page = c.get(f"/dashboard?tech={tech['id']}").text
    assert "Дейност на Техник" in page
    page = c.get(f"/dashboard?requester={ivan['id']}&date_from={old}").text
    assert "Заявки на Иван за периода: 1" in page


# ---- 16 ------------------------------------------------------------------------------------

def test_excel_exports(app):  # noqa: F811
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    s.tickets.create(requester_id=ivan["id"], subject="Мониторът мига", category="Хардуер")
    c = admin(app)
    r = c.get("/tickets?status=&export=xlsx")
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats")
    ws = load_workbook(io.BytesIO(r.content)).active
    assert ws["B1"].value == "Тема" and ws["B2"].value == "Мониторът мига" and ws["E2"].value == "Хардуер"
    r = c.get("/dashboard?export=xlsx")
    wb = load_workbook(io.BytesIO(r.content))
    assert "Обобщение" in wb.sheetnames and "По категория" in wb.sheetnames
    # requesters cannot export everyone's tickets
    u = TestClient(app)
    login(u, "ivan@firma.bg")
    assert u.get("/dashboard?export=xlsx").status_code == 403


# ---- 10 ------------------------------------------------------------------------------------

def test_make_cert_and_https_config(tmp_path):
    from helpdesk.cli import main, uvicorn_config
    from helpdesk.config import load_config
    cfgfile = tmp_path / "config.toml"
    cfgfile.write_text('[server]\nport = 8443\nssl_certfile = "data/tls/helpdesk.crt"\n'
                       'ssl_keyfile = "data/tls/helpdesk.key"\n', encoding="utf-8")
    main(["-c", str(cfgfile), "make-cert", "--host", "helpdesk.firma.local", "--ip", "10.0.0.5"])
    crt = tmp_path / "data" / "tls" / "helpdesk.crt"
    assert crt.exists() and (tmp_path / "data" / "tls" / "helpdesk.key").exists()
    from cryptography import x509
    cert = x509.load_pem_x509_certificate(crt.read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "helpdesk.firma.local" in san.get_values_for_type(x509.DNSName)
    conf = uvicorn_config(load_config(cfgfile))
    assert conf.ssl_certfile == str(crt) and conf.port == 8443
