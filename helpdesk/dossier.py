"""Employee dossier, stage 1 (task 47): employees, IT equipment register, handover protocols and their history.

Only data IT needs is kept here - personal ID numbers, addresses and pay stay in the HR system (GDPR).
Equipment moves always go through a handover protocol (issue or return), so the history of every asset and
every employee comes from the protocols; edits of the records themselves go to the audit log.
"""
from __future__ import annotations

import logging
import re
import secrets
from datetime import date
from pathlib import Path

from .attachments import AttachmentPolicy
from .db import Database, iso, now
from .i18n import N_

log = logging.getLogger("helpdesk.dossier")

EMP_STATUS = {"active": N_("Активен"), "leave": N_("В отпуск"), "left": N_("Напуснал")}
EMPLOYMENT = {"contract": N_("Трудов договор"), "civil": N_("Граждански договор"), "external": N_("Външен")}
# kind -> (code used in the inventory number, label)
ASSET_KINDS = {
    "laptop": ("LT", N_("Лаптоп")),
    "desktop": ("PC", N_("Настолен компютър")),
    "monitor": ("MON", N_("Монитор")),
    "dock": ("DOC", N_("Докинг станция")),
    "keyboard": ("KM", N_("Клавиатура / мишка")),
    "headset": ("HS", N_("Слушалки / уебкамера")),
    "phone": ("PH", N_("Служебен телефон")),
    "sim": ("SIM", N_("SIM карта")),
    "tablet": ("TAB", N_("Таблет")),
    "storage": ("USB", N_("USB флашка / външен диск")),
    "printer": ("PRN", N_("Принтер")),
    "token": ("TOK", N_("Токен / смарт карта")),
    "key": ("KEY", N_("Ключ")),
    "card": ("CARD", N_("Карта за вход")),
    "other": ("OTH", N_("Друго")),
}
CONDITIONS = {"new": N_("Ново"), "used": N_("Ползвано"), "repair": N_("В ремонт"), "scrapped": N_("Бракувано")}
SIGNED_TYPES = {"pdf", "jpg", "jpeg", "png"}

EMP_FIELDS = {  # field -> label (for the change history)
    "name": N_("Име"), "position": N_("Длъжност"), "department": N_("Отдел"), "manager_id": N_("Ръководител"),
    "location": N_("Месторабота"), "email": N_("Имейл"), "phone": N_("Телефон"),
    "start_date": N_("Постъпване"), "end_date": N_("Напускане"), "status": N_("Статус"),
    "employment": N_("Тип заетост"), "user_id": N_("Акаунт"), "ad_username": N_("AD акаунт"),
    "notes": N_("Бележки"),
}
ASSET_FIELDS = {
    "kind": N_("Тип"), "model": N_("Марка / модел"), "serial": N_("Сериен номер"), "hostname": N_("Име в мрежата"),
    "os": N_("Операционна система"), "purchase_date": N_("Дата на покупка"), "supplier": N_("Доставчик"),
    "warranty_until": N_("Гаранция до"), "price": N_("Цена"), "condition": N_("Състояние"),
    "encryption": N_("Криптиране на диска"), "notes": N_("Бележки"),
}


def clean_date(text: str | None) -> str | None:
    """'' / invalid -> None; accepts YYYY-MM-DD (date inputs) and DD.MM.YYYY."""
    text = (text or "").strip()
    if not text:
        return None
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text)
    try:
        if m:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def clean_price(text: str | None) -> float | None:
    text = (text or "").replace(" ", "").replace(" ", "").replace(",", ".").strip()
    try:
        return round(float(text), 2) if text else None
    except ValueError:
        return None


def windows_name(value: str | None) -> str:
    return (value or "").split("\\")[-1].strip().lower()


