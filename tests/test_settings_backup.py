"""Tasks 36 (mail settings from the web) and 37 (backups)."""
import io
import smtplib
import zipfile

from fastapi.testclient import TestClient

from test_helpdesk import app, csrf_of, login  # noqa: F401


def admin_client(app):  # noqa: F811
    c = TestClient(app)
    login(c, "admin@firma.bg")
    return c, csrf_of(c, "/admin/settings")


# ---- 36 ------------------------------------------------------------------------------------

def test_smtp_settings_saved_encrypted(app):  # noqa: F811
    s = app.state.services
    c, tok = admin_client(app)
    c.post("/admin/settings/smtp", data={"enabled": "1", "host": "smtp.firma.bg", "port": "465", "security": "ssl",
                                         "username": "helpdesk", "password": "S3cret!", "from_addr": "hd@firma.bg",
                                         "from_name": "HD", "csrf": tok})
    smtp = s.cfg["smtp"]
    assert smtp["enabled"] and smtp["host"] == "smtp.firma.bg" and smtp["port"] == 465
    assert smtp["password"] == "S3cret!" and s.mailer.security() == "ssl"
    raw = s.db.one("SELECT value FROM settings WHERE key='section:smtp'")["value"]
    assert "S3cret!" not in raw and '"enc:' in raw
    # empty password field keeps the saved one; the page never shows it
    c.post("/admin/settings/smtp", data={"enabled": "1", "host": "smtp2.firma.bg", "port": "587",
                                         "security": "starttls", "password": "", "csrf": tok})
    assert s.cfg["smtp"]["password"] == "S3cret!" and s.cfg["smtp"]["host"] == "smtp2.firma.bg"
    page = c.get("/admin/settings").text
    assert "S3cret!" not in page and "smtp2.firma.bg" in page
    # settings survive a restart (new Services on the same database)
    from helpdesk.app import Services
    assert Services(s.cfg).cfg["smtp"]["password"] == "S3cret!"
    c.post("/admin/settings/smtp", data={"host": "smtp2.firma.bg", "port": "587", "security": "starttls",
                                         "clear_password": "1", "csrf": tok})
    assert s.cfg["smtp"]["password"] == "" and not s.cfg["smtp"]["enabled"]


def test_smtp_test_mail(app, monkeypatch):  # noqa: F811
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None, **kw):
            self.host, self.port = host, port

        def starttls(self, context=None):
            sent.append("starttls")

        def login(self, u, p):
            sent.append(("login", u, p))

        def send_message(self, msg):
            sent.append(("to", msg["To"], msg["Subject"]))

        def quit(self):
            pass

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    c, tok = admin_client(app)
    r = c.post("/admin/settings/smtp", data={"enabled": "1", "host": "smtp.firma.bg", "port": "587",
                                             "security": "starttls", "username": "hd", "password": "pw1",
                                             "action": "test", "test_to": "me@firma.bg", "csrf": tok})
    assert "starttls" in sent and ("login", "hd", "pw1") in sent
    assert any(x[0] == "to" and x[1] == "me@firma.bg" for x in sent if isinstance(x, tuple))
    assert "Тестовото писмо е изпратено до me@firma.bg" in r.text


def test_smtp_and_imap_test_errors_are_shown(app):  # noqa: F811
    c, tok = admin_client(app)
    r = c.post("/admin/settings/smtp", data={"enabled": "1", "host": "127.0.0.1", "port": "1",
                                             "security": "none", "action": "test", "test_to": "x@firma.bg",
                                             "csrf": tok})
    assert "тестовото писмо не тръгна" in r.text
    r = c.post("/admin/settings/imap", data={"enabled": "1", "host": "127.0.0.1", "port": "1", "folder": "INBOX",
                                             "poll_seconds": "5", "action": "test", "csrf": tok})
    assert "връзката не успя" in r.text
    assert app.state.services.cfg["imap"]["poll_seconds"] == 15  # clamped


def test_settings_admin_only(app):  # noqa: F811
    c = TestClient(app)
    login(c, "tech@firma.bg")
    assert c.get("/admin/settings").status_code == 403
    assert c.get("/admin/backup").status_code == 403


# ---- 37 ------------------------------------------------------------------------------------

