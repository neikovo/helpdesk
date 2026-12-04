"""Employee dossier, stage 3 (task 49): onboarding, change and offboarding as tickets with a checklist.

A process starts from a dossier and opens a ticket. The direct manager gets a link to an online form (no sign-in
needed) and says what the person needs: equipment, folder and other access, software - or, when someone leaves,
where the mail and files go. The filled-in form is the manager's approval: the checklist is built from it and from
the checklist template of that kind of process. Every item records who did it and when; an item that does not
apply needs a reason. Items the system can see for itself (equipment given or returned, signed protocols, AD
account state, groups and folders) are ticked automatically. The ticket cannot be resolved while items are open.
"""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta

from .db import Database, iso, now, parse
from .dossier import ASSET_KINDS
from .i18n import N_, gettext
from .security import new_token, token_hash

log = logging.getLogger("helpdesk.processes")

KINDS = {"onboard": N_("Постъпване"), "change": N_("Промяна"), "offboard": N_("Напускане"),
         "review": N_("Махане на достъп (преглед)")}  # review: created by the access review (task 51)
STARTABLE = ("onboard", "change", "offboard")
STATES = {"request": N_("Чака формата на ръководителя"), "open": N_("В изпълнение"), "done": N_("Завършен"),
          "cancelled": N_("Отказан")}
TOKEN_DAYS = 30

# Checklist items the system cannot check; one per line, edited in Dossiers -> Catalog (section 6 of the spec).
DEFAULT_TEMPLATES = {
    "onboard": "\n".join([
        "Имейл кутия и лиценз Microsoft 365",
        "Teams и споделени кутии",
        "Подготовка на компютъра: BitLocker, обновления, антивирусна",
        "Акаунти в бизнес системите извън AD",
        "Правила за ползване на ИТ - подписани",
        "Обучение по киберсигурност и включване на MFA",
    ]),
    "change": "\n".join([
        "Смяна на OU, длъжност и отдел в AD",
        "Преглед на достъпите до системи извън AD",
    ]),
    "offboard": "\n".join([
        "Смяна на паролата, прекъсване на сесиите и MFA устройствата",
        "Пренасочване на пощата и архив на кутията",
        "Спиране на VPN и отдалечения достъп",
        "Прехвърляне на файловете от личните папки (OneDrive / H:)",
        "Деактивиран акаунт - изтриване след 30-90 дни (напомняне)",
    ]),
}
SAMPLE_CATALOG = [
    ("access", "VPN (отдалечен достъп)", "VPN_Users"), ("access", "Remote Desktop", ""),
    ("access", "Споделена кутия office@", ""), ("access", "Счетоводен софтуер", "APP_Accounting"),
    ("access", "Банкиране / портали на НАП и НОИ", ""), ("access", "Принтери на етажа", ""),
    ("software", "Microsoft Office", ""), ("software", "Adobe Acrobat Reader", ""),
    ("software", "Браузър Chrome", ""), ("software", "7-Zip", ""), ("software", "Счетоводна програма", ""),
    ("software", "КЕП - драйвер и софтуер за подписа", ""),
]


