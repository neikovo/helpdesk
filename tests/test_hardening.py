"""Security hardening (review 2026-12): attachments, agent identity, AD roles, sessions, headers, limits, mail."""
from fastapi.testclient import TestClient

from test_helpdesk import app, csrf_of, login  # noqa: F401

SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


def new_ticket_with(c, name, data, ctype):
    tok = csrf_of(c)
    r = c.post("/tickets/new", data={"subject": "x", "csrf": tok}, files=[("files", (name, data, ctype))],
               follow_redirects=False)
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_attachment_type_comes_from_extension_not_sender(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "ivan@firma.bg")
    tid = new_ticket_with(c, "shot.png", SVG, "image/svg+xml; charset=utf-8")
    att = s.db.one("SELECT * FROM attachments WHERE ticket_id=?", (tid,))
    assert att["content_type"] == "image/png"
    # an old row that still carries the sender's type is not trusted either
    s.db.run("UPDATE attachments SET content_type='image/svg+xml; x=1' WHERE id=?", (att["id"],))
    r = c.get(f"/attachments/{att['id']}")
    assert r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]
    # anything that is not a plain picture is a download
    tid2 = new_ticket_with(c, "notes.txt", b"hello", "text/html")
    att2 = s.db.one("SELECT * FROM attachments WHERE ticket_id=?", (tid2,))
    r = c.get(f"/attachments/{att2['id']}")
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith("attachment")


def enroll(c):
    return c.post("/api/agent/enroll", json={"enrollment_key": "k", "hostname": "PC"}).json()["device_token"]


