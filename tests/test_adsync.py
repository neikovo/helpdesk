"""Employee dossier, stage 2 (task 48): AD sync (fake directory), folder access, alerts and their recipients."""
import re
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from helpdesk.adsync import effective_groups, filetime, parse_user, share_access
from test_helpdesk import app, csrf_of, login  # noqa: F401

BASE = "DC=firma,DC=local"


def ft(days: float) -> int:
    """FILETIME 'days' from now."""
    dt = datetime.now(timezone.utc) + timedelta(days=days)
    return int((dt - datetime(1601, 1, 1, tzinfo=timezone.utc)).total_seconds() * 10_000_000)


def g(name, member_of=()):
    return {"dn": f"CN={name},OU=Groups,{BASE}", "name": name, "member_of": [f"CN={m},OU=Groups,{BASE}" for m in member_of]}


def user(sam, groups=(), disabled=False, locked=False, pwd_days=60.5, acct_days=None, logon_days=-1, mail=""):
    raw = {"sAMAccountName": [sam.encode()], "userPrincipalName": [f"{sam}@firma.local".encode()],
           "displayName": [sam.title().encode()], "mail": [mail.encode()] if mail else [],
           "whenCreated": [b"20261101090000.0Z"], "userAccountControl": [str(512 | (2 if disabled else 0)).encode()],
           "msDS-User-Account-Control-Computed": [b"16" if locked else b"0"],
           "msDS-UserPasswordExpiryTimeComputed": [str(ft(pwd_days)).encode()],
           "pwdLastSet": [str(ft(-30)).encode()], "lastLogonTimestamp": [str(ft(logon_days)).encode()],
           "accountExpires": [str(ft(acct_days) if acct_days is not None else 0x7FFFFFFFFFFFFFFF).encode()],
           "memberOf": [f"CN={x},OU=Groups,{BASE}".encode() for x in groups]}
    return parse_user(raw, f"CN={sam},OU=Finance,OU=Staff,{BASE}")


GROUPS = [g("GG_Finance", ["DL_Share_Finance_RW", "DL_Share_Common_RO", "APP_Accounting"]),
          g("DL_Share_Finance_RW"), g("DL_Share_Common_RO"), g("APP_Accounting"), g("DL_Share_Common_RW"),
          g("DL_Share_Broken"), g("Domain Admins"), g("VPN_Users")]


def setup(app, users):  # noqa: F811
    s = app.state.services
    s.adsync.fetcher = lambda: {"users": users, "groups": GROUPS}
    s.cfg.raw["ldap"].update({"server": "ldap://dc", "domain": "firma.local", "base_dn": BASE})
    return s


def employee(c, **kw):
    tok = csrf_of(c, "/dossiers")
    data = {"name": "Иван Петров", "email": "ivan@firma.bg", "department": "Финанси", "csrf": tok, **kw}
    r = c.post("/dossiers/save", data=data, follow_redirects=False)
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_parsing_nested_groups_and_folder_convention():
    assert filetime(0) is None and filetime(0x7FFFFFFFFFFFFFFF) is None
    assert filetime(ft(1))[:4] == str((datetime.now(timezone.utc) + timedelta(days=1)).year)
    u = user("ivan", ["GG_Finance", "VPN_Users"], disabled=True, locked=True)
    assert u["disabled"] and u["locked"] and u["sam"] == "ivan" and u["expires"] is None
    by_dn = {x["dn"].lower(): x for x in GROUPS}
    eff = effective_groups(u["member_of"], by_dn)
    assert {"GG_Finance", "DL_Share_Finance_RW", "DL_Share_Common_RO", "APP_Accounting", "VPN_Users"} == set(eff)
    acc, odd = share_access(eff + ["DL_Share_Broken", "DL_Share_Common_RW"], "DL_Share_")
    assert acc == {"Finance": "rw", "Common": "rw"} and odd == ["DL_Share_Broken"]  # write wins over read
    never = parse_user({"sAMAccountName": [b"svc"], "userAccountControl": [str(512 | 0x10000).encode()],
                        "msDS-UserPasswordExpiryTimeComputed": [b"9223372036854775807"]}, "CN=svc," + BASE)
    assert never["pwd_never"] and never["pwd_expires"] is None


