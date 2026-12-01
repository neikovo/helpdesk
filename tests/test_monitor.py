"""Task 41: system monitoring - checks, retries, automatic tickets, recovery."""
import http.server
import threading

from fastapi.testclient import TestClient

from helpdesk.monitor import CheckResult, check_http, check_ping, parse_ping
from test_helpdesk import app, csrf_of, login  # noqa: F401


def add_monitor(s, **kw):
    data = {"name": "ERP", "kind": "http", "target": "http://erp.local", "interval_s": 60, "retries": 3,
            "timeout_s": 5, "verify_tls": 1, "enabled": 1, "priority": "P1", "category": "Мрежа / интернет",
            "assignee_id": None, **kw}
    return s.monitors.save(data)


def test_outage_opens_one_ticket_and_recovery_adds_note(app):  # noqa: F811
    s = app.state.services
    tech = s.auth.find_by_email("tech@firma.bg")
    mid = add_monitor(s, assignee_id=tech["id"])
    down = CheckResult(False, None, "ConnectionRefusedError: refused")
    s.monitors.apply(mid, CheckResult(True, 12))
    assert s.monitors.get(mid)["status"] == "up"
    s.monitors.apply(mid, down)
    s.monitors.apply(mid, down)
    assert s.monitors.get(mid)["status"] == "up"  # 2 of 3 attempts: not down yet
    assert s.db.one("SELECT COUNT(*) n FROM tickets")["n"] == 0
    s.monitors.apply(mid, down)
    m = s.monitors.get(mid)
    assert m["status"] == "down" and m["open_ticket_id"]
    t = s.tickets.get(m["open_ticket_id"])
    assert t["subject"] == "Недостъпна система: ERP" and t["priority"] == "P1"
    assert t["category"] == "Мрежа / интернет" and t["assignee_id"] == tech["id"]
    assert "refused" in t["description"]
    # still down: no second ticket
    for _ in range(5):
        s.monitors.apply(mid, down)
    assert s.db.one("SELECT COUNT(*) n FROM tickets")["n"] == 1
    # recovery: note in the same ticket
    s.monitors.apply(mid, CheckResult(True, 20))
    assert s.monitors.get(mid)["status"] == "up"
    notes = [c["body"] for c in s.tickets.comments(t["id"], True)]
    assert any("отново е достъпна" in n for n in notes)
    assert [e["status"] for e in s.monitors.events(mid)] == ["up", "down"]


def test_new_outage_after_ticket_closed_opens_new_ticket(app):  # noqa: F811
    s = app.state.services
    admin = s.auth.find_by_email("admin@firma.bg")
    mid = add_monitor(s, retries=1)
    s.monitors.apply(mid, CheckResult(False, None, "x"))
    first = s.monitors.get(mid)["open_ticket_id"]
    s.monitors.apply(mid, CheckResult(True, 5))
    s.tickets.change_status(first, admin, "closed")
    s.monitors.apply(mid, CheckResult(False, None, "y"))
    second = s.monitors.get(mid)["open_ticket_id"]
    assert second and second != first


def test_down_while_ticket_still_open_reuses_it(app):  # noqa: F811
    s = app.state.services
    mid = add_monitor(s, retries=1)
    s.monitors.apply(mid, CheckResult(False, None, "x"))
    first = s.monitors.get(mid)["open_ticket_id"]
    s.monitors.apply(mid, CheckResult(True, 5))
    s.monitors.apply(mid, CheckResult(False, None, "again"))  # flapping, IT has not closed the ticket yet
    assert s.monitors.get(mid)["open_ticket_id"] == first
    assert s.db.one("SELECT COUNT(*) n FROM tickets")["n"] == 1


