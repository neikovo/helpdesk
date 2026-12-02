"""Ticket lifecycle, SLA clock, assignment, comments, notifications."""
from __future__ import annotations

import json
import logging
import mimetypes
import secrets
from datetime import timedelta
from pathlib import Path

from .config import Config
from .db import Database, iso, now, parse
from .attachments import AttachmentPolicy
from .i18n import N_, gettext, norm_lang
from .sla_calendar import clock_for
from .mailer import Mailer

log = logging.getLogger("helpdesk.tickets")

STATUSES = ["new", "open", "in_progress", "waiting", "resolved", "closed"]
STATUS_LABELS = {
    "new": N_("Нова"),
    "open": N_("Отворена"),
    "in_progress": N_("В работа"),
    "waiting": N_("Чака потребителя"),
    "resolved": N_("Решена"),
    "closed": N_("Затворена"),
}
ACTIVE_STATUSES = ("new", "open", "in_progress", "waiting")
SOURCES = {"web": N_("Уеб"), "email": N_("Имейл"), "phone": N_("Телефон"), "agent": N_("Агент (PC)"),
           "monitor": N_("Наблюдение")}
AUTO_CLOSE_AFTER = timedelta(days=3)
# Column key (from the list page header) -> SQL expression. Whitelist: never put user input in ORDER BY.
SORT_COLUMNS = {
    "number": "t.id",
    "subject": "t.subject COLLATE NOCASE",
    "requester": "r.name COLLATE NOCASE",
    "priority": "t.priority",
    "status": "CASE t.status WHEN 'new' THEN 0 WHEN 'open' THEN 1 WHEN 'in_progress' THEN 2"
              " WHEN 'waiting' THEN 3 WHEN 'resolved' THEN 4 ELSE 5 END",
    "assignee": "COALESCE(a.name, '') COLLATE NOCASE",
    "sla": "CASE WHEN t.status IN ('resolved','closed') THEN 1 ELSE 0 END, t.resolve_due",
    "created": "t.created_at",
}
MAX_ATTACHMENT = 15 * 1024 * 1024


def is_staff(user) -> bool:
    return bool(user) and user["role"] in ("agent", "admin")


