"""Tasks 13 (working-hours SLA), 27 (new-ticket mails to IT), 29 (merge/delete), 31 (pause on priority change),
39 (transfers by seniority) and 40 (requester informed about every change)."""
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from helpdesk.db import iso, now, parse
from helpdesk.sla_calendar import TZ, BusinessClock, parse_holidays
from test_helpdesk import app, csrf_of, login  # noqa: F401


def users(s):
    return (s.auth.find_by_email("ivan@firma.bg"), s.auth.find_by_email("tech@firma.bg"),
            s.auth.find_by_email("admin@firma.bg"))


def mails_to(s, addr):
    return s.db.all("SELECT * FROM outbox WHERE to_addr=? ORDER BY id", (addr,))


# ---- 13 ------------------------------------------------------------------------------------

def local(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=TZ)


def test_business_clock_add_and_between():
    from datetime import time
    clock = BusinessClock([0, 1, 2, 3, 4], time(8), time(17), parse_holidays(["25.12.2026"]))
    # Friday 16:00 + 2 working hours -> Monday 09:00
    assert clock.add(local(2026, 12, 4, 16), 2 * 3600).astimezone(TZ) == local(2026, 12, 7, 9)
    # before opening: counted from 08:00
    assert clock.add(local(2026, 12, 7, 6), 3600).astimezone(TZ) == local(2026, 12, 7, 9)
    # holiday (Fri 25.12) is skipped: Thu 16:00 + 2 h -> Mon 28.12 09:00
    assert clock.add(local(2026, 12, 24, 16), 2 * 3600).astimezone(TZ) == local(2026, 12, 28, 9)
    assert clock.between(local(2026, 12, 4, 16), local(2026, 12, 7, 9)) == 2 * 3600
    assert clock.between(local(2026, 12, 5, 10), local(2026, 12, 6, 10)) == 0  # weekend
    assert parse_holidays("01.01.2027\nnot a date\n2027-03-03") == {datetime(2027, 1, 1).date(),
                                                                       datetime(2027, 3, 3).date()}


def test_ticket_due_uses_working_hours_except_24x7(app):  # noqa: F811
    s = app.state.services
    ivan, tech, admin = users(s)
    c = TestClient(app)
    login(c, "admin@firma.bg")
    tok = csrf_of(c, "/admin/settings")
    c.post("/admin/settings/business-hours", data={"enabled": "1", "days": ["0", "1", "2", "3", "4"],
                                                    "start": "08:00", "end": "17:00", "always_on": ["P1"],
                                                    "holidays": "", "csrf": tok})
    assert s.cfg["business_hours"]["enabled"]
    t3 = s.tickets.create(requester_id=ivan["id"], subject="p3", priority="P3")  # 40 working hours
    t1 = s.tickets.create(requester_id=ivan["id"], subject="p1", priority="P1")  # 4 h, 24/7
    created = parse(t3["created_at"])
    assert parse(t3["resolve_due"]) - created >= timedelta(hours=40 + 2 * 15)  # at least the nights in between
    assert parse(t1["resolve_due"]) - parse(t1["created_at"]) == timedelta(hours=4)
    # invalid settings are refused
    r = c.post("/admin/settings/business-hours", data={"enabled": "1", "start": "18:00", "end": "08:00",
                                                        "csrf": tok})
    assert "Невалидно работно време" in r.text


# ---- 31 ------------------------------------------------------------------------------------

def test_priority_change_while_waiting_counts_running_pause(app):  # noqa: F811
    s = app.state.services
    ivan, tech, _ = users(s)
    t = s.tickets.create(requester_id=ivan["id"], subject="a", priority="P3")
    s.tickets.change_status(t["id"], tech, "waiting")
    s.db.run("UPDATE tickets SET paused_since=? WHERE id=?", (iso(now() - timedelta(hours=3)), t["id"]))
    s.tickets.set_priority(t["id"], tech, "P2")  # 8 h resolution
    t2 = s.tickets.get(t["id"])
    due_offset = parse(t2["resolve_due"]) - parse(t2["created_at"])
    assert timedelta(hours=10, minutes=59) < due_offset < timedelta(hours=11, minutes=1)  # 8 h + 3 h paused
    # resuming must not count those 3 hours a second time
    s.tickets.change_status(t["id"], tech, "in_progress")
    t3 = s.tickets.get(t["id"])
    assert abs((parse(t3["resolve_due"]) - parse(t2["resolve_due"])).total_seconds()) < 5


