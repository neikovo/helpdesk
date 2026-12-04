"""Excel exports (task 16): the filtered ticket list and the dashboard summary."""
from __future__ import annotations

import io
from datetime import datetime

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .db import parse
from .i18n import category_label, fmt_hours, gettext, sla_name
from .sla_calendar import TZ
from .tickets import SOURCES, STATUS_LABELS

HEAD_FILL = PatternFill("solid", fgColor="1F5FBF")
HEAD_FONT = Font(bold=True, color="FFFFFF")


def _local(value):
    """Excel has no time zones: write local (Sofia) time without tzinfo."""
    if not value:
        return None
    dt = parse(value) if isinstance(value, str) else value
    return dt.astimezone(TZ).replace(tzinfo=None)


def _sheet(ws, headers: list[str], rows: list[list], widths: list[int] | None = None):
    ws.append(headers)
    for cell in ws[1]:
        cell.fill, cell.font = HEAD_FILL, HEAD_FONT
        cell.alignment = Alignment(vertical="center")
    for r in rows:
        ws.append(r)
    for i, w in enumerate(widths or [], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value, datetime):
                cell.number_format = "dd.mm.yyyy hh:mm"
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions


def tickets_workbook(cfg, tickets: list[dict], lang: str) -> Workbook:
    _ = gettext(lang)
    wb = Workbook()
    ws = wb.active
    ws.title = _("Заявки")[:31]
    headers = ["№", _("Тема"), _("Подател"), _("Отдел"), _("Категория"), _("Пр."), _("Статус"), _("Канал"),
               _("Отговорник"), _("Създадена"), _("Първа реакция"), _("Решена"), _("SLA реакция"),
               _("SLA решаване")]
    rows = []
    for t in tickets:
        rows.append([
            t["number"], t["subject"], t.get("requester_name") or "", t.get("requester_department") or "",
            category_label(cfg, t["category"], lang), t["priority"], _(STATUS_LABELS[t["status"]]),
            _(SOURCES.get(t["source"], t["source"])), t.get("assignee_name") or "",
            _local(t["created_at"]), _local(t["first_response_at"]), _local(t["resolved_at"]),
            _("просрочена") if t["response_breached"] else _("в срок"),
            _("просрочена") if t["resolve_breached"] else _("в срок"),
        ])
    _sheet(ws, headers, rows, [12, 48, 22, 16, 18, 6, 14, 12, 20, 17, 17, 17, 12, 12])
    return wb


def dashboard_workbook(cfg, d: dict, lang: str, tech=None, requester=None) -> Workbook:
    _ = gettext(lang)
    wb = Workbook()
    ws = wb.active
    ws.title = _("Обобщение")[:31]
    period = f"{d['date_from']:%d.%m.%Y} - {d['date_to']:%d.%m.%Y}"
    summary = [
        [_("Период"), period],
        [_("ИТ служител"), tech["name"] if tech else _("всички")],
        [_("Потребител"), requester["name"] if requester else _("всички")],
        [], [_("Активни сега"), d["active_total"]], [_("Невъзложени"), d["unassigned"]],
        [_("SLA просрочени (активни)"), d["breached_open"]], [_("Нови за периода"), d["created_n"]],
        [_("Решени от тях"), d["resolved_n"]], [_("Средна реакция"), fmt_hours(d["avg_response"], lang)],
        [_("Средно решаване"), fmt_hours(d["avg_resolve"], lang)],
        [_("Решени в SLA срок"), f"{d['sla_pct']}%" if d["sla_pct"] is not None else "-"],
    ]
    _sheet(ws, [_("Показател"), _("Стойност")], summary, [32, 28])

    def table(title, headers, rows, widths):
        sh = wb.create_sheet(title[:31])
        _sheet(sh, headers, rows, widths)

    table(_("По категория"), [_("Категория"), _("Брой")],
          [[category_label(cfg, x["k"], lang), x["n"]] for x in d["by_category"]], [28, 10])
    table(_("По канал"), [_("Канал"), _("Брой")], [[_(SOURCES.get(x["k"], x["k"])), x["n"]] for x in d["by_source"]],
          [20, 10])
    table(_("По отдел"), [_("Отдел"), _("Брой")], [[_(x["k"]), x["n"]] for x in d["by_department"]], [28, 10])
    table(_("По потребител"), [_("Потребител"), _("Брой")], [[x["k"], x["n"]] for x in d["by_requester"]], [28, 10])
    table(_("Натовареност на ИТ"), [_("Служител"), _("Активни"), _("Решени за периода")],
          [[_(x["k"]), x["open_n"], x["resolved_n"]] for x in d["by_assignee"]], [28, 10, 18])
    table(_("По приоритет"), [_("Приоритет"), _("Активни")],
          [[f"{p} {sla_name(cfg, p, lang)}", n] for p, n in d["open_by_priority"]], [22, 10])
    table(_("По дни"), [_("Ден"), _("постъпили"), _("решени")], [[x["day"], x["created"], x["resolved"]]
                                                               for x in d["trend"]], [10, 12, 12])
    if d.get("activity"):
        a = d["activity"]
        table(_("Дейност на служителя"), [_("Действие"), _("Брой")], [
            [_("поети / възложени"), a["taken"]], [_("прехвърлени"), a["transferred"]],
            [_("В работа"), a["in_progress"]], [_("Чака потребителя"), a["waiting"]], [_("Решена"), a["resolved"]],
            [_("Затворена"), a["closed"]], [_("отговори до потребители"), a["replies"]],
            [_("вътрешни бележки"), a["notes"]], [_("смени на приоритет"), a["priority"]],
            [_("обединени"), a["merged"]]], [28, 10])
    if d.get("requester_tickets") is not None:
        table(_("Заявки на потребителя"), ["№", _("Тема"), _("Статус"), _("Пр."), _("Отговорник"), _("Създадена"),
                                           _("Решена")],
              [[f"{cfg['server']['ticket_prefix']}-{t['id']:06d}", t["subject"], _(STATUS_LABELS[t["status"]]),
                t["priority"], t["assignee_name"] or "", _local(t["created_at"]), _local(t["resolved_at"])]
               for t in d["requester_tickets"]], [12, 48, 14, 6, 20, 17, 17])
    return wb


