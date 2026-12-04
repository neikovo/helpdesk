"""Employee dossier, stage 4b (task 51): access review by the direct managers."""
import io
import re
from datetime import date, timedelta

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from test_adsync import GROUPS, g, user
from test_helpdesk import app, csrf_of, login  # noqa: F401


def tok(c):
    return csrf_of(c, "/dossiers")


def mk_employee(c, **kw):
    r = c.post("/dossiers/save", data={"name": "Иван Петров", "email": "ivan@firma.bg", "csrf": tok(c), **kw},
               follow_redirects=False)
    return int(r.headers["location"].rsplit("/", 1)[1])


def setup(app, c):  # noqa: F811
    s = app.state.services
    s.cfg.raw["ldap"].update({"server": "ldap://dc", "base_dn": "DC=firma,DC=local"})
    groups = GROUPS + [g("Domain Users")]
    s.adsync.fetcher = lambda: {"users": [user("ivan", ["GG_Finance", "VPN_Users", "Domain Admins", "Domain Users"]),
                                          user("boss", ["Domain Users"])], "groups": groups}
    c.post("/dossiers/catalog/save", data={"kind": "access", "name": "VPN", "ad_group": "VPN_Users", "csrf": tok(c)})
    c.post("/dossiers/ext-systems/save", data={"name": "ERP", "csrf": tok(c)})
    boss = mk_employee(c, name="Мария", email="maria@firma.bg", ad_username="boss")
    e = mk_employee(c, manager_id=str(boss))
    c.post(f"/dossiers/{e}/records", data={"kind": "system", "ref_id": "1", "identifier": "ipetrov", "csrf": tok(c)})
    s.adsync.run()
    return s, boss, e


def link_of(s, to):
    body = s.db.one("SELECT body FROM outbox WHERE to_addr=? ORDER BY id DESC", (to,))["body"]
    return re.search(r"/review/(\S+)", body).group(1)


def test_review_campaign_manager_link_removals_and_report(app):  # noqa: F811
    c = TestClient(app)
    login(c, "admin@firma.bg")
    s, boss, e = setup(app, c)
    r = c.post("/reviews/start", data={"name": "Q1 2027", "csrf": csrf_of(c, "/reviews")}, follow_redirects=False)
    rid = int(r.headers["location"].rsplit("/", 1)[1])
    rev = s.reviews.get(rid)
    assert rev["due_date"] == (date.today() + timedelta(days=14)).isoformat()
    rms = {r["manager_name"]: r for r in s.reviews.reviewers(rid)}
    assert set(rms) == {"Мария", None}  # Мария has no manager -> IT reviews her
    lines = {ln["label"]: ln for grp in s.reviews.lines(rms["Мария"]["id"]) for ln in grp["lines"]}
    assert "Finance: четене и писане" in lines and "Common: само четене" in lines
    assert "VPN_Users" in lines and "Domain Admins" in lines and "Domain Users" not in lines  # only groups that matter
    assert lines["Domain Admins"]["privileged"] == 1
    assert any(x.startswith("Система извън AD: ERP (ipetrov)") for x in lines)

    # the manager answers through the link, without signing in
    tk = link_of(s, "maria@firma.bg")
    m = TestClient(app)
    page = m.get(f"/review/{tk}")
    assert page.status_code == 200 and "Иван Петров" in page.text and "Domain Admins" in page.text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    data = {"csrf": csrf, f"d{lines['VPN_Users']['id']}": "remove", f"n{lines['VPN_Users']['id']}": "не ползва"}
    erp = next(ln for x, ln in lines.items() if x.startswith("Система извън AD"))
    data[f"d{erp['id']}"] = "remove"
    r = m.post(f"/review/{tk}", data=data)
    assert "Благодарим" in r.text and m.get(f"/review/{tk}").status_code == 404
    st = s.reviews.stats(rid)
    assert st["remove"] == 2 and st["keep"] >= 3
    # removals became a "review" process with automatic items
    procs = s.reviews.removal_processes(rid)
    assert len(procs) == 1 and procs[0]["employee_name"] == "Иван Петров"
    items = {i["text"]: i for i in s.processes.items(procs[0]["id"])}
    assert "Махни от групата VPN_Users (не ползва)" in items
    assert any(t.startswith("Махни: Система извън AD: ERP") for t in items)
    # history of the dossier records the decision
    h = [x["details"] for x in s.dossier.history(e) if x["action"] == "review_answer"][0]
    assert "Q1 2027" in h and "махане" in h and "VPN_Users" in h

    # privileged group: the administrator's second check
    pending = s.reviews.privileged_pending(rid)
    assert [p["label"] for p in pending] == ["Domain Admins"]
    c.post(f"/reviews/{rid}/privileged/{pending[0]['id']}", data={"decision": "remove", "csrf": tok(c)})
    items = {i["text"]: i for i in s.processes.items(procs[0]["id"])}
    assert "Махни от групата Domain Admins" in items  # added to the same process
    # AD and the dossier confirm the removals -> ticked automatically
    s.adsync.fetcher = lambda: {"users": [user("ivan", ["GG_Finance"]), user("boss")], "groups": GROUPS}
    s.adsync.run()
    rec = s.records.records(e)[0]
    c.post(f"/dossiers/{e}/records/{rec['id']}/end", data={"csrf": tok(c)})
    items = s.processes.items(procs[0]["id"])
    removal = [i for i in items if i["auto"]]
    assert all(i["state"] == "done" for i in removal)

    # IT fills in for employees without a manager; report and Excel
    c.post(f"/reviews/{rid}/fill/{rms[None]['id']}", data={"csrf": tok(c)})
    assert all(r["submitted_at"] for r in s.reviews.reviewers(rid))
    page = c.get(f"/reviews/{rid}").text
    assert "Q1 2027" in page and "Иван Петров" in page
    wb = load_workbook(io.BytesIO(c.get(f"/reviews/{rid}?export=xlsx").content))
    ws = wb.active
    rows = [[cell.value for cell in row] for row in ws.iter_rows(min_row=2)]
    vpn = next(r for r in rows if r[3] == "VPN_Users")
    assert vpn[5] == "Да се махне" and vpn[6] == "не ползва" and vpn[10] == "✓"
    c.post(f"/reviews/{rid}/close", data={"csrf": tok(c)})
    assert s.reviews.get(rid)["status"] == "closed"


