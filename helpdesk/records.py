"""Employee dossier, stage 4a (task 50): licences, systems outside AD, physical access, documents, trainings, KEP.

Keys and access cards are equipment (asset kinds "key" / "card") and move with handover protocols. Everything
else an employee is given lives here as a record: issued on a date, maybe with an expiry, ended when it is
released / disabled / taken back. Records with an expiry (trainings, KEP, documents) and licence renewals are
reminded to whoever is chosen in the dossier notification settings; when someone leaves, every open licence,
account and access becomes its own checklist item, ticked automatically once the record is ended.
"""
from __future__ import annotations

import logging
import secrets
from datetime import date, timedelta
from pathlib import Path

from .attachments import AttachmentPolicy
from .db import Database, iso, now
from .dossier import clean_date, clean_price
from .i18n import N_, gettext

log = logging.getLogger("helpdesk.records")

KINDS = {"license": N_("Лиценз"), "system": N_("Система извън AD"), "access": N_("Физически достъп"),
         "document": N_("Документ"), "training": N_("Обучение"), "kep": N_("КЕП")}
ENDED = {"license": N_("освободен"), "system": N_("спрян"), "access": N_("отнет"), "document": N_("отменен"),
         "training": N_("отменено"), "kep": N_("отменен")}
FILE_TYPES = {"pdf", "jpg", "jpeg", "png"}
# alert kind -> (label, default recipients, company-level?)  - shown with the AD alerts in the settings
RECORD_ALERTS = {
    "kep_expiring": (N_("КЕП изтича"), {"it": True, "employee": True}),
    "training_due": (N_("Наближава срок за обучение"), {"it": True, "employee": True, "manager": False}),
    "document_expiring": (N_("Документ изтича"), {"it": True}),
    "license_renewal": (N_("Подновяване на лиценз"), {"it": True}),
    "license_over": (N_("Заети са повече места от купените"), {"it": True}),
}
COMPANY_ALERTS = {"license_renewal", "license_over"}


