"""Employee dossier, stage 4b (task 51): periodic access review by the direct managers.

A campaign takes a snapshot of every active employee's access - folders, the AD groups that matter (catalog groups,
privileged groups, groups outside the folder naming convention), accounts in systems outside AD, licences and
physical access - grouped by direct manager. Each manager gets a personal link (no sign-in) and confirms or asks to
remove every line. Employees without a manager are reviewed by IT. Privileged groups also need an administrator's
confirmation. Every removal becomes a checklist item of a "review" process with its own ticket, ticked
automatically once AD / the dossier shows the access is gone. All decisions go to the dossier history.
"""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta

from .adsync import PRIVILEGED, share_access
from .db import Database, iso, now, parse
from .i18n import N_, gettext
from .records import KINDS as RECORD_KINDS
from .security import new_token, token_hash

log = logging.getLogger("helpdesk.reviews")

LINE_KINDS = {"folder": N_("Папка"), "group": N_("Група в AD"), "record": N_("Запис")}
DECISIONS = {"keep": N_("Потвърдено"), "remove": N_("Да се махне"), "not_mine": N_("Не е в моя екип"), "": N_("Без отговор")}


class ReviewService:
    def __init__(self, cfg, db: Database, dossier, adsync, records, processes, mailer, audit):
        self.cfg = cfg
        self.db = db
        self.dossier = dossier
        self.adsync = adsync
        self.records = records
        self.processes = processes
        self.mailer = mailer
        self.audit = audit

    @property
    def conf(self) -> dict:
        return self.cfg["review"]

    # ---- reading ---------------------------------------------------------------------------

    def get(self, rid: int):
        return self.db.one("SELECT * FROM reviews WHERE id=?", (rid,))

    def all(self):
        return self.db.all(
            "SELECT r.*, (SELECT COUNT(*) FROM review_managers m WHERE m.review_id=r.id) AS reviewers,"
            " (SELECT COUNT(*) FROM review_managers m WHERE m.review_id=r.id AND m.submitted_at IS NOT NULL) AS answered,"
            " (SELECT COUNT(*) FROM review_lines l WHERE l.review_id=r.id AND l.kind<>'member') AS lines,"
            " (SELECT COUNT(*) FROM review_lines l WHERE l.review_id=r.id AND (l.decision='remove'"
            "  OR l.admin_decision='remove')) AS removals FROM reviews r ORDER BY r.id DESC")

    def reviewers(self, rid: int):
        return self.db.all(
            "SELECT m.*, e.name AS manager_name, e.email AS manager_email,"
            " (SELECT COUNT(DISTINCT l.employee_id) FROM review_lines l WHERE l.rm_id=m.id) AS people,"
            " (SELECT COUNT(*) FROM review_lines l WHERE l.rm_id=m.id AND l.decision='remove') AS removals"
            " FROM review_managers m LEFT JOIN employees e ON e.id=m.manager_id WHERE m.review_id=?"
            " ORDER BY m.manager_id IS NULL, e.name", (rid,))

    def reviewer(self, rm_id: int):
        return self.db.one("SELECT m.*, e.name AS manager_name, e.email AS manager_email, r.name AS review_name,"
                           " r.due_date, r.status AS review_status FROM review_managers m"
                           " JOIN reviews r ON r.id=m.review_id LEFT JOIN employees e ON e.id=m.manager_id WHERE m.id=?",
                           (rm_id,))

    def lines(self, rm_id: int) -> list[dict]:
        """Lines of one reviewer grouped by employee: [{emp, member, lines: [...]}]."""
        out: dict[int, dict] = {}
        for ln in self.db.all("SELECT l.*, e.name AS employee_name, e.position, e.department, e.emp_no"
                              " FROM review_lines l JOIN employees e ON e.id=l.employee_id WHERE l.rm_id=?"
                              " ORDER BY e.name, l.kind, l.label", (rm_id,)):
            g = out.setdefault(ln["employee_id"], {"id": ln["employee_id"], "name": ln["employee_name"],
                                                   "position": ln["position"], "department": ln["department"],
                                                   "member": None, "lines": []})
            if ln["kind"] == "member":
                g["member"] = dict(ln)
            else:
                g["lines"].append(dict(ln))
        return list(out.values())

    def privileged_pending(self, rid: int):
        return self.db.all("SELECT l.*, e.name AS employee_name FROM review_lines l JOIN employees e ON e.id=l.employee_id"
                           " WHERE l.review_id=? AND l.privileged=1 AND l.admin_decision='' ORDER BY e.name", (rid,))

    def removal_processes(self, rid: int):
        return self.db.all(
            "SELECT DISTINCT p.id, p.status, p.ticket_id, e.name AS employee_name, e.id AS employee_id,"
            " (SELECT COUNT(*) FROM process_items i WHERE i.process_id=p.id) AS total,"
            " (SELECT COUNT(*) FROM process_items i WHERE i.process_id=p.id AND i.state<>'open') AS closed"
            " FROM review_lines l JOIN processes p ON p.id=l.process_id JOIN employees e ON e.id=p.employee_id"
            " WHERE l.review_id=? ORDER BY e.name", (rid,))

    def stats(self, rid: int) -> dict:
        row = self.db.one(
            "SELECT COUNT(*) total, SUM(decision='keep') keep, SUM(decision='remove' OR admin_decision='remove') remove,"
            " SUM(decision='') open FROM review_lines WHERE review_id=? AND kind<>'member'", (rid,))
        not_mine = self.db.one("SELECT COUNT(*) n FROM review_lines WHERE review_id=? AND kind='member'"
                               " AND decision='not_mine'", (rid,))["n"]
        procs = self.removal_processes(rid)
        return {"total": row["total"] or 0, "keep": row["keep"] or 0, "remove": row["remove"] or 0,
                "open": row["open"] or 0, "not_mine": not_mine,
                "done": sum(p["closed"] for p in procs), "todo": sum(p["total"] for p in procs)}

    # ---- starting a campaign ---------------------------------------------------------------

    def snapshot(self, emp) -> list[tuple[str, str, str, int]]:
        """(kind, ref, label, privileged) for every access of an employee that is worth reviewing."""
        _ = gettext(self.cfg["server"].get("default_language") or "bg")
        account = self.adsync.account_for(emp)
        out = []
        for f in self.adsync.folder_access(emp, account):
            right = _("четене и писане") if f["access"] == "rw" else _("само четене")
            out.append(("folder", f["folder"], f"{f['folder']}: {right}", 0))
        if account and not account.get("missing") and not account.get("gone"):
            catalog = {r["ad_group"].lower() for r in self.db.all(
                "SELECT ad_group FROM catalog_items WHERE COALESCE(ad_group,'')<>''")}
            prefix = self.adsync.conf.get("share_prefix") or ""
            odd = set(share_access(account["groups"], prefix)[1])
            for g in account["groups"]:
                low = g.lower()
                if low in PRIVILEGED or low in catalog or g in odd:
                    out.append(("group", g, g, 1 if low in PRIVILEGED else 0))
        for r in self.records.records(emp["id"], include_ended=False):
            if r["kind"] in ("license", "system", "access"):
                label = f"{_(RECORD_KINDS[r['kind']])}: {self.records.title(r)}"
                if r["identifier"]:
                    label += f" ({r['identifier']})"
                if r["role"]:
                    label += f" · {r['role']}"
                out.append(("record", str(r["id"]), label, 0))
        return out

    def start(self, name: str, due: str | None, by: str) -> int:
        due = due or (date.today() + timedelta(days=int(self.conf.get("due_days") or 14))).isoformat()
        rid = self.db.run("INSERT INTO reviews (name, due_date, created_by, created_at) VALUES (?,?,?,?)",
                          (name.strip()[:100] or date.today().isoformat(), due, by[:200], iso(now())))
        rms: dict = {}
        for emp in self.db.all("SELECT * FROM employees WHERE status<>'left' ORDER BY name"):
            mgr = emp["manager_id"]
            if mgr and not self.db.one("SELECT 1 FROM employees WHERE id=? AND status<>'left'", (mgr,)):
                mgr = None  # the manager has left: IT reviews
            if mgr not in rms:
                rms[mgr] = self.db.run("INSERT INTO review_managers (review_id, manager_id) VALUES (?,?)", (rid, mgr))
            rm = rms[mgr]
            self.db.run("INSERT INTO review_lines (review_id, rm_id, employee_id, kind, label) VALUES (?,?,?,'member',?)",
                        (rid, rm, emp["id"], emp["name"]))
            for kind, ref, label, priv in self.snapshot(emp):
                self.db.run("INSERT INTO review_lines (review_id, rm_id, employee_id, kind, ref, label, privileged)"
                            " VALUES (?,?,?,?,?,?,?)", (rid, rm, emp["id"], kind, ref, label[:300], priv))
        for rm in rms.values():
            self.send(rm)
        return rid

    # ---- links -----------------------------------------------------------------------------

    def send(self, rm_id: int) -> bool:
        """Mail the manager a fresh link. False for IT (no manager) or a manager without e-mail."""
        rm = self.reviewer(rm_id)
        if not rm or rm["submitted_at"] or rm["review_status"] != "open" or not rm["manager_email"]:
            return False
        tok = new_token()
        expires = date.fromisoformat(rm["due_date"]) + timedelta(days=30)
        self.db.run("UPDATE review_managers SET token_hash=?, token_expires=?, sent_at=? WHERE id=?",
                    (token_hash(tok), expires.isoformat() + "T23:59:59+00:00", iso(now()), rm_id))
        people = self.db.one("SELECT COUNT(*) n FROM review_lines WHERE rm_id=? AND kind='member'", (rm_id,))["n"]
        _ = gettext(self.mailer.lang_for(rm["manager_email"]))
        link = f"{self.cfg['server']['base_url'].rstrip('/')}/review/{tok}"
        due = date.fromisoformat(rm["due_date"]).strftime("%d.%m.%Y")
        body = "\n".join([
            _("Здравейте, {name},").format(name=rm["manager_name"]), "",
            _("Моля, прегледайте достъпа на вашите служители ({n}): папки, системи, лицензи.").format(n=people),
            _("Потвърдете или посочете какво да се махне."),
            _("Срок: {date}").format(date=due), "", link, "",
            _("Линкът е личен. Прегледът се изисква от политиката за киберсигурност (NIS2).")])
        self.mailer.queue(rm["manager_email"], f"{_('Преглед на достъпа')} {rm['review_name']} - {_('срок')} {due}", body)
        return True

    def by_token(self, tok: str):
        if not tok or len(tok) > 200:
            return None
        m = self.db.one("SELECT id, token_expires FROM review_managers WHERE token_hash=? AND submitted_at IS NULL",
                        (token_hash(tok),))
        if not m or not m["token_expires"] or parse(m["token_expires"]) < now():
            return None
        rm = self.reviewer(m["id"])
        return rm if rm and rm["review_status"] == "open" else None

    # ---- answers ---------------------------------------------------------------------------

    def submit(self, rm_id: int, form, by: str) -> bool:
        rm = self.reviewer(rm_id)
        if not rm or rm["submitted_at"] or rm["review_status"] != "open":
            return False
        ts = iso(now())
        for ln in self.db.all("SELECT * FROM review_lines WHERE rm_id=?", (rm_id,)):
            raw = str(form.get(f"d{ln['id']}") or "")
            if ln["kind"] == "member":
                decision = "not_mine" if raw == "not_mine" else "keep"
            else:
                decision = "remove" if raw == "remove" else "keep"
            self.db.run("UPDATE review_lines SET decision=?, note=?, decided_by=?, decided_at=? WHERE id=?",
                        (decision, str(form.get(f"n{ln['id']}") or "").strip()[:500], by[:200], ts, ln["id"]))
        self.db.run("UPDATE review_managers SET submitted_at=?, submitted_by=?, token_hash=NULL WHERE id=?",
                    (ts, by[:200], rm_id))
        for group in self.lines(rm_id):
            keep = [ln["label"] for ln in group["lines"] if ln["decision"] == "keep"]
            remove = [ln for ln in group["lines"] if ln["decision"] == "remove"]
            parts = [f"{rm['review_name']}: {by}"]
            if group["member"] and group["member"]["decision"] == "not_mine":
                parts.append("не е в моя екип")
            if keep:
                parts.append("потвърди: " + ", ".join(keep))
            if remove:
                parts.append("махане: " + ", ".join(ln["label"] for ln in remove))
            self.audit.add({"id": None, "name": by}, "review_answer", target=group["name"], details="; ".join(parts),
                           employee_id=group["id"])
            if remove:
                self.create_removals(rm["review_id"], group["id"], remove, by)
        return True

    def admin_decide(self, line_id: int, decision: str, actor) -> bool:
        ln = self.db.one("SELECT * FROM review_lines WHERE id=? AND privileged=1", (line_id,))
        if not ln or decision not in ("keep", "remove") or ln["admin_decision"]:
            return False
        self.db.run("UPDATE review_lines SET admin_decision=?, admin_by=? WHERE id=?", (decision, actor["name"], line_id))
        rev = self.get(ln["review_id"])
        self.audit.add(actor, "review_answer", target=ln["label"],
                       details=f"{rev['name']}: {actor['name']} (администратор) - "
                               + ("потвърди" if decision == "keep" else "махане") + f": {ln['label']}",
                       employee_id=ln["employee_id"])
        if decision == "remove" and ln["decision"] != "remove":
            self.create_removals(ln["review_id"], ln["employee_id"], [dict(ln)], actor["name"])
        return True

    def create_removals(self, rid: int, emp_id: int, lines: list, by: str) -> int:
        """Removal items for IT, in one 'review' process per employee and campaign."""
        _ = gettext(self.cfg["server"].get("default_language") or "bg")
        rev = self.get(rid)
        items = []
        for ln in lines:
            if ln["kind"] == "folder":
                items.append((f"{_('Махни достъпа до папка')} {ln['ref']}", f"no_folder:{ln['ref']}"))
            elif ln["kind"] == "group":
                items.append((f"{_('Махни от групата')} {ln['ref']}", f"no_group:{ln['ref']}"))
            elif ln["kind"] == "record":
                items.append((f"{_('Махни')}: {ln['label']}", f"record_ended:{ln['ref']}"))
            if ln.get("note"):
                items[-1] = (items[-1][0] + f" ({ln['note']})", items[-1][1])
        existing = self.db.one("SELECT DISTINCT l.process_id FROM review_lines l JOIN processes p ON p.id=l.process_id"
                               " WHERE l.review_id=? AND l.employee_id=? AND p.status IN ('request','open')",
                               (rid, emp_id))
        if existing and existing["process_id"]:
            pid = existing["process_id"]
        else:
            admin = self.db.one("SELECT * FROM users WHERE role='admin' AND active=1 ORDER BY id")
            pid = self.processes.start("review", emp_id, admin, None, None)
            self.db.run("UPDATE processes SET form_json=? WHERE id=?",
                        (json.dumps({"review": rev["name"]}, ensure_ascii=False), pid))
        self.processes.add_items(pid, items, by)
        for ln in lines:
            self.db.run("UPDATE review_lines SET process_id=? WHERE id=?", (pid, ln["id"]))
        return pid

    def close(self, rid: int) -> bool:
        rev = self.get(rid)
        if not rev or rev["status"] != "open":
            return False
        self.db.run("UPDATE reviews SET status='closed', closed_at=? WHERE id=?", (iso(now()), rid))
        self.db.run("UPDATE review_managers SET token_hash=NULL WHERE review_id=?", (rid,))
        return True

    # ---- background: reminders and automatic campaigns -------------------------------------

    def tick(self) -> int:
        n = 0
        remind = int(self.conf.get("remind_days") or 5)
        for rm in self.db.all("SELECT m.id, m.sent_at FROM review_managers m JOIN reviews r ON r.id=m.review_id"
                              " WHERE r.status='open' AND m.submitted_at IS NULL AND m.reminded_at IS NULL"
                              " AND m.sent_at IS NOT NULL"):
            if parse(rm["sent_at"]) < now() - timedelta(days=remind) and self.send(rm["id"]):
                self.db.run("UPDATE review_managers SET reminded_at=? WHERE id=?", (iso(now()), rm["id"]))
                n += 1
        it = [x.strip() for x in self.cfg["dossier_notify"].get("it_emails") or [] if x.strip()]
        for rev in self.db.all("SELECT * FROM reviews WHERE status='open' AND due_date<?", (date.today().isoformat(),)):
            key = f"review:{rev['id']}:overdue"
            late = [r for r in self.reviewers(rev["id"]) if not r["submitted_at"]]
            if not late or self.db.one("SELECT 1 FROM dossier_alerts WHERE key=?", (key,)):
                continue
            self.db.run("INSERT INTO dossier_alerts (key, sent_at) VALUES (?,?)", (key, iso(now())))
            for addr in it:
                _ = gettext(self.mailer.lang_for(addr))
                names = ", ".join(r["manager_name"] or _("ИТ (служители без ръководител)") for r in late)
                self.mailer.queue(addr, f"[{_('Досиета')}] {_('Преглед на достъпа')} {rev['name']}: "
                                        f"{_('не са отговорили {n}').format(n=len(late))}",
                                  "\n".join([_("Срокът мина. Не са отговорили:"), names, "",
                                             f"{self.cfg['server']['base_url'].rstrip('/')}/reviews/{rev['id']}"]))
            n += 1
        if self.conf.get("auto"):
            today = date.today()
            months = {int(m) for m in self.conf.get("months") or []}
            if today.month in months and not self.db.one(
                    "SELECT 1 FROM reviews WHERE substr(created_at,1,7)=?", (today.strftime("%Y-%m"),)):
                q = (today.month - 1) // 3 + 1
                self.start(f"Q{q} {today.year}", None, "автоматично")
                n += 1
        return n
