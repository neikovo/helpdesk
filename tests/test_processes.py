"""Employee dossier, stage 3 (task 49): processes, the manager's online form, checklist and automatic ticks."""
import re
from datetime import date, timedelta

from fastapi.testclient import TestClient

from test_adsync import GROUPS, user
from test_helpdesk import app, csrf_of, login  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


def tok(c):
    return csrf_of(c, "/dossiers")


def mk_employee(c, **kw):
    data = {"name": "Иван Петров", "email": "ivan@firma.bg", "position": "Счетоводител", "department": "Финанси",
            "csrf": tok(c), **kw}
    r = c.post("/dossiers/save", data=data, follow_redirects=False)
    return int(r.headers["location"].rsplit("/", 1)[1])


def mk_asset(c, kind, serial):
    r = c.post("/assets/save", data={"kind": kind, "serial": serial, "csrf": tok(c)}, follow_redirects=False)
    return int(r.headers["location"].rsplit("/", 1)[1])


def form_link(s, to):
    body = s.db.one("SELECT body FROM outbox WHERE to_addr=? ORDER BY id DESC", (to,))["body"]
    return re.search(r"/form/(\S+)", body).group(1)


def items(s, pid):
    return {i["text"]: i for i in s.processes.items(pid)}


def test_onboarding_with_the_managers_online_form(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "admin@firma.bg")
    c.post("/dossiers/catalog/samples", data={"csrf": tok(c)})
    c.post("/dossiers/folders/save", data={"name": "Finance", "csrf": tok(c)})
    boss = mk_employee(c, name="Мария Георгиева", email="maria@firma.bg", position="Директор")
    e = mk_employee(c, manager_id=str(boss), start_date=(date.today() + timedelta(days=10)).isoformat())
    r = c.post(f"/dossiers/{e}/process", data={"kind": "onboard", "send": "1", "csrf": tok(c)}, follow_redirects=False)
    pid = int(r.headers["location"].rsplit("/", 1)[1])
    p = s.processes.get(pid)
    assert p["status"] == "request" and p["due_date"] == s.dossier.employee(e)["start_date"]
    t = s.tickets.get(p["ticket_id"])
    assert "Иван Петров" in t["subject"] and t["category"] == "Достъп / пароли"
    # the ticket cannot be resolved before the form and the checklist are done
    s.tickets.change_status(t["id"], s.auth.find_by_email("admin@firma.bg"), "resolved")
    assert s.tickets.get(t["id"])["status"] != "resolved"

    # the manager opens the link without signing in
    link = form_link(s, "maria@firma.bg")
    m = TestClient(app)
    page = m.get(f"/form/{link}")
    assert page.status_code == 200 and "Microsoft Office" in page.text and "Finance" in page.text
    vpn = s.db.one("SELECT id FROM catalog_items WHERE ad_group='VPN_Users'")["id"]
    office = s.db.one("SELECT id FROM catalog_items WHERE name='Microsoft Office'")["id"]
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    r = m.post(f"/form/{link}", data={"csrf": csrf, "eq_laptop": "1", "eq_monitor": "2", "folder:Finance": "rw",
                                       "access": str(vpn), "software": str(office), "software_other": "Paint.NET",
                                       "notes": "от понеделник"})
    assert r.status_code == 200 and "Благодарим" in r.text
    assert m.get(f"/form/{link}").status_code == 404  # used once
    p = s.processes.get(pid)
    assert p["status"] == "open" and "ръководител, по линк" in p["submitted_by"]
    it = items(s, pid)
    assert "Зачисли: Лаптоп × 1" in it and "Зачисли: Монитор × 2" in it
    assert "Достъп до папка Finance: четене и писане" in it and "Достъп: VPN (отдалечен достъп) (VPN_Users)" in it
    assert "Софтуер: Microsoft Office" in it and "Софтуер: Paint.NET" in it
    assert "Имейл кутия и лиценз Microsoft 365" in it  # from the template
    comment = s.db.one("SELECT body FROM comments WHERE ticket_id=? ORDER BY id DESC", (t["id"],))["body"]
    assert "Microsoft Office" in comment and "от понеделник" in comment

    # automatic ticks: equipment given with a protocol, signed scan, AD account / group / folder
    lt, m1, m2 = mk_asset(c, "laptop", "L1"), mk_asset(c, "monitor", "M1"), mk_asset(c, "monitor", "M2")
    c.post(f"/dossiers/{e}/issue", data={"asset": [str(lt), str(m1)], "csrf": tok(c)})
    s.processes.refresh(pid)
    it = items(s, pid)
    assert it["Зачисли: Лаптоп × 1"]["state"] == "done" and it["Зачисли: Монитор × 2"]["state"] == "open"
    c.post(f"/dossiers/{e}/issue", data={"asset": str(m2), "csrf": tok(c)})
    s.adsync.fetcher = lambda: {"users": [user("ivan", ["VPN_Users", "DL_Share_Finance_RW"])], "groups": GROUPS}
    s.cfg.raw["ldap"].update({"server": "ldap://dc", "base_dn": "DC=firma,DC=local"})
    s.adsync.run()  # ticks after the sync
    it = items(s, pid)
    for text in ("Зачисли: Монитор × 2", "AD акаунт - създаден в правилния OU и активен",
                 "Достъп: VPN (отдалечен достъп) (VPN_Users)", "Достъп до папка Finance: четене и писане"):
        assert it[text]["state"] == "done" and it[text]["done_by"] == "автоматично", text
    signed = it["Подписани приемо-предавателни протоколи (сканирани)"]
    assert signed["state"] == "open"
    for ho in s.db.all("SELECT id FROM handovers"):
        c.post(f"/handovers/{ho['id']}/signed", data={"csrf": tok(c)}, files={"file": ("p.png", PNG, "image/png")})
    s.processes.refresh(pid)
    assert items(s, pid)["Подписани приемо-предавателни протоколи (сканирани)"]["state"] == "done"

    # by hand: "not applicable" needs a reason
    office_item = it["Софтуер: Microsoft Office"]
    r = c.post(f"/processes/{pid}/items/{office_item['id']}", data={"state": "na", "csrf": tok(c)})
    assert "защо" in r.text
    c.post(f"/processes/{pid}/items/{office_item['id']}", data={"state": "na", "note": "има лиценз", "csrf": tok(c)})
    assert items(s, pid)["Софтуер: Microsoft Office"]["state"] == "na"
    tech = s.auth.find_by_email("tech@firma.bg")
    r = c.post(f"/tickets/{t['id']}/update", data={"status": "resolved", "csrf": csrf_of(c, f"/tickets/{t['id']}")})
    assert "не е завършена" in r.text and s.tickets.get(t["id"])["status"] != "resolved"
    for i in s.processes.items(pid):
        if i["state"] == "open":
            s.processes.set_item(pid, i["id"], "done", tech)
    assert s.tickets.change_status(t["id"], tech, "resolved")
    s.processes.refresh(pid)
    assert s.processes.get(pid)["status"] == "done"
    assert "process_form" in {h["action"] for h in s.dossier.history(e)}