# ---- 39 ------------------------------------------------------------------------------------

def test_transfer_rules_by_level(app):  # noqa: F811
    s = app.state.services
    ivan, tech, admin = users(s)
    jr_id = s.auth.create_user(name="Младши", email="jr@firma.bg", role="agent", password="pw")
    sr_id = s.auth.create_user(name="Старши", email="sr@firma.bg", role="agent", password="pw")
    s.db.run("UPDATE users SET level=2 WHERE id=?", (sr_id,))
    jr, sr = s.auth.get_user(jr_id), s.auth.get_user(sr_id)
    t = s.tickets.create(requester_id=ivan["id"], subject="x")
    assert s.tickets.assign(t["id"], jr, jr_id)                       # free ticket: anyone may take it
    assert not s.tickets.assign(t["id"], tech, tech["id"])           # same level, held by someone else
    assert s.tickets.assign(t["id"], sr, tech["id"], reason="тя е по мрежите")  # more senior: may transfer
    assert s.tickets.get(t["id"])["assignee_id"] == tech["id"]
    assert not s.tickets.assign(t["id"], jr, jr_id)                  # junior cannot pull it back
    assert s.tickets.assign(t["id"], tech, jr_id)                    # holder hands over own ticket
    assert s.tickets.assign(t["id"], admin, sr_id)                   # admins rank above everybody
    kinds = [e["kind"] for e in s.tickets.events(t["id"])]
    assert kinds.count("transfer") == 3
    notes = s.tickets.comments(t["id"], include_internal=True)
    assert any(c["internal"] and c["body"] == "тя е по мрежите" for c in notes)
    assert not s.tickets.comments(t["id"], include_internal=False)   # reason hidden from the requester
    assert "тя е по мрежите" in mails_to(s, "tech@firma.bg")[-1]["body"]


def test_transfer_blocked_in_ui(app):  # noqa: F811
    s = app.state.services
    ivan, tech, admin = users(s)
    sr_id = s.auth.create_user(name="Старши", email="sr@firma.bg", role="agent", password="pw")
    s.db.run("UPDATE users SET level=3 WHERE id=?", (sr_id,))
    t = s.tickets.create(requester_id=ivan["id"], subject="x", assignee_id=sr_id)
    c = TestClient(app)
    login(c, "tech@firma.bg")
    page = c.get(f"/tickets/{t['id']}").text
    assert "по-старши колега" in page and "Поемам я" not in page
    tok = csrf_of(c, f"/tickets/{t['id']}")
    c.post(f"/tickets/{t['id']}/take", data={"csrf": tok})
    c.post(f"/tickets/{t['id']}/update", data={"assignee_id": str(tech["id"]), "csrf": tok})
    assert s.tickets.get(t["id"])["assignee_id"] == sr_id


# ---- 40 ------------------------------------------------------------------------------------

def test_requester_mailed_on_every_change_in_one_mail(app):  # noqa: F811
    s = app.state.services
    ivan, tech, admin = users(s)
    t = s.tickets.create(requester_id=ivan["id"], subject="Принтер")
    before = len(mails_to(s, "ivan@firma.bg"))
    c = TestClient(app)
    login(c, "tech@firma.bg")
    tok = csrf_of(c, f"/tickets/{t['id']}")
    c.post(f"/tickets/{t['id']}/take", data={"csrf": tok})
    m = mails_to(s, "ivan@firma.bg")
    assert len(m) == before + 1  # one mail for take + in progress
    assert "Техник" in m[-1]["body"] and "В работа" in m[-1]["body"]
    c.post(f"/tickets/{t['id']}/update", data={"priority": "P2", "status": "in_progress", "assignee_id": "keep",
                                               "csrf": tok})
    m = mails_to(s, "ivan@firma.bg")
    assert len(m) == before + 2 and "P2" in m[-1]["body"]
    # transfer by an admin is reported too
    login(c, "admin@firma.bg")
    tok = csrf_of(c, f"/tickets/{t['id']}")
    c.post(f"/tickets/{t['id']}/update", data={"assignee_id": str(admin["id"]), "csrf": tok})
    assert "прехвърлена" in mails_to(s, "ivan@firma.bg")[-1]["body"]
    # the requester's own actions do not mail the requester
    s.tickets.change_status(t["id"], tech, "resolved")
    n = len(mails_to(s, "ivan@firma.bg"))
    s.tickets.change_status(t["id"], ivan, "closed")
    assert len(mails_to(s, "ivan@firma.bg")) == n