def _day(value):
    """'YYYY-MM-DD' -> date for Excel."""
    from datetime import date
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def dossier_workbook(db, lang: str) -> Workbook:
    """Task 47: employees, equipment and handover protocols - three sheets."""
    from .dossier import ASSET_KINDS, CONDITIONS, EMP_STATUS, EMPLOYMENT
    _ = gettext(lang)
    wb = Workbook()
    ws = wb.active
    ws.title = _("Служители")[:31]
    emps = db.all("SELECT e.*, m.name AS manager_name, u.username AS account,"
                  " (SELECT GROUP_CONCAT(inv_no, ', ') FROM assets a WHERE a.employee_id=e.id) AS inv"
                  " FROM employees e LEFT JOIN employees m ON m.id=e.manager_id LEFT JOIN users u ON u.id=e.user_id"
                  " ORDER BY e.emp_no")
    _sheet(ws, [_("Служебен №"), _("Име"), _("Длъжност"), _("Отдел"), _("Ръководител"), _("Месторабота"),
                _("Имейл"), _("Телефон"), _("Акаунт"), _("Постъпване"), _("Напускане"), _("Статус"),
                _("Тип заетост"), _("Зачислена техника")],
           [[e["emp_no"], e["name"], e["position"], e["department"], e["manager_name"] or "", e["location"],
             e["email"], e["phone"], e["account"] or "", _day(e["start_date"]), _day(e["end_date"]),
             _(EMP_STATUS.get(e["status"], e["status"])), _(EMPLOYMENT.get(e["employment"], e["employment"])),
             e["inv"] or ""] for e in emps],
           [12, 26, 20, 16, 22, 22, 26, 16, 14, 12, 12, 12, 18, 30])
    ws = wb.create_sheet(_("Техника")[:31])
    assets = db.all("SELECT a.*, e.name AS employee_name, e.emp_no FROM assets a"
                    " LEFT JOIN employees e ON e.id=a.employee_id ORDER BY a.inv_no")
    _sheet(ws, [_("Инвентарен №"), _("Тип"), _("Марка / модел"), _("Сериен номер"), _("Име в мрежата"),
                _("Операционна система"), _("Дата на покупка"), _("Доставчик"), _("Гаранция до"), _("Цена"),
                _("Състояние"), _("Криптиране на диска"), _("Зачислено на"), _("От дата")],
           [[a["inv_no"], _(ASSET_KINDS[a["kind"]][1]) if a["kind"] in ASSET_KINDS else a["kind"], a["model"],
             a["serial"], a["hostname"], a["os"], _day(a["purchase_date"]), a["supplier"], _day(a["warranty_until"]),
             a["price"], _(CONDITIONS.get(a["condition"], a["condition"])), a["encryption"],
             f"{a['emp_no']} {a['employee_name']}" if a["employee_name"] else "", _day(a["assigned_at"])]
            for a in assets],
           [14, 18, 24, 16, 16, 18, 12, 18, 12, 10, 12, 16, 28, 12])
    ws = wb.create_sheet(_("Протоколи")[:31])
    hos = db.all("SELECT h.*, e.emp_no, e.name AS employee_name,"
                 " (SELECT GROUP_CONCAT(a.inv_no, ', ') FROM handover_items i JOIN assets a ON a.id=i.asset_id"
                 "  WHERE i.handover_id=h.id) AS inv FROM handovers h JOIN employees e ON e.id=h.employee_id"
                 " ORDER BY h.id")
    _sheet(ws, ["№", _("Дата"), _("Вид"), _("Служител"), _("Техника"), _("ИТ"), _("Подписан")],
           [[h["id"], _day(h["date"]), _("Зачисляване") if h["kind"] == "issue" else _("Връщане"),
             f"{h['emp_no']} {h['employee_name']}", h["inv"] or "", h["by_name"],
             _("да") if h["signed_file"] else _("не")] for h in hos],
           [8, 12, 14, 28, 40, 22, 10])
    # task 50: records, licences, systems outside AD
    from .records import KINDS as RKINDS
    ws = wb.create_sheet(_("Записи")[:31])
    recs = db.all("SELECT r.*, e.emp_no, e.name AS employee_name, l.product, x.name AS system_name"
                  " FROM employee_records r JOIN employees e ON e.id=r.employee_id"
                  " LEFT JOIN licenses l ON r.kind='license' AND l.id=r.ref_id"
                  " LEFT JOIN ext_systems x ON r.kind='system' AND x.id=r.ref_id ORDER BY e.emp_no, r.kind")
    _sheet(ws, [_("Служител"), _("Вид"), _("Име"), _("Номер / потребител"), _("Роля"), _("От дата"), _("Изтича"),
                _("Край"), _("Файл"), _("Бележка")],
           [[f"{r['emp_no']} {r['employee_name']}", _(RKINDS.get(r["kind"], r["kind"])),
             r["product"] or r["system_name"] or r["name"], r["identifier"], r["role"], _day(r["issued"]),
             _day(r["expires"]), _day(r["ended"]), _("да") if r["file"] else "", r["notes"]] for r in recs],
           [28, 18, 30, 18, 16, 12, 12, 12, 8, 30])
    ws = wb.create_sheet(_("Лицензи")[:31])
    lics = db.all("SELECT l.*, (SELECT COUNT(*) FROM employee_records r WHERE r.kind='license' AND r.ref_id=l.id"
                  " AND r.ended IS NULL) AS used FROM licenses l ORDER BY l.product")
    _sheet(ws, [_("Продукт"), _("Заети"), _("Места"), _("Доставчик"), _("Подновяване"), _("Цена"), _("Активен")],
           [[x["product"], x["used"], x["seats"], x["supplier"], _day(x["renew_date"]), x["price"],
             _("да") if x["active"] else _("не")] for x in lics], [34, 8, 8, 20, 12, 10, 8])
    ws = wb.create_sheet(_("Системи извън AD")[:31])
    syss = db.all("SELECT x.*, (SELECT COUNT(*) FROM employee_records r WHERE r.kind='system' AND r.ref_id=x.id"
                  " AND r.ended IS NULL) AS used FROM ext_systems x ORDER BY x.name")
    _sheet(ws, [_("Система"), _("Акаунти"), _("Отговорник"), _("Адрес"), _("Бележка")],
           [[x["name"], x["used"], x["owner"], x["url"], x["notes"]] for x in syss], [28, 10, 22, 34, 30])
    for sheet in wb.worksheets:
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                if cell.value.__class__.__name__ == "date":
                    cell.number_format = "dd.mm.yyyy"
    return wb