class RecordService:
    def __init__(self, cfg, db: Database, mailer, adsync):
        self.cfg = cfg
        self.db = db
        self.mailer = mailer
        self.adsync = adsync
        self.policy = AttachmentPolicy(cfg)

    @property
    def conf(self) -> dict:
        return self.cfg["records"]

    # ---- registers -------------------------------------------------------------------------

    def licenses(self, active_only: bool = False):
        return self.db.all(
            "SELECT l.*, (SELECT COUNT(*) FROM employee_records r WHERE r.kind='license' AND r.ref_id=l.id"
            " AND r.ended IS NULL) AS used FROM licenses l" + (" WHERE l.active=1" if active_only else "")
            + " ORDER BY l.active DESC, l.product")

    def systems(self, active_only: bool = False):
        return self.db.all(
            "SELECT s.*, (SELECT COUNT(*) FROM employee_records r WHERE r.kind='system' AND r.ref_id=s.id"
            " AND r.ended IS NULL) AS used FROM ext_systems s" + (" WHERE s.active=1" if active_only else "")
            + " ORDER BY s.active DESC, s.name")

    def save_license(self, form, lid: int | None) -> int:
        seats = str(form.get("seats") or "").strip()
        vals = (str(form.get("product") or "").strip()[:200], int(seats) if seats.isdigit() else None,
                str(form.get("supplier") or "").strip()[:200], clean_date(form.get("renew_date")),
                clean_price(form.get("price")), str(form.get("notes") or "").strip()[:1000],
                1 if form.get("active") or not lid else 0, iso(now()))
        if lid:
            self.db.run("UPDATE licenses SET product=?, seats=?, supplier=?, renew_date=?, price=?, notes=?, active=?,"
                        " updated_at=? WHERE id=?", (*vals, lid))
            return lid
        return self.db.run("INSERT INTO licenses (product, seats, supplier, renew_date, price, notes, active, updated_at)"
                           " VALUES (?,?,?,?,?,?,?,?)", vals)

    def save_system(self, form, sid: int | None) -> int:
        vals = (str(form.get("name") or "").strip()[:200], str(form.get("owner") or "").strip()[:200],
                str(form.get("url") or "").strip()[:500], str(form.get("notes") or "").strip()[:1000],
                1 if form.get("active") or not sid else 0, iso(now()))
        if sid:
            self.db.run("UPDATE ext_systems SET name=?, owner=?, url=?, notes=?, active=?, updated_at=? WHERE id=?",
                        (*vals, sid))
            return sid
        return self.db.run("INSERT INTO ext_systems (name, owner, url, notes, active, updated_at) VALUES (?,?,?,?,?,?)",
                           vals)

    # ---- records of an employee ------------------------------------------------------------

    def records(self, emp_id: int, include_ended: bool = True):
        return self.db.all(
            "SELECT r.*, l.product AS license_name, s.name AS system_name FROM employee_records r"
            " LEFT JOIN licenses l ON r.kind='license' AND l.id=r.ref_id"
            " LEFT JOIN ext_systems s ON r.kind='system' AND s.id=r.ref_id"
            " WHERE r.employee_id=?" + ("" if include_ended else " AND r.ended IS NULL")
            + " ORDER BY r.ended IS NOT NULL, r.kind, r.issued DESC, r.id DESC", (emp_id,))

    def record(self, rid: int):
        return self.db.one("SELECT r.*, l.product AS license_name, s.name AS system_name FROM employee_records r"
                           " LEFT JOIN licenses l ON r.kind='license' AND l.id=r.ref_id"
                           " LEFT JOIN ext_systems s ON r.kind='system' AND s.id=r.ref_id WHERE r.id=?", (rid,))

    @staticmethod
    def title(r) -> str:
        if r["kind"] == "license":
            return r["license_name"] or r["name"]
        if r["kind"] == "system":
            return r["system_name"] or r["name"]
        return r["name"]

    def add(self, emp_id: int, form, actor) -> tuple[int | None, str]:
        """Returns (record id, '') or (None, Bulgarian reason)."""
        kind = str(form.get("kind") or "")
        if kind not in KINDS:
            return None, N_("Непознат вид запис.")
        ref = str(form.get("ref_id") or "")
        ref_id = int(ref) if ref.isdigit() else None
        name = str(form.get("name") or "").strip()[:200]
        issued = clean_date(form.get("issued")) or date.today().isoformat()
        expires = clean_date(form.get("expires"))
        if kind == "license":
            lic = self.db.one("SELECT * FROM licenses WHERE id=?", (ref_id or 0,))
            if not lic:
                return None, N_("Изберете лиценз от регистъра.")
            if self.db.one("SELECT 1 FROM employee_records WHERE employee_id=? AND kind='license' AND ref_id=?"
                           " AND ended IS NULL", (emp_id, ref_id)):
                return None, N_("Служителят вече има този лиценз.")
            name = lic["product"]
        elif kind == "system":
            sysrow = self.db.one("SELECT * FROM ext_systems WHERE id=?", (ref_id or 0,))
            if not sysrow:
                return None, N_("Изберете система от регистъра.")
            name = sysrow["name"]
        elif not name:
            return None, N_("Попълнете името.")
        if kind == "training" and not expires:
            months = int(self.conf.get("training_months") or 12)
            d = date.fromisoformat(issued)
            y, m = divmod(d.month - 1 + months, 12)
            expires = date(d.year + y, m + 1, min(d.day, 28)).isoformat()
        if kind == "kep" and not expires:
            return None, N_("Попълнете датата на изтичане на КЕП.")
        rid = self.db.run(
            "INSERT INTO employee_records (employee_id, kind, ref_id, name, identifier, role, issued, expires, notes,"
            " by_name, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (emp_id, kind, ref_id if kind in ("license", "system") else None, name,
             str(form.get("identifier") or "").strip()[:200], str(form.get("role") or "").strip()[:200],
             issued, expires, str(form.get("notes") or "").strip()[:1000], actor["name"], iso(now())))
        return rid, ""

    def end(self, rid: int, day: str | None = None) -> bool:
        r = self.record(rid)
        if not r or r["ended"]:
            return False
        self.db.run("UPDATE employee_records SET ended=? WHERE id=?", (day or date.today().isoformat(), rid))
        return True

    def delete(self, rid: int) -> bool:
        r = self.record(rid)
        if not r:
            return False
        if r["file"]:
            (self.cfg.upload_dir / r["file"]).unlink(missing_ok=True)
        self.db.run("DELETE FROM employee_records WHERE id=?", (rid,))
        return True

    def store_file(self, rid: int, filename: str, data: bytes) -> str:
        safe = Path(filename or "file").name[:120] or "file"
        ext = Path(safe).suffix.lower().lstrip(".")
        if ext not in FILE_TYPES:
            return N_("Качете PDF или снимка (JPG, PNG).")
        err = self.policy.check(safe, data)
        if err:
            return err
        stored = f"rec_{rid}_{secrets.token_hex(8)}.{ext}"
        path = self.cfg.upload_dir / stored
        path.write_bytes(data)
        err = self.policy.scan(path)
        if err:
            path.unlink(missing_ok=True)
            return err
        old = self.record(rid)
        self.db.run("UPDATE employee_records SET file=?, file_name=? WHERE id=?", (stored, safe, rid))
        if old and old["file"]:
            (self.cfg.upload_dir / old["file"]).unlink(missing_ok=True)
        return ""

    def missing_docs(self, emp_id: int) -> list[str]:
        have = {r["name"].lower() for r in self.db.all(
            "SELECT name FROM employee_records WHERE employee_id=? AND kind='document' AND ended IS NULL", (emp_id,))}
        return [d for d in self.conf.get("required_docs") or [] if d.lower() not in have]

    # ---- what expires ----------------------------------------------------------------------

    def expiring(self, days: int = 90) -> dict:
        until = (date.today() + timedelta(days=days)).isoformat()
        records = self.db.all(
            "SELECT r.*, e.name AS employee_name, e.emp_no, e.status AS employee_status FROM employee_records r"
            " JOIN employees e ON e.id=r.employee_id WHERE r.ended IS NULL AND r.expires IS NOT NULL"
            " AND r.expires<=? AND e.status<>'left' ORDER BY r.expires", (until,))
        licenses = [dict(lic) for lic in self.licenses(True)
                    if lic["renew_date"] and lic["renew_date"] <= until]
        over = [dict(lic) for lic in self.licenses(True) if lic["seats"] is not None and lic["used"] > lic["seats"]]
        missing = []
        for e in self.db.all("SELECT id, name, emp_no FROM employees WHERE status<>'left' ORDER BY name"):
            m = self.missing_docs(e["id"])
            if m:
                missing.append({"emp": e, "docs": m})
        return {"records": [dict(r, days=self.days(r["expires"])) for r in records],
                "licenses": [dict(lic, days=self.days(lic["renew_date"])) for lic in licenses],
                "over": over, "missing": missing}

    @staticmethod
    def days(value: str | None) -> int | None:
        return (date.fromisoformat(value) - date.today()).days if value else None

    # ---- reminders -------------------------------------------------------------------------

    def rules(self) -> dict:
        saved = self.cfg["dossier_notify"].get("rules") or {}
        return {k: {**{"it": False, "employee": False, "manager": False}, **default, **(saved.get(k) or {})}
                for k, (_label, default) in RECORD_ALERTS.items()}

    def _due_step(self, base: str, days: int, steps: list[int]) -> bool:
        """Remind once at each step before the date; an expired date reminds once (step 0)."""
        due = [0] if days < 0 else [s for s in steps if days <= s]
        if not due:
            return False
        key = f"{base}:{min(due)}"
        if self.db.one("SELECT 1 FROM dossier_alerts WHERE key=?", (key,)):
            return False
        for s in due:
            self.db.run("INSERT OR IGNORE INTO dossier_alerts (key, sent_at) VALUES (?,?)", (f"{base}:{s}", iso(now())))
        return True

    def check_alerts(self) -> int:
        steps = sorted({int(x) for x in self.conf.get("warn_days") or [30, 7, 1]})
        lsteps = sorted({int(x) for x in self.conf.get("license_warn_days") or [30, 7]})
        n = 0
        kind_alert = {"kep": "kep_expiring", "training": "training_due", "document": "document_expiring"}
        for r in self.db.all("SELECT r.*, e.name AS employee_name, e.emp_no, e.email, e.manager_id FROM employee_records r"
                             " JOIN employees e ON e.id=r.employee_id WHERE r.ended IS NULL AND r.expires IS NOT NULL"
                             " AND e.status<>'left' AND r.kind IN ('kep','training','document')"):
            days = self.days(r["expires"])
            if days is not None and days <= max(steps) and self._due_step(f"rec:{r['id']}:{r['expires']}", days, steps):
                n += self._send(kind_alert[r["kind"]], r, days)
        for lic in self.licenses(True):
            if lic["renew_date"]:
                days = self.days(lic["renew_date"])
                if days <= max(lsteps) and self._due_step(f"lic:{lic['id']}:{lic['renew_date']}", days, lsteps):
                    n += self._send("license_renewal", None, days, lic=lic)
            key = f"licover:{lic['id']}"
            if lic["seats"] is not None and lic["used"] > lic["seats"]:
                if not self.db.one("SELECT 1 FROM dossier_alerts WHERE key=?", (key,)):
                    self.db.run("INSERT INTO dossier_alerts (key, sent_at) VALUES (?,?)", (key, iso(now())))
                    n += self._send("license_over", None, None, lic=lic)
            else:
                self.db.run("DELETE FROM dossier_alerts WHERE key=?", (key,))
        return n

    def _send(self, kind: str, r, days, lic=None) -> int:
        rule = self.rules()[kind]
        to = set()
        if rule.get("it"):
            to.update(x.strip() for x in self.cfg["dossier_notify"].get("it_emails") or [] if x.strip())
        if r is not None and rule.get("employee") and r["email"]:
            to.add(r["email"])
        if r is not None and rule.get("manager") and r["manager_id"]:
            m = self.db.one("SELECT email FROM employees WHERE id=?", (r["manager_id"],))
            if m and m["email"]:
                to.add(m["email"])
        base = self.cfg["server"]["base_url"].rstrip("/")
        for addr in sorted(to):
            _ = gettext(self.mailer.lang_for(addr))
            label = _(RECORD_ALERTS[kind][0])
            if lic is not None:
                subject = f"[{_('Досиета')}] {label}: {lic['product']}"
                lines = [label + ".", f"{lic['product']} · {lic['used']}/{lic['seats'] if lic['seats'] is not None else '∞'}"]
                if lic["renew_date"]:
                    lines.append(_("Подновяване") + f": {date.fromisoformat(lic['renew_date']).strftime('%d.%m.%Y')}")
                lines += ["", f"{base}/dossiers/registers"]
            else:
                when = date.fromisoformat(r["expires"]).strftime("%d.%m.%Y")
                own = (r["email"] or "").lower() == addr.lower()
                subject = f"[{_('Досиета')}] {label}: {r['name']} - {r['employee_name']}"
                lines = [label + ".", "", _("Служител") + f": {r['employee_name']}", f"{_(KINDS[r['kind']])}: {r['name']}",
                         _("Срок") + f": {when}" + (f" ({_('след {n} дни').format(n=days)})" if days and days > 0 else "")]
                if not own:
                    lines += ["", f"{base}/dossiers/{r['employee_id']}#records"]
            self.mailer.queue(addr, subject, "\n".join(lines))
        return 1

    # ---- offboarding checklist -------------------------------------------------------------

    def offboard_items(self, emp_id: int) -> list[tuple[str, str]]:
        """One checklist item per open licence, account outside AD and physical access."""
        _ = gettext(self.cfg["server"].get("default_language") or "bg")
        out = []
        for r in self.records(emp_id, include_ended=False):
            if r["kind"] == "license":
                out.append((f"{_('Освободи лиценз')}: {self.title(r)}", f"record_ended:{r['id']}"))
            elif r["kind"] == "system":
                who = f" ({r['identifier']})" if r["identifier"] else ""
                out.append((f"{_('Спри акаунта в')} {self.title(r)}{who}", f"record_ended:{r['id']}"))
            elif r["kind"] == "access":
                out.append((f"{_('Отнеми физически достъп')}: {r['name']}", f"record_ended:{r['id']}"))
        return out

    def is_ended(self, rid: int) -> bool:
        r = self.db.one("SELECT ended FROM employee_records WHERE id=?", (rid,))
        return r is None or bool(r["ended"])
