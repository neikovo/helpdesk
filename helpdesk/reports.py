"""Dashboard numbers, with filters by period, IT technician and requester (task 18)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

from .config import Config
from .db import Database, iso, now, parse
from .i18n import N_
from .sla_calendar import TZ
from .tickets import ACTIVE_STATUSES, STATUS_LABELS

NO_DEPARTMENT = N_("(без отдел)")
UNASSIGNED = N_("(невъзложени)")


def _utc(d: date) -> str:
    return iso(datetime.combine(d, time(0), TZ).astimezone(timezone.utc))


class Reports:
    def __init__(self, cfg: Config, db: Database):
        self.cfg = cfg
        self.db = db

    def dashboard(self, days: int = 30, date_from: date | None = None, date_to: date | None = None,
                  assignee_id: int | None = None, requester_id: int | None = None) -> dict:
        today = now().astimezone(TZ).date()
        if date_from or date_to:
            d_to = date_to or today
            d_from = date_from or (d_to - timedelta(days=29))
            if d_from > d_to:
                d_from, d_to = d_to, d_from
        else:
            d_to, d_from = today, today - timedelta(days=days - 1)
        since, until = _utc(d_from), _utc(d_to + timedelta(days=1))
        span_days = (d_to - d_from).days + 1

        # common filter on tickets (alias t)
        f_sql, f_args = "", []
        if assignee_id:
            f_sql += " AND t.assignee_id=?"
            f_args.append(assignee_id)
        if requester_id:
            f_sql += " AND t.requester_id=?"
            f_args.append(requester_id)
        act = ",".join("?" * len(ACTIVE_STATUSES))
        period = " AND t.created_at >= ? AND t.created_at < ?"

        def q(sql: str, args: tuple = ()):
            return self.db.all(sql, args)

        by_status = {r["status"]: r["n"] for r in q(
            f"SELECT status, COUNT(*) n FROM tickets t WHERE 1=1{f_sql} GROUP BY status", tuple(f_args))}
        open_by_priority = {r["priority"]: r["n"] for r in q(
            f"SELECT priority, COUNT(*) n FROM tickets t WHERE status IN ({act}){f_sql} GROUP BY priority",
            (*ACTIVE_STATUSES, *f_args))}
        breached_open = q(f"SELECT COUNT(*) n FROM tickets t WHERE status IN ({act})"
                          f" AND (response_breached=1 OR resolve_breached=1){f_sql}", (*ACTIVE_STATUSES, *f_args))[0]["n"]
        unassigned = q(f"SELECT COUNT(*) n FROM tickets t WHERE status IN ({act}) AND assignee_id IS NULL{f_sql}",
                       (*ACTIVE_STATUSES, *f_args))[0]["n"]

        pargs = (since, until, *f_args)
        created = q(f"SELECT * FROM tickets t WHERE 1=1{period}{f_sql}", pargs)
        resolved = [r for r in created if r["resolved_at"]]
        resp = [(parse(r["first_response_at"]) - parse(r["created_at"])).total_seconds() / 3600
                for r in created if r["first_response_at"]]
        res = [max(0, (parse(r["resolved_at"]) - parse(r["created_at"])).total_seconds() - r["paused_seconds"]) / 3600
               for r in resolved]
        sla_ok = [r for r in resolved if not r["resolve_breached"]]
        sla_pct = round(100 * len(sla_ok) / len(resolved)) if resolved else None
        # task 14: ratings given in the period
        rated = q(f"SELECT t.rating FROM tickets t WHERE t.rating IS NOT NULL AND t.rated_at >= ? AND t.rated_at < ?"
                  f"{f_sql}", (since, until, *f_args))
        scores = [r["rating"] for r in rated]
        rating_avg = round(sum(scores) / len(scores), 2) if scores else None
        rating_pos = round(100 * sum(1 for x in scores if x >= 4) / len(scores)) if scores else None
        rating_by_tech = [dict(r) for r in q(
            "SELECT COALESCE(u.name, ?) k, ROUND(AVG(t.rating), 2) avg, COUNT(*) n FROM tickets t"
            " LEFT JOIN users u ON u.id=t.assignee_id WHERE t.rating IS NOT NULL AND t.rated_at >= ?"
            f" AND t.rated_at < ?{f_sql} GROUP BY k ORDER BY avg DESC", (UNASSIGNED, since, until, *f_args))]

        def group(sql: str, args: tuple = ()):
            return [dict(r) for r in q(sql, args)]

        by_category = group(f"SELECT category k, COUNT(*) n FROM tickets t WHERE 1=1{period}{f_sql}"
                            " GROUP BY category ORDER BY n DESC", pargs)
        by_source = group(f"SELECT source k, COUNT(*) n FROM tickets t WHERE 1=1{period}{f_sql}"
                          " GROUP BY source ORDER BY n DESC", pargs)
        by_department = group(
            "SELECT COALESCE(NULLIF(u.department,''),?) k, COUNT(*) n FROM tickets t"
            f" JOIN users u ON u.id=t.requester_id WHERE 1=1{period}{f_sql} GROUP BY k ORDER BY n DESC LIMIT 10",
            (NO_DEPARTMENT, *pargs))
        by_requester = group(
            "SELECT u.name k, COUNT(*) n FROM tickets t JOIN users u ON u.id=t.requester_id"
            f" WHERE 1=1{period}{f_sql} GROUP BY u.id ORDER BY n DESC LIMIT 10", pargs)
        by_assignee = group(
            "SELECT COALESCE(u.name,?) k,"
            f" SUM(CASE WHEN t.status IN ({act}) THEN 1 ELSE 0 END) open_n,"
            " SUM(CASE WHEN t.resolved_at >= ? AND t.resolved_at < ? THEN 1 ELSE 0 END) resolved_n"
            f" FROM tickets t LEFT JOIN users u ON u.id=t.assignee_id WHERE 1=1{f_sql} GROUP BY k"
            " HAVING open_n > 0 OR resolved_n > 0 ORDER BY open_n DESC",
            (UNASSIGNED, *ACTIVE_STATUSES, since, until, *f_args))

        # Daily created/resolved for the trend chart (max ~1 year of bars).
        span = min(span_days, 366)
        start = d_to - timedelta(days=span - 1)
        daily = {start + timedelta(days=i): {"created": 0, "resolved": 0} for i in range(span)}
        for r in q(f"SELECT created_at, resolved_at FROM tickets t WHERE ((t.created_at >= ? AND t.created_at < ?)"
                   f" OR (t.resolved_at >= ? AND t.resolved_at < ?)){f_sql}", (since, until, since, until, *f_args)):
            d = parse(r["created_at"]).astimezone(TZ).date()
            if d in daily:
                daily[d]["created"] += 1
            if r["resolved_at"]:
                d2 = parse(r["resolved_at"]).astimezone(TZ).date()
                if d2 in daily:
                    daily[d2]["resolved"] += 1
        trend = [{"day": d.strftime("%d.%m"), **v} for d, v in sorted(daily.items())]

        out = {
            "days": days, "date_from": d_from, "date_to": d_to,
            "by_status": {s: by_status.get(s, 0) for s in STATUS_LABELS},
            "active_total": sum(by_status.get(s, 0) for s in ACTIVE_STATUSES),
            "open_by_priority": [(p, open_by_priority.get(p, 0)) for p in self.cfg.priorities],
            "breached_open": breached_open,
            "unassigned": unassigned,
            "created_n": len(created),
            "resolved_n": len(resolved),
            "avg_response": sum(resp) / len(resp) if resp else None,
            "avg_resolve": sum(res) / len(res) if res else None,
            "sla_pct": sla_pct,
            "rating_avg": rating_avg, "rating_n": len(scores), "rating_pos": rating_pos,
            "rating_by_tech": rating_by_tech,
            "by_category": by_category,
            "by_source": by_source,
            "by_department": by_department,
            "by_requester": by_requester,
            "by_assignee": by_assignee,
            "trend": trend,
            "trend_max": max([max(t["created"], t["resolved"]) for t in trend] + [1]),
            "activity": None,
            "requester_tickets": None,
        }
        if assignee_id:
            out["activity"] = self.activity(assignee_id, since, until)
        if requester_id:
            out["requester_tickets"] = [dict(r) for r in q(
                "SELECT t.id, t.subject, t.status, t.priority, t.category, t.created_at, t.resolved_at,"
                " a.name AS assignee_name FROM tickets t LEFT JOIN users a ON a.id=t.assignee_id"
                f" WHERE t.requester_id=? AND t.created_at >= ? AND t.created_at < ? ORDER BY t.id DESC LIMIT 200",
                (requester_id, since, until))]
        return out

    def activity(self, user_id: int, since: str, until: str) -> dict:
        """What one IT person did in the period: actions from the history, replies/notes, resolved tickets."""
        ev = {r["kind"]: r["n"] for r in self.db.all(
            "SELECT kind, COUNT(*) n FROM events WHERE actor_id=? AND created_at >= ? AND created_at < ? GROUP BY kind",
            (user_id, since, until))}
        st = {r["new_value"]: r["n"] for r in self.db.all(
            "SELECT new_value, COUNT(*) n FROM events WHERE actor_id=? AND kind='status' AND created_at >= ?"
            " AND created_at < ? GROUP BY new_value", (user_id, since, until))}
        cm = self.db.one("SELECT SUM(CASE WHEN internal=0 THEN 1 ELSE 0 END) pub,"
                         " SUM(CASE WHEN internal=1 THEN 1 ELSE 0 END) intl FROM comments"
                         " WHERE author_id=? AND created_at >= ? AND created_at < ?", (user_id, since, until))
        touched = self.db.all(
            "SELECT t.id, t.subject, t.status, t.priority, MAX(x.ts) last FROM ("
            " SELECT ticket_id, created_at ts FROM events WHERE actor_id=? AND created_at >= ? AND created_at < ?"
            " UNION ALL SELECT ticket_id, created_at FROM comments WHERE author_id=? AND created_at >= ?"
            " AND created_at < ?) x JOIN tickets t ON t.id=x.ticket_id GROUP BY t.id ORDER BY last DESC LIMIT 100",
            (user_id, since, until, user_id, since, until))
        return {
            "taken": ev.get("assign", 0), "transferred": ev.get("transfer", 0), "merged": ev.get("merge", 0),
            "priority": ev.get("priority", 0), "in_progress": st.get("in_progress", 0), "waiting": st.get("waiting", 0),
            "resolved": st.get("resolved", 0), "closed": st.get("closed", 0),
            "replies": (cm["pub"] or 0) if cm else 0, "notes": (cm["intl"] or 0) if cm else 0,
            "tickets": [dict(r) for r in touched],
        }
