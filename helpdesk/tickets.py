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
from .i18n import N_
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
                 iso(created + timedelta(hours=float(sla["response_hours"]))),
                 iso(created + timedelta(hours=float(sla["resolve_hours"])))),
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
        elif priority in ("P1", "P2"):
            for s in self.staff():
                self.mailer.new_ticket_for_it(t, s["email"])
        return t

    # ---- list / search ---------------------------------------------------------------------

    def list(self, *, user, status: str | None = None, assignee: str | None = None, priority: str | None = None,
             category: str | None = None, q: str | None = None, mine: bool = False, limit: int = 500,
             source: str | None = None, sort: str | None = None, desc: bool = False) -> list[dict]:
        where, args = [], []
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
        if sort in SORT_COLUMNS:
            direction = "DESC" if desc else "ASC"
            sql += f" ORDER BY {SORT_COLUMNS[sort]} {direction}, t.id DESC LIMIT ?"
        else:
            sql += " ORDER BY CASE WHEN t.status IN ('resolved','closed') THEN 1 ELSE 0 END, t.priority, t.id DESC LIMIT ?"
        args.append(limit)
        return [self._decorate(r) for r in self.db.all(sql, tuple(args))]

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

    def change_status(self, ticket_id: int, actor, status: str, notify: bool = True) -> bool:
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
        # SLA pause while waiting for the user.
        if status == "waiting" and not t["paused_since"]:
            sets.append("paused_since=?")
            args.append(iso(ts))
        if t["status"] == "waiting" and t["paused_since"]:
            paused = ts - parse(t["paused_since"])
            sets += ["paused_since=NULL", "paused_seconds=paused_seconds+?", "resolve_due=?"]
            args += [int(paused.total_seconds()), iso(parse(t["resolve_due"]) + paused)]
            if not t["first_response_at"]:
                sets.append("response_due=?")
                args.append(iso(parse(t["response_due"]) + paused))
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
        if notify and status in ("in_progress", "waiting", "resolved", "closed"):
            requester = self.db.one("SELECT * FROM users WHERE id=?", (t["requester_id"],))
            if requester and not (actor and actor["id"] == requester["id"]):
                self.mailer.status_changed(self.get(ticket_id), requester, status)
        return True

    def assign(self, ticket_id: int, actor, assignee_id: int | None) -> bool:
        t = self.get(ticket_id)
        if not t or not is_staff(actor) or t["assignee_id"] == assignee_id:
            return False
        agent = None
        if assignee_id:
            agent = self.db.one("SELECT * FROM users WHERE id=? AND role IN ('agent','admin') AND active=1",
                                (assignee_id,))
            if not agent:
                return False
        with self.db.tx() as c:
            c.execute("UPDATE tickets SET assignee_id=?, updated_at=? WHERE id=?",
                      (assignee_id, iso(now()), ticket_id))
            if t["status"] == "new" and assignee_id:
                c.execute("UPDATE tickets SET status='open' WHERE id=?", (ticket_id,))
                self._event(c, ticket_id, actor["id"], "status", "new", "open")
            self._event(c, ticket_id, actor["id"], "assign",
                        str(t["assignee_id"]) if t["assignee_id"] else None,
                        str(assignee_id) if assignee_id else None)
        if agent and agent["id"] != actor["id"]:
            self.mailer.ticket_assigned(self.get(ticket_id), agent)
        return True

    def set_priority(self, ticket_id: int, actor, priority: str) -> bool:
        t = self.get(ticket_id)
        if not t or not is_staff(actor) or priority not in self.cfg["sla"] or priority == t["priority"]:
            return False
        sla = self._sla(priority)
        created = parse(t["created_at"])
        pause = timedelta(seconds=t["paused_seconds"])
        resp_due = created + timedelta(hours=float(sla["response_hours"])) + pause
        res_due = created + timedelta(hours=float(sla["resolve_hours"])) + pause
        ts = now()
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
            self._event(c, ticket_id, actor["id"], "priority", t["priority"], priority)
        return True

    def set_category(self, ticket_id: int, actor, category: str) -> bool:
        t = self.get(ticket_id)
        if not t or not is_staff(actor) or category not in self.cfg.categories or category == t["category"]:
            return False
        with self.db.tx() as c:
            c.execute("UPDATE tickets SET category=?, updated_at=? WHERE id=?", (category, iso(now()), ticket_id))
            self._event(c, ticket_id, actor["id"], "category", t["category"], category)
        return True

    def add_attachment(self, ticket_id: int, filename: str, data: bytes, content_type: str | None = None,
                       comment_id: int | None = None) -> int | None:
        if not data or len(data) > MAX_ATTACHMENT:
            return None
        safe = Path(filename or "file").name[:120] or "file"
        stored = f"{ticket_id}_{secrets.token_hex(8)}{Path(safe).suffix[:10]}"
        (self.cfg.upload_dir / stored).write_bytes(data)
        ctype = content_type or mimetypes.guess_type(safe)[0] or "application/octet-stream"
        return self.db.run(
            "INSERT INTO attachments (ticket_id, comment_id, filename, stored_name, content_type, size, created_at)"
            " VALUES (?,?,?,?,?,?,?)", (ticket_id, comment_id, safe, stored, ctype, len(data), iso(now())))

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
