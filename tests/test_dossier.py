"""Employee dossier, stage 1 (task 47): access, employees, equipment, handover protocols, history, export."""
import io
import re

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from test_helpdesk import app, csrf_of, login  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


def tok(c):
    return csrf_of(c, "/dossiers")


def new_employee(c, **kw):
    data = {"name": "Иван Петров Иванов", "position": "Счетоводител", "department": "Финанси",
            "email": "ivan@firma.bg", "start_date": "2027-01-05", "csrf": tok(c), **kw}
    r = c.post("/dossiers/save", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text
    return int(r.headers["location"].rsplit("/", 1)[1])


def new_asset(c, **kw):
    data = {"kind": "laptop", "model": "Dell Latitude 5450", "serial": "7XK2M93", "hostname": "FIN-LT-0001",
            "price": "2 400,50", "csrf": tok(c), **kw}
    r = c.post("/assets/save", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_only_admins_and_allowed_it_staff_see_dossiers(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "ivan@firma.bg")
    assert c.get("/dossiers").status_code == 403
    assert c.get("/assets").status_code == 403
    ct = TestClient(app)
    login(ct, "tech@firma.bg")
    assert ct.get("/dossiers").status_code == 403
    assert "/dossiers" not in ct.get("/tickets").text
    # the administrator gives the right on the Users page
    ca = TestClient(app)
    login(ca, "admin@firma.bg")
    tech = s.auth.find_by_email("tech@firma.bg")
    ca.post(f"/admin/users/{tech['id']}", data={"role": "agent", "active": "1", "dossier": "1",
                                                "csrf": csrf_of(ca, "/admin/users")})
    assert s.auth.get_user(tech["id"])["dossier_access"] == 1
    ct = TestClient(app)  # role/right change ends older sessions
    login(ct, "tech@firma.bg")
    assert ct.get("/dossiers").status_code == 200
    # a requester never gets it, even if the flag is set by hand
    s.db.run("UPDATE users SET dossier_access=1 WHERE email='ivan@firma.bg'")
    assert TestClient(app).get("/dossiers", follow_redirects=False).status_code == 303
    assert c.get("/dossiers").status_code == 403


def test_employee_numbers_account_link_and_change_history(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "admin@firma.bg")
    e1 = new_employee(c)
    emp = s.dossier.employee(e1)
    assert emp["emp_no"] == "EMP-0001"
    assert emp["user_id"] == s.auth.find_by_email("ivan@firma.bg")["id"]  # linked by the same e-mail
    e2 = new_employee(c, name="Мария Георгиева", email="", position="Ръководител")
    assert s.dossier.employee(e2)["emp_no"] == "EMP-0002"
    # duplicate number is refused
    r = c.post("/dossiers/save", data={"name": "X", "emp_no": "emp-0001", "csrf": tok(c)})
    assert r.status_code == 400 and "служебен номер" in r.text
    # an account belongs to one dossier only
    r = c.post("/dossiers/save", data={"name": "Y", "user_id": str(emp["user_id"]), "csrf": tok(c)})
    assert r.status_code == 400
    # changes are recorded in the dossier's history
    c.post("/dossiers/save", data={"id": e1, "emp_no": "EMP-0001", "name": emp["name"], "position": "Главен счетоводител",
                                   "department": "Финанси", "manager_id": str(e2), "email": "ivan@firma.bg",
                                   "user_id": str(emp["user_id"]), "start_date": "05.01.2027", "csrf": tok(c)})
    emp = s.dossier.employee(e1)
    assert emp["manager_name"] == "Мария Георгиева" and emp["start_date"] == "2027-01-05"
    hist = " | ".join(h["details"] for h in s.dossier.history(e1))
    assert "Длъжност: Счетоводител → Главен счетоводител" in hist and "Ръководител: — → Мария Георгиева" in hist
    page = c.get(f"/dossiers/{e1}").text
    assert "Главен счетоводител" in page and "05.01.2027" in page


def test_issue_return_protocols_and_signed_scan(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "admin@firma.bg")
    e = new_employee(c)
    lt = new_asset(c)
    mon = new_asset(c, kind="monitor", model="Dell P2425", serial="MON1", hostname="")
    a = s.dossier.asset(lt)
    assert a["inv_no"] == "IT-LT-0001" and a["price"] == 2400.5
    assert s.dossier.asset(mon)["inv_no"] == "IT-MON-0001"
    # duplicate serial
    assert c.post("/assets/save", data={"kind": "laptop", "serial": "7xk2m93", "csrf": tok(c)}).status_code == 400

    r = c.post(f"/dossiers/{e}/issue", data={"asset": [str(lt), str(mon)], "date": "2026-12-01", "notes": "нов",
                                             "csrf": tok(c)}, follow_redirects=False)
    assert r.status_code == 303
    assert s.dossier.asset(lt)["employee_id"] == e and s.dossier.asset(mon)["assigned_at"] == "2026-12-01"
    ho = s.db.one("SELECT * FROM handovers WHERE employee_id=?", (e,))
    assert ho["kind"] == "issue" and len(s.dossier.handover_items(ho["id"])) == 2
    p = c.get(f"/handovers/{ho['id']}").text
    assert "ПРИЕМО-ПРЕДАВАТЕЛЕН ПРОТОКОЛ" in p and "IT-LT-0001" in p and "7XK2M93" in p and "Иван Петров Иванов" in p
    # given equipment cannot be given again, deleted or scrapped
    e2 = new_employee(c, name="Друг", email="")
    c.post(f"/dossiers/{e2}/issue", data={"asset": str(lt), "csrf": tok(c)})
    assert s.dossier.asset(lt)["employee_id"] == e
    c.post(f"/assets/{lt}/delete", data={"csrf": tok(c)})
    assert s.dossier.asset(lt)
    assert c.post("/assets/save", data={"id": lt, "inv_no": "IT-LT-0001", "kind": "laptop", "condition": "scrapped",
                                        "csrf": tok(c)}).status_code == 400

    # signed scan: only PDF / pictures
    r = c.post(f"/handovers/{ho['id']}/signed", data={"csrf": tok(c)},
               files={"file": ("p.html", b"<script>", "text/html")}, follow_redirects=False)
    assert not s.dossier.handover(ho["id"])["signed_file"]
    c.post(f"/handovers/{ho['id']}/signed", data={"csrf": tok(c)}, files={"file": ("signed.png", PNG, "image/png")})
    ho2 = s.dossier.handover(ho["id"])
    assert ho2["signed_name"] == "signed.png"
    r = c.get(f"/handovers/{ho['id']}/signed")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and "sandbox" in r.headers["content-security-policy"]

    # return the laptop, broken
    c.post(f"/dossiers/{e}/return", data={"asset": str(lt), f"cond_{lt}": "repair", "csrf": tok(c)})
    a = s.dossier.asset(lt)
    assert a["employee_id"] is None and a["condition"] == "repair"
    moves = s.dossier.asset_history(lt)
    assert [m["kind"] for m in moves] == ["return", "issue"]
    # history of the dossier lists both protocols and the upload
    actions = [h["action"] for h in s.dossier.history(e)]
    assert {"asset_issue", "asset_return", "handover_signed"} <= set(actions)
    # an employee with protocols cannot be deleted; one never given anything can
    c.post(f"/dossiers/{e}/delete", data={"csrf": tok(c)})
    assert s.dossier.employee(e)
    c.post(f"/dossiers/{e2}/delete", data={"csrf": tok(c)})
    assert not s.dossier.employee(e2)


def test_left_employee_warning_and_agent_mismatch(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "admin@firma.bg")
    e = new_employee(c)
    lt = new_asset(c)
    c.post(f"/dossiers/{e}/issue", data={"asset": str(lt), "csrf": tok(c)})
    # the agent reports the same PC (by serial) with someone else signed in
    tokn = c.post("/api/agent/enroll", json={"enrollment_key": "k", "hostname": "OTHER-NAME",
                                             "info": {"serial": "7XK2M93"}}).json()["device_token"]
    d = s.db.one("SELECT id FROM devices")
    s.db.run("UPDATE devices SET last_user='FIRMA\\\\maria', info_json='{\"serial\": \"7XK2M93\"}' WHERE id=?", (d["id"],))
    assert tokn
    page = c.get(f"/assets/{lt}").text
    assert "maria" in page and "Компютърът е зачислен на" in page
    assert "влиза" in c.get("/assets").text
    # the same user: no warning
    s.db.run("UPDATE devices SET last_user='FIRMA\\\\IVAN'")
    assert "Компютърът е зачислен на" not in c.get(f"/assets/{lt}").text
    # leaving with equipment still assigned
    emp = s.dossier.employee(e)
    r = c.post("/dossiers/save", data={"id": e, "emp_no": emp["emp_no"], "name": emp["name"], "status": "left",
                                       "end_date": "2027-06-30", "user_id": str(emp["user_id"]), "csrf": tok(c)})
    assert "още има зачислена техника" in r.text
    # nothing new can be given to someone who has left
    mon = new_asset(c, kind="monitor", serial="M2", hostname="")
    c.post(f"/dossiers/{e}/issue", data={"asset": str(mon), "csrf": tok(c)})
    assert s.dossier.asset(mon)["employee_id"] is None


def test_excel_export_and_english(app):  # noqa: F811
    s = app.state.services
    s.db.run("UPDATE users SET name='Staff'")  # names are data - keep them Latin for the language check
    s.cfg.raw["records"]["required_docs"] = ["IT rules"]  # the list is data (set by the administrator)
    c = TestClient(app)
    login(c, "admin@firma.bg")
    c.get("/lang/en?next=/")  # history entries are written in the language of the person making the change
    e = new_employee(c, name="Ivan Ivanov", position="Accountant", department="Finance")
    lt = new_asset(c, model="Dell")
    c.post(f"/dossiers/{e}/issue", data={"asset": str(lt), "csrf": tok(c)})
    r = c.get("/dossiers?export=xlsx")
    wb = load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames[:3] == ["Employees", "Equipment", "Protocols"]
    assert wb["Employees"]["B2"].value == "Ivan Ivanov" and "IT-LT-0001" in wb["Employees"]["N2"].value
    assert wb["Equipment"]["A2"].value == "IT-LT-0001"
    # English pages show no Bulgarian interface text
    ho = c.app.state.services.db.one("SELECT id FROM handovers")["id"]
    for path in ["/dossiers", f"/dossiers/{e}", "/dossiers/new", "/assets", f"/assets/{lt}", "/assets/new",
                 f"/handovers/{ho}"]:
        html = c.get(path).text
        html = re.sub(r"(?is)<(script|style|textarea)[^>]*>.*?</\1>", "", html)
        text = re.sub(r"(?s)<[^>]+>", " ", html).replace("Български", "")
        assert not re.search("[А-Яа-я]", text), (path, re.findall(r"\S*[А-Яа-я]\S*", text)[:10])