class TicketService:
    def __init__(self, cfg: Config, db: Database, mailer: Mailer):
        self.cfg = cfg
        self.db = db
        self.mailer = mailer
        self.policy = AttachmentPolicy(cfg)

    # ---- helpers ---------------------------------------------------------------------------

    def number(self, ticket_id: int) -> str:
        return f"{self.cfg['server']['ticket_prefix']}-{ticket_id:06d}"

    def parse_number(self, text: str) -> int | None:
        import re
        m = re.search(rf"\[{re.escape(self.cfg['server']['ticket_prefix'])}-(\d{{1,9}})\]", text or "")
        return int(m.group(1)) if m else None

    def _decorate(self, row) -> dict | None:
        if row is None:
            return None
        t = dict(row)
        t["number"] = self.number(t["id"])
        return t

    def _sla(self, priority: str) -> dict:
        return self.cfg["sla"].get(priority) or self.cfg["sla"]["P3"]

    def _event(self, conn, ticket_id, actor_id, kind, old=None, new=None):
        conn.execute(
            "INSERT INTO events (ticket_id, actor_id, kind, old_value, new_value, created_at) VALUES (?,?,?,?,?,?)",
            (ticket_id, actor_id, kind, old, new, iso(now())),
        )

    def staff(self):
        return self.db.all("SELECT * FROM users WHERE role IN ('agent','admin') AND active=1 ORDER BY name")

    def get(self, ticket_id: int) -> dict | None:
        return self._decorate(self.db.one("SELECT * FROM tickets WHERE id=?", (ticket_id,)))

    def can_view(self, user, t) -> bool:
        return is_staff(user) or (user and t["requester_id"] == user["id"])

    # ---- create ----------------------------------------------------------------------------

    def create(self, *, requester_id: int, subject: str, description: str = "", category: str | None = None,
               priority: str = "P3", source: str = "web", created_by_id: int | None = None,
               device_id: int | None = None, device_snapshot: dict | None = None,
               assignee_id: int | None = None) -> dict:
        subject = (subject or "").strip()[:200] or "(без тема)"
        if priority not in self.cfg["sla"]:
            priority = "P3"
        if category not in self.cfg.categories:
            category = "Друго" if "Друго" in self.cfg.categories else self.cfg.categories[-1]
        if source not in SOURCES:
            source = "web"
        created = now()
        sla = self._sla(priority)
        clock = clock_for(self.cfg, priority)
        status = "open" if assignee_id else "new"
        with self.db.tx() as c:
            tid = c.execute(
                "INSERT INTO tickets (subject, description, category, priority, status, source, requester_id,"
                " assignee_id, created_by_id, device_id, device_snapshot, created_at, updated_at,"
                " response_due, resolve_due) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (subject, description.strip(), category, priority, status, source, requester_id, assignee_id,
                 created_by_id or requester_id, device_id,
                 json.dumps(device_snapshot, ensure_ascii=False) if device_snapshot else "",
                 iso(created), iso(created),
                 iso(clock.add(created, float(sla["response_hours"]) * 3600)),
                 iso(clock.add(created, float(sla["resolve_hours"]) * 3600))),
            ).lastrowid
            self._event(c, tid, created_by_id or requester_id, "created", None, source)
            if assignee_id:
                self._event(c, tid, created_by_id, "assign", None, str(assignee_id))
        t = self.get(tid)
        requester = self.db.one("SELECT * FROM users WHERE id=?", (requester_id,))
        self.mailer.ticket_created(t, requester)
        if assignee_id:
            agent = self.db.one("SELECT * FROM users WHERE id=?", (assignee_id,))
            if agent:
                self.mailer.ticket_assigned(t, agent)
        else:
            # task 27: who in IT hears about a new, unassigned ticket (Settings -> Notifications)
            who = self.cfg["notify"].get("new_ticket_staff", "all")
            if who == "all" or (who == "high" and priority in ("P1", "P2")):
                for s in self.staff():
                    if s["id"] != (created_by_id or requester_id):
                        self.mailer.new_ticket_for_it(t, s["email"])
        return t

    # ---- list / search ---------------------------------------------------------------------

    def list(self, *, user, status: str | None = None, assignee: str | None = None, priority: str | None = None,
             category: str | None = None, q: str | None = None, mine: bool = False, limit: int = 500,
             source: str | None = None, sort: str | None = None, desc: bool = False,
             col: dict | None = None, offset: int = 0, with_total: bool = False):
        """`col` = per-column filters from the table header (task 17): number, subject, requester, sla,
        created_from / created_to (dates, local time)."""
        where, args = [], []
        col = col or {}
        if col.get("number"):
            digits = "".join(ch for ch in col["number"] if ch.isdigit())
            if digits:
                where.append("CAST(t.id AS TEXT) LIKE ?")
                args.append(f"%{int(digits)}%")
        if col.get("subject"):
            where.append("t.subject LIKE ?")
            args.append(f"%{col['subject'].strip()}%")
        if col.get("requester"):
            where.append("(r.name LIKE ? OR r.department LIKE ? OR r.email LIKE ?)")
            args += [f"%{col['requester'].strip()}%"] * 3
        if col.get("sla") == "breached":
            where.append("(t.response_breached=1 OR t.resolve_breached=1)")
        elif col.get("sla") == "ok":
            where.append("t.response_breached=0 AND t.resolve_breached=0")
        for key, op, shift in (("created_from", ">=", 0), ("created_to", "<", 1)):
            d = col.get(key)
            if d:
                from datetime import datetime as _dt, time as _time, timezone as _tz
                from .sla_calendar import TZ as _TZ
                bound = _dt.combine(d + timedelta(days=shift), _time(0), _TZ).astimezone(_tz.utc)
                where.append(f"t.created_at {op} ?")
                args.append(iso(bound))
        if source in SOURCES:
            where.append("t.source=?")
            args.append(source)
        if not is_staff(user) or mine:
            where.append("t.requester_id=?")
            args.append(user["id"])
        if status == "active":
            where.append(f"t.status IN ({','.join('?' * len(ACTIVE_STATUSES))})")
            args += ACTIVE_STATUSES
        elif status == "breached":
            where.append(f"t.status IN ({','.join('?' * len(ACTIVE_STATUSES))})")
            args += ACTIVE_STATUSES
            where.append("(t.response_breached=1 OR t.resolve_breached=1)")
        elif status in STATUSES:
            where.append("t.status=?")
            args.append(status)
        if assignee == "me":
            where.append("t.assignee_id=?")
            args.append(user["id"])
        elif assignee == "none":
            where.append("t.assignee_id IS NULL")
        elif assignee and assignee.isdigit():
            where.append("t.assignee_id=?")
            args.append(int(assignee))
        if priority in self.cfg["sla"]:
            where.append("t.priority=?")
            args.append(priority)
        if category in self.cfg.categories:
            where.append("t.category=?")
            args.append(category)
        if q:
            q = q.strip()
            tid = self.parse_number(f"[{q.upper()}]") if "-" in q else (int(q) if q.isdigit() else None)
            like = f"%{q}%"
            where.append("(t.subject LIKE ? OR t.description LIKE ? OR r.name LIKE ? OR r.email LIKE ?"
                         " OR t.device_snapshot LIKE ? OR t.id=?)")
            args += [like, like, like, like, like, tid or -1]
        sql = ("SELECT t.*, r.name AS requester_name, r.department AS requester_department,"
               " a.name AS assignee_name FROM tickets t JOIN users r ON r.id=t.requester_id"
               " LEFT JOIN users a ON a.id=t.assignee_id")
        if where:
            sql += " WHERE " + " AND ".join(where)
        total = None
        if with_total:  # task 28: total for the page links
            total = self.db.one(f"SELECT COUNT(*) n FROM ({sql})", tuple(args))["n"]
        if sort in SORT_COLUMNS:
            direction = "DESC" if desc else "ASC"
            sql += f" ORDER BY {SORT_COLUMNS[sort]} {direction}, t.id DESC LIMIT ? OFFSET ?"
        else:
            sql += (" ORDER BY CASE WHEN t.status IN ('resolved','closed') THEN 1 ELSE 0 END, t.priority, t.id DESC"
                    " LIMIT ? OFFSET ?")
        args += [limit, max(0, offset)]
        rows = [self._decorate(r) for r in self.db.all(sql, tuple(args))]
        return (rows, total) if with_total else rows

    def comments(self, ticket_id: int, include_internal: bool):
        sql = ("SELECT c.*, u.name AS author_name, u.role AS author_role FROM comments c"
               " LEFT JOIN users u ON u.id=c.author_id WHERE c.ticket_id=?")
        if not include_internal:
            sql += " AND c.internal=0"
        return self.db.all(sql + " ORDER BY c.id", (ticket_id,))

    def events(self, ticket_id: int):
        return self.db.all(
            "SELECT e.*, u.name AS actor_name FROM events e LEFT JOIN users u ON u.id=e.actor_id"
            " WHERE e.ticket_id=? ORDER BY e.id", (ticket_id,))

    def attachments(self, ticket_id: int):
        return self.db.all("SELECT * FROM attachments WHERE ticket_id=? ORDER BY id", (ticket_id,))

    # ---- changes ---------------------------------------------------------------------------

    def _mark_first_response(self, c, t, actor) -> None:
        if is_staff(actor) and not t["first_response_at"] and actor["id"] != t["requester_id"]:
            c.execute("UPDATE tickets SET first_response_at=? WHERE id=?", (iso(now()), t["id"]))

    def add_comment(self, ticket_id: int, author, body: str, internal: bool = False, source: str = "web",
                    notify: bool = True) -> int | None:
        body = (body or "").strip()
        t = self.get(ticket_id)
        if not body or not t:
            return None
        internal = bool(internal) and is_staff(author)
        with self.db.tx() as c:
            cid = c.execute(
                "INSERT INTO comments (ticket_id, author_id, body, internal, source, created_at) VALUES (?,?,?,?,?,?)",
                (ticket_id, author["id"] if author else None, body, int(internal), source, iso(now())),
            ).lastrowid
            c.execute("UPDATE tickets SET updated_at=? WHERE id=?", (iso(now()), ticket_id))
            if not internal:
                self._mark_first_response(c, t, author)
        # Requester answering moves the ticket back into IT's court (and reopens a resolved one).
        if author and author["id"] == t["requester_id"] and t["status"] in ("waiting", "resolved"):
            self.change_status(ticket_id, author, "open", notify=False)
        if notify and not internal:
            requester = self.db.one("SELECT * FROM users WHERE id=?", (t["requester_id"],))
            if author and author["id"] == t["requester_id"]:
                if t["assignee_id"]:
                    a = self.db.one("SELECT * FROM users WHERE id=?", (t["assignee_id"],))
                    if a:
                        self.mailer.comment_added(t, a["email"], author["name"], body)
            elif requester:
                self.mailer.comment_added(t, requester["email"], author["name"] if author else None, body)
        return cid

    def _notify_requester(self, ticket_id: int, actor, changes: list[str]) -> None:
        """Task 40: one mail to the requester listing what changed (never to the person who made the change)."""
        if not changes:
            return
        t = self.get(ticket_id)
        requester = self.db.one("SELECT * FROM users WHERE id=?", (t["requester_id"],))
        if requester and requester["email"] and not (actor and actor["id"] == requester["id"]):
            self.mailer.ticket_changed(t, requester, changes)

    def change_status(self, ticket_id: int, actor, status: str, notify: bool = True,
                      changes: list | None = None) -> bool:
        """notify=True mails the requester now; or pass a `changes` list to collect it into one mail."""
        t = self.get(ticket_id)
        if not t or status not in STATUSES or status == t["status"]:
            return False
        if actor is not None and not is_staff(actor):  # actor None = system (auto-close)
            # Requesters may only close a resolved ticket or reopen one.
            allowed = (t["status"] == "resolved" and status in ("closed", "open")) or \
                      (t["status"] in ("waiting",) and status == "open")
            if not allowed:
                return False
        ts = now()
        sets, args = ["status=?", "updated_at=?"], [status, iso(ts)]
        # SLA pause while waiting for the user (counted on the ticket's SLA clock: 24/7 or working hours).
        if status == "waiting" and not t["paused_since"]:
            sets.append("paused_since=?")
            args.append(iso(ts))
        if t["status"] == "waiting" and t["paused_since"]:
            clock = clock_for(self.cfg, t["priority"])
            paused = clock.between(parse(t["paused_since"]), ts)
            sets += ["paused_since=NULL", "paused_seconds=paused_seconds+?", "resolve_due=?"]
            args += [int(paused), iso(clock.add(parse(t["resolve_due"]), paused))]
            if not t["first_response_at"]:
                sets.append("response_due=?")
                args.append(iso(clock.add(parse(t["response_due"]), paused)))
        if status == "resolved":
            sets.append("resolved_at=?")
            args.append(iso(ts))
        elif status == "closed":
            sets.append("closed_at=?")
            args.append(iso(ts))
            if not t["resolved_at"]:
                sets.append("resolved_at=?")
                args.append(iso(ts))
        else:
            sets += ["resolved_at=NULL", "closed_at=NULL"]
        with self.db.tx() as c:
            c.execute(f"UPDATE tickets SET {', '.join(sets)} WHERE id=?", (*args, ticket_id))
            self._event(c, ticket_id, actor["id"] if actor else None, "status", t["status"], status)
            if status in ("in_progress", "waiting", "resolved"):
                self._mark_first_response(c, t, actor)
        line = ("status", status)
        if changes is not None:
            changes.append(line)
        elif notify:
            self._notify_requester(ticket_id, actor, [line])
        return True

    # ---- assignment and transfer (task 39) -------------------------------------------------

    @staticmethod
    def level(user) -> int:
        """Seniority used for transfers. Administrators rank above every level."""
        if not user:
            return 0
        if user["role"] == "admin":
            return 99
        return int(user["level"] or 1) if "level" in user.keys() else 1

    def can_reassign(self, actor, t) -> bool:
        """Free and own tickets can be handed to anyone; a ticket someone else holds only by a more senior person."""
        if not is_staff(actor):
            return False
        if not t["assignee_id"] or t["assignee_id"] == actor["id"]:
            return True
        holder = self.db.one("SELECT * FROM users WHERE id=?", (t["assignee_id"],))
        if not holder or not holder["active"] or holder["role"] not in ("agent", "admin"):
            return True  # the holder left / lost the role: anyone in IT may pick it up
        return self.level(actor) > self.level(holder)

    def assign(self, ticket_id: int, actor, assignee_id: int | None, reason: str = "", notify: bool = True,
               changes: list | None = None) -> bool:
        t = self.get(ticket_id)
        if not t or not is_staff(actor) or t["assignee_id"] == assignee_id:
            return False
        if not self.can_reassign(actor, t):
            return False
        agent = None
        if assignee_id:
            agent = self.db.one("SELECT * FROM users WHERE id=? AND role IN ('agent','admin') AND active=1",
                                (assignee_id,))
            if not agent:
                return False
        transfer = bool(t["assignee_id"])
        reason = (reason or "").strip()[:1000]
        with self.db.tx() as c:
            c.execute("UPDATE tickets SET assignee_id=?, updated_at=? WHERE id=?",
                      (assignee_id, iso(now()), ticket_id))
            if t["status"] == "new" and assignee_id:
                c.execute("UPDATE tickets SET status='open' WHERE id=?", (ticket_id,))
                self._event(c, ticket_id, actor["id"], "status", "new", "open")
            self._event(c, ticket_id, actor["id"], "transfer" if transfer else "assign",
                        str(t["assignee_id"]) if t["assignee_id"] else None,
                        str(assignee_id) if assignee_id else None)
            if reason:
                # the reason stays inside IT (internal note)
                c.execute("INSERT INTO comments (ticket_id, author_id, body, internal, source, created_at)"
                          " VALUES (?,?,?,1,'web',?)", (ticket_id, actor["id"], reason, iso(now())))
        if agent and agent["id"] != actor["id"]:
            self.mailer.ticket_assigned(self.get(ticket_id), agent, reason=reason, by=actor["name"])
        if agent:
            line = ("taken" if agent["id"] == actor["id"] and not transfer else
                    "transferred" if transfer else "assigned", agent["name"])
            if changes is not None:
                changes.append(line)
            elif notify:
                self._notify_requester(ticket_id, actor, [line])
        return True

    def set_priority(self, ticket_id: int, actor, priority: str, notify: bool = True,
                     changes: list | None = None) -> bool:
        t = self.get(ticket_id)
        if not t or not is_staff(actor) or priority not in self.cfg["sla"] or priority == t["priority"]:
            return False
        sla = self._sla(priority)
        clock = clock_for(self.cfg, priority)
        created = parse(t["created_at"])
        ts = now()
        # task 31: also count a pause that is still running (ticket waiting for the user right now)
        pause = float(t["paused_seconds"])
        if t["paused_since"]:
            pause += clock.between(parse(t["paused_since"]), ts)
        resp_due = clock.add(created, float(sla["response_hours"]) * 3600 + pause)
        res_due = clock.add(created, float(sla["resolve_hours"]) * 3600 + pause)
        sets_pause = []
        if t["paused_since"]:
            # fold the running pause in, so it is not counted twice when the ticket resumes
            sets_pause = [int(pause), iso(ts)]
        # A new target still in the future clears the breach flag (response only while unanswered).
        resp_breached = t["response_breached"]
        if not t["first_response_at"] and resp_due > ts:
            resp_breached = 0
        res_breached = 0 if res_due > ts else t["resolve_breached"]
        with self.db.tx() as c:
            c.execute(
                "UPDATE tickets SET priority=?, response_due=?, resolve_due=?, updated_at=?,"
                " response_breached=?, resolve_breached=? WHERE id=?",
                (priority, iso(resp_due), iso(res_due), iso(ts), resp_breached, res_breached, ticket_id),
            )
            if sets_pause:
                c.execute("UPDATE tickets SET paused_seconds=?, paused_since=? WHERE id=?", (*sets_pause, ticket_id))
            self._event(c, ticket_id, actor["id"], "priority", t["priority"], priority)
        line = ("priority", priority)
        if changes is not None:
            changes.append(line)
        elif notify:
            self._notify_requester(ticket_id, actor, [line])
        return True

    def set_category(self, ticket_id: int, actor, category: str) -> bool:
        t = self.get(ticket_id)
        if not t or not is_staff(actor) or category not in self.cfg.categories or category == t["category"]:
            return False
        with self.db.tx() as c:
            c.execute("UPDATE tickets SET category=?, updated_at=? WHERE id=?", (category, iso(now()), ticket_id))
            self._event(c, ticket_id, actor["id"], "category", t["category"], category)
        return True

    def rate(self, ticket_id: int, score: int, comment: str | None = None) -> bool:
        """Task 14: store the requester's rating (1-5) of a resolved/closed ticket; can be changed later."""
        t = self.get(ticket_id)
        if not t or t["status"] not in ("resolved", "closed") or not 1 <= int(score) <= 5:
            return False
        with self.db.tx() as c:
            if comment is None:
                c.execute("UPDATE tickets SET rating=?, rated_at=? WHERE id=?", (int(score), iso(now()), ticket_id))
            else:
                c.execute("UPDATE tickets SET rating=?, rating_comment=?, rated_at=? WHERE id=?",
                          (int(score), comment.strip()[:2000], iso(now()), ticket_id))
            if t["rating"] != int(score):
                self._event(c, ticket_id, t["requester_id"], "rated", str(t["rating"] or ""), str(int(score)))
        if int(score) <= 2 and t["rating"] != int(score):
            # a poor rating goes to the assignee so it is not missed
            if t["assignee_id"]:
                a = self.db.one("SELECT email FROM users WHERE id=?", (t["assignee_id"],))
                if a and a["email"]:
                    self.mailer.low_rating(self.get(ticket_id), a["email"], int(score), comment or "")
        return True

    def recompute_due(self) -> int:
        """Task 42: after the SLA targets change, recalculate due times of active tickets from their creation
        time, the new targets and the time spent waiting. Returns how many tickets were updated."""
        ts = now()
        n = 0
        act = ",".join("?" * len(ACTIVE_STATUSES))
        for t in self.db.all(f"SELECT * FROM tickets WHERE status IN ({act})", ACTIVE_STATUSES):
            sla = self._sla(t["priority"])
            clock = clock_for(self.cfg, t["priority"])
            created = parse(t["created_at"])
            pause = float(t["paused_seconds"])
            if t["paused_since"]:
                pause += clock.between(parse(t["paused_since"]), ts)
            resp_due = clock.add(created, float(sla["response_hours"]) * 3600 + pause)
            res_due = clock.add(created, float(sla["resolve_hours"]) * 3600 + pause)
            resp_b = t["response_breached"]
            if not t["first_response_at"]:
                resp_b = 0 if resp_due > ts else resp_b
            res_b = 0 if res_due > ts else t["resolve_breached"]
            self.db.run("UPDATE tickets SET response_due=?, resolve_due=?, response_breached=?, resolve_breached=?"
                        " WHERE id=?", (iso(resp_due), iso(res_due), resp_b, res_b, t["id"]))
            n += 1
        return n

    # ---- merge / delete (task 29) ----------------------------------------------------------

    def merge(self, source_id: int, target_id: int, actor) -> tuple[bool, str]:
        """Merge a duplicate (source) into target: its text, public comments and files are copied into target,
        source is closed with a pointer. Returns (ok, Bulgarian error text)."""
        src, dst = self.get(source_id), self.get(target_id)
        if not is_staff(actor):
            return False, N_("Нямате права.")
        if not src or not dst:
            return False, N_("Няма такава заявка.")
        if src["id"] == dst["id"]:
            return False, N_("Заявка не може да се обедини със себе си.")
        if dst["status"] == "closed" or dst["merged_into"]:
            return False, N_("Целевата заявка е затворена или вече е обединена.")
        if src["merged_into"]:
            return False, N_("Тази заявка вече е обединена.")
        lang_ = gettext(norm_lang(self.cfg["server"].get("default_language")))
        requester = self.db.one("SELECT * FROM users WHERE id=?", (src["requester_id"],))
        parts = [lang_("Обединена заявка {n} от {name}: {s}").format(
            n=src["number"], name=requester["name"] if requester else "?", s=src["subject"])]
        if src["description"]:
            parts += ["", src["description"]]
        for cm in self.comments(src["id"], include_internal=False):
            parts += ["", f"— {cm['author_name'] or '?'} ({cm['created_at'][:16].replace('T', ' ')}):", cm["body"]]
        ts = iso(now())
        with self.db.tx() as c:
            cid = c.execute("INSERT INTO comments (ticket_id, author_id, body, internal, source, created_at)"
                            " VALUES (?,?,?,0,'web',?)", (dst["id"], actor["id"], "\n".join(parts), ts)).lastrowid
            # attachments are shared (same stored file), so nothing is lost when either ticket is deleted later
            c.execute("INSERT INTO attachments (ticket_id, comment_id, filename, stored_name, content_type, size,"
                      " created_at) SELECT ?, ?, filename, stored_name, content_type, size, created_at"
                      " FROM attachments WHERE ticket_id=?", (dst["id"], cid, src["id"]))
            c.execute("UPDATE tickets SET merged_into=?, updated_at=? WHERE id=?", (dst["id"], ts, src["id"]))
            c.execute("UPDATE tickets SET updated_at=? WHERE id=?", (ts, dst["id"]))
            self._event(c, src["id"], actor["id"], "merge", None, str(dst["id"]))
            self._event(c, dst["id"], actor["id"], "merged_from", None, str(src["id"]))
        self.add_comment(src["id"], actor, lang_("Заявката е обединена с {n}. Продължението е там.").format(
            n=dst["number"]), notify=True)
        self.change_status(src["id"], actor, "closed", notify=False)
        return True, ""

    def delete(self, ticket_id: int, actor) -> bool:
        """Permanently delete a ticket with its comments, history and files (admins only)."""
        t = self.get(ticket_id)
        if not t or not actor or actor["role"] != "admin":
            return False
        files = [r["stored_name"] for r in self.attachments(ticket_id)]
        with self.db.tx() as c:
            c.execute("DELETE FROM attachments WHERE ticket_id=?", (ticket_id,))
            c.execute("DELETE FROM comments WHERE ticket_id=?", (ticket_id,))
            c.execute("DELETE FROM events WHERE ticket_id=?", (ticket_id,))
            c.execute("UPDATE tickets SET merged_into=NULL WHERE merged_into=?", (ticket_id,))
            c.execute("UPDATE monitors SET open_ticket_id=NULL WHERE open_ticket_id=?", (ticket_id,))
            c.execute("UPDATE monitor_events SET ticket_id=NULL WHERE ticket_id=?", (ticket_id,))
            c.execute("UPDATE outbox SET ticket_id=NULL WHERE ticket_id=?", (ticket_id,))
            c.execute("DELETE FROM tickets WHERE id=?", (ticket_id,))
        for name in files:  # remove a file only when no other ticket (e.g. a merge target) still uses it
            if not self.db.one("SELECT 1 FROM attachments WHERE stored_name=?", (name,)):
                (self.cfg.upload_dir / name).unlink(missing_ok=True)
        log.warning("ticket %s deleted by %s", t["number"], actor["email"] or actor["id"])
        return True

    def attach(self, ticket_id: int, filename: str, data: bytes, content_type: str | None = None,
               comment_id: int | None = None) -> tuple[int | None, str]:
        """Store a file after the checks of task 24. Returns (attachment id, '') or (None, Bulgarian reason)."""
        safe = Path(filename or "file").name[:120] or "file"
        err = self.policy.check(safe, data)
        if err:
            log.info("attachment %r on ticket %s refused: %s", safe, ticket_id, err)
            return None, err
        stored = f"{ticket_id}_{secrets.token_hex(8)}{Path(safe).suffix[:10]}"
        path = self.cfg.upload_dir / stored
        path.write_bytes(data)
        err = self.policy.scan(path)
        if err:
            path.unlink(missing_ok=True)
            return None, err
        # The type always comes from the (checked) extension, never from the sender: a client-supplied
        # "image/svg+xml; x" on a .png would otherwise be served inline as a script-running SVG.
        ctype = mimetypes.guess_type(safe)[0] or "application/octet-stream"
        aid = self.db.run(
            "INSERT INTO attachments (ticket_id, comment_id, filename, stored_name, content_type, size, created_at)"
            " VALUES (?,?,?,?,?,?,?)", (ticket_id, comment_id, safe, stored, ctype, len(data), iso(now())))
        return aid, ""

    def add_attachment(self, ticket_id: int, filename: str, data: bytes, content_type: str | None = None,
                       comment_id: int | None = None) -> int | None:
        return self.attach(ticket_id, filename, data, content_type, comment_id)[0]

    # ---- periodic --------------------------------------------------------------------------

    def check_sla(self) -> int:
        """Flag newly breached SLA targets and notify. Returns number of new breaches."""
        ts = iso(now())
        found = 0
        active = ",".join("?" * len(ACTIVE_STATUSES))
        rows = self.db.all(
            f"SELECT * FROM tickets WHERE status IN ({active}) AND status != 'waiting' AND ("
            " (response_breached=0 AND first_response_at IS NULL AND response_due < ?) OR"
            " (resolve_breached=0 AND resolve_due < ?))", (*ACTIVE_STATUSES, ts, ts))
        for r in rows:
            t = self._decorate(r)
            kinds = []
            if not t["response_breached"] and not t["first_response_at"] and t["response_due"] < ts:
                kinds.append("response")
            if not t["resolve_breached"] and t["resolve_due"] < ts:
                kinds.append("resolve")
            with self.db.tx() as c:
                for k in kinds:
                    c.execute(f"UPDATE tickets SET {k}_breached=1 WHERE id=?", (t["id"],))
                    self._event(c, t["id"], None, "sla", None, k)
            recipients = set()
            if t["assignee_id"]:
                a = self.db.one("SELECT email FROM users WHERE id=?", (t["assignee_id"],))
                if a and a["email"]:
                    recipients.add(a["email"])
            for adm in self.db.all("SELECT email FROM users WHERE role='admin' AND active=1"):
                if adm["email"]:
                    recipients.add(adm["email"])
            for k in kinds:
                for to in recipients:
                    self.mailer.sla_breach(t, to, k)
            found += len(kinds)
        return found

    def auto_close(self) -> int:
        cutoff = iso(now() - AUTO_CLOSE_AFTER)
        rows = self.db.all("SELECT id FROM tickets WHERE status='resolved' AND resolved_at < ?", (cutoff,))
        for r in rows:
            self.change_status(r["id"], None, "closed", notify=False)
        return len(rows)