def test_offboarding_filled_in_by_it_and_reminder(app):  # noqa: F811
    s = app.state.services
    s.cfg.raw["dossier_notify"]["it_emails"] = ["it@firma.bg"]
    c = TestClient(app)
    login(c, "admin@firma.bg")
    e = mk_employee(c)  # no manager: IT fills in the form
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    r = c.post(f"/dossiers/{e}/process", data={"kind": "offboard", "due_date": yesterday, "send": "1", "csrf": tok(c)},
               follow_redirects=False)
    assert r.headers["location"].endswith("/form")
    pid = int(r.headers["location"].split("/")[2])
    c.post(f"/processes/{pid}/form", data={"forward_to": "Мария", "files_to": "Мария", "csrf": tok(c)})
    p = s.processes.get(pid)
    assert p["status"] == "open" and "ИТ, вместо ръководителя" in p["submitted_by"]
    it = items(s, pid)
    assert "Пренасочи пощата към Мария" in it and "AD акаунтът е забранен в последния работен ден" in it
    assert it["Цялата техника е върната с протокол"]["state"] == "done"  # never had any
    # last day passed, account still active in AD -> IT is told once
    s.adsync.fetcher = lambda: {"users": [user("ivan")], "groups": GROUPS}
    s.cfg.raw["ldap"].update({"server": "ldap://dc", "base_dn": "DC=firma,DC=local"})
    s.adsync.run()
    s.processes.remind()
    s.processes.remind()
    mails = s.db.all("SELECT subject FROM outbox WHERE to_addr='it@firma.bg' AND subject LIKE '%AD акаунтът%'")
    assert len(mails) == 1
    # disabled in AD -> ticked; status "left" -> ticked
    s.adsync.fetcher = lambda: {"users": [user("ivan", disabled=True)], "groups": GROUPS}
    s.adsync.run()
    emp = s.dossier.employee(e)
    c.post("/dossiers/save", data={"id": e, "emp_no": emp["emp_no"], "name": emp["name"], "status": "left",
                                   "user_id": str(emp["user_id"]), "csrf": tok(c)})
    s.processes.refresh(pid)
    it = items(s, pid)
    assert it["AD акаунтът е забранен в последния работен ден"]["state"] == "done"
    assert it["Статус „Напуснал“ и дата на напускане в досието"]["state"] == "done"


