"""Employee dossier, stage 4a (task 50): licences, systems outside AD, access, documents, trainings, KEP."""
import io
import re
from datetime import date, timedelta

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from test_helpdesk import app, csrf_of, login  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


def tok(c):
    return csrf_of(c, "/dossiers")


def mk_employee(c, **kw):
    r = c.post("/dossiers/save", data={"name": "Иван Петров", "email": "ivan@firma.bg", "csrf": tok(c), **kw},
               follow_redirects=False)
    return int(r.headers["location"].rsplit("/", 1)[1])


def d(days):
    return (date.today() + timedelta(days=days)).isoformat()


def test_licences_systems_and_records(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "admin@firma.bg")
    c.post("/dossiers/licenses/save", data={"product": "Microsoft 365 Business Standard", "seats": "1",
                                            "renew_date": d(20), "price": "12,50", "csrf": tok(c)})
    c.post("/dossiers/ext-systems/save", data={"name": "ERP", "owner": "Финанси", "csrf": tok(c)})
    lic = s.db.one("SELECT * FROM licenses")
    erp = s.db.one("SELECT * FROM ext_systems")
    assert lic["price"] == 12.5 and lic["seats"] == 1
    e1, e2 = mk_employee(c), mk_employee(c, name="Мария", email="maria@firma.bg")
    c.post(f"/dossiers/{e1}/records", data={"kind": "license", "ref_id": lic["id"], "csrf": tok(c)})
    r = c.post(f"/dossiers/{e1}/records", data={"kind": "license", "ref_id": lic["id"], "csrf": tok(c)})
    assert "вече има този лиценз" in r.text
    c.post(f"/dossiers/{e2}/records", data={"kind": "license", "ref_id": lic["id"], "csrf": tok(c)})
    assert s.records.licenses()[0]["used"] == 2  # over the bought seats
    c.post(f"/dossiers/{e1}/records", data={"kind": "system", "ref_id": erp["id"], "identifier": "ipetrov",
                                            "role": "счетоводител", "csrf": tok(c)})
    c.post(f"/dossiers/{e1}/records", data={"kind": "access", "name": "Код за аларма", "csrf": tok(c)})
    c.post(f"/dossiers/{e1}/records", data={"kind": "training", "name": "Киберсигурност", "issued": "2026-03-15",
                                            "csrf": tok(c)})
    r = c.post(f"/dossiers/{e1}/records", data={"kind": "kep", "name": "B-Trust", "csrf": tok(c)})
    assert "КЕП" in r.text  # expiry required
    c.post(f"/dossiers/{e1}/records", data={"kind": "kep", "name": "B-Trust", "expires": d(5), "csrf": tok(c)},
           files={"file": ("kep.png", PNG, "image/png")})
    c.post(f"/dossiers/{e1}/records", data={"kind": "document", "name": "Правила за ползване на ИТ",
                                            "issued": d(-1), "csrf": tok(c)})
    recs = {r["kind"]: r for r in s.records.records(e1)}
    assert recs["training"]["expires"] == "2027-03-15"  # +12 months by default
    assert recs["kep"]["file_name"] == "kep.png"
    assert c.get(f"/dossiers/{e1}/records/{recs['kep']['id']}/file").headers["content-type"] == "image/png"
    assert c.get(f"/dossiers/{e2}/records/{recs['kep']['id']}/file").status_code == 404  # not that dossier's
    page = c.get(f"/dossiers/{e1}").text
    assert "ERP" in page and "ipetrov" in page and "Липсват подписани документи" in page
    assert "Декларация за поверителност" in page and s.records.missing_docs(e1) == [
        "Декларация за поверителност", "Политика за киберсигурност"]
    # what expires
    x = s.records.expiring(30)
    assert [r["kind"] for r in x["records"]] == ["kep"] and x["licenses"][0]["product"].startswith("Microsoft")
    assert x["over"][0]["used"] == 2
    assert "B-Trust" in c.get("/dossiers/expiring?days=30").text
    # ending a record frees the seat; history records everything
    c.post(f"/dossiers/{e2}/records/{s.records.records(e2)[0]['id']}/end", data={"csrf": tok(c)})
    assert s.records.licenses()[0]["used"] == 1
    actions = [h["action"] for h in s.dossier.history(e1)]
    assert actions.count("record_add") >= 6
    wb = load_workbook(io.BytesIO(c.get("/dossiers?export=xlsx").content))
    assert {"Записи", "Лицензи", "Системи извън AD"} <= set(wb.sheetnames)