def review_workbook(db, rev, lang: str) -> Workbook:
    """Task 51: every line of an access review with the decisions - evidence for the auditor."""
    from .reviews import DECISIONS, LINE_KINDS
    _ = gettext(lang)
    wb = Workbook()
    ws = wb.active
    ws.title = _("Преглед на достъпа")[:31]
    rows = db.all("SELECT l.*, e.emp_no, e.name AS employee_name, m.name AS manager_name FROM review_lines l"
                  " JOIN employees e ON e.id=l.employee_id JOIN review_managers rm ON rm.id=l.rm_id"
                  " LEFT JOIN employees m ON m.id=rm.manager_id WHERE l.review_id=? AND l.kind<>'member'"
                  " ORDER BY m.name, e.name, l.kind", (rev["id"],))
    _sheet(ws, [_("Преглежда"), _("Служител"), _("Вид"), _("Достъп"), _("Привилегирован"), _("Решение"),
                _("Бележка"), _("Решил"), _("Кога"), _("Администратор"), _("Махнато")],
           [[r["manager_name"] or _("ИТ (служители без ръководител)"), f"{r['emp_no']} {r['employee_name']}",
             _(LINE_KINDS.get(r["kind"], r["kind"])), r["label"], _("да") if r["privileged"] else "",
             _(DECISIONS.get(r["decision"], r["decision"])), r["note"], r["decided_by"], _local(r["decided_at"]),
             _(DECISIONS.get(r["admin_decision"], "")) if r["privileged"] else "",
             _done(db, r)] for r in rows],
           [24, 26, 14, 36, 10, 14, 24, 26, 16, 14, 10])
    return wb


def _done(db, r) -> str:
    if not r["process_id"]:
        return ""
    auto = {"folder": f"no_folder:{r['ref']}", "group": f"no_group:{r['ref']}", "record": f"record_ended:{r['ref']}"}
    it = db.one("SELECT state FROM process_items WHERE process_id=? AND auto=?", (r["process_id"], auto.get(r["kind"], "")))
    return "✓" if it and it["state"] != "open" else "…"


def to_bytes(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
