"""Employee dossier, stage 2 (task 48): read-only Active Directory sync, folder access and AD alerts.

Once a night (and on demand) the user accounts and groups are read from AD with a read-only service account.
Nothing is ever written to AD. From the result the dossier shows the account state, the effective groups
(nested included) and folder access by the naming convention DL_Share_<folder>_RW / _RO - plus access entered
by hand. After every sync the accounts of the employees are checked (disabled, locked out, password or account
about to expire, left but still active, unused) and mails go to whoever is chosen for each kind of alert.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from .db import Database, iso, now, parse
from .i18n import N_, gettext

log = logging.getLogger("helpdesk.adsync")

FILETIME_NEVER = (0, 0x7FFFFFFFFFFFFFFF)
UAC_DISABLED, UAC_PWD_NEVER = 0x2, 0x10000
UACC_LOCKOUT, UACC_PWD_EXPIRED = 0x10, 0x800000
PRIVILEGED = {"domain admins", "enterprise admins", "schema admins", "administrators", "account operators",
              "backup operators", "server operators", "print operators", "group policy creator owners",
              "dnsadmins"}
USER_ATTRS = ["sAMAccountName", "userPrincipalName", "mail", "displayName", "whenCreated", "accountExpires",
              "pwdLastSet", "lastLogonTimestamp", "userAccountControl", "msDS-User-Account-Control-Computed",
              "msDS-UserPasswordExpiryTimeComputed", "memberOf"]

# alert kind -> (label, default recipients)
ALERTS = {
    "disabled": (N_("Акаунтът е забранен"), {"it": True}),
    "locked": (N_("Акаунтът е заключен"), {"it": True}),
    "pwd_expiring": (N_("Паролата изтича скоро"), {"it": False, "employee": True}),
    "pwd_expired": (N_("Паролата е изтекла"), {"it": True, "employee": True}),
    "account_expiring": (N_("Акаунтът изтича скоро"), {"it": True, "manager": True}),
    "left_active": (N_("Напуснал служител с активен акаунт"), {"it": True}),
    "inactive": (N_("Акаунтът не е ползван дълго"), {"it": True}),
}
RECIPIENTS = {"it": N_("ИТ (адресите по-горе)"), "employee": N_("Служителят"), "manager": N_("Прекият ръководител")}


# ---- parsing raw AD values -------------------------------------------------------------------

def _first(raw: dict, name: str) -> bytes | None:
    for k, v in raw.items():
        if k.lower() == name.lower():
            return v[0] if v else None
    return None


def _all(raw: dict, name: str) -> list[str]:
    for k, v in raw.items():
        if k.lower() == name.lower():
            return [x.decode("utf-8", "replace") if isinstance(x, bytes) else str(x) for x in v]
    return []


def _text(raw, name) -> str:
    v = _first(raw, name)
    return (v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)) if v is not None else ""


def _int(raw, name) -> int | None:
    t = _text(raw, name).strip()
    try:
        return int(t) if t else None
    except ValueError:
        return None


def filetime(value: int | None) -> str | None:
    """AD FILETIME (100 ns since 1601) -> UTC ISO; 0 / 'never' -> None."""
    if value is None or value in FILETIME_NEVER or value < 0:
        return None
    try:
        dt = datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=value // 10)
    except OverflowError:
        return None
    return iso(dt.replace(microsecond=0))


def gentime(text: str) -> str | None:
    """Generalized time '20261201101112.0Z' -> UTC ISO."""
    try:
        return iso(datetime.strptime(text[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc))
    except ValueError:
        return None


def parse_user(raw: dict, dn: str) -> dict | None:
    sam = _text(raw, "sAMAccountName")
    if not sam:
        return None
    uac = _int(raw, "userAccountControl") or 0
    uacc = _int(raw, "msDS-User-Account-Control-Computed") or 0
    pwd_never = bool(uac & UAC_PWD_NEVER)
    return {
        "sam": sam, "dn": dn, "upn": _text(raw, "userPrincipalName"), "mail": _text(raw, "mail"),
        "display_name": _text(raw, "displayName"), "created": gentime(_text(raw, "whenCreated")),
        "expires": filetime(_int(raw, "accountExpires")), "pwd_last_set": filetime(_int(raw, "pwdLastSet")),
        "pwd_expires": None if pwd_never else filetime(_int(raw, "msDS-UserPasswordExpiryTimeComputed")),
        "pwd_never": pwd_never, "disabled": bool(uac & UAC_DISABLED), "locked": bool(uacc & UACC_LOCKOUT),
        "last_logon": filetime(_int(raw, "lastLogonTimestamp")), "member_of": _all(raw, "memberOf"),
    }


def parse_group(raw: dict, dn: str) -> dict:
    name = _text(raw, "sAMAccountName") or _text(raw, "cn") or dn.split(",")[0].split("=", 1)[-1]
    return {"dn": dn, "name": name, "member_of": _all(raw, "memberOf")}


def ou_of(dn: str) -> str:
    """'CN=Ivan,OU=Finance,OU=Staff,DC=firma,DC=local' -> 'Staff / Finance'."""
    parts = [p.split("=", 1)[1] for p in dn.split(",") if p.upper().startswith("OU=")]
    return " / ".join(reversed(parts))


def effective_groups(member_of: list[str], groups_by_dn: dict) -> list[str]:
    """Names of all groups the account is in, directly or through nested groups."""
    seen, out, todo = set(), [], [d.lower() for d in member_of]
    while todo:
        dn = todo.pop()
        if dn in seen:
            continue
        seen.add(dn)
        g = groups_by_dn.get(dn)
        out.append(g["name"] if g else dn.split(",")[0].split("=", 1)[-1])
        if g:
            todo += [d.lower() for d in g["member_of"]]
    return sorted(set(out), key=str.lower)


def share_access(groups: list[str], prefix: str) -> tuple[dict, list[str]]:
    """({folder: 'rw'|'ro', ...}, [groups with the prefix that do not follow the convention])."""
    access, odd = {}, []
    p = (prefix or "").lower()
    for g in groups:
        if not p or not g.lower().startswith(p):
            continue
        rest = g[len(prefix):]
        folder, _, right = rest.rpartition("_")
        right = right.lower()
        if not folder or right not in ("rw", "ro"):
            odd.append(g)
            continue
        if access.get(folder) != "rw":  # write wins over read
            access[folder] = right
    return access, odd


class ADSync:
    def __init__(self, cfg, db: Database, mailer, settings, audit):
        self.cfg = cfg
        self.db = db
        self.mailer = mailer
        self.settings = settings
        self.audit = audit
        self.fetcher = self.fetch_ldap  # replaced in tests

    @property
    def conf(self) -> dict:
        return self.cfg["adsync"]

    # ---- reading AD ------------------------------------------------------------------------

    def connect(self):
        import ldap3
        c, a = self.cfg["ldap"], self.conf
        if not c.get("server") or not a.get("bind_user"):
            raise RuntimeError("AD server ([ldap] server) or service account is not set")
        user = a["bind_user"].strip()
        if "@" not in user and "\\" not in user and "=" not in user and c.get("domain"):
            user = f"{user}@{c['domain']}"
        server = ldap3.Server(c["server"], use_ssl=bool(c.get("use_ssl")), get_info=ldap3.NONE, connect_timeout=8)
        conn = ldap3.Connection(server, user=user, password=a.get("bind_password") or "", read_only=True,
                                receive_timeout=60, raise_exceptions=False)
        if not conn.bind():
            raise RuntimeError(f"AD sign-in of the service account failed: {conn.result.get('description', '')}")
        return conn

    def fetch_ldap(self) -> dict:
        c = self.cfg["ldap"]
        conn = self.connect()
        try:
            base = (self.conf.get("search_base") or c["base_dn"]).strip()
            users, groups = [], []
            for e in conn.extend.standard.paged_search(base, "(&(objectCategory=person)(objectClass=user))",
                                                       attributes=USER_ATTRS, paged_size=500, generator=True):
                if e.get("type") == "searchResEntry":
                    u = parse_user(e.get("raw_attributes") or {}, e["dn"])
                    if u:
                        users.append(u)
            for e in conn.extend.standard.paged_search(c["base_dn"], "(objectClass=group)",
                                                       attributes=["sAMAccountName", "cn", "memberOf"],
                                                       paged_size=500, generator=True):
                if e.get("type") == "searchResEntry":
                    groups.append(parse_group(e.get("raw_attributes") or {}, e["dn"]))
        finally:
            conn.unbind()
        return {"users": users, "groups": groups}

    def test_connection(self) -> str:
        """'' when the service account can sign in and read, else the error."""
        try:
            conn = self.connect()
            base = (self.conf.get("search_base") or self.cfg["ldap"]["base_dn"]).strip()
            conn.search(base, "(&(objectCategory=person)(objectClass=user))", attributes=["sAMAccountName"],
                        size_limit=1)
            conn.unbind()
            return ""
        except Exception as e:  # noqa: BLE001
            return str(e) or e.__class__.__name__

    # ---- sync ------------------------------------------------------------------------------

    def status(self) -> dict:
        row = self.db.one("SELECT value FROM settings WHERE key='adsync:status'")
        return json.loads(row["value"]) if row else {}

    def _set_status(self, st: dict) -> None:
        self.db.run("INSERT INTO settings (key, value) VALUES ('adsync:status', ?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(st, ensure_ascii=False),))

    def run(self) -> dict:
        """Read AD, store the result, record changes in the dossiers, send alerts. Returns the status."""
        started = now()
        try:
            data = self.fetcher()
        except Exception as e:  # noqa: BLE001
            log.warning("AD sync failed: %s", e)
            st = {"ts": iso(started), "ok": False, "error": str(e)[:500] or e.__class__.__name__}
            prev = self.status()
            if prev.get("last_ok"):
                st["last_ok"] = prev["last_ok"]
            self._set_status(st)
            return st
        changes = self.apply(data)
        sent = self.check_alerts()
        if getattr(self, "on_synced", None):
            self.on_synced()  # task 49: tick checklist items that AD now confirms
        st = {"ts": iso(started), "ok": True, "last_ok": iso(started), "users": len(data["users"]),
              "groups": len(data["groups"]), "changes": changes, "alerts": sent}
        self._set_status(st)
        log.info("AD sync: %s users, %s groups, %s changes, %s alerts", st["users"], st["groups"], changes, sent)
        return st

    def maybe_run(self) -> None:
        """Called by the background loop: once a day after the configured hour."""
        if not self.conf.get("enabled"):
            return
        from .sla_calendar import TZ
        local = datetime.now(TZ)
        if local.hour < int(self.conf.get("sync_hour") or 0):
            return
        last = self.status().get("ts")
        if last and parse(last).astimezone(TZ).date() == local.date():
            return
        self.run()

    def employee_sams(self) -> dict:
        """lower(sAMAccountName) -> employee row, for every dossier with a known AD account."""
        out = {}
        for e in self.db.all("SELECT e.*, COALESCE(NULLIF(e.ad_username,''), u.username) AS sam FROM employees e"
                             " LEFT JOIN users u ON u.id=e.user_id"):
            if e["sam"]:
                out[e["sam"].split("\\")[-1].lower()] = e
        return out

    def apply(self, data: dict) -> int:
        groups_by_dn = {g["dn"].lower(): g for g in data["groups"]}
        emps = self.employee_sams()
        old = {r["sam"].lower(): r for r in self.db.all("SELECT * FROM ad_accounts")}
        ts = iso(now())
        actor = {"id": None, "name": "AD"}
        changes = 0
        seen = set()
        for u in data["users"]:
            key = u["sam"].lower()
            seen.add(key)
            eff = effective_groups(u["member_of"], groups_by_dn)
            direct = sorted({(groups_by_dn.get(d.lower()) or {"name": d.split(",")[0].split("=", 1)[-1]})["name"]
                             for d in u["member_of"]}, key=str.lower)
            self.db.run(
                "INSERT INTO ad_accounts (sam, dn, upn, mail, display_name, created, expires, pwd_last_set,"
                " pwd_expires, pwd_never, disabled, locked, last_logon, groups_json, direct_json, seen_at, gone)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0) ON CONFLICT(sam) DO UPDATE SET dn=excluded.dn,"
                " upn=excluded.upn, mail=excluded.mail, display_name=excluded.display_name, created=excluded.created,"
                " expires=excluded.expires, pwd_last_set=excluded.pwd_last_set, pwd_expires=excluded.pwd_expires,"
                " pwd_never=excluded.pwd_never, disabled=excluded.disabled, locked=excluded.locked,"
                " last_logon=excluded.last_logon, groups_json=excluded.groups_json, direct_json=excluded.direct_json,"
                " seen_at=excluded.seen_at, gone=0",
                (u["sam"], u["dn"], u["upn"], u["mail"], u["display_name"], u["created"], u["expires"],
                 u["pwd_last_set"], u["pwd_expires"], int(u["pwd_never"]), int(u["disabled"]), int(u["locked"]),
                 u["last_logon"], json.dumps(eff, ensure_ascii=False), json.dumps(direct, ensure_ascii=False), ts))
            emp, before = emps.get(key), old.get(key)
            if not emp or not before:
                continue
            notes = []
            was = set(json.loads(before["groups_json"] or "[]"))
            added, removed = sorted(set(eff) - was, key=str.lower), sorted(was - set(eff), key=str.lower)
            if added:
                notes.append("+ " + ", ".join(added))
            if removed:
                notes.append("− " + ", ".join(removed))
            if bool(before["disabled"]) != u["disabled"]:
                notes.append("забранен" if u["disabled"] else "разрешен")
            if before["expires"] != u["expires"]:
                notes.append(f"изтича: {(u['expires'] or '—')[:10]}")
            if notes:
                changes += 1
                self.audit.add(actor, "ad_change", target=f"{emp['emp_no']} {u['sam']}", details="; ".join(notes),
                               employee_id=emp["id"])
        for key, r in old.items():
            if key not in seen and not r["gone"]:
                self.db.run("UPDATE ad_accounts SET gone=1 WHERE sam=?", (r["sam"],))
                emp = emps.get(key)
                if emp:
                    changes += 1
                    self.audit.add(actor, "ad_change", target=f"{emp['emp_no']} {r['sam']}",
                                   details="акаунтът вече не е в AD", employee_id=emp["id"])
        return changes

    # ---- what the dossier shows ------------------------------------------------------------

    def account_for(self, emp) -> dict | None:
        sam = (emp["ad_username"] or "").strip() if "ad_username" in emp.keys() else ""
        if not sam and emp["user_id"]:
            u = self.db.one("SELECT username FROM users WHERE id=?", (emp["user_id"],))
            sam = u["username"] if u and u["username"] else ""
        if not sam:
            return None
        r = self.db.one("SELECT * FROM ad_accounts WHERE sam=?", (sam.split("\\")[-1],))
        if not r:
            return {"sam": sam, "missing": True}
        d = dict(r)
        d["groups"] = json.loads(r["groups_json"] or "[]")
        d["direct"] = set(json.loads(r["direct_json"] or "[]"))
        d["pwd_days"] = self.days_left(r["pwd_expires"])
        d["acct_days"] = self.days_left(r["expires"])
        d["privileged"] = [g for g in d["groups"] if g.lower() in PRIVILEGED]
        return d

    @staticmethod
    def days_left(value: str | None) -> int | None:
        if not value:
            return None
        return int((parse(value) - now()).total_seconds() // 86400)

    def folder_access(self, emp, account: dict | None) -> list[dict]:
        """One row per folder: name, right, how (groups / by hand), register details."""
        rows: dict[str, dict] = {}
        if account and not account.get("missing"):
            prefix = self.conf.get("share_prefix") or ""
            for g in account["groups"]:
                acc, _odd = share_access([g], prefix)
                for folder, right in acc.items():
                    r = rows.setdefault(folder.lower(), {"folder": folder, "access": right, "via": [], "manual": []})
                    if right == "rw":
                        r["access"] = "rw"
                    r["via"].append(g)
        for m in self.db.all("SELECT * FROM employee_shares WHERE employee_id=? ORDER BY share", (emp["id"],)):
            r = rows.setdefault(m["share"].lower(), {"folder": m["share"], "access": m["access"], "via": [], "manual": []})
            if m["access"] == "rw":
                r["access"] = "rw"
            r["manual"].append(dict(m))
        reg = {s["name"].lower(): s for s in self.db.all("SELECT * FROM shares")}
        for r in rows.values():
            r["share"] = reg.get(r["folder"].lower())
        return sorted(rows.values(), key=lambda r: r["folder"].lower())

    def known_folders(self) -> list[str]:
        names = {r["name"] for r in self.db.all("SELECT name FROM shares")}
        prefix = self.conf.get("share_prefix") or ""
        for r in self.db.all("SELECT groups_json FROM ad_accounts WHERE gone=0"):
            acc, _ = share_access(json.loads(r["groups_json"] or "[]"), prefix)
            names.update(acc)
        names.update(r["share"] for r in self.db.all("SELECT DISTINCT share FROM employee_shares"))
        return sorted(names, key=str.lower)

    def folders_overview(self) -> list[dict]:
        """Every known folder with its register details and who has access (from AD and by hand)."""
        prefix = self.conf.get("share_prefix") or ""
        emps = self.employee_sams()
        out: dict[str, dict] = {}

        def row(name):
            return out.setdefault(name.lower(), {"name": name, "rw": [], "ro": [], "share": None})
        for r in self.db.all("SELECT sam, display_name, groups_json FROM ad_accounts WHERE gone=0"):
            acc, _ = share_access(json.loads(r["groups_json"] or "[]"), prefix)
            emp = emps.get(r["sam"].lower())
            who = {"name": emp["name"] if emp else (r["display_name"] or r["sam"]),
                   "emp_id": emp["id"] if emp else None, "manual": False}
            for folder, right in acc.items():
                row(folder)[right].append(who)
        for m in self.db.all("SELECT s.*, e.name FROM employee_shares s JOIN employees e ON e.id=s.employee_id"):
            row(m["share"])[m["access"] if m["access"] in ("rw", "ro") else "rw"].append(
                {"name": m["name"], "emp_id": m["employee_id"], "manual": True})
        for s in self.db.all("SELECT * FROM shares"):
            row(s["name"])["share"] = s
        return sorted(out.values(), key=lambda r: r["name"].lower())

    # ---- report ----------------------------------------------------------------------------

    def report(self) -> dict:
        emps = self.employee_sams()
        accounts = {r["sam"].lower(): r for r in self.db.all("SELECT * FROM ad_accounts WHERE gone=0")}
        inactive = int(self.conf.get("inactive_days") or 60)
        warn = max([int(x) for x in self.conf.get("pwd_warn_days") or [14]] or [14])
        awarn = max([int(x) for x in self.conf.get("account_warn_days") or [14]] or [14])
        prefix = self.conf.get("share_prefix") or ""
        rep = {k: [] for k in ("left_active", "no_dossier", "no_account", "disabled", "locked", "pwd", "acct",
                               "inactive", "privileged", "odd_groups")}
        for key, a in accounts.items():
            emp = emps.get(key)
            item = {"a": a, "emp": emp, "pwd_days": self.days_left(a["pwd_expires"]),
                    "acct_days": self.days_left(a["expires"])}
            if not emp:
                if not a["disabled"]:
                    rep["no_dossier"].append(item)
            elif emp["status"] == "left":
                if not a["disabled"]:
                    rep["left_active"].append(item)
                continue
            elif a["disabled"]:
                rep["disabled"].append(item)
            if a["disabled"]:
                continue
            if a["locked"]:
                rep["locked"].append(item)
            if item["pwd_days"] is not None and item["pwd_days"] <= warn:
                rep["pwd"].append(item)
            if item["acct_days"] is not None and item["acct_days"] <= awarn:
                rep["acct"].append(item)
            last = parse(a["last_logon"]) if a["last_logon"] else (parse(a["created"]) if a["created"] else None)
            if last and (now() - last).days >= inactive:
                item["idle_days"] = (now() - last).days
                rep["inactive"].append(item)
            groups = json.loads(a["groups_json"] or "[]")
            priv = [g for g in groups if g.lower() in PRIVILEGED]
            if priv:
                rep["privileged"].append({**item, "groups": priv})
        for key, emp in emps.items():
            if emp["status"] != "left" and key not in accounts:
                rep["no_account"].append({"emp": emp, "sam": key})
        for e in self.db.all("SELECT * FROM employees WHERE status<>'left' AND COALESCE(ad_username,'')=''"
                             " AND (user_id IS NULL OR user_id IN (SELECT id FROM users WHERE COALESCE(username,'')=''))"):
            rep["no_account"].append({"emp": e, "sam": ""})
        odd = set()
        for a in accounts.values():
            odd.update(share_access(json.loads(a["groups_json"] or "[]"), prefix)[1])
        rep["odd_groups"] = sorted(odd, key=str.lower)
        rep["pwd"].sort(key=lambda i: i["pwd_days"])
        rep["acct"].sort(key=lambda i: i["acct_days"])
        rep["inactive"].sort(key=lambda i: -i["idle_days"])
        return rep

    # ---- alerts ----------------------------------------------------------------------------

    def rules(self) -> dict:
        saved = (self.cfg["dossier_notify"].get("rules") or {})
        return {k: {**{"it": False, "employee": False, "manager": False}, **default, **(saved.get(k) or {})}
                for k, (_label, default) in ALERTS.items()}

    def _sent(self, key: str) -> bool:
        return bool(self.db.one("SELECT 1 FROM dossier_alerts WHERE key=?", (key,)))

    def _mark(self, key: str) -> None:
        self.db.run("INSERT OR IGNORE INTO dossier_alerts (key, sent_at) VALUES (?,?)", (key, iso(now())))

    def _clear(self, prefix: str) -> None:
        self.db.run("DELETE FROM dossier_alerts WHERE key LIKE ?", (prefix + "%",))

    def check_alerts(self) -> int:
        """Mail every alert that is due and has not been sent yet. Returns the number of alerts."""
        emps = self.employee_sams()
        accounts = {r["sam"].lower(): r for r in self.db.all("SELECT * FROM ad_accounts WHERE gone=0")}
        pwd_steps = sorted({int(x) for x in self.conf.get("pwd_warn_days") or []})
        acct_steps = sorted({int(x) for x in self.conf.get("account_warn_days") or []})
        inactive = int(self.conf.get("inactive_days") or 60)
        n = 0
        for key, emp in emps.items():
            a = accounts.get(key)
            if not a:
                continue
            sam = a["sam"]
            if emp["status"] == "left":
                if not a["disabled"]:
                    n += self._alert("left_active", f"left:{sam}", emp, a)
                else:
                    self._clear(f"left:{sam}")
                continue
            if a["disabled"]:
                n += self._alert("disabled", f"disabled:{sam}", emp, a)
                continue
            self._clear(f"disabled:{sam}")
            if a["locked"]:
                n += self._alert("locked", f"locked:{sam}", emp, a)
            else:
                self._clear(f"locked:{sam}")
            days = self.days_left(a["pwd_expires"])
            if days is not None:
                stamp = (a["pwd_expires"] or "")[:10]
                if days < 0:
                    n += self._alert("pwd_expired", f"pwdx:{sam}:{stamp}", emp, a, days=days)
                else:
                    n += self._step_alert("pwd_expiring", f"pwd:{sam}:{stamp}", pwd_steps, days, emp, a)
            days = self.days_left(a["expires"])
            if days is not None and days >= 0:
                n += self._step_alert("account_expiring", f"acct:{sam}:{(a['expires'] or '')[:10]}", acct_steps,
                                      days, emp, a)
            last = parse(a["last_logon"]) if a["last_logon"] else None
            if last and (now() - last).days >= inactive:
                n += self._alert("inactive", f"inactive:{sam}:{a['last_logon'][:10]}", emp, a,
                                 days=(now() - last).days)
        return n

    def _step_alert(self, kind, base, steps, days, emp, a) -> int:
        """Remind once at each step (e.g. 14, 7, 3, 1 days before); a first look that is already late sends
        only the nearest step."""
        due = [s for s in steps if days <= s]
        if not due:
            return 0
        step = min(due)
        key = f"{base}:{step}"
        if self._sent(key):
            return 0
        for s in due:
            self._mark(f"{base}:{s}")
        self._mark(key)
        return self._send(kind, emp, a, days=days)

    def _alert(self, kind, key, emp, a, days=None) -> int:
        if self._sent(key):
            return 0
        self._mark(key)
        return self._send(kind, emp, a, days=days)

    def recipients(self, kind: str, emp, a) -> set[str]:
        rule = self.rules()[kind]
        out = set()
        if rule.get("it"):
            out.update(x.strip() for x in self.cfg["dossier_notify"].get("it_emails") or [] if x.strip())
        if rule.get("employee"):
            addr = emp["email"] or a["mail"]
            if addr:
                out.add(addr)
        if rule.get("manager") and emp["manager_id"]:
            m = self.db.one("SELECT email FROM employees WHERE id=?", (emp["manager_id"],))
            if m and m["email"]:
                out.add(m["email"])
        return out

    def _send(self, kind, emp, a, days=None) -> int:
        to = self.recipients(kind, emp, a)
        if not to:
            return 1  # recorded as due (shown in the report) even when nobody is chosen for it
        link = f"{self.cfg['server']['base_url'].rstrip('/')}/dossiers/{emp['id']}"
        for addr in sorted(to):
            _ = gettext(self.mailer.lang_for(addr))
            own = (emp["email"] or a["mail"] or "").lower() == addr.lower()
            when = {"pwd_expiring": a["pwd_expires"], "pwd_expired": a["pwd_expires"],
                    "account_expiring": a["expires"]}.get(kind)
            when_txt = self.mailer._dt(when)[:10] if when else ""
            subject = f"[{_('Досиета')}] {_(ALERTS[kind][0])}: {emp['name']} ({a['sam']})"
            lines = []
            if own and kind == "pwd_expiring":
                subject = _("Паролата ви изтича след {d} дни").format(d=days)
                lines = [_("Здравейте, {name},").format(name=emp["name"]), "",
                         _("Паролата на вашия служебен акаунт {sam} изтича на {date}.").format(sam=a["sam"], date=when_txt),
                         _("Сменете я навреме: Ctrl+Alt+Del → „Смяна на парола“."), ""]
            elif own and kind == "pwd_expired":
                subject = _("Паролата ви е изтекла")
                lines = [_("Здравейте, {name},").format(name=emp["name"]), "",
                         _("Паролата на вашия служебен акаунт {sam} е изтекла. Свържете се с ИТ отдела.").format(sam=a["sam"]),
                         ""]
            else:
                lines = [_(ALERTS[kind][0]) + ".", "",
                         _("Служител") + f": {emp['emp_no']} {emp['name']}",
                         _("Акаунт") + f": {a['sam']}"]
                if when_txt:
                    lines.append(_("Дата") + f": {when_txt}")
                if days is not None and kind == "inactive":
                    lines.append(_("Последен вход преди {d} дни").format(d=days))
                if not own:
                    lines += ["", link]
            self.mailer.queue(addr, subject, "\n".join(lines))
        return 1
