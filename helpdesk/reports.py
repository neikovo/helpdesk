"""Dashboard numbers."""
from __future__ import annotations

from datetime import timedelta

from .config import Config
from .db import Database, iso, now, parse
from .tickets import ACTIVE_STATUSES, STATUS_LABELS


def _fmt_hours(h: float | None) -> str:
    if h is None:
        return "-"
    if h < 1:
        return f"{round(h * 60)} мин"
    if h < 48:
        return f"{h:.1f} ч"
    return f"{h / 24:.1f} дни"


class Reports:
    def __init__(self, cfg: Config, db: Database):
        self.cfg = cfg
        self.db = db

    def dashboard(self, days: int = 30) -> dict:
        since = iso(now() - timedelta(days=days))
        act = ",".join("?" * len(ACTIVE_STATUSES))
        by_status = {r["status"]: r["n"] for r in self.db.all(
            "SELECT status, COUNT(*) n FROM tickets GROUP BY status")}
        open_by_priority = {r["priority"]: r["n"] for r in self.db.all(
            f"SELECT priority, COUNT(*) n FROM tickets WHERE status IN ({act}) GROUP BY priority", ACTIVE_STATUSES)}
        breached_open = self.db.one(
            f"SELECT COUNT(*) n FROM tickets WHERE status IN ({act}) AND (response_breached=1 OR resolve_breached=1)",
            ACTIVE_STATUSES)["n"]
        unassigned = self.db.one(
            f"SELECT COUNT(*) n FROM tickets WHERE status IN ({act}) AND assignee_id IS NULL", ACTIVE_STATUSES)["n"]

        created = self.db.all("SELECT * FROM tickets WHERE created_at >= ?", (since,))
        resolved = [r for r in created if r["resolved_at"]]
        resp = [(parse(r["first_response_at"]) - parse(r["created_at"])).total_seconds() / 3600
                for r in created if r["first_response_at"]]
        res = [max(0, (parse(r["resolved_at"]) - parse(r["created_at"])).total_seconds() - r["paused_seconds"]) / 3600
               for r in resolved]
        sla_ok = [r for r in created if r["resolved_at"] and not r["resolve_breached"]]
        sla_pct = round(100 * len(sla_ok) / len(resolved)) if resolved else None

        def group(sql: str, args: tuple = ()):
            return [dict(r) for r in self.db.all(sql, args)]

        by_category = group("SELECT category k, COUNT(*) n FROM tickets WHERE created_at >= ? GROUP BY category"
                            " ORDER BY n DESC", (since,))
        by_source = group("SELECT source k, COUNT(*) n FROM tickets WHERE created_at >= ? GROUP BY source"
                          " ORDER BY n DESC", (since,))
        by_department = group(
            "SELECT COALESCE(NULLIF(u.department,''),'(без отдел)') k, COUNT(*) n FROM tickets t"
            " JOIN users u ON u.id=t.requester_id WHERE t.created_at >= ? GROUP BY k ORDER BY n DESC LIMIT 10",
            (since,))
        by_assignee = group(
            "SELECT COALESCE(u.name,'(невъзложени)') k,"
            f" SUM(CASE WHEN t.status IN ({act}) THEN 1 ELSE 0 END) open_n,"
            " SUM(CASE WHEN t.resolved_at >= ? THEN 1 ELSE 0 END) resolved_n"
            " FROM tickets t LEFT JOIN users u ON u.id=t.assignee_id GROUP BY k"
            " HAVING open_n > 0 OR resolved_n > 0 ORDER BY open_n DESC",
            (*ACTIVE_STATUSES, since))

        # Daily created/resolved for the trend chart.
        start = (now() - timedelta(days=days - 1)).date()
        daily = {start + timedelta(days=i): {"created": 0, "resolved": 0} for i in range(days)}
        for r in self.db.all("SELECT created_at, resolved_at FROM tickets WHERE created_at >= ? OR resolved_at >= ?",
                             (since, since)):
            d = parse(r["created_at"]).date()
            if d in daily:
                daily[d]["created"] += 1
            if r["resolved_at"]:
                d2 = parse(r["resolved_at"]).date()
                if d2 in daily:
                    daily[d2]["resolved"] += 1
        trend = [{"day": d.strftime("%d.%m"), **v} for d, v in sorted(daily.items())]

        return {
            "days": days,
            "by_status": {STATUS_LABELS[s]: by_status.get(s, 0) for s in STATUS_LABELS},
            "active_total": sum(by_status.get(s, 0) for s in ACTIVE_STATUSES),
            "open_by_priority": [(p, self.cfg["sla"][p]["name"], open_by_priority.get(p, 0))
                                 for p in self.cfg.priorities],
            "breached_open": breached_open,
            "unassigned": unassigned,
            "created_n": len(created),
            "resolved_n": len(resolved),
            "avg_response": _fmt_hours(sum(resp) / len(resp) if resp else None),
            "avg_resolve": _fmt_hours(sum(res) / len(res) if res else None),
            "sla_pct": sla_pct,
            "by_category": by_category,
            "by_source": by_source,
            "by_department": by_department,
            "by_assignee": by_assignee,
            "trend": trend,
            "trend_max": max([max(t["created"], t["resolved"]) for t in trend] + [1]),
        }
