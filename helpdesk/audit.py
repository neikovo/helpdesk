"""Audit log of administrative actions (task 25). Entries can only be added; the web UI never edits or deletes them."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from .db import Database, iso, now
from .i18n import N_
from .sla_calendar import TZ

# action -> Bulgarian label (translated on the page)
ACTIONS = {
    "login": N_("вход"),
    "login_failed": N_("неуспешен вход"),
    "user_create": N_("създаден потребител"),
    "user_update": N_("променен потребител"),
    "user_password": N_("сменена парола на потребител"),
    "settings": N_("променени настройки"),
    "categories": N_("променени категории"),
    "backup_run": N_("ръчен бекъп"),
    "backup_settings": N_("настройки на бекъпа"),
    "backup_restore": N_("възстановяване от бекъп"),
    "backup_delete": N_("изтрит бекъп"),
    "backup_upload": N_("качен бекъп"),
    "ticket_delete": N_("изтрита заявка"),
    "ticket_merge": N_("обединени заявки"),
    "ticket_transfer": N_("прехвърлена заявка"),
    "system_save": N_("записана система за наблюдение"),
    "system_delete": N_("изтрита система за наблюдение"),
    "kb_delete": N_("изтрита статия от базата знания"),
    "employee_save": N_("записано досие на служител"),
    "employee_delete": N_("изтрито досие на служител"),
    "asset_save": N_("записана техника"),
    "asset_delete": N_("изтрита техника"),
    "asset_issue": N_("зачислена техника"),
    "asset_return": N_("върната техника"),
    "handover_signed": N_("качен подписан протокол"),
    "ad_change": N_("промяна в AD"),
    "folder_access": N_("ръчен достъп до папка"),
    "share_save": N_("записана папка"),
    "adsync_run": N_("ръчна синхронизация с AD"),
    "process_start": N_("започнат процес (постъпване / промяна / напускане)"),
    "process_form": N_("попълнена форма на ръководителя"),
    "process_item": N_("точка от чеклиста"),
    "process_cancel": N_("отказан процес"),
    "catalog": N_("променен каталог / шаблони"),
    "record_add": N_("добавен запис в досието"),
    "record_end": N_("освободен / спрян / върнат запис"),
    "record_delete": N_("изтрит запис от досието"),
    "license_save": N_("записан лиценз"),
    "ext_system_save": N_("записана система извън AD"),
    "review_start": N_("започнат преглед на достъпа"),
    "review_answer": N_("решение от прегледа на достъпа"),
    "review_close": N_("затворен преглед на достъпа"),
}


class AuditLog:
    def __init__(self, db: Database):
        self.db = db

    def add(self, actor, action: str, target: str = "", details: str = "", ip: str = "",
            employee_id: int | None = None) -> None:
        self.db.run(
            "INSERT INTO audit_log (ts, actor_id, actor_name, action, target, details, ip, employee_id)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (iso(now()), actor["id"] if actor else None,
             (actor["name"] if actor else "")[:200], action, str(target)[:300], str(details)[:2000], ip[:64],
             employee_id))

    def search(self, *, actor_id: int | None = None, action: str = "", q: str = "", date_from=None, date_to=None,
               limit: int = 500):
        where, args = [], []
        if actor_id:
            where.append("actor_id=?")
            args.append(actor_id)
        if action in ACTIONS:
            where.append("action=?")
            args.append(action)
        if q:
            where.append("(target LIKE ? OR details LIKE ? OR actor_name LIKE ?)")
            args += [f"%{q}%"] * 3
        if date_from:
            where.append("ts >= ?")
            args.append(iso(datetime.combine(date_from, time(0), TZ).astimezone(timezone.utc)))
        if date_to:
            where.append("ts < ?")
            args.append(iso(datetime.combine(date_to + timedelta(days=1), time(0), TZ).astimezone(timezone.utc)))
        sql = "SELECT * FROM audit_log"
        if where:
            sql += " WHERE " + " AND ".join(where)
        return self.db.all(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))

    def actors(self):
        return self.db.all("SELECT DISTINCT actor_id, actor_name FROM audit_log WHERE actor_id IS NOT NULL"
                           " ORDER BY actor_name")