def test_sync_dossier_view_history_and_report(app):  # noqa: F811
    s = setup(app, [user("ivan", ["GG_Finance"]), user("old", ["Domain Admins"]), user("svc", [], logon_days=-200)])
    c = TestClient(app)
    login(c, "admin@firma.bg")
    e = employee(c)  # linked to the helpdesk user ivan (username "ivan")
    gone = employee(c, name="Стар служител", email="", ad_username="FIRMA\\old", status="left")
    st = s.adsync.run()
    assert st["ok"] and st["users"] == 3
    page = c.get(f"/dossiers/{e}").text
    assert "DL_Share_Finance_RW" in page and "Finance" in page and "Common" in page
    acc = s.adsync.account_for(s.dossier.employee(e))
    assert acc["pwd_days"] in (59, 60) and not acc["disabled"]
    # a change in AD is recorded in the dossier history
    s.adsync.fetcher = lambda: {"users": [user("ivan", ["VPN_Users"], disabled=True), user("old", ["Domain Admins"]),
                                          user("svc", [], logon_days=-200)], "groups": GROUPS}
    s.adsync.run()
    h = [x["details"] for x in s.dossier.history(e) if x["action"] == "ad_change"][0]
    assert "+ VPN_Users" in h and "DL_Share_Finance_RW" in h and "забранен" in h
    rep = s.adsync.report()
    assert [i["a"]["sam"] for i in rep["left_active"]] == ["old"]
    assert [i["a"]["sam"] for i in rep["disabled"]] == ["ivan"]
    assert [i["a"]["sam"] for i in rep["no_dossier"]] == ["svc"]
    assert [i["a"]["sam"] for i in rep["inactive"]] == ["svc"]
    assert "Domain Admins" not in str([i["groups"] for i in rep["privileged"]])  # 'old' has left: not listed again
    r = c.get("/dossiers/ad")
    assert r.status_code == 200 and "old" in r.text and "svc" in r.text
    assert "акаунтът в AD е активен" in c.get(f"/dossiers/{gone}").text


def test_manual_folder_access_and_register(app):  # noqa: F811
    s = setup(app, [user("ivan", ["GG_Finance"])])
    c = TestClient(app)
    login(c, "admin@firma.bg")
    e = employee(c)
    s.adsync.run()
    tok = csrf_of(c, "/dossiers")
    c.post(f"/dossiers/{e}/folders", data={"share": "HR", "access": "ro", "notes": "временно", "csrf": tok})
    c.post("/dossiers/folders/save", data={"name": "Finance", "path": r"\\srv\Finance", "owner": "Мария",
                                           "backup": "всяка нощ", "csrf": tok})
    rows = {r["folder"]: r for r in s.adsync.folder_access(s.dossier.employee(e), s.adsync.account_for(s.dossier.employee(e)))}
    assert rows["HR"]["access"] == "ro" and rows["HR"]["manual"] and not rows["HR"]["via"]
    assert rows["Finance"]["share"]["path"] == r"\\srv\Finance" and rows["Finance"]["via"] == ["DL_Share_Finance_RW"]
    page = c.get("/dossiers/folders").text
    assert "HR" in page and "Иван Петров" in page and r"\\srv\Finance" in page
    mid = s.db.one("SELECT id FROM employee_shares")["id"]
    c.post(f"/dossiers/{e}/folders/{mid}/delete", data={"csrf": tok})
    assert not s.db.one("SELECT 1 FROM employee_shares")
    assert {x["action"] for x in s.dossier.history(e)} >= {"folder_access"}


def outbox(s, to):
    return s.db.all("SELECT * FROM outbox WHERE to_addr=? ORDER BY id", (to,))