class ProcessService:
    def __init__(self, cfg, db: Database, tickets, dossier, adsync, mailer, audit):
        self.cfg = cfg
        self.db = db
        self.tickets = tickets
        self.dossier = dossier
        self.adsync = adsync
        self.mailer = mailer
        self.audit = audit

    # ---- catalog & templates ---------------------------------------------------------------

    def catalog(self, kind: str, active_only: bool = True):
        return self.db.all("SELECT * FROM catalog_items WHERE kind=?" + (" AND active=1" if active_only else "")
                           + " ORDER BY sort, name", (kind,))

    def template(self, kind: str) -> list[str]:
        text = self.cfg["process_templates"].get(kind)
        if text is None:
            text = DEFAULT_TEMPLATES.get(kind, "")
        return [ln.strip() for ln in str(text).splitlines() if ln.strip()]

    def add_samples(self) -> int:
        n = 0
        for kind, name, group in SAMPLE_CATALOG:
            if not self.db.one("SELECT 1 FROM catalog_items WHERE kind=? AND name=?", (kind, name)):
                self.db.run("INSERT INTO catalog_items (kind, name, ad_group, sort) VALUES (?,?,?,?)",
                            (kind, name, group, n))
                n += 1
        return n

    # ---- reading ---------------------------------------------------------------------------

    def get(self, pid: int):
        return self.db.one("SELECT p.*, e.name AS employee_name, e.emp_no, m.name AS manager_name,"
                           " m.email AS manager_email FROM processes p JOIN employees e ON e.id=p.employee_id"
                           " LEFT JOIN employees m ON m.id=p.manager_id WHERE p.id=?", (pid,))

    def for_employee(self, emp_id: int):
        return self.db.all("SELECT p.*, (SELECT COUNT(*) FROM process_items i WHERE i.process_id=p.id) AS total,"
                           " (SELECT COUNT(*) FROM process_items i WHERE i.process_id=p.id AND i.state<>'open') AS closed"
                           " FROM processes p WHERE p.employee_id=? ORDER BY p.id DESC", (emp_id,))

    def active(self):
        return self.db.all("SELECT p.*, e.name AS employee_name, e.emp_no,"
                           " (SELECT COUNT(*) FROM process_items i WHERE i.process_id=p.id) AS total,"
                           " (SELECT COUNT(*) FROM process_items i WHERE i.process_id=p.id AND i.state<>'open') AS closed"
                           " FROM processes p JOIN employees e ON e.id=p.employee_id"
                           " WHERE p.status IN ('request','open') ORDER BY p.due_date IS NULL, p.due_date, p.id")

    def items(self, pid: int):
        return self.db.all("SELECT * FROM process_items WHERE process_id=? ORDER BY sort, id", (pid,))

    def form(self, p) -> dict:
        return json.loads(p["form_json"] or "{}")

    def by_ticket(self, ticket_id: int):
        return self.db.one("SELECT * FROM processes WHERE ticket_id=?", (ticket_id,))

    def open_items(self, ticket_id: int) -> int:
        """Items still open on the process of this ticket (the ticket cannot be resolved while > 0)."""
        p = self.by_ticket(ticket_id)
        if not p or p["status"] in ("done", "cancelled"):
            return 0
        if p["status"] == "request":
            return max(1, len(self.items(p["id"])))
        self.refresh(p["id"])
        return self.db.one("SELECT COUNT(*) n FROM process_items WHERE process_id=? AND state='open'", (p["id"],))["n"]

    def progress(self, ticket_id: int) -> dict | None:
        p = self.by_ticket(ticket_id)
        if not p:
            return None
        rows = self.items(p["id"])
        return {"id": p["id"], "kind": p["kind"], "status": p["status"], "total": len(rows),
                "closed": sum(1 for r in rows if r["state"] != "open")}

    # ---- starting --------------------------------------------------------------------------

    def start(self, kind: str, emp_id: int, actor, due: str | None, manager_id: int | None) -> int:
        emp = self.dossier.employee(emp_id)
        assert kind in KINDS and emp
        _ = gettext(self.cfg["server"].get("default_language") or "bg")
        mgr = self.dossier.employee(manager_id) if manager_id else None
        requester = None
        if mgr and mgr["user_id"]:
            requester = self.db.one("SELECT * FROM users WHERE id=? AND active=1", (mgr["user_id"],))
        cat = next((c for c in ("Достъп / пароли", "Достъп / акаунти", "Достъп") if c in self.cfg.categories), None)
        when = f" ({date.fromisoformat(due).strftime('%d.%m.%Y')})" if due else ""
        t = self.tickets.create(
            requester_id=(requester or actor)["id"], created_by_id=actor["id"], source="phone", category=cat,
            subject=f"{_(KINDS[kind])}: {emp['name']}{when}",
            description=_("Процес за служител {emp} ({no}). Чеклистата е в досието.").format(emp=emp["name"],
                                                                                           no=emp["emp_no"]))
        pid = self.db.run("INSERT INTO processes (kind, employee_id, ticket_id, status, manager_id, due_date,"
                          " created_by, created_at) VALUES (?,?,?,'request',?,?,?,?)",
                          (kind, emp_id, t["id"], mgr["id"] if mgr else None, due, actor["id"], iso(now())))
        return pid

    def add_items(self, pid: int, items: list[tuple[str, str]], by: str = "") -> None:
        """Append checklist items to an open process (task 51: removals from an access review)."""
        start = self.db.one("SELECT COALESCE(MAX(sort), -1) + 1 n FROM process_items WHERE process_id=?", (pid,))["n"]
        for i, (text, auto) in enumerate(items):
            self.db.run("INSERT INTO process_items (process_id, sort, text, auto) VALUES (?,?,?,?)",
                        (pid, start + i, text[:500], auto))
        self.db.run("UPDATE processes SET status='open', token_hash=NULL, submitted_by=COALESCE(NULLIF(submitted_by,''), ?),"
                    " submitted_at=COALESCE(submitted_at, ?) WHERE id=?", (by[:200], iso(now()), pid))
        self.refresh(pid)

    def new_link(self, pid: int) -> str:
        """A fresh link to the manager's form (any older link stops working)."""
        tok = new_token()
        self.db.run("UPDATE processes SET token_hash=?, token_expires=? WHERE id=?",
                    (token_hash(tok), iso(now() + timedelta(days=TOKEN_DAYS)), pid))
        return f"{self.cfg['server']['base_url'].rstrip('/')}/form/{tok}"

    def send_form(self, pid: int) -> bool:
        """Mail the manager the link to the form. False when the manager has no e-mail."""
        p = self.get(pid)
        if not p or p["status"] != "request" or not p["manager_email"]:
            return False
        link = self.new_link(pid)
        _ = gettext(self.mailer.lang_for(p["manager_email"]))
        what = {"onboard": _("Моля, попълнете какво да подготви ИТ: оборудване, достъп и софтуер."),
                "change": _("Моля, попълнете новата длъжност и отдел, и какъв достъп да се добави или махне."),
                "offboard": _("Моля, потвърдете последния работен ден и къде да отидат пощата и файловете.")}[p["kind"]]
        when = f" · {date.fromisoformat(p['due_date']).strftime('%d.%m.%Y')}" if p["due_date"] else ""
        body = "\n".join([
            _("Здравейте, {name},").format(name=p["manager_name"]), "",
            f"{_(KINDS[p['kind']])}: {p['employee_name']}{when}", what, "",
            link, "",
            _("Линкът е личен и важи {d} дни. Попълнената форма е вашето одобрение.").format(d=TOKEN_DAYS)])
        self.mailer.queue(p["manager_email"], f"{_(KINDS[p['kind']])}: {p['employee_name']} - {_('попълнете формата')}",
                          body, ticket_id=p["ticket_id"])
        self.db.run("UPDATE processes SET reminded_at=NULL WHERE id=?", (pid,))
        return True

    def by_token(self, tok: str):
        if not tok or len(tok) > 200:
            return None
        p = self.db.one("SELECT id, token_expires FROM processes WHERE token_hash=? AND status='request'",
                        (token_hash(tok),))
        if not p or not p["token_expires"] or parse(p["token_expires"]) < now():
            return None
        return self.get(p["id"])

    # ---- the manager's form ----------------------------------------------------------------

    def parse_form(self, kind: str, form) -> dict:
        def txt(k, n=2000):
            return str(form.get(k) or "").strip()[:n]
        out: dict = {"notes": txt("notes")}
        if kind == "offboard":
            out.update(last_day=txt("last_day", 10), forward_to=txt("forward_to", 300), files_to=txt("files_to", 300))
            return out
        eq = {}
        for k in ASSET_KINDS:
            q = str(form.get(f"eq_{k}") or "0")
            if q.isdigit() and int(q) > 0:
                eq[k] = min(int(q), 20)
        folders = {}
        for key in form.keys():
            if key.startswith("folder:"):
                v = form.get(key)
                if v in ("rw", "ro"):
                    folders[key[7:][:200]] = v
        new_folder = txt("folder_new", 200)
        if new_folder:
            folders[new_folder] = "ro" if form.get("folder_new_access") == "ro" else "rw"
        ids = {r["id"] for r in self.db.all("SELECT id FROM catalog_items WHERE active=1")}
        out.update(
            equipment=eq, equipment_notes=txt("equipment_notes"), folders=folders,
            access=[int(v) for v in form.getlist("access") if str(v).isdigit() and int(v) in ids],
            access_other=txt("access_other"),
            software=[int(v) for v in form.getlist("software") if str(v).isdigit() and int(v) in ids],
            software_other=txt("software_other"))
        if kind == "change":
            mgr = str(form.get("new_manager_id") or "")
            out.update(new_position=txt("new_position", 200), new_department=txt("new_department", 200),
                       new_manager_id=int(mgr) if mgr.isdigit() else None,
                       remove_folders=[str(v)[:200] for v in form.getlist("remove_folder")],
                       remove_groups=[str(v)[:200] for v in form.getlist("remove_group")])
        return out

    def submit(self, pid: int, data: dict, by: str, actor=None) -> bool:
        """Store the manager's answers, build the checklist and move the process on. Returns False if closed."""
        p = self.get(pid)
        if not p or p["status"] != "request":
            return False
        if p["kind"] == "offboard" and data.get("last_day"):
            try:
                p_due = date.fromisoformat(data["last_day"]).isoformat()
                self.db.run("UPDATE processes SET due_date=? WHERE id=?", (p_due, pid))
            except ValueError:
                pass
        if p["kind"] == "change":
            self._apply_change(p, data, by, actor)
        self.db.run("UPDATE processes SET form_json=?, status='open', token_hash=NULL, submitted_by=?, submitted_at=?"
                    " WHERE id=?", (json.dumps(data, ensure_ascii=False), by[:200], iso(now()), pid))
        self.db.run("DELETE FROM process_items WHERE process_id=?", (pid,))
        for i, (text, auto) in enumerate(self.build_items(p["kind"], data, p["employee_id"])):
            self.db.run("INSERT INTO process_items (process_id, sort, text, auto) VALUES (?,?,?,?)",
                        (pid, i, text[:500], auto))
        p = self.get(pid)
        summary = self.summary(p, gettext(self.cfg["server"].get("default_language") or "bg"))
        if p["ticket_id"]:
            self.tickets.add_comment(p["ticket_id"], actor, summary, internal=False, notify=False)
        self.audit.add(actor or {"id": None, "name": by}, "process_form", target=f"{p['emp_no']} {p['employee_name']}",
                       details=f"{p['kind']} № {pid}: {by}", employee_id=p["employee_id"])
        self.refresh(pid)
        return True

    def _apply_change(self, p, data, by, actor):
        emp = self.dossier.employee(p["employee_id"])
        sets, notes = {}, []
        for field, key, label in (("position", "new_position", "Длъжност"), ("department", "new_department", "Отдел")):
            if data.get(key) and data[key] != emp[field]:
                sets[field] = data[key]
                notes.append(f"{label}: {emp[field] or '—'} → {data[key]}")
        mid = data.get("new_manager_id")
        if mid and mid != emp["manager_id"] and mid != emp["id"] and self.dossier.employee(mid):
            sets["manager_id"] = mid
            notes.append(f"Ръководител: {emp['manager_name'] or '—'} → {self.dossier.employee(mid)['name']}")
        if sets:
            self.db.run(f"UPDATE employees SET {', '.join(k + '=?' for k in sets)}, updated_at=? WHERE id=?",
                        (*sets.values(), iso(now()), emp["id"]))
            self.audit.add(actor or {"id": None, "name": by}, "employee_save", target=f"{emp['emp_no']} {emp['name']}",
                           details="; ".join(notes), employee_id=emp["id"])

    def build_items(self, kind: str, data: dict, emp_id: int) -> list[tuple[str, str]]:
        _ = gettext(self.cfg["server"].get("default_language") or "bg")
        items: list[tuple[str, str]] = []
        cat = {r["id"]: r for r in self.db.all("SELECT * FROM catalog_items")}
        if kind == "onboard":
            items.append((_("AD акаунт - създаден в правилния OU и активен"), "ad_enabled"))
        if kind in ("onboard", "change"):
            have = {}
            for a in self.dossier.assets(employee_id=emp_id):
                have[a["kind"]] = have.get(a["kind"], 0) + 1
            for k, q in (data.get("equipment") or {}).items():
                if k in ASSET_KINDS:
                    need = q + (have.get(k, 0) if kind == "change" else 0)
                    items.append((f"{_('Зачисли')}: {_(ASSET_KINDS[k][1])} × {q}", f"asset:{k}:{need}"))
            if data.get("equipment_notes"):
                items.append((f"{_('Оборудване')}: {data['equipment_notes']}", ""))
            for folder, right in (data.get("folders") or {}).items():
                label = _("четене и писане") if right == "rw" else _("само четене")
                items.append((f"{_('Достъп до папка')} {folder}: {label}", f"folder:{right}:{folder}"))
            for cid in data.get("access") or []:
                c = cat.get(cid)
                if c:
                    items.append((f"{_('Достъп')}: {c['name']}" + (f" ({c['ad_group']})" if c["ad_group"] else ""),
                                  f"group:{c['ad_group']}" if c["ad_group"] else ""))
            if data.get("access_other"):
                items.append((f"{_('Достъп')}: {data['access_other']}", ""))
            for cid in data.get("software") or []:
                c = cat.get(cid)
                if c:
                    items.append((f"{_('Софтуер')}: {c['name']}", ""))
            if data.get("software_other"):
                items.append((f"{_('Софтуер')}: {data['software_other']}", ""))
        if kind == "change":
            for folder in data.get("remove_folders") or []:
                items.append((f"{_('Махни достъпа до папка')} {folder}", f"no_folder:{folder}"))
            for g in data.get("remove_groups") or []:
                items.append((f"{_('Махни от групата')} {g}", f"no_group:{g}"))
        if kind == "offboard":
            items.append((_("AD акаунтът е забранен в последния работен ден"), "ad_disabled"))
            if data.get("forward_to"):
                items.append((f"{_('Пренасочи пощата към')} {data['forward_to']}", ""))
            if data.get("files_to"):
                items.append((f"{_('Прехвърли файловете на')} {data['files_to']}", ""))
            items.append((_("Цялата техника е върната с протокол"), "no_assets"))
            if getattr(self, "records", None):  # task 50: every open licence / account / access
                items += self.records.offboard_items(emp_id)
        items += [(t, "") for t in self.template(kind)]
        if kind in ("onboard", "offboard"):
            items.append((_("Подписани приемо-предавателни протоколи (сканирани)"), "signed"))
        if kind == "offboard":
            items.append((_("Статус „Напуснал“ и дата на напускане в досието"), "status_left"))
        return items

    def summary(self, p, _) -> str:
        d = self.form(p)
        cat = {r["id"]: r["name"] for r in self.db.all("SELECT id, name FROM catalog_items")}
        lines = [_("Формата е попълнена от {who} на {when}.").format(
            who=p["submitted_by"] or "-", when=self.mailer._dt(p["submitted_at"]))]
        if p["kind"] == "review":
            return "\n".join(lines[:1] + [f"{_('Преглед на достъпа')}: {d.get('review', '-')}"])
        if p["kind"] == "offboard":
            lines += [f"{_('Последен работен ден')}: {p['due_date'] or '-'}",
                      f"{_('Поща към')}: {d.get('forward_to') or '-'}", f"{_('Файлове към')}: {d.get('files_to') or '-'}"]
        else:
            if p["kind"] == "change":
                lines += [f"{_('Нова длъжност')}: {d.get('new_position') or '-'}",
                          f"{_('Нов отдел')}: {d.get('new_department') or '-'}"]
            eq = ", ".join(f"{_(ASSET_KINDS[k][1])} × {q}" for k, q in (d.get("equipment") or {}).items() if k in ASSET_KINDS)
            lines.append(f"{_('Оборудване')}: {eq or '-'}" + (f" ({d['equipment_notes']})" if d.get("equipment_notes") else ""))
            fol = ", ".join(f"{f} ({r.upper()})" for f, r in (d.get("folders") or {}).items())
            lines.append(f"{_('Папки')}: {fol or '-'}")
            acc = [cat[i] for i in d.get("access") or [] if i in cat] + ([d["access_other"]] if d.get("access_other") else [])
            lines.append(f"{_('Достъп')}: {', '.join(acc) or '-'}")
            sw = [cat[i] for i in d.get("software") or [] if i in cat] + ([d["software_other"]] if d.get("software_other") else [])
            lines.append(f"{_('Софтуер')}: {', '.join(sw) or '-'}")
            if p["kind"] == "change" and (d.get("remove_folders") or d.get("remove_groups")):
                lines.append(f"{_('Да се махне')}: {', '.join((d.get('remove_folders') or []) + (d.get('remove_groups') or []))}")
        if d.get("notes"):
            lines.append(f"{_('Бележка')}: {d['notes']}")
        return "\n".join(lines)

    # ---- checklist -------------------------------------------------------------------------

    def set_item(self, pid: int, iid: int, state: str, actor, note: str = "") -> str:
        """'' when changed, else the Bulgarian reason."""
        p = self.get(pid)
        item = self.db.one("SELECT * FROM process_items WHERE id=? AND process_id=?", (iid, pid))
        if not p or not item or p["status"] != "open" or state not in ("open", "done", "na"):
            return N_("Точката не може да се промени.")
        if state == "na" and not note.strip():
            return N_("Напишете защо точката не се отнася.")
        if state == "open":
            self.db.run("UPDATE process_items SET state='open', note='', done_by='', done_at=NULL WHERE id=?", (iid,))
        else:
            self.db.run("UPDATE process_items SET state=?, note=?, done_by=?, done_at=? WHERE id=?",
                        (state, note.strip()[:500], actor["name"], iso(now()), iid))
        return ""

    def _rule_met(self, rule: str, emp, account, folders, assets) -> bool:
        kind, _, arg = rule.partition(":")
        groups = {g.lower() for g in (account or {}).get("groups") or []}
        live = account and not account.get("missing") and not account.get("gone")
        if kind == "ad_enabled":
            return bool(live and not account["disabled"])
        if kind == "ad_disabled":
            return bool(account and not account.get("missing") and (account["disabled"] or account.get("gone")))
        if kind == "asset":
            k, _, n = arg.partition(":")
            return sum(1 for a in assets if a["kind"] == k) >= int(n or 1)
        if kind == "no_assets":
            return not assets
        if kind == "status_left":
            return emp["status"] == "left"
        if kind == "group":
            return bool(live and arg.lower() in groups)
        if kind == "no_group":
            return bool(live and arg.lower() not in groups)
        if kind == "folder":
            right, _, name = arg.partition(":")
            f = folders.get(name.lower())
            return bool(f and (f["access"] == "rw" or right == "ro"))
        if kind == "no_folder":
            return arg.lower() not in folders
        if kind == "record_ended" and getattr(self, "records", None):
            return arg.isdigit() and self.records.is_ended(int(arg))
        return False

    def refresh(self, pid: int) -> int:
        """Tick the automatic items that the dossier / AD now confirm. Returns how many were ticked."""
        p = self.get(pid)
        if not p or p["status"] != "open":
            return 0
        emp = self.dossier.employee(p["employee_id"])
        account = self.adsync.account_for(emp)
        folders = {f["folder"].lower(): f for f in self.adsync.folder_access(emp, account)}
        assets = self.dossier.assets(employee_id=emp["id"])
        n = 0
        for it in self.items(pid):
            if it["state"] != "open" or not it["auto"]:
                continue
            if it["auto"] == "signed":
                hos = self.db.all("SELECT signed_file FROM handovers WHERE employee_id=? AND created_at>=?",
                                  (emp["id"], p["created_at"]))
                ok = bool(hos) and all(h["signed_file"] for h in hos)
            else:
                ok = self._rule_met(it["auto"], emp, account, folders, assets)
            if ok:
                self.db.run("UPDATE process_items SET state='done', done_by='автоматично', done_at=? WHERE id=?",
                            (iso(now()), it["id"]))
                n += 1
        t = self.tickets.get(p["ticket_id"]) if p["ticket_id"] else None
        if t and t["status"] in ("resolved", "closed") and not self.db.one(
                "SELECT 1 FROM process_items WHERE process_id=? AND state='open'", (pid,)):
            self.db.run("UPDATE processes SET status='done', closed_at=? WHERE id=?", (iso(now()), pid))
        return n

    def refresh_all(self) -> int:
        return sum(self.refresh(p["id"]) for p in self.db.all("SELECT id FROM processes WHERE status='open'"))

    def cancel(self, pid: int, actor, reason: str) -> bool:
        p = self.get(pid)
        if not p or p["status"] in ("done", "cancelled"):
            return False
        self.db.run("UPDATE processes SET status='cancelled', token_hash=NULL, closed_at=? WHERE id=?", (iso(now()), pid))
        if p["ticket_id"]:
            _ = gettext(self.cfg["server"].get("default_language") or "bg")
            self.tickets.add_comment(p["ticket_id"], actor, f"{_('Процесът е отказан')}: {reason}", internal=True)
            self.tickets.change_status(p["ticket_id"], actor, "closed", notify=False)
        return True

    # ---- reminders (background loop) -------------------------------------------------------

    def remind(self) -> int:
        """Manager has not filled in the form for 2 days -> a new link once; last day passed with the AD account
        still active / start date close with open items -> mail to IT once."""
        n = 0
        cutoff = now() - timedelta(days=2)
        for p in self.db.all("SELECT id, created_at FROM processes WHERE status='request' AND reminded_at IS NULL"):
            if parse(p["created_at"]) < cutoff and self.send_form(p["id"]):
                self.db.run("UPDATE processes SET reminded_at=? WHERE id=?", (iso(now()), p["id"]))
                n += 1
        it = [x.strip() for x in self.cfg["dossier_notify"].get("it_emails") or [] if x.strip()]
        today = date.today()
        for p in self.db.all("SELECT * FROM processes WHERE status='open' AND due_date IS NOT NULL"):
            self.refresh(p["id"])
            due = date.fromisoformat(p["due_date"])
            open_n = self.db.one("SELECT COUNT(*) n FROM process_items WHERE process_id=? AND state='open'",
                                 (p["id"],))["n"]
            if not open_n:
                continue
            key = None
            if p["kind"] == "offboard" and today > due and self.db.one(
                    "SELECT 1 FROM process_items WHERE process_id=? AND auto='ad_disabled' AND state='open'", (p["id"],)):
                key, msg = f"proc:{p['id']}:ad", N_("Последният работен ден мина, а AD акаунтът още не е забранен")
            elif p["kind"] == "onboard" and 0 <= (due - today).days <= 2:
                key, msg = f"proc:{p['id']}:start", N_("Служителят постъпва скоро, а чеклистата не е завършена")
            if not key or self.db.one("SELECT 1 FROM dossier_alerts WHERE key=?", (key,)):
                continue
            self.db.run("INSERT INTO dossier_alerts (key, sent_at) VALUES (?,?)", (key, iso(now())))
            full = self.get(p["id"])
            for addr in it:
                _ = gettext(self.mailer.lang_for(addr))
                self.mailer.queue(addr, f"[{_('Досиета')}] {_(msg)}: {full['employee_name']}",
                                  "\n".join([_(msg) + ".", f"{_(KINDS[p['kind']])}: {full['employee_name']} · "
                                             f"{due.strftime('%d.%m.%Y')}",
                                             _("Отворени точки: {n}").format(n=open_n), "",
                                             f"{self.cfg['server']['base_url'].rstrip('/')}/processes/{p['id']}"]),
                                  ticket_id=p["ticket_id"])
            n += 1
        return n