def test_due_and_fast_retry(app):  # noqa: F811
    s = app.state.services
    mid = add_monitor(s, interval_s=300)
    assert [m["id"] for m in s.monitors.due()] == [mid]  # never checked
    s.monitors.apply(mid, CheckResult(True, 5))
    assert s.monitors.due() == []
    s.monitors.apply(mid, CheckResult(False, None, "x"))
    s.db.run("UPDATE monitors SET last_check_at=datetime(last_check_at, '-25 seconds') WHERE id=?", (mid,))
    s.db.run("UPDATE monitors SET last_check_at=replace(last_check_at, ' ', 'T') || '+00:00' WHERE id=?", (mid,))
    assert [m["id"] for m in s.monitors.due()] == [mid]  # failing: re-checked after 20 s, not 300 s


def test_system_user_cannot_sign_in(app):  # noqa: F811
    s = app.state.services
    uid = s.monitors.system_user_id()
    u = s.auth.get_user(uid)
    assert not u["password_hash"] and not u["email"]
    assert s.auth.login_password("helpdesk-monitor", "") is None


def test_parse_ping_windows_outputs():
    ok = "Reply from 10.0.0.5: bytes=32 time=3ms TTL=128"
    assert parse_ping(0, ok, 50).ok and parse_ping(0, ok, 50).ms == 3
    assert parse_ping(0, "Reply from 10.0.0.5: bytes=32 time<1ms TTL=64", 9).ms == 1
    unreachable = "Pinging 10.0.0.9 with 32 bytes of data:\nReply from 10.0.0.1: Destination host unreachable."
    r = parse_ping(0, unreachable, 5)  # Windows returns 0 here!
    import sys
    if sys.platform == "win32":
        assert not r.ok and "unreachable" in r.error
    assert not parse_ping(1, "Request timed out.", 5).ok


def test_real_ping_and_http():
    assert check_ping("127.0.0.1", 2).ok
    assert not check_ping("-n 5 127.0.0.1", 2).ok  # option injection refused

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/" else 503)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        assert check_http(f"http://127.0.0.1:{port}/", 3).ok
        bad = check_http(f"http://127.0.0.1:{port}/down", 3)
        assert not bad.ok and bad.error == "HTTP 503"
    finally:
        srv.shutdown()
    assert not check_http("http://127.0.0.1:1/", 2).ok
    assert not check_http("file:///etc/passwd", 2).ok


def test_systems_pages_and_permissions(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "admin@firma.bg")
    tok = csrf_of(c, "/systems/new")
    r = c.post("/systems/save", data={"name": "Файлов сървър", "kind": "ping", "target": "127.0.0.1; rm -rf /",
                                      "interval_s": "60", "retries": "3", "timeout_s": "2", "enabled": "1",
                                      "priority": "P1", "csrf": tok}, follow_redirects=False)
    assert r.status_code == 400 and not s.monitors.all()
    r = c.post("/systems/save", data={"name": "Файлов сървър", "kind": "ping", "target": "127.0.0.1",
                                      "interval_s": "5", "retries": "99", "timeout_s": "2", "enabled": "1",
                                      "priority": "P1", "csrf": tok}, follow_redirects=False)
    mid = int(r.headers["location"].rsplit("/", 1)[1])
    m = s.monitors.get(mid)
    assert m["interval_s"] == 10 and m["retries"] == 10  # clamped
    assert c.post(f"/systems/{mid}/check", data={"csrf": tok}).status_code == 200
    assert s.monitors.get(mid)["status"] == "up"
    assert "Файлов сървър" in c.get("/systems").text
    assert c.get(f"/systems/{mid}").status_code == 200
    # technicians can look and re-check, not change
    t = TestClient(app)
    login(t, "tech@firma.bg")
    assert t.get("/systems").status_code == 200
    ttok = csrf_of(t, "/systems")
    assert t.post("/systems/save", data={"id": str(mid), "name": "x", "kind": "ping", "target": "1.1.1.1",
                                         "csrf": ttok}).status_code == 403
    assert t.post(f"/systems/{mid}/delete", data={"csrf": ttok}).status_code == 403
    # requesters do not see the tab
    rq = TestClient(app)
    login(rq, "ivan@firma.bg")
    assert rq.get("/systems").status_code == 403
    c.post(f"/systems/{mid}/delete", data={"csrf": tok})
    assert not s.monitors.all()
