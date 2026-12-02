"""Tasks 14 (rating), 15 (knowledge base, ready replies), 24 (attachments), 28 (pages), 30 (mobile),
38 (outbox cleanup) and 42 (SLA editing)."""
import re
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from helpdesk import attachments
from helpdesk.db import iso, now, parse
from helpdesk.rating import make_token
from test_helpdesk import app, csrf_of, login  # noqa: F401


def admin(app):  # noqa: F811
    c = TestClient(app)
    login(c, "admin@firma.bg")
    return c


# ---- 24 ------------------------------------------------------------------------------------

def test_attachment_policy(app):  # noqa: F811
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    t = s.tickets.create(requester_id=ivan["id"], subject="x")
    assert s.tickets.attach(t["id"], "screen.png", b"\x89PNG data")[0]
    assert s.tickets.attach(t["id"], "evil.exe", b"MZ...")[1] == "Този тип файл не е разрешен."
    assert s.tickets.attach(t["id"], "invoice.pdf", b"MZ\x90\x00 fake pdf")[1] == "Файлът е програма и не е разрешен."
    assert s.tickets.attach(t["id"], "page.html", b"<script>")[1]
    s.cfg.raw["attachments"]["max_mb"] = 0.001
    assert s.tickets.attach(t["id"], "big.txt", b"x" * 5000)[1] == "Файлът е твърде голям."
    s.cfg.raw["attachments"]["max_mb"] = 15
    # admin can narrow the list; programs stay blocked even if listed
    c = admin(app)
    tok = csrf_of(c, "/admin/settings")
    c.post("/admin/settings/attachments", data={"allowed": "png, pdf, exe", "max_mb": "5", "antivirus": "off",
                                                 "csrf": tok})
    assert s.tickets.policy.allowed() == {"png", "pdf"}
    assert s.tickets.attach(t["id"], "notes.txt", b"hi")[1] == "Този тип файл не е разрешен."
    # web upload shows which file was refused
    r = c.post(f"/tickets/{t['id']}/comment", data={"body": "файлове", "csrf": tok},
               files=[("files", ("ok.png", b"\x89PNG", "image/png")), ("files", ("bad.bat", b"echo", "text/plain"))])
    assert "bad.bat" in r.text and len(s.tickets.attachments(t["id"])) == 2


def test_antivirus_rejects_threat(app, monkeypatch):  # noqa: F811
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    t = s.tickets.create(requester_id=ivan["id"], subject="x")
    s.cfg.raw["attachments"]["antivirus"] = "auto"
    monkeypatch.setattr(attachments, "defender_scan", lambda p, timeout=120: (False, "EICAR"))
    aid, err = s.tickets.attach(t["id"], "doc.pdf", b"%PDF-1.4")
    assert aid is None and "заплаха" in err
    assert not list(s.cfg.upload_dir.glob(f"{t['id']}_*"))  # file removed
    monkeypatch.setattr(attachments, "defender_scan", lambda p, timeout=120: (None, "not found"))
    assert s.tickets.attach(t["id"], "doc.pdf", b"%PDF-1.4")[0]  # auto: unavailable scanner does not block
    s.cfg.raw["attachments"]["antivirus"] = "required"
    assert s.tickets.attach(t["id"], "doc2.pdf", b"%PDF-1.4")[0] is None


def test_real_defender_scan_of_clean_file(tmp_path):
    if not attachments._defender():
        return  # not on Windows / no Defender
    f = tmp_path / "clean.txt"
    f.write_text("hello")
    ok, msg = attachments.defender_scan(f)
    assert ok in (True, None), msg  # None if the scanner is blocked by policy in this environment


# ---- 28 ------------------------------------------------------------------------------------

def test_ticket_list_pages(app):  # noqa: F811
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    for i in range(60):
        s.tickets.create(requester_id=ivan["id"], subject=f"Заявка номер {i:02d}")
    c = admin(app)
    p1 = c.get("/tickets?status=&per=25").text
    assert "1–25 от 60" in p1 and "page=3" in p1
    p3 = c.get("/tickets?status=&per=25&page=3").text
    assert "51–60 от 60" in p3
    assert c.get("/tickets?status=&per=25&page=99").status_code == 200  # clamps to the last page
    rows, total = s.tickets.list(user=s.auth.find_by_email("admin@firma.bg"), limit=10, offset=55, with_total=True)
    assert total == 60 and len(rows) == 5


# ---- 30 ------------------------------------------------------------------------------------

def test_mobile_css_present():
    css = (Path(__file__).resolve().parent.parent / "helpdesk" / "static" / "style.css").read_text(encoding="utf-8")
    assert "@media (max-width: 760px)" in css and ".tickets-table td[data-label]::before" in css


# ---- 38 ------------------------------------------------------------------------------------

def test_outbox_cleanup(app):  # noqa: F811
    s = app.state.services
    old = iso(now() - timedelta(days=100))
    very_old = iso(now() - timedelta(days=400))
    for status, ts in (("sent", old), ("stored", old), ("failed", old), ("failed", very_old), ("pending", very_old),
                       ("sent", iso(now()))):
        s.db.run("INSERT INTO outbox (to_addr, subject, body, status, created_at) VALUES ('a@b','s','b',?,?)",
                 (status, ts))
    assert s.mailer.prune() == 3  # 2 old sent/stored + 1 very old failed
    left = sorted(r["status"] for r in s.db.all("SELECT status FROM outbox WHERE to_addr='a@b'"))
    assert left == ["failed", "pending", "sent"]