def test_agent_never_changes_existing_accounts(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    dev = enroll(c)
    h = {"Authorization": f"Bearer {dev}"}
    admin = s.auth.find_by_email("admin@firma.bg")
    r = c.post("/api/agent/tickets", headers=h,
               data={"subject": "hi", "username": "FIRMA\\mallory", "email": "admin@firma.bg", "phone": "0888"})
    assert r.status_code == 200
    assert s.auth.get_user(admin["id"])["username"] is None  # admin account untouched
    t = s.tickets.get(r.json()["id"])
    u = s.auth.get_user(t["requester_id"])
    assert u["username"] == "mallory" and u["email"] is None and u["id"] != admin["id"] and u["role"] == "requester"
    assert "0888" in t["description"]
    # an existing user's details are not overwritten from the PC
    ivan = s.auth.find_by_username("ivan")
    c.post("/api/agent/tickets", headers=h, data={"subject": "x", "username": "ivan", "phone": "123"})
    assert s.auth.get_user(ivan["id"])["phone"] == (ivan["phone"] or "")


def test_agent_ticket_marked_unverified_for_it(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    r = c.post("/api/agent/tickets", headers={"Authorization": f"Bearer {enroll(c)}"},
               data={"subject": "reset my password", "username": "ivan"})
    tid = r.json()["id"]
    ct = TestClient(app)
    login(ct, "tech@firma.bg")
    assert "не е потвърден с парола" in ct.get(f"/tickets/{tid}").text
    ci = TestClient(app)
    login(ci, "ivan@firma.bg")
    assert "не е потвърден с парола" not in ci.get(f"/tickets/{tid}").text
    assert s.tickets.get(tid)["source"] == "agent"


def test_directory_login_cannot_take_local_admin_and_groups_decide_role(app):  # noqa: F811
    s = app.state.services
    a = s.auth
    admin = a.find_by_email("admin@firma.bg")
    s.db.run("UPDATE users SET username='mallory' WHERE id=?", (admin["id"],))  # even if a name got attached
    assert a.upsert_directory_user(username="mallory", name="M", email="m@firma.bg", role=None) is None
    assert a.get_user(admin["id"])["source"] == "local"

    s.cfg.raw["ldap"].update({"agent_group_dn": "CN=IT,DC=f", "admin_group_dn": "CN=Adm,DC=f"})
    assert a.role_from_groups(["cn=it,dc=f"]) == "agent"
    assert a.role_from_groups(["CN=Adm,DC=f", "CN=IT,DC=f"]) == "admin"
    assert a.role_from_groups(["CN=Other,DC=f"]) == "requester"
    # an IT member taken out of the group loses the role at the next AD sign-in
    u = a.upsert_directory_user(username="petar", name="Petar", email="petar@firma.bg", role="agent")
    assert u["role"] == "agent"
    u2 = a.upsert_directory_user(username="petar", name="Petar", email="petar@firma.bg",
                                 role=a.role_from_groups([]))
    assert u2["role"] == "requester" and u2["session_ver"] > u["session_ver"]
    # without configured groups the role set on the Users page stays
    s.cfg.raw["ldap"].update({"agent_group_dn": "", "admin_group_dn": ""})
    assert a.role_from_groups([]) is None


def replay(app, cookie):
    c = TestClient(app)
    c.cookies.set("helpdesk_session", cookie)
    return c.get("/tickets", follow_redirects=False).status_code


def test_old_session_cookies_stop_working(app):  # noqa: F811
    s = app.state.services
    ivan = s.auth.find_by_username("ivan")
    # sign-out ends the session everywhere
    c = TestClient(app)
    login(c, "ivan@firma.bg")
    cookie = c.cookies.get("helpdesk_session")
    assert replay(app, cookie) == 200
    c.post("/logout", data={"csrf": csrf_of(c)})
    assert replay(app, cookie) == 303
    # password change
    c = TestClient(app)
    login(c, "ivan@firma.bg")
    cookie = c.cookies.get("helpdesk_session")
    s.auth.set_password(ivan["id"], "pw")
    assert replay(app, cookie) == 303
    # role change by an administrator
    c = TestClient(app)
    login(c, "tech@firma.bg")
    cookie = c.cookies.get("helpdesk_session")
    ca = TestClient(app)
    login(ca, "admin@firma.bg")
    tech = s.auth.find_by_email("tech@firma.bg")
    ca.post(f"/admin/users/{tech['id']}", data={"role": "requester", "active": "1", "csrf": csrf_of(ca, "/admin/users")})
    assert replay(app, cookie) == 303
    # an administrator changing their own password stays signed in here
    me = s.auth.find_by_email("admin@firma.bg")
    ca.post(f"/admin/users/{me['id']}", data={"role": "admin", "active": "1", "password": "pw",
                                              "csrf": csrf_of(ca, "/admin/users")})
    assert ca.get("/admin/users", follow_redirects=False).status_code == 200


def test_security_headers(app):  # noqa: F811
    r = TestClient(app).get("/login")
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["referrer-policy"] == "same-origin"
    assert "strict-transport-security" not in r.headers  # only over HTTPS
    assert "max-age=43200" in r.headers["set-cookie"].lower()
    rs = TestClient(app, base_url="https://testserver").get("/login")
    assert "max-age=" in rs.headers["strict-transport-security"]


def test_request_size_limits(app):  # noqa: F811
    big = b"a" * (2 * 1024 * 1024)
    c = TestClient(app)
    # not signed in: 1 MB
    assert c.post("/login", content=big, headers={"content-type": "application/x-www-form-urlencoded"}
                  ).status_code == 413

    def chunks():  # no Content-Length at all
        for _ in range(4):
            yield b"a" * (512 * 1024)
    assert c.post("/login", content=chunks(), headers={"content-type": "application/x-www-form-urlencoded"}
                  ).status_code == 413
    assert c.post("/api/agent/tickets", content=big, headers={"Authorization": "Bearer nope"}).status_code == 413
    # signed-in users can still attach normal files
    login(c, "ivan@firma.bg")
    tid = new_ticket_with(c, "big.png", PNG + big, "image/png")
    assert app.state.services.db.one("SELECT 1 FROM attachments WHERE ticket_id=?", (tid,))


def mail(frm, subject, msg_id):
    return (f"From: {frm}\r\nTo: helpdesk@firma.bg\r\nSubject: {subject}\r\nMessage-ID: <{msg_id}>\r\n\r\n"
            "Please log in at https://evil.example").encode()


def test_staff_mail_reply_is_internal_unless_trusted(app):  # noqa: F811
    s = app.state.services
    ivan = s.auth.find_by_username("ivan")
    t = s.tickets.create(requester_id=ivan["id"], subject="printer")
    before = s.db.one("SELECT COUNT(*) n FROM outbox WHERE to_addr='ivan@firma.bg'")["n"]
    res = s.intake.handle_message(mail("Tech <tech@firma.bg>", f"Re: [{t['number']}]", "m1@x"))
    assert res == f"note:{t['id']}"
    c = s.db.one("SELECT * FROM comments WHERE ticket_id=? ORDER BY id DESC", (t["id"],))
    assert c["internal"] == 1 and "не е потвърден" in c["body"]
    assert s.db.one("SELECT COUNT(*) n FROM outbox WHERE to_addr='ivan@firma.bg'")["n"] == before
    # the requester's own reply is still a normal comment
    assert s.intake.handle_message(mail("ivan@firma.bg", f"Re: [{t['number']}]", "m2@x")) == f"comment:{t['id']}"
    # trusted mail server: IT replies by e-mail go to the requester again
    s.cfg.raw["imap"]["trust_staff_mail"] = True
    assert s.intake.handle_message(mail("tech@firma.bg", f"Re: [{t['number']}]", "m3@x")) == f"comment:{t['id']}"
