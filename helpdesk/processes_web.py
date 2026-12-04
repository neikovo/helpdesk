"""Web pages of stage 3 (task 49): processes, the checklist, the manager's online form and the catalog."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .dossier import ASSET_KINDS, clean_date
from .dossier_web import can_dossiers
from .processes import DEFAULT_TEMPLATES, KINDS, STARTABLE, STATES


def register(app: FastAPI, s, h: SimpleNamespace) -> None:
    P = s.processes

    def require(request: Request):
        u = h.require_user(request)
        if not can_dossiers(u):
            raise HTTPException(403, h.T(request)("Нямате достъп до досиетата"))
        return u

    def require_admin(request: Request):
        u = require(request)
        if u["role"] != "admin":
            raise HTTPException(403, h.T(request)("Само за администратори"))
        return u

    async def form_of(request: Request):
        form = await request.form()
        h.csrf(request, form.get("csrf"))
        return form

    def load(pid: int):
        p = P.get(pid)
        if not p:
            raise HTTPException(404)
        return p

    def form_context(p) -> dict:
        emp = s.dossier.employee(p["employee_id"])
        account = s.adsync.account_for(emp)
        current = s.adsync.folder_access(emp, account)
        return {"pr": p, "emp": emp, "access_items": P.catalog("access"), "software_items": P.catalog("software"),
                "folders": s.adsync.known_folders(), "current_folders": current,
                "groups": [g for g in (account or {}).get("groups") or []] if account and not account.get("missing") else [],
                "managers": [e for e in s.dossier.employees() if e["id"] != emp["id"] and e["status"] != "left"],
                "departments": s.dossier.departments(), "KINDS": KINDS}

    # ---- catalog & templates (admin) - before /dossiers/{emp_id} ---------------------------

    @app.get("/dossiers/catalog", response_class=HTMLResponse)
    def catalog(request: Request):
        u = require_admin(request)
        return h.render(request, "dossier_catalog.html", u, access=P.catalog("access", False),
                        software=P.catalog("software", False),
                        templates={k: "\n".join(P.template(k)) for k in STARTABLE},
                        KINDS={k: KINDS[k] for k in STARTABLE})

    @app.post("/dossiers/catalog/save")
    async def catalog_save(request: Request):
        u = require_admin(request)
        form = await form_of(request)
        kind = "software" if form.get("kind") == "software" else "access"
        name = str(form.get("name") or "").strip()[:200]
        if not name:
            h.flash(request, "Името е задължително.", "error")
            return RedirectResponse("/dossiers/catalog", 303)
        group = str(form.get("ad_group") or "").strip()[:200] if kind == "access" else ""
        notes = str(form.get("notes") or "").strip()[:500]
        active = 1 if form.get("active") or not form.get("id") else 0
        raw_id = str(form.get("id") or "")
        if raw_id.isdigit():
            s.db.run("UPDATE catalog_items SET name=?, ad_group=?, notes=?, active=? WHERE id=?",
                     (name, group, notes, active, int(raw_id)))
        else:
            s.db.run("INSERT INTO catalog_items (kind, name, ad_group, notes, sort) VALUES (?,?,?,?,"
                     " (SELECT COALESCE(MAX(sort),0)+1 FROM catalog_items))", (kind, name, group, notes))
        h.audit(request, u, "catalog", target=name, details=f"{kind} {group}".strip())
        h.flash(request, "Записано.")
        return RedirectResponse(f"/dossiers/catalog#{kind}", 303)

    @app.post("/dossiers/catalog/samples")
    async def catalog_samples(request: Request):
        u = require_admin(request)
        await form_of(request)
        n = P.add_samples()
        h.audit(request, u, "catalog", target="samples", details=str(n))
        h.flash_t(request, "Добавени примерни точки: {n}.", n=n)
        return RedirectResponse("/dossiers/catalog", 303)

    @app.post("/dossiers/catalog/templates")
    async def catalog_templates(request: Request):
        u = require_admin(request)
        form = await form_of(request)
        vals = {}
        for k in STARTABLE:
            text = "\n".join(ln.strip()[:300] for ln in str(form.get(k) or "").splitlines() if ln.strip())
            vals[k] = text if form.get(f"reset_{k}") is None else DEFAULT_TEMPLATES[k]
        s.settings.save("process_templates", vals)
        h.audit(request, u, "catalog", target="templates")
        h.flash(request, "Записано.")
        return RedirectResponse("/dossiers/catalog#templates", 303)

    # ---- starting a process from the dossier -----------------------------------------------

    @app.post("/dossiers/{emp_id}/process")
    async def process_start(request: Request, emp_id: int):
        u = require(request)
        form = await form_of(request)
        emp = s.dossier.employee(emp_id)
        kind = str(form.get("kind") or "")
        if not emp or kind not in STARTABLE:
            raise HTTPException(404)
        mgr = str(form.get("manager_id") or "")
        manager_id = int(mgr) if mgr.isdigit() else emp["manager_id"]
        due = clean_date(form.get("due_date")) or (emp["start_date"] if kind == "onboard" else None)
        pid = P.start(kind, emp_id, u, due, manager_id)
        h.audit(request, u, "process_start", target=f"{emp['emp_no']} {emp['name']}",
                details=f"{kind} № {pid}", employee_id=emp_id)
        if form.get("send") and P.send_form(pid):
            h.flash(request, "Процесът е започнат. Ръководителят получи линк към формата по имейл.")
            return RedirectResponse(f"/processes/{pid}", 303)
        h.flash(request, "Процесът е започнат. Попълнете формата вместо ръководителя.")
        return RedirectResponse(f"/processes/{pid}/form", 303)

    # ---- process pages ---------------------------------------------------------------------

    @app.get("/processes", response_class=HTMLResponse)
    def processes(request: Request):
        u = require(request)
        return h.render(request, "processes.html", u, rows=P.active(), KINDS=KINDS, STATES=STATES)

    @app.get("/processes/{pid}", response_class=HTMLResponse)
    def process_view(request: Request, pid: int):
        u = require(request)
        P.refresh(pid)
        p = load(pid)
        return h.render(request, "process.html", u, pr=p, items=P.items(pid), KINDS=KINDS, STATES=STATES,
                        summary=P.summary(p, h.T(request)) if p["submitted_at"] else "",
                        ticket=s.tickets.get(p["ticket_id"]) if p["ticket_id"] else None)

    @app.get("/processes/{pid}/form", response_class=HTMLResponse)
    def process_form(request: Request, pid: int):
        u = require(request)
        p = load(pid)
        if p["status"] != "request":
            return RedirectResponse(f"/processes/{pid}", 303)
        return h.render(request, "process_form.html", u, public=False, action=f"/processes/{pid}/form",
                        **form_context(p))

    @app.post("/processes/{pid}/form")
    async def process_form_save(request: Request, pid: int):
        u = require(request)
        form = await form_of(request)
        p = load(pid)
        data = P.parse_form(p["kind"], form)
        if not P.submit(pid, data, h.T(request)("{name} (ИТ, вместо ръководителя)").format(name=u["name"]), u):
            h.flash(request, "Формата вече е попълнена.", "error")
        else:
            h.flash(request, "Формата е записана и чеклистата е готова.")
        return RedirectResponse(f"/processes/{pid}", 303)

    @app.post("/processes/{pid}/send")
    async def process_send(request: Request, pid: int):
        u = require(request)
        await form_of(request)
        p = load(pid)
        if P.send_form(pid):
            h.audit(request, u, "process_start", target=f"{p['emp_no']} {p['employee_name']}",
                    details=f"№ {pid}: link → {p['manager_email']}", employee_id=p["employee_id"])
            h.flash_t(request, "Изпратен е нов линк на {to}. Старият линк вече не работи.", to=p["manager_email"])
        else:
            h.flash(request, "Ръководителят няма имейл в досието - попълнете формата вместо него.", "error")
        return RedirectResponse(f"/processes/{pid}", 303)

    @app.post("/processes/{pid}/items/{iid}")
    async def process_item(request: Request, pid: int, iid: int):
        u = require(request)
        form = await form_of(request)
        p = load(pid)
        state = str(form.get("state") or "")
        err = P.set_item(pid, iid, state, u, str(form.get("note") or ""))
        if err:
            h.flash(request, err, "error")
        else:
            it = s.db.one("SELECT text FROM process_items WHERE id=?", (iid,))
            h.audit(request, u, "process_item", target=f"{p['emp_no']} {p['employee_name']}",
                    details=f"№ {pid}: {it['text']} → {state}" + (f" ({form.get('note')})" if form.get("note") else ""),
                    employee_id=p["employee_id"])
        return RedirectResponse(f"/processes/{pid}#i{iid}", 303)

    @app.post("/processes/{pid}/cancel")
    async def process_cancel(request: Request, pid: int):
        u = require(request)
        form = await form_of(request)
        p = load(pid)
        reason = str(form.get("reason") or "").strip()[:500]
        if not reason:
            h.flash(request, "Напишете причина.", "error")
        elif P.cancel(pid, u, reason):
            h.audit(request, u, "process_cancel", target=f"{p['emp_no']} {p['employee_name']}",
                    details=f"№ {pid}: {reason}", employee_id=p["employee_id"])
            h.flash(request, "Процесът е отказан.")
        return RedirectResponse(f"/processes/{pid}", 303)

    # ---- the manager's form (link from the e-mail, no sign-in) -----------------------------

    @app.get("/form/{token}", response_class=HTMLResponse)
    def public_form(request: Request, token: str):
        p = P.by_token(token)
        if not p:
            return h.render(request, "process_form_done.html", None, status_code=404, expired=True)
        return h.render(request, "process_form.html", None, public=True, action=f"/form/{token}", **form_context(p))

    @app.post("/form/{token}")
    async def public_form_save(request: Request, token: str):
        form = await form_of(request)
        p = P.by_token(token)
        if not p:
            return h.render(request, "process_form_done.html", None, status_code=404, expired=True)
        data = P.parse_form(p["kind"], form)
        P.submit(p["id"], data, f"{p['manager_name']} ({h.T(request)('ръководител, по линк')})")
        return h.render(request, "process_form_done.html", None, expired=False, pr=p)