# ---- 42 ------------------------------------------------------------------------------------

def test_sla_editing_and_recompute(app):  # noqa: F811
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    t = s.tickets.create(requester_id=ivan["id"], subject="x", priority="P3")
    c = admin(app)
    tok = csrf_of(c, "/admin/sla")
    data = {"csrf": tok}
    for p in s.cfg.priorities:
        data |= {f"name_{p}": s.cfg["sla"][p]["name"], f"resp_{p}": s.cfg["sla"][p]["response_hours"],
                 f"res_{p}": s.cfg["sla"][p]["resolve_hours"]}
    bad = dict(data, resp_P3="50", res_P3="10")
    assert "Невалидни срокове" in c.post("/admin/sla", data=bad).text
    good = dict(data, resp_P3="1", res_P3="2", name_P3="Обикновен", name_en_P3="Regular", recompute="1")
    r = c.post("/admin/sla", data=good)
    assert "преизчислени" in r.text
    assert s.cfg["sla"]["P3"]["resolve_hours"] == 2 and s.cfg["sla"]["P3"]["name"] == "Обикновен"
    t2 = s.tickets.get(t["id"])
    assert parse(t2["resolve_due"]) - parse(t2["created_at"]) == timedelta(hours=2)
    new = s.tickets.create(requester_id=ivan["id"], subject="y", priority="P3")
    assert parse(new["response_due"]) - parse(new["created_at"]) == timedelta(hours=1)
    from helpdesk.app import Services
    assert Services(s.cfg).cfg["sla"]["P3"]["resolve_hours"] == 2  # survives a restart


# ---- 14 ------------------------------------------------------------------------------------

def test_rating_flow(app):  # noqa: F811
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    tech = s.auth.find_by_email("tech@firma.bg")
    t = s.tickets.create(requester_id=ivan["id"], subject="x", assignee_id=tech["id"])
    token = make_token(s.cfg, t["id"])
    anon = TestClient(app)
    assert "още не е решена" in anon.get(f"/rate/{token}?score=5").text
    s.tickets.change_status(t["id"], tech, "resolved")
    mail = s.db.one("SELECT body FROM outbox WHERE to_addr='ivan@firma.bg' ORDER BY id DESC")["body"]
    assert f"/rate/{token}?score=5" in mail
    page = anon.get(f"/rate/{token}?score=2").text  # one click from the mail, no sign-in
    assert "2 от 5" in page
    assert s.tickets.get(t["id"])["rating"] == 2
    low = s.db.one("SELECT * FROM outbox WHERE to_addr='tech@firma.bg' AND subject LIKE '%Ниска оценка%'")
    assert low
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    anon.post(f"/rate/{token}", data={"score": "4", "comment": "бързо и ясно", "csrf": tok})
    t2 = s.tickets.get(t["id"])
    assert t2["rating"] == 4 and t2["rating_comment"] == "бързо и ясно"
    assert anon.get("/rate/forged-token?score=5").status_code == 404
    d = s.reports.dashboard()
    assert d["rating_avg"] == 4 and d["rating_n"] == 1 and d["rating_pos"] == 100
    c = admin(app)
    assert "бързо и ясно" in c.get(f"/tickets/{t['id']}").text


# ---- 15 ------------------------------------------------------------------------------------

def test_knowledge_base_and_ready_replies(app):  # noqa: F811
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    c = TestClient(app)
    login(c, "tech@firma.bg")
    tok = csrf_of(c, "/kb/new")
    r = c.post("/kb/save", data={"title": "Как да рестартирам принтера", "body": "1. Изключете го...",
                                 "category": "Принтер", "public": "1", "csrf": tok}, follow_redirects=False)
    pub = int(r.headers["location"].rsplit("/", 1)[1])
    c.post("/kb/save", data={"title": "Админ парола на принтерите", "body": "тайна", "csrf": tok})
    c.post("/kb/replies/save", data={"title": "Рестарт", "body": "Здравейте, {name}, рестартирайте ({number}).",
                                     "csrf": tok})
    # requesters see public articles only, and get suggestions while typing
    u = TestClient(app)
    login(u, "ivan@firma.bg")
    lst = u.get("/kb?q=принтер").text
    assert "Как да рестартирам принтера" in lst and "Админ парола" not in lst
    internal = s.db.one("SELECT id FROM kb_articles WHERE public=0")["id"]
    assert u.get(f"/kb/{internal}").status_code == 404
    assert u.get(f"/kb/{pub}").status_code == 200
    assert [a["id"] for a in u.get("/kb/suggest?q=Принтерът не печата").json()] == [pub]
    assert u.get("/kb/new").status_code == 403 and u.get("/kb/replies").status_code == 403
    # ready replies are offered on the ticket page for IT
    t = s.tickets.create(requester_id=ivan["id"], subject="Принтер")
    page = c.get(f"/tickets/{t['id']}").text
    assert "Вмъкни" in page and ">Рестарт</option>" in page and "Как да рестартирам принтера" in page
    assert s.kb.get(pub)["views"] == 1