def test_backup_create_restore_roundtrip(app):  # noqa: F811
    s = app.state.services
    ivan = s.auth.find_by_email("ivan@firma.bg")
    t1 = s.tickets.create(requester_id=ivan["id"], subject="преди бекъпа")
    s.tickets.add_attachment(t1["id"], "a.txt", b"hello")
    c, tok = admin_client(app)
    c.post("/admin/backup/run", data={"csrf": tok})
    backups = s.backup.list()
    assert len(backups) == 1 and backups[0]["manifest"]["counts"]["tickets"] == 1
    name = backups[0]["name"]
    with zipfile.ZipFile(s.backup.path_of(name)) as z:
        assert "helpdesk.db" in z.namelist() and any(n.startswith("uploads/") for n in z.namelist())

    # changes after the backup
    s.tickets.create(requester_id=ivan["id"], subject="след бекъпа")
    for f in s.cfg.upload_dir.iterdir():
        f.unlink()
    # restore needs the confirmation
    c.post(f"/admin/backup/restore/{name}", data={"csrf": tok})
    assert s.db.one("SELECT COUNT(*) n FROM tickets")["n"] == 2
    c.post(f"/admin/backup/restore/{name}", data={"csrf": tok, "confirm": "yes"})
    assert [r["subject"] for r in s.db.all("SELECT subject FROM tickets")] == ["преди бекъпа"]
    assert len(list(s.cfg.upload_dir.iterdir())) == 1
    kinds = sorted(b["kind"] for b in s.backup.list())
    assert kinds == ["before-restore", "manual"]
    assert c.get("/admin/backup").status_code == 200  # still signed in
    # download
    r = c.get(f"/admin/backup/download/{name}")
    assert r.status_code == 200 and r.content[:2] == b"PK"


def test_backup_names_are_checked(app):  # noqa: F811
    c, tok = admin_client(app)
    for bad in ["..%2F..%2Fhelpdesk.db", "secret.key", "helpdesk-20260101-000000.zip"]:
        assert c.get(f"/admin/backup/download/{bad}").status_code == 404
    assert c.post("/admin/backup/delete/secret.key", data={"csrf": tok}).status_code == 404


def test_upload_rejects_non_backups(app):  # noqa: F811
    s = app.state.services
    c, tok = admin_client(app)
    c.post("/admin/backup/upload", data={"csrf": tok}, files={"file": ("x.zip", b"not a zip", "application/zip")})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("helpdesk.db", b"garbage")
    c.post("/admin/backup/upload", data={"csrf": tok}, files={"file": ("y.zip", buf.getvalue(), "application/zip")})
    assert s.backup.list() == []
    # a real backup uploads fine
    name = s.backup.create()
    data = s.backup.path_of(name).read_bytes()
    s.backup.delete(name)
    c.post("/admin/backup/upload", data={"csrf": tok}, files={"file": ("z.zip", data, "application/zip")})
    assert [b["kind"] for b in s.backup.list()] == ["uploaded"]


def test_backup_settings_schedule_and_retention(app):  # noqa: F811
    s = app.state.services
    c, tok = admin_client(app)
    c.post("/admin/backup/settings", data={"enabled": "1", "time": "25:00", "keep": "3", "csrf": tok})
    assert not s.cfg["backup"]["enabled"]  # invalid time rejected
    c.post("/admin/backup/settings", data={"enabled": "1", "time": "00:00", "keep": "3", "include_uploads": "1",
                                           "csrf": tok})
    assert s.cfg["backup"]["enabled"] and s.cfg["backup"]["keep"] == 3
    assert s.backup.maybe_run_scheduled()           # due (00:00 has passed)
    assert s.backup.maybe_run_scheduled() is None    # only once a day
    import time
    for _ in range(4):
        s.backup.create()
        time.sleep(0)  # names differ by second; create() waits if needed
    s.backup.prune()
    assert len(s.backup.list()) == 3


def test_unusable_backup_folder_is_refused(app, tmp_path):  # noqa: F811
    s = app.state.services
    blocker = tmp_path / "file-not-folder"
    blocker.write_text("x")
    c, tok = admin_client(app)
    r = c.post("/admin/backup/settings", data={"time": "02:00", "keep": "5", "folder": str(blocker), "csrf": tok})
    assert s.cfg["backup"]["folder"] == ""  # previous value kept
    assert "Папката не може да се използва" in r.text
