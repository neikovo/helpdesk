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


def to_bytes(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