# ---- 27 ------------------------------------------------------------------------------------

def test_new_ticket_mail_to_it_setting(app):  # noqa: F811
    s = app.state.services
    ivan, tech, admin = users(s)
    s.tickets.create(requester_id=ivan["id"], subject="low", priority="P4")
    assert any("low" in m["subject"] for m in mails_to(s, "tech@firma.bg"))  # default: all priorities
    s.settings.save("notify", {"new_ticket_staff": "high"})
    s.tickets.create(requester_id=ivan["id"], subject="low2", priority="P4")
    s.tickets.create(requester_id=ivan["id"], subject="high2", priority="P2")
    subs = [m["subject"] for m in mails_to(s, "tech@firma.bg")]
    assert not any("low2" in x for x in subs) and any("high2" in x for x in subs)
    s.settings.save("notify", {"new_ticket_staff": "none"})
    s.tickets.create(requester_id=ivan["id"], subject="high3", priority="P1")
    assert not any("high3" in m["subject"] for m in mails_to(s, "tech@firma.bg"))


# ---- 29 ------------------------------------------------------------------------------------

def test_merge_duplicate(app):  # noqa: F811
    s = app.state.services
    ivan, tech, admin = users(s)
    maria = s.auth.get_user(s.auth.create_user(name="Мария", email="maria@firma.bg", password="pw"))
    main = s.tickets.create(requester_id=ivan["id"], subject="Няма интернет")
    dup = s.tickets.create(requester_id=maria["id"], subject="Интернетът не работи", description="и при мен")
    s.tickets.add_attachment(dup["id"], "s.png", b"png")
    c = TestClient(app)
    login(c, "tech@firma.bg")
    tok = csrf_of(c, f"/tickets/{dup['id']}")
    r = c.post(f"/tickets/{dup['id']}/merge", data={"target": main["number"].lower(), "csrf": tok},
               follow_redirects=False)
    assert r.headers["location"] == f"/tickets/{main['id']}"
    d = s.tickets.get(dup["id"])
    assert d["status"] == "closed" and d["merged_into"] == main["id"]
    body = s.tickets.comments(main["id"], False)[-1]["body"]
    assert dup["number"] in body and "и при мен" in body
    assert len(s.tickets.attachments(main["id"])) == 1
    assert any(main["number"] in m["body"] for m in mails_to(s, "maria@firma.bg"))
    # a mail reply to the duplicate lands in the main ticket
    raw = (f"From: maria@firma.bg\r\nSubject: RE: [{dup['number']}] x\r\nMessage-ID: <m1@x>\r\n"
           "Content-Type: text/plain; charset=utf-8\r\n\r\nоще не работи").encode()
    assert s.intake.handle_message(raw) == f"comment:{main['id']}"
    # cannot merge into itself / into a merged one
    assert not s.tickets.merge(main["id"], main["id"], tech)[0]
    assert not s.tickets.merge(main["id"], dup["id"], tech)[0]


def test_delete_ticket_admin_only_and_keeps_shared_files(app):  # noqa: F811
    s = app.state.services
    ivan, tech, admin = users(s)
    a = s.tickets.create(requester_id=ivan["id"], subject="a")
    b = s.tickets.create(requester_id=ivan["id"], subject="b")
    s.tickets.add_attachment(a["id"], "f.txt", b"data")
    s.tickets.merge(a["id"], b["id"], tech)
    stored = s.tickets.attachments(b["id"])[0]["stored_name"]
    c = TestClient(app)
    login(c, "tech@firma.bg")
    tok = csrf_of(c, f"/tickets/{a['id']}")
    assert c.post(f"/tickets/{a['id']}/delete", data={"confirm": "yes", "csrf": tok}).status_code == 403
    login(c, "admin@firma.bg")
    tok = csrf_of(c, f"/tickets/{a['id']}")
    c.post(f"/tickets/{a['id']}/delete", data={"csrf": tok})  # no confirmation: nothing happens
    assert s.tickets.get(a["id"])
    c.post(f"/tickets/{a['id']}/delete", data={"confirm": "yes", "csrf": tok})
    assert s.tickets.get(a["id"]) is None
    assert (s.cfg.upload_dir / stored).exists()  # still used by ticket b
    c.post(f"/tickets/{b['id']}/delete", data={"confirm": "yes", "csrf": tok})
    assert not (s.cfg.upload_dir / stored).exists()