class DossierService:
    def __init__(self, cfg, db: Database):
        self.cfg = cfg
        self.db = db
        self.policy = AttachmentPolicy(cfg)

    # ---- employees -------------------------------------------------------------------------

    def employee(self, emp_id: int):
        return self.db.one(
            "SELECT e.*, m.name AS manager_name, u.username AS account, u.email AS account_email"
            " FROM employees e LEFT JOIN employees m ON m.id=e.manager_id LEFT JOIN users u ON u.id=e.user_id"
            " WHERE e.id=?", (emp_id,))

    def employees(self, q: str = "", department: str = "", status: str = ""):
        where, args = [], []
        if q:
            where.append("(e.name LIKE ? OR e.emp_no LIKE ? OR e.email LIKE ? OR e.position LIKE ? OR u.username LIKE ?)")
            args += [f"%{q.strip()}%"] * 5
        if department:
            where.append("e.department=?")
            args.append(department)
        if status in EMP_STATUS:
            where.append("e.status=?")
            args.append(status)
        sql = ("SELECT e.*, m.name AS manager_name, u.username AS account,"
               " (SELECT COUNT(*) FROM assets a WHERE a.employee_id=e.id) AS asset_n"
               " FROM employees e LEFT JOIN employees m ON m.id=e.manager_id LEFT JOIN users u ON u.id=e.user_id"
               + (" WHERE " + " AND ".join(where) if where else "")
               + " ORDER BY CASE e.status WHEN 'left' THEN 1 ELSE 0 END, e.name")
        return self.db.all(sql, tuple(args))

    def departments(self) -> list[str]:
        return [r["department"] for r in self.db.all(
            "SELECT DISTINCT department FROM employees WHERE COALESCE(department,'')<>'' ORDER BY department")]

    def next_emp_no(self) -> str:
        n = 0
        for r in self.db.all("SELECT emp_no FROM employees WHERE emp_no LIKE 'EMP-%'"):
            tail = r["emp_no"][4:]
            if tail.isdigit():
                n = max(n, int(tail))
        return f"EMP-{n + 1:04d}"

    def employee_data(self, form: dict) -> dict:
        def txt(k, n=200):
            return (form.get(k) or "").strip()[:n]
        manager = form.get("manager_id") or ""
        user = form.get("user_id") or ""
        return {
            "emp_no": txt("emp_no", 40), "name": txt("name"), "position": txt("position"),
            "department": txt("department"), "manager_id": int(manager) if str(manager).isdigit() else None,
            "location": txt("location"), "email": txt("email"), "phone": txt("phone", 100),
            "start_date": clean_date(form.get("start_date")), "end_date": clean_date(form.get("end_date")),
            "status": form.get("status") if form.get("status") in EMP_STATUS else "active",
            "employment": form.get("employment") if form.get("employment") in EMPLOYMENT else "contract",
            "user_id": int(user) if str(user).isdigit() else None,
            "ad_username": txt("ad_username", 100).split("\\")[-1], "notes": txt("notes", 4000),
        }

    def validate_employee(self, data: dict, emp_id: int | None) -> list[str]:
        errors = []
        if not data["name"]:
            errors.append(N_("Името е задължително."))
        if data["emp_no"] and self.db.one("SELECT 1 FROM employees WHERE emp_no=? AND id<>?",
                                          (data["emp_no"], emp_id or 0)):
            errors.append(N_("Вече има служител с този служебен номер."))
        if data["user_id"]:
            if not self.db.one("SELECT 1 FROM users WHERE id=?", (data["user_id"],)):
                data["user_id"] = None
            elif self.db.one("SELECT 1 FROM employees WHERE user_id=? AND id<>?", (data["user_id"], emp_id or 0)):
                errors.append(N_("Този акаунт вече е свързан с друго досие."))
        if data["manager_id"] and (data["manager_id"] == emp_id
                                   or not self.db.one("SELECT 1 FROM employees WHERE id=?", (data["manager_id"],))):
            data["manager_id"] = None
        return errors

    def save_employee(self, data: dict, emp_id: int | None) -> tuple[int, list[str]]:
        """Returns (id, list of 'field: old → new' changes) - the list is empty for a new dossier."""
        data = dict(data)
        if not data["emp_no"]:
            data["emp_no"] = self.next_emp_no()
        if not data["user_id"] and data["email"] and not emp_id:  # link the account with the same e-mail
            u = self.db.one("SELECT id FROM users WHERE email=? AND id NOT IN"
                            " (SELECT user_id FROM employees WHERE user_id IS NOT NULL)", (data["email"],))
            if u:
                data["user_id"] = u["id"]
        ts = iso(now())
        cols = list(data)
        if emp_id:
            before = self.db.one("SELECT * FROM employees WHERE id=?", (emp_id,))
            self.db.run(f"UPDATE employees SET {', '.join(c + '=?' for c in cols)}, updated_at=? WHERE id=?",
                        (*data.values(), ts, emp_id))
            changes = [(k, before[k], data[k]) for k in ["emp_no", *EMP_FIELDS] if before[k] != data[k]]
            return emp_id, changes
        new_id = self.db.run(
            f"INSERT INTO employees ({', '.join(cols)}, created_at, updated_at) VALUES ({', '.join('?' * len(cols))}, ?, ?)",
            (*data.values(), ts, ts))
        return new_id, []

    def can_delete_employee(self, emp_id: int) -> bool:
        return not (self.db.one("SELECT 1 FROM handovers WHERE employee_id=?", (emp_id,))
                    or self.db.one("SELECT 1 FROM assets WHERE employee_id=?", (emp_id,)))

    def delete_employee(self, emp_id: int) -> bool:
        if not self.can_delete_employee(emp_id):
            return False
        self.db.run("UPDATE employees SET manager_id=NULL WHERE manager_id=?", (emp_id,))
        self.db.run("DELETE FROM employees WHERE id=?", (emp_id,))
        return True

    def free_accounts(self, emp_id: int | None):
        """Helpdesk accounts that are not linked to another dossier."""
        return self.db.all(
            "SELECT id, name, email, username FROM users WHERE id NOT IN"
            " (SELECT user_id FROM employees WHERE user_id IS NOT NULL AND id<>?) ORDER BY name", (emp_id or 0,))

    def history(self, emp_id: int, limit: int = 200):
        return self.db.all("SELECT * FROM audit_log WHERE employee_id=? ORDER BY id DESC LIMIT ?", (emp_id, limit))

    # ---- assets ----------------------------------------------------------------------------

    def asset(self, asset_id: int):
        return self.db.one(
            "SELECT a.*, e.name AS employee_name, e.emp_no FROM assets a LEFT JOIN employees e ON e.id=a.employee_id"
            " WHERE a.id=?", (asset_id,))

    def assets(self, q: str = "", kind: str = "", condition: str = "", holder: str = "", employee_id: int | None = None):
        where, args = [], []
        if q:
            where.append("(a.inv_no LIKE ? OR a.model LIKE ? OR a.serial LIKE ? OR a.hostname LIKE ? OR e.name LIKE ?)")
            args += [f"%{q.strip()}%"] * 5
        if kind in ASSET_KINDS:
            where.append("a.kind=?")
            args.append(kind)
        if condition in CONDITIONS:
            where.append("a.condition=?")
            args.append(condition)
        if holder == "free":
            where.append("a.employee_id IS NULL AND a.condition<>'scrapped'")
        elif holder == "assigned":
            where.append("a.employee_id IS NOT NULL")
        if employee_id:
            where.append("a.employee_id=?")
            args.append(employee_id)
        sql = ("SELECT a.*, e.name AS employee_name, e.emp_no FROM assets a LEFT JOIN employees e ON e.id=a.employee_id"
               + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY a.inv_no")
        return self.db.all(sql, tuple(args))

    def free_assets(self):
        return self.db.all("SELECT * FROM assets WHERE employee_id IS NULL AND condition NOT IN ('scrapped','repair')"
                           " ORDER BY kind, inv_no")

    def next_inv_no(self, kind: str) -> str:
        code = ASSET_KINDS.get(kind, ASSET_KINDS["other"])[0]
        prefix = f"IT-{code}-"
        n = 0
        for r in self.db.all("SELECT inv_no FROM assets WHERE inv_no LIKE ?", (prefix + "%",)):
            tail = r["inv_no"][len(prefix):]
            if tail.isdigit():
                n = max(n, int(tail))
        return f"{prefix}{n + 1:04d}"

    def asset_data(self, form: dict) -> dict:
        def txt(k, n=200):
            return (form.get(k) or "").strip()[:n]
        return {
            "inv_no": txt("inv_no", 40), "kind": form.get("kind") if form.get("kind") in ASSET_KINDS else "other",
            "model": txt("model"), "serial": txt("serial", 100), "hostname": txt("hostname", 100), "os": txt("os"),
            "purchase_date": clean_date(form.get("purchase_date")), "supplier": txt("supplier"),
            "warranty_until": clean_date(form.get("warranty_until")), "price": clean_price(form.get("price")),
            "condition": form.get("condition") if form.get("condition") in CONDITIONS else "new",
            "encryption": txt("encryption"), "notes": txt("notes", 4000),
        }

    def validate_asset(self, data: dict, asset_id: int | None) -> list[str]:
        errors = []
        if data["inv_no"] and self.db.one("SELECT 1 FROM assets WHERE inv_no=? AND id<>?", (data["inv_no"], asset_id or 0)):
            errors.append(N_("Вече има техника с този инвентарен номер."))
        if data["serial"] and self.db.one("SELECT 1 FROM assets WHERE serial=? COLLATE NOCASE AND id<>?",
                                          (data["serial"], asset_id or 0)):
            errors.append(N_("Вече има техника с този сериен номер."))
        if asset_id and data["condition"] == "scrapped" and self.db.one(
                "SELECT 1 FROM assets WHERE id=? AND employee_id IS NOT NULL", (asset_id,)):
            errors.append(N_("Техниката е зачислена на служител - първо я върнете с протокол."))
        return errors

    def save_asset(self, data: dict, asset_id: int | None) -> tuple[int, list]:
        data = dict(data)
        if not data["inv_no"]:
            data["inv_no"] = self.next_inv_no(data["kind"])
        ts = iso(now())
        cols = list(data)
        if asset_id:
            before = self.db.one("SELECT * FROM assets WHERE id=?", (asset_id,))
            self.db.run(f"UPDATE assets SET {', '.join(c + '=?' for c in cols)}, updated_at=? WHERE id=?",
                        (*data.values(), ts, asset_id))
            return asset_id, [(k, before[k], data[k]) for k in ["inv_no", *ASSET_FIELDS] if before[k] != data[k]]
        new_id = self.db.run(
            f"INSERT INTO assets ({', '.join(cols)}, created_at, updated_at) VALUES ({', '.join('?' * len(cols))}, ?, ?)",
            (*data.values(), ts, ts))
        return new_id, []

    def delete_asset(self, asset_id: int) -> bool:
        """Only a record entered by mistake: never given to anyone. Old equipment is marked 'scrapped' instead."""
        if self.db.one("SELECT 1 FROM handover_items WHERE asset_id=?", (asset_id,)) or self.db.one(
                "SELECT 1 FROM assets WHERE id=? AND employee_id IS NOT NULL", (asset_id,)):
            return False
        self.db.run("DELETE FROM assets WHERE id=?", (asset_id,))
        return True

    def asset_history(self, asset_id: int):
        return self.db.all(
            "SELECT h.*, i.condition AS item_condition, e.name AS employee_name, e.emp_no FROM handover_items i"
            " JOIN handovers h ON h.id=i.handover_id JOIN employees e ON e.id=h.employee_id"
            " WHERE i.asset_id=? ORDER BY h.date DESC, h.id DESC", (asset_id,))

    # ---- the desktop agent's view of the same computer -------------------------------------

    def device_for(self, asset):
        """The enrolled PC that matches this asset by serial number or network name, if any."""
        if asset["serial"]:
            d = self.db.one("SELECT * FROM devices WHERE json_extract(info_json, '$.serial')=? COLLATE NOCASE"
                            " ORDER BY last_seen_at DESC", (asset["serial"],))
            if d:
                return d
        if asset["hostname"]:
            return self.db.one("SELECT * FROM devices WHERE hostname=? COLLATE NOCASE ORDER BY last_seen_at DESC",
                               (asset["hostname"],))
        return None

    def user_mismatch(self, asset, device) -> bool:
        """The PC is given to someone with a known Windows account, but someone else signs in on it."""
        if not device or not asset["employee_id"] or not device["last_user"]:
            return False
        acc = self.db.one("SELECT u.username FROM employees e JOIN users u ON u.id=e.user_id WHERE e.id=?",
                          (asset["employee_id"],))
        return bool(acc and acc["username"]) and windows_name(acc["username"]) != windows_name(device["last_user"])

    # ---- handover protocols ----------------------------------------------------------------

    def handover(self, hid: int):
        return self.db.one("SELECT * FROM handovers WHERE id=?", (hid,))

    def handover_items(self, hid: int):
        return self.db.all("SELECT a.*, i.condition AS item_condition FROM handover_items i"
                           " JOIN assets a ON a.id=i.asset_id WHERE i.handover_id=? ORDER BY a.kind, a.inv_no", (hid,))

    def handovers(self, emp_id: int):
        rows = []
        for h in self.db.all("SELECT * FROM handovers WHERE employee_id=? ORDER BY date DESC, id DESC", (emp_id,)):
            d = dict(h)
            d["items"] = self.handover_items(h["id"])
            rows.append(d)
        return rows

    def issue(self, emp_id: int, asset_ids: list[int], day: str | None, actor, notes: str = "") -> int | None:
        """Give free equipment to an employee with one protocol. Returns the protocol id."""
        ids = [a["id"] for a in self.free_assets() if a["id"] in set(asset_ids)]
        if not ids or not self.db.one("SELECT 1 FROM employees WHERE id=? AND status<>'left'", (emp_id,)):
            return None
        day = day or date.today().isoformat()
        with self.db.tx() as c:
            hid = c.execute("INSERT INTO handovers (kind, employee_id, date, by_id, by_name, notes, created_at)"
                            " VALUES ('issue',?,?,?,?,?,?)",
                            (emp_id, day, actor["id"], actor["name"], notes.strip()[:2000], iso(now()))).lastrowid
            for aid in ids:
                cond = c.execute("SELECT condition FROM assets WHERE id=?", (aid,)).fetchone()["condition"]
                c.execute("INSERT INTO handover_items (handover_id, asset_id, condition) VALUES (?,?,?)",
                          (hid, aid, cond))
                c.execute("UPDATE assets SET employee_id=?, assigned_at=?, updated_at=? WHERE id=?",
                          (emp_id, day, iso(now()), aid))
        return hid

    def take_back(self, emp_id: int, conditions: dict[int, str], day: str | None, actor, notes: str = "") -> int | None:
        """Return equipment from an employee with one protocol; conditions = {asset id: condition after return}."""
        held = {a["id"] for a in self.assets(employee_id=emp_id)}
        ids = [aid for aid in conditions if aid in held]
        if not ids:
            return None
        day = day or date.today().isoformat()
        with self.db.tx() as c:
            hid = c.execute("INSERT INTO handovers (kind, employee_id, date, by_id, by_name, notes, created_at)"
                            " VALUES ('return',?,?,?,?,?,?)",
                            (emp_id, day, actor["id"], actor["name"], notes.strip()[:2000], iso(now()))).lastrowid
            for aid in ids:
                cond = conditions[aid] if conditions[aid] in CONDITIONS else "used"
                c.execute("INSERT INTO handover_items (handover_id, asset_id, condition) VALUES (?,?,?)",
                          (hid, aid, cond))
                c.execute("UPDATE assets SET employee_id=NULL, assigned_at=NULL, condition=?, updated_at=? WHERE id=?",
                          (cond, iso(now()), aid))
        return hid

    def store_signed(self, hid: int, filename: str, data: bytes) -> str:
        """Keep the scan of the signed protocol. '' when stored, else the Bulgarian reason."""
        safe = Path(filename or "protocol").name[:120] or "protocol"
        ext = Path(safe).suffix.lower().lstrip(".")
        if ext not in SIGNED_TYPES:
            return N_("Качете PDF или снимка (JPG, PNG).")
        err = self.policy.check(safe, data)
        if err:
            return err
        stored = f"hov_{hid}_{secrets.token_hex(8)}.{ext}"
        path = self.cfg.upload_dir / stored
        path.write_bytes(data)
        err = self.policy.scan(path)
        if err:
            path.unlink(missing_ok=True)
            return err
        old = self.handover(hid)
        self.db.run("UPDATE handovers SET signed_file=?, signed_name=?, signed_at=? WHERE id=?",
                    (stored, safe, iso(now()), hid))
        if old and old["signed_file"]:
            (self.cfg.upload_dir / old["signed_file"]).unlink(missing_ok=True)
        return ""