def test_change_updates_the_dossier_and_removal_items(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "admin@firma.bg")
    boss = mk_employee(c, name="Нов шеф", email="")
    e = mk_employee(c)
    c.post(f"/dossiers/{e}/folders", data={"share": "Finance", "access": "rw", "csrf": tok(c)})
    r = c.post(f"/dossiers/{e}/process", data={"kind": "change", "csrf": tok(c)}, follow_redirects=False)
    pid = int(r.headers["location"].split("/")[2])
    form_page = c.get(f"/processes/{pid}/form").text
    assert "remove_folder" in form_page and "Finance" in form_page
    c.post(f"/processes/{pid}/form", data={"new_position": "Главен счетоводител", "new_department": "Финанси",
                                           "new_manager_id": str(boss), "remove_folder": "Finance", "csrf": tok(c)})
    emp = s.dossier.employee(e)
    assert emp["position"] == "Главен счетоводител" and emp["manager_id"] == boss
    assert any("Главен счетоводител" in h["details"] for h in s.dossier.history(e))
    it = items(s, pid)
    assert it["Махни достъпа до папка Finance"]["state"] == "open"
    mid = s.db.one("SELECT id FROM employee_shares")["id"]
    c.post(f"/dossiers/{e}/folders/{mid}/delete", data={"csrf": tok(c)})
    s.processes.refresh(pid)
    assert items(s, pid)["Махни достъпа до папка Finance"]["state"] == "done"


def test_reminder_sends_a_new_link_and_cancel(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "admin@firma.bg")
    boss = mk_employee(c, name="Мария", email="maria@firma.bg")
    e = mk_employee(c, manager_id=str(boss))
    r = c.post(f"/dossiers/{e}/process", data={"kind": "onboard", "send": "1", "csrf": tok(c)}, follow_redirects=False)
    pid = int(r.headers["location"].rsplit("/", 1)[1])
    old = form_link(s, "maria@firma.bg")
    s.db.run("UPDATE processes SET created_at=? WHERE id=?", ("2026-01-01T00:00:00+00:00", pid))
    assert s.processes.remind() == 1 and s.processes.remind() == 0
    new = form_link(s, "maria@firma.bg")
    assert new != old and TestClient(app).get(f"/form/{old}").status_code == 404
    assert TestClient(app).get(f"/form/{new}").status_code == 200
    c.post(f"/processes/{pid}/cancel", data={"reason": "не постъпи", "csrf": tok(c)})
    p = s.processes.get(pid)
    assert p["status"] == "cancelled" and s.tickets.get(p["ticket_id"])["status"] == "closed"
    assert TestClient(app).get(f"/form/{new}").status_code == 404


def test_catalog_and_templates_admin_only_and_english(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "admin@firma.bg")
    c.post("/dossiers/catalog/templates", data={"onboard": "Ред едно\n\nРед две", "change": "", "offboard": "X",
                                                "csrf": tok(c)})
    assert s.processes.template("onboard") == ["Ред едно", "Ред две"] and s.processes.template("change") == []
    tech = s.auth.find_by_email("tech@firma.bg")
    s.db.run("UPDATE users SET dossier_access=1 WHERE id=?", (tech["id"],))
    ct = TestClient(app)
    login(ct, "tech@firma.bg")
    assert ct.get("/dossiers/catalog").status_code == 403 and ct.get("/processes").status_code == 200
    # English pages
    s.db.run("UPDATE users SET name='Staff'")
    s.cfg.raw["records"]["required_docs"] = ["IT rules"]  # the list is data (set by the administrator)
    c.get("/lang/en?next=/")
    c.post("/dossiers/catalog/save", data={"kind": "software", "name": "Office", "csrf": tok(c)})
    e = mk_employee(c, name="Ivan", position="Accountant", department="Finance")
    r = c.post(f"/dossiers/{e}/process", data={"kind": "onboard", "csrf": tok(c)}, follow_redirects=False)
    pid = int(r.headers["location"].split("/")[2])
    pages = ["/processes", f"/processes/{pid}", f"/processes/{pid}/form", "/dossiers/catalog", f"/dossiers/{e}"]
    for path in pages:
        html = c.get(path).text
        html = re.sub(r"(?is)<(script|style|textarea)[^>]*>.*?</\1>", "", html)
        text = re.sub(r"(?s)<[^>]+>", " ", html).replace("Български", "")
        assert not re.search("[А-Яа-я]", text), (path, re.findall(r"\S*[А-Яа-я]\S*", text)[:10])
