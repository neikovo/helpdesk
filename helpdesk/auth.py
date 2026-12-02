"""Sign-in: local password, one-time e-mail code, Active Directory (LDAP bind)."""
from __future__ import annotations

import logging
from datetime import timedelta

from .config import Config
from .db import Database, iso, now, parse
from .mailer import Mailer
from .security import hash_password, new_login_code, token_hash, verify_password

log = logging.getLogger("helpdesk.auth")

CODE_TTL = timedelta(minutes=10)
CODE_MAX_ATTEMPTS = 5


class AuthService:
    def __init__(self, cfg: Config, db: Database, mailer: Mailer):
        self.cfg = cfg
        self.db = db
        self.mailer = mailer

    # ---- users -----------------------------------------------------------------------------

    def get_user(self, user_id: int):
        return self.db.one("SELECT * FROM users WHERE id=? AND active=1", (user_id,))

    def find_by_email(self, email: str):
        return self.db.one("SELECT * FROM users WHERE email=?", (email.strip(),))

    def find_by_username(self, username: str):
        return self.db.one("SELECT * FROM users WHERE username=?", (username.strip(),))

    def create_user(self, *, name: str, email: str | None = None, username: str | None = None,
                    role: str = "requester", password: str | None = None, source: str = "local",
                    department: str = "", phone: str = "") -> int:
        return self.db.run(
            "INSERT INTO users (email, username, name, department, phone, role, password_hash, source, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (email.strip().lower() if email else None, username or None, name, department, phone, role,
             hash_password(password) if password else None, source, iso(now())),
        )

    def get_or_create_by_email(self, email: str, name: str | None = None, source: str = "email"):
        email = email.strip().lower()
        u = self.find_by_email(email)
        if u:
            return u
        uid = self.create_user(name=name or email.split("@")[0], email=email, source=source)
        return self.get_user(uid)

    def set_password(self, user_id: int, password: str) -> None:
        self.db.run("UPDATE users SET password_hash=?, session_ver=session_ver+1 WHERE id=?",
                    (hash_password(password), user_id))

    def end_sessions(self, user_id: int) -> None:
        """Sign the user out everywhere: every session cookie issued so far stops working."""
        self.db.run("UPDATE users SET session_ver=session_ver+1 WHERE id=?", (user_id,))

    def touch_login(self, user_id: int) -> None:
        self.db.run("UPDATE users SET last_login_at=? WHERE id=?", (iso(now()), user_id))

    # ---- password / AD ---------------------------------------------------------------------

    def _find_login(self, login: str):
        return self.find_by_email(login) if "@" in login else self.find_by_username(login)

    def login_password(self, login: str, password: str):
        login = login.strip()
        if not login or not password:
            return None
        if self.cfg["ldap"]["enabled"]:
            local_user = self._find_login(login)
            # Local accounts with a password stay local (e.g. the break-glass admin); everyone else -> AD.
            if not (local_user and local_user["source"] == "local" and local_user["password_hash"]):
                u = self.login_ldap(login, password)
                if u:
                    return u
        if not self.cfg["auth"]["allow_password"]:
            return None
        u = self._find_login(login)
        if u and u["active"] and verify_password(password, u["password_hash"]):
            return u
        return None

    def login_ldap(self, login: str, password: str):
        try:
            import ldap3
            from ldap3.utils.conv import escape_filter_chars
        except ImportError:  # pragma: no cover
            log.error("ldap3 not installed")
            return None
        c = self.cfg["ldap"]
        domain = c["domain"]
        if "@" in login:
            upn, sam = login, login.split("@")[0]
        elif "\\" in login:
            sam = login.split("\\", 1)[1]
            upn = f"{sam}@{domain}"
        else:
            sam, upn = login, f"{login}@{domain}"
        try:
            server = ldap3.Server(c["server"], use_ssl=bool(c["use_ssl"]), get_info=ldap3.NONE, connect_timeout=5)
            conn = ldap3.Connection(server, user=upn, password=password, auto_bind=False, receive_timeout=10)
            if not conn.bind():
                return None
            flt = (f"(&(objectClass=user)(|(sAMAccountName={escape_filter_chars(sam)})"
                   f"(userPrincipalName={escape_filter_chars(upn)})))")
            conn.search(c["base_dn"], flt, attributes=[
                "sAMAccountName", "displayName", "mail", "department", "telephoneNumber", "memberOf"])
            entry = conn.entries[0] if conn.entries else None
            conn.unbind()
        except Exception as e:  # noqa: BLE001
            log.warning("LDAP login failed for %s: %s", sam, e)
            return None
        if entry is None:
            return None

        def val(attr: str) -> str:
            v = entry[attr].value if attr in entry else None
            return str(v) if v else ""

        role = self.role_from_groups(entry["memberOf"].values if "memberOf" in entry else [])
        return self.upsert_directory_user(
            username=val("sAMAccountName") or sam, name=val("displayName") or sam,
            email=val("mail") or None, department=val("department"), phone=val("telephoneNumber"),
            role=role,
        )

    def role_from_groups(self, member_of) -> str | None:
        """When IT/admin groups are configured they decide the role at every sign-in: taken out of the
        group = back to an ordinary user. Without groups (None) the role stays as set on the Users page."""
        c = self.cfg["ldap"]
        groups = {str(g).lower() for g in member_of or []}
        if not (c["admin_group_dn"] or c["agent_group_dn"]):
            return None
        if c["admin_group_dn"] and c["admin_group_dn"].lower() in groups:
            return "admin"
        if c["agent_group_dn"] and c["agent_group_dn"].lower() in groups:
            return "agent"
        return "requester"

    def upsert_directory_user(self, *, username, name, email, department="", phone="", role=None):
        u = self.find_by_username(username) or (self.find_by_email(email) if email else None)
        if u and u["source"] == "local" and u["password_hash"]:
            # A local account with a password (e.g. the break-glass administrator) is never taken over
            # by a directory sign-in that happens to match its name or e-mail.
            log.warning("AD sign-in %s matches local account #%s - refused", username, u["id"])
            return None
        if u:
            new_role = role or u["role"]
            with self.db.tx() as c:
                c.execute(
                    "UPDATE users SET username=?, name=?, email=COALESCE(?, email), department=?, phone=?,"
                    " role=?, source='ldap' WHERE id=?",
                    (username, name, email.lower() if email else None, department, phone, new_role, u["id"]))
                if new_role != u["role"]:
                    c.execute("UPDATE users SET session_ver=session_ver+1 WHERE id=?", (u["id"],))
                    log.warning("role of %s changed by AD groups: %s -> %s", username, u["role"], new_role)
            return self.get_user(u["id"])
        uid = self.create_user(name=name, email=email, username=username, role=role or "requester",
                               source="ldap", department=department, phone=phone)
        return self.get_user(uid)

    # ---- brute-force protection ------------------------------------------------------------

    def _window(self) -> timedelta:
        return timedelta(minutes=float(self.cfg["auth"]["lockout_minutes"]))

    def _limit(self, key: str) -> int:
        a = self.cfg["auth"]
        kind = key.split(":", 1)[0]
        return int({"acct": a["max_failures_per_account"], "ip": a["max_failures_per_ip"],
                    "code": a["max_codes_per_email"]}[kind])

    def blocked_for(self, *keys: str) -> int:
        """Seconds until all given keys are below their limit again (0 = not blocked)."""
        since = now() - self._window()
        wait = 0
        for key in keys:
            rows = self.db.all("SELECT created_at FROM login_failures WHERE key=? AND created_at >= ?"
                               " ORDER BY created_at", (key, iso(since)))
            limit = self._limit(key)
            if len(rows) >= limit:
                # free again when the oldest failure that keeps us at the limit leaves the window
                oldest = parse(rows[len(rows) - limit]["created_at"])
                wait = max(wait, int((oldest + self._window() - now()).total_seconds()) + 1)
        return wait

    def record_failure(self, *keys: str) -> None:
        ts = iso(now())
        with self.db.tx() as c:
            for key in keys:
                c.execute("INSERT INTO login_failures (key, created_at) VALUES (?,?)", (key, ts))
            # housekeeping: nothing older than a day is ever needed
            c.execute("DELETE FROM login_failures WHERE created_at < ?", (iso(now() - timedelta(days=1)),))

    def clear_failures(self, key: str) -> None:
        self.db.run("DELETE FROM login_failures WHERE key=?", (key,))

    def account_key(self, login: str) -> str:
        """One key per person, whichever form they type (e-mail, user, DOMAIN\\user)."""
        login = login.strip().lower()
        if "\\" in login:
            login = login.split("\\", 1)[1]
        u = self._find_login(login)
        if not u and "@" in login:
            u = self.find_by_username(login.split("@")[0])
        return f"acct:#{u['id']}" if u else f"acct:{login}"

    # ---- e-mail one-time code --------------------------------------------------------------

    def _may_use_email(self, email: str) -> bool:
        u = self.find_by_email(email)
        if u:
            return bool(u["active"])
        domains = [d.lower().lstrip("@") for d in self.cfg["auth"]["self_register_domains"]]
        return "@" in email and email.rsplit("@", 1)[1].lower() in domains

    def request_code(self, email: str) -> None:
        """Always behaves the same for the caller (no account enumeration)."""
        email = email.strip().lower()
        if not self.cfg["auth"]["allow_email_code"] or not self._may_use_email(email):
            return
        code = new_login_code()
        self.db.run("UPDATE login_codes SET used=1 WHERE email=? AND used=0", (email,))
        self.db.run("INSERT INTO login_codes (email, code_hash, expires_at) VALUES (?,?,?)",
                    (email, token_hash(code), iso(now() + CODE_TTL)))
        self.mailer.login_code(email, code)
        if not self.mailer.enabled:
            log.info("SMTP disabled - login code for %s is in Admin -> Outbox", email)

    def verify_code(self, email: str, code: str):
        email = email.strip().lower()
        row = self.db.one(
            "SELECT * FROM login_codes WHERE email=? AND used=0 ORDER BY id DESC LIMIT 1", (email,))
        if not row:
            return None
        if parse(row["expires_at"]) < now() or row["attempts"] >= CODE_MAX_ATTEMPTS:
            self.db.run("UPDATE login_codes SET used=1 WHERE id=?", (row["id"],))
            return None
        if token_hash(code.strip()) != row["code_hash"]:
            self.db.run("UPDATE login_codes SET attempts=attempts+1 WHERE id=?", (row["id"],))
            return None
        self.db.run("UPDATE login_codes SET used=1 WHERE id=?", (row["id"],))
        return self.get_or_create_by_email(email, source="email")