def test_reminder_overdue_and_automatic_quarterly_start(app):  # noqa: F811
    c = TestClient(app)
    login(c, "admin@firma.bg")
    s, boss, e = setup(app, c)
    s.cfg.raw["dossier_notify"]["it_emails"] = ["it@firma.bg"]
    rid = s.reviews.start("Q4", (date.today() - timedelta(days=1)).isoformat(), "test")
    old = link_of(s, "maria@firma.bg")
    s.db.run("UPDATE review_managers SET sent_at='2026-01-01T00:00:00+00:00' WHERE review_id=?", (rid,))
    s.reviews.tick()
    new = link_of(s, "maria@firma.bg")
    assert new != old and TestClient(app).get(f"/review/{old}").status_code == 404
    late = s.db.all("SELECT body FROM outbox WHERE to_addr='it@firma.bg'")
    assert len(late) == 1 and "Мария" in late[0]["body"]
    s.reviews.tick()
    assert len(s.db.all("SELECT 1 FROM outbox WHERE to_addr='it@firma.bg'")) == 1  # once
    # automatic campaign in the chosen months, once a month
    s.cfg.raw["review"].update({"auto": True, "months": [date.today().month]})
    s.db.run("UPDATE reviews SET created_at='2020-01-01T00:00:00+00:00'")
    s.reviews.tick()
    s.reviews.tick()
    assert s.db.one("SELECT COUNT(*) n FROM reviews")["n"] == 2
    # only administrators start reviews; IT staff with the right can see them
    tech = s.auth.find_by_email("tech@firma.bg")
    s.db.run("UPDATE users SET dossier_access=1 WHERE id=?", (tech["id"],))
    ct = TestClient(app)
    login(ct, "tech@firma.bg")
    assert ct.get("/reviews").status_code == 200
    assert ct.post("/reviews/start", data={"csrf": csrf_of(ct, "/reviews")}).status_code == 403


def test_review_pages_in_english(app):  # noqa: F811
    c = TestClient(app)
    login(c, "admin@firma.bg")
    s, boss, e = setup(app, c)
    s.db.run("UPDATE users SET name='Staff'")
    s.db.run("UPDATE employees SET name='Emp '||id")
    s.cfg.raw["records"]["required_docs"] = ["IT rules"]
    c.get("/lang/en?next=/")
    rid = s.reviews.start("Q1", None, "test")
    rm = s.reviews.reviewers(rid)[0]["id"]
    for path in ["/reviews", f"/reviews/{rid}", f"/reviews/{rid}/fill/{rm}"]:
        html = c.get(path).text
        html = re.sub(r"(?is)<(script|style|textarea)[^>]*>.*?</\1>", "", html)
        text = re.sub(r"(?s)<[^>]+>", " ", html).replace("Български", "")
        for phrase in ("само четене", "четене и писане", "Система извън AD"):  # line labels are stored data
            text = text.replace(phrase, "")
        assert not re.search("[А-Яа-я]", text), (path, re.findall(r"\S*[А-Яа-я]\S*", text)[:10])