def test_alerts_recipients_steps_and_no_repeats(app):  # noqa: F811
    s = setup(app, [user("ivan", pwd_days=6.5, locked=True), user("maria", acct_days=0.5, mail="maria@firma.bg")])
    c = TestClient(app)
    login(c, "admin@firma.bg")
    boss = employee(c, name="Мария", email="maria@firma.bg", ad_username="maria")
    employee(c, manager_id=str(boss))
    tok = csrf_of(c, "/dossiers/settings")
    data = {"it_emails": "it@firma.bg; sec@firma.bg", "csrf": tok, "locked:it": "1", "pwd_expiring:employee": "1",
            "pwd_expiring:manager": "1", "account_expiring:it": "1"}
    c.post("/dossiers/settings/notify", data=data)
    assert s.cfg["dossier_notify"]["it_emails"] == ["it@firma.bg", "sec@firma.bg"]
    s.adsync.run()
    ivan = [m["subject"] for m in outbox(s, "ivan@firma.bg")]
    assert ivan == ["Паролата ви изтича след 6 дни"]  # only the nearest step (7), not 14 as well
    assert any("Паролата изтича скоро" in m["subject"] for m in outbox(s, "maria@firma.bg"))  # as the manager
    it = [m["subject"] for m in outbox(s, "it@firma.bg")]
    assert any("заключен" in x for x in it) and any("Акаунтът изтича скоро" in x for x in it)
    assert not any("Паролата" in x for x in it)  # IT is not ticked for passwords
    # the next sync sends nothing new
    before = s.db.one("SELECT COUNT(*) n FROM outbox")["n"]
    s.adsync.run()
    assert s.db.one("SELECT COUNT(*) n FROM outbox")["n"] == before
    # three days later the next step (3 days) reminds again; unlocking and locking again alerts again
    s.adsync.fetcher = lambda: {"users": [user("ivan", pwd_days=2.5), user("maria", acct_days=0.5)], "groups": GROUPS}
    s.adsync.run()
    assert [m["subject"] for m in outbox(s, "ivan@firma.bg")][-1] == "Паролата ви изтича след 2 дни"
    s.adsync.fetcher = lambda: {"users": [user("ivan", pwd_days=2.5, locked=True), user("maria", acct_days=0.5)],
                                "groups": GROUPS}
    s.adsync.run()
    assert sum("заключен" in m["subject"] for m in outbox(s, "it@firma.bg")) == 2


def test_settings_page_saves_encrypted_password_and_failed_sync_is_reported(app):  # noqa: F811
    s = app.state.services
    c = TestClient(app)
    login(c, "admin@firma.bg")
    tok = csrf_of(c, "/dossiers/settings")
    c.post("/dossiers/settings/ad", data={"enabled": "1", "bind_user": "svc-helpdesk", "bind_password": "S3cret!",
                                          "sync_hour": "5", "share_prefix": "DL_Share_", "inactive_days": "45",
                                          "pwd_warn_days": "10, 5,1", "account_warn_days": "x", "csrf": tok})
    conf = s.cfg["adsync"]
    assert conf["enabled"] and conf["sync_hour"] == 5 and conf["pwd_warn_days"] == [10, 5, 1]
    assert conf["account_warn_days"] == [14, 7, 1] and conf["bind_password"] == "S3cret!"
    stored = s.db.one("SELECT value FROM settings WHERE key='section:adsync'")["value"]
    assert "S3cret!" not in stored  # kept encrypted
    # an empty password field keeps the saved one
    c.post("/dossiers/settings/ad", data={"bind_user": "svc-helpdesk", "bind_password": "", "csrf": tok})
    assert s.cfg["adsync"]["bind_password"] == "S3cret!"
    # no AD server: the sync fails cleanly and says so
    s.cfg.raw["ldap"]["server"] = ""
    r = c.post("/dossiers/ad/sync", data={"csrf": tok})
    assert "не успя" in r.text or s.adsync.status()["ok"] is False
    assert s.adsync.status()["ok"] is False
    # only administrators see the settings; IT staff with the dossier right do not
    tech = s.auth.find_by_email("tech@firma.bg")
    s.db.run("UPDATE users SET dossier_access=1 WHERE id=?", (tech["id"],))
    ct = TestClient(app)
    login(ct, "tech@firma.bg")
    assert ct.get("/dossiers/ad").status_code == 200
    assert ct.get("/dossiers/settings").status_code == 403


def test_new_pages_in_english(app):  # noqa: F811
    s = setup(app, [user("ivan", ["GG_Finance", "DL_Share_Broken"], pwd_days=3)])
    s.db.run("UPDATE users SET name='Staff'")
    s.cfg.raw["records"]["required_docs"] = ["IT rules"]  # the list is data (set by the administrator)
    c = TestClient(app)
    login(c, "admin@firma.bg")
    c.get("/lang/en?next=/")
    e = employee(c, name="Ivan", department="Finance")
    s.adsync.run()
    for path in ["/dossiers/ad", "/dossiers/folders", "/dossiers/settings", f"/dossiers/{e}"]:
        html = c.get(path).text
        html = re.sub(r"(?is)<(script|style|textarea)[^>]*>.*?</\1>", "", html)
        text = re.sub(r"(?s)<[^>]+>", " ", html).replace("Български", "")
        assert not re.search("[А-Яа-я]", text), (path, re.findall(r"\S*[А-Яа-я]\S*", text)[:10])