def test_reminders_with_chosen_recipients_once(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "admin@firma.bg")
    boss = mk_employee(c, name="Шеф", email="boss@firma.bg")
    e = mk_employee(c, manager_id=str(boss))
    c.post("/dossiers/settings/notify", data={"it_emails": "it@firma.bg", "kep_expiring:employee": "1",
                                              "training_due:manager": "1", "license_renewal:it": "1",
                                              "license_over:it": "1", "license_over:employee": "1",
                                              "csrf": csrf_of(c, "/dossiers/settings")})
    rules = s.records.rules()
    assert rules["license_over"]["employee"] is False  # company-level: IT only
    c.post("/dossiers/licenses/save", data={"product": "Adobe", "seats": "0", "renew_date": d(6), "csrf": tok(c)})
    lic = s.db.one("SELECT id FROM licenses")["id"]
    c.post(f"/dossiers/{e}/records", data={"kind": "license", "ref_id": lic, "csrf": tok(c)})
    c.post(f"/dossiers/{e}/records", data={"kind": "kep", "name": "B-Trust", "expires": d(6), "csrf": tok(c)})
    c.post(f"/dossiers/{e}/records", data={"kind": "training", "name": "Фишинг", "issued": d(-360), "expires": d(3),
                                           "csrf": tok(c)})
    assert s.records.check_alerts() == 4
    assert s.records.check_alerts() == 0  # not twice

    def subjects(to):
        return [r["subject"] for r in s.db.all("SELECT subject FROM outbox WHERE to_addr=?", (to,))]
    assert any("КЕП изтича" in x for x in subjects("ivan@firma.bg"))
    assert any("Наближава срок за обучение" in x for x in subjects("boss@firma.bg"))
    it = subjects("it@firma.bg")
    assert any("Подновяване на лиценз" in x for x in it) and any("повече места" in x for x in it)
    assert not any("КЕП" in x for x in it)  # IT not ticked for KEP
    # settings for documents / trainings
    c.post("/dossiers/settings/records", data={"required_docs": "Правила\nNDA", "training_months": "6",
                                               "warn_days": "14,3", "license_warn_days": "x",
                                               "csrf": csrf_of(c, "/dossiers/settings")})
    conf = s.cfg["records"]
    assert conf["required_docs"] == ["Правила", "NDA"] and conf["training_months"] == 6
    assert conf["warn_days"] == [14, 3] and conf["license_warn_days"] == [30, 7]


def test_offboarding_gets_an_item_per_licence_account_and_access(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "admin@firma.bg")
    e = mk_employee(c)
    c.post("/dossiers/licenses/save", data={"product": "M365", "csrf": tok(c)})
    c.post("/dossiers/ext-systems/save", data={"name": "Банкиране", "csrf": tok(c)})
    c.post(f"/dossiers/{e}/records", data={"kind": "license", "ref_id": "1", "csrf": tok(c)})
    c.post(f"/dossiers/{e}/records", data={"kind": "system", "ref_id": "1", "identifier": "ivan.b", "csrf": tok(c)})
    c.post(f"/dossiers/{e}/records", data={"kind": "access", "name": "Сървърно помещение", "csrf": tok(c)})
    r = c.post(f"/dossiers/{e}/process", data={"kind": "offboard", "csrf": tok(c)}, follow_redirects=False)
    pid = int(r.headers["location"].split("/")[2])
    c.post(f"/processes/{pid}/form", data={"csrf": tok(c)})
    items = {i["text"]: i for i in s.processes.items(pid)}
    assert "Освободи лиценз: M365" in items and "Спри акаунта в Банкиране (ivan.b)" in items
    assert "Отнеми физически достъп: Сървърно помещение" in items
    for rec in s.records.records(e):
        c.post(f"/dossiers/{e}/records/{rec['id']}/end", data={"csrf": tok(c)})
    items = {i["text"]: i for i in s.processes.items(pid)}
    assert all(items[t]["state"] == "done" for t in ("Освободи лиценз: M365", "Спри акаунта в Банкиране (ivan.b)",
                                                     "Отнеми физически достъп: Сървърно помещение"))
    # keys and cards are equipment with protocols
    r = c.post("/assets/save", data={"kind": "key", "notes": "офис 204", "csrf": tok(c)}, follow_redirects=False)
    assert s.dossier.asset(int(r.headers["location"].rsplit("/", 1)[1]))["inv_no"] == "IT-KEY-0001"


def test_pages_in_english(app):  # noqa: F811
    s = app.state.services
    s.db.run("UPDATE users SET name='Staff'")
    s.cfg.raw["records"]["required_docs"] = ["IT rules"]
    c = TestClient(app)
    login(c, "admin@firma.bg")
    c.get("/lang/en?next=/")
    c.post("/dossiers/licenses/save", data={"product": "M365", "seats": "0", "renew_date": d(3), "csrf": tok(c)})
    e = mk_employee(c, name="Ivan", email="")
    c.post(f"/dossiers/{e}/records", data={"kind": "license", "ref_id": "1", "csrf": tok(c)})
    c.post(f"/dossiers/{e}/records", data={"kind": "kep", "name": "B-Trust", "expires": d(3), "csrf": tok(c)})
    for path in ["/dossiers/registers", "/dossiers/expiring", f"/dossiers/{e}", "/dossiers/settings"]:
        html = c.get(path).text
        html = re.sub(r"(?is)<(script|style|textarea)[^>]*>.*?</\1>", "", html)
        text = re.sub(r"(?s)<[^>]+>", " ", html).replace("Български", "")
        assert not re.search("[А-Яа-я]", text), (path, re.findall(r"\S*[А-Яа-я]\S*", text)[:10])
