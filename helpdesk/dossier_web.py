"""Web pages of the employee dossier (task 47): /dossiers, /assets and the handover protocols."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from .db import iso, now

from . import exports
from .adsync import ALERTS, RECIPIENTS
from .records import COMPANY_ALERTS, RECORD_ALERTS
from .dossier import ASSET_FIELDS, ASSET_KINDS, CONDITIONS, EMP_FIELDS, EMP_STATUS, EMPLOYMENT, DossierService, clean_date
from .tickets import is_staff

INLINE = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}


def can_dossiers(u) -> bool:
    """Dossiers map who has what and access to what: administrators, and IT staff given the right."""
    return bool(u) and (u["role"] == "admin" or (is_staff(u) and bool(u["dossier_access"])))


def register(app: FastAPI, s, h: SimpleNamespace) -> None:
    d: DossierService = s.dossier

    def require(request: Request):
        u = h.require_user(request)
        if not can_dossiers(u):
            raise HTTPException(403, h.T(request)("Нямате достъп до досиетата"))
        return u

    async def form_of(request: Request):
        form = await request.form()
        h.csrf(request, form.get("csrf"))
        return form

    def describe(changes, fields, request) -> str:
        _ = h.T(request)
        out = []
        for k, old, new in changes:
            if k == "manager_id":
                old, new = (d.employee(v)["name"] if v and d.employee(v) else "" for v in (old, new))
            elif k == "user_id":
                old, new = ((s.auth.get_user(v) or {"name": ""})["name"] if v else "" for v in (old, new))
            elif k == "status":
                old, new = _(EMP_STATUS.get(old, old or "")), _(EMP_STATUS.get(new, new or ""))
            elif k == "employment":
                old, new = _(EMPLOYMENT.get(old, old or "")), _(EMPLOYMENT.get(new, new or ""))
            elif k == "condition":
                old, new = _(CONDITIONS.get(old, old or "")), _(CONDITIONS.get(new, new or ""))
            elif k == "kind":
                old, new = (_(ASSET_KINDS[v][1]) if v in ASSET_KINDS else v or "" for v in (old, new))
            label = "№" if k in ("emp_no", "inv_no") else _(fields[k])
            if k == "notes":
                out.append(label)
            else:
                out.append(f"{label}: {old if old not in (None, '') else '—'} → {new if new not in (None, '') else '—'}")
        return "; ".join(out)

    # ---- AD, folders and alert settings (task 48) - before /dossiers/{emp_id} ----------------

    def require_admin(request: Request):
        u = require(request)
        if u["role"] != "admin":
            raise HTTPException(403, h.T(request)("Само за администратори"))
        return u

    @app.get("/dossiers/ad", response_class=HTMLResponse)
    def dossiers_ad(request: Request):
        u = require(request)
        return h.render(request, "dossier_ad.html", u, st=s.adsync.status(), rep=s.adsync.report(),
                        conf=s.cfg["adsync"], ldap_server=s.cfg["ldap"].get("server"))

    @app.post("/dossiers/ad/sync")
    async def dossiers_ad_sync(request: Request):
        u = require(request)
        await form_of(request)
        st = s.adsync.run()
        h.audit(request, u, "adsync_run", target="AD",
                details=f"ok users={st.get('users')} changes={st.get('changes')} alerts={st.get('alerts')}"
                if st["ok"] else f"error: {st.get('error')}")
        if st["ok"]:
            h.flash_t(request, "Синхронизацията е готова: {u} акаунта, {c} промени, {a} известия.",
                      u=st["users"], c=st["changes"], a=st["alerts"])
        else:
            h.flash_t(request, "Синхронизацията не успя: {err}", "error", err=st.get("error") or "-")
        return RedirectResponse("/dossiers/ad", 303)

    @app.get("/dossiers/folders", response_class=HTMLResponse)
    def dossiers_folders(request: Request):
        u = require(request)
        return h.render(request, "dossier_folders.html", u, folders=s.adsync.folders_overview(),
                        prefix=s.cfg["adsync"].get("share_prefix") or "")

    @app.post("/dossiers/folders/save")
    async def dossiers_folder_save(request: Request):
        u = require(request)
        form = await form_of(request)
        name = str(form.get("name") or "").strip()[:200]
        if not name:
            h.flash(request, "Името на папката е задължително.", "error")
            return RedirectResponse("/dossiers/folders", 303)
        vals = [str(form.get(k) or "").strip()[:500] for k in ("path", "owner", "backup", "notes")]
        s.db.run("INSERT INTO shares (name, path, owner, backup, notes, updated_at) VALUES (?,?,?,?,?,?)"
                 " ON CONFLICT(name) DO UPDATE SET path=excluded.path, owner=excluded.owner, backup=excluded.backup,"
                 " notes=excluded.notes, updated_at=excluded.updated_at", (name, *vals, iso(now())))
        h.audit(request, u, "share_save", target=name, details=" · ".join(v for v in vals if v))
        h.flash(request, "Записано.")
        return RedirectResponse("/dossiers/folders", 303)

    @app.post("/dossiers/folders/{share_id}/delete")
    async def dossiers_folder_delete(request: Request, share_id: int):
        u = require(request)
        await form_of(request)
        row = s.db.one("SELECT * FROM shares WHERE id=?", (share_id,))
        if row:
            s.db.run("DELETE FROM shares WHERE id=?", (share_id,))
            h.audit(request, u, "share_save", target=row["name"], details=h.T(request)("данните на папката са изтрити"))
        return RedirectResponse("/dossiers/folders", 303)

    @app.get("/dossiers/settings", response_class=HTMLResponse)
    def dossiers_settings(request: Request):
        u = require_admin(request)
        return h.render(request, "dossier_settings.html", u, conf=s.cfg["adsync"], ldap=s.cfg["ldap"],
                        notify=s.cfg["dossier_notify"], rules={**s.adsync.rules(), **s.records.rules()},
                        ALERTS={**ALERTS, **RECORD_ALERTS}, RECIPIENTS=RECIPIENTS, rec=s.cfg["records"],
                        has_password=bool(s.cfg["adsync"].get("bind_password")))

    def day_list(text: str, default: list[int]) -> list[int]:
        out = sorted({int(x) for x in str(text).replace(";", ",").split(",") if x.strip().isdigit()
                      and 0 < int(x) <= 365}, reverse=True)
        return out or default

    @app.post("/dossiers/settings/ad")
    async def dossiers_settings_ad(request: Request):
        u = require_admin(request)
        form = await form_of(request)
        hour = str(form.get("sync_hour") or "6")
        idle = str(form.get("inactive_days") or "60")
        vals = {
            "enabled": bool(form.get("enabled")),
            "bind_user": str(form.get("bind_user") or "").strip()[:200],
            "bind_password": str(form.get("bind_password") or ""),
            "search_base": str(form.get("search_base") or "").strip()[:500],
            "share_prefix": str(form.get("share_prefix") or "").strip()[:50],
            "sync_hour": min(23, max(0, int(hour))) if hour.isdigit() else 6,
            "inactive_days": min(3650, max(1, int(idle))) if idle.isdigit() else 60,
            "pwd_warn_days": day_list(form.get("pwd_warn_days") or "", [14, 7, 3, 1]),
            "account_warn_days": day_list(form.get("account_warn_days") or "", [14, 7, 1]),
        }
        s.settings.save("adsync", vals)
        h.audit(request, u, "settings", target="adsync",
                details=", ".join(f"{k}={v}" for k, v in vals.items() if k != "bind_password"))
        if form.get("test"):
            err = s.adsync.test_connection()
            if err:
                h.flash_t(request, "Записано, но връзката с AD не успя: {err}", "error", err=err)
            else:
                h.flash(request, "Записано. Връзката с AD работи.")
        else:
            h.flash(request, "Записано.")
        return RedirectResponse("/dossiers/settings", 303)

    @app.post("/dossiers/settings/notify")
    async def dossiers_settings_notify(request: Request):
        u = require_admin(request)
        form = await form_of(request)
        emails = [e.strip() for e in str(form.get("it_emails") or "").replace(";", ",").replace("\n", ",").split(",")
                  if "@" in e]
        rules = {k: {r: bool(form.get(f"{k}:{r}")) and (r == "it" or k not in COMPANY_ALERTS) for r in RECIPIENTS}
                 for k in {**ALERTS, **RECORD_ALERTS}}
        s.settings.save("dossier_notify", {"it_emails": emails[:50], "rules": rules})
        h.audit(request, u, "settings", target="dossier_notify",
                details="it=" + ", ".join(emails) + "; " + "; ".join(
                    f"{k}:" + "+".join(r for r, on in v.items() if on) for k, v in rules.items()))
        h.flash(request, "Записано.")
        return RedirectResponse("/dossiers/settings#notify", 303)

    @app.post("/dossiers/{emp_id}/folders")
    async def dossier_folder_add(request: Request, emp_id: int):
        u = require(request)
        form = await form_of(request)
        emp = d.employee(emp_id)
        if not emp:
            raise HTTPException(404)
        share = str(form.get("share") or "").strip()[:300]
        access = "ro" if form.get("access") == "ro" else "rw"
        if not share:
            h.flash(request, "Посочете папка.", "error")
            return RedirectResponse(f"/dossiers/{emp_id}#folders", 303)
        s.db.run("INSERT INTO employee_shares (employee_id, share, access, notes, by_name, created_at)"
                 " VALUES (?,?,?,?,?,?)", (emp_id, share, access, str(form.get("notes") or "").strip()[:500],
                                          u["name"], iso(now())))
        h.audit(request, u, "folder_access", target=f"{emp['emp_no']} {emp['name']}",
                details=f"+ {share} ({access.upper()})", employee_id=emp_id)
        h.flash(request, "Записано.")
        return RedirectResponse(f"/dossiers/{emp_id}#folders", 303)

    @app.post("/dossiers/{emp_id}/folders/{fid}/delete")
    async def dossier_folder_delete(request: Request, emp_id: int, fid: int):
        u = require(request)
        await form_of(request)
        row = s.db.one("SELECT * FROM employee_shares WHERE id=? AND employee_id=?", (fid, emp_id))
        emp = d.employee(emp_id)
        if row and emp:
            s.db.run("DELETE FROM employee_shares WHERE id=?", (fid,))
            h.audit(request, u, "folder_access", target=f"{emp['emp_no']} {emp['name']}",
                    details=f"− {row['share']} ({row['access'].upper()})", employee_id=emp_id)
        return RedirectResponse(f"/dossiers/{emp_id}#folders", 303)

    # ---- employees -------------------------------------------------------------------------

    @app.get("/dossiers", response_class=HTMLResponse)
    def dossiers(request: Request, q: str = "", department: str = "", status: str = "", export: str = ""):
        u = require(request)
        if export == "xlsx":
            wb = exports.dossier_workbook(s.db, h.lang_of(request))
            return h.xlsx_response(wb, "dossiers")
        rows = d.employees(q, department, status)
        return h.render(request, "dossiers.html", u, employees=rows, departments=d.departments(),
                        f={"q": q, "department": department, "status": status})

    def employee_page(request, u, emp, status_code=200):
        emp_id = emp.get("id")
        account = s.adsync.account_for(emp) if emp_id else None
        return h.render(
            request, "dossier.html", u, emp=emp, status_code=status_code,
            managers=[e for e in d.employees() if e["id"] != emp_id and e["status"] != "left"],
            accounts=d.free_accounts(emp_id), departments=d.departments(),
            assets=d.assets(employee_id=emp_id) if emp_id else [],
            free=d.free_assets() if emp_id else [],
            handovers=d.handovers(emp_id) if emp_id else [],
            history=d.history(emp_id) if emp_id else [],
            account=account, folders=s.adsync.folder_access(emp, account) if emp_id else [],
            known_folders=s.adsync.known_folders() if emp_id else [],
            procs=s.processes.for_employee(emp_id) if emp_id else [],
            records=s.records.records(emp_id) if emp_id else [], missing_docs=s.records.missing_docs(emp_id) if emp_id else [],
            lic_options=s.records.licenses(True), sys_options=s.records.systems(True),
            required_docs=s.cfg["records"].get("required_docs") or [],
            can_delete=bool(emp_id) and d.can_delete_employee(emp_id))

    @app.get("/dossiers/new", response_class=HTMLResponse)
    def dossier_new(request: Request):
        u = require(request)
        emp = {"id": None, "emp_no": d.next_emp_no(), "name": "", "position": "", "department": "",
               "manager_id": None, "location": "", "email": "", "phone": "", "start_date": None, "end_date": None,
               "status": "active", "employment": "contract", "user_id": None, "ad_username": "", "notes": ""}
        return employee_page(request, u, emp)

    @app.get("/dossiers/{emp_id}", response_class=HTMLResponse)
    def dossier_view(request: Request, emp_id: int):
        u = require(request)
        emp = d.employee(emp_id)
        if not emp:
            raise HTTPException(404)
        return employee_page(request, u, dict(emp))

    @app.post("/dossiers/save")
    async def dossier_save(request: Request):
        u = require(request)
        form = await form_of(request)
        raw_id = str(form.get("id") or "")
        emp_id = int(raw_id) if raw_id.isdigit() and d.employee(int(raw_id)) else None
        data = d.employee_data(dict(form))
        errors = d.validate_employee(data, emp_id)
        if errors:
            request.session["flash"] = {"msg": " ".join(h.T(request)(e) for e in errors), "kind": "error"}
            return employee_page(request, u, {**data, "id": emp_id}, status_code=400)
        emp_id, changes = d.save_employee(data, emp_id)
        emp = d.employee(emp_id)
        if changes or not raw_id:
            h.audit(request, u, "employee_save", target=f"{emp['emp_no']} {emp['name']}",
                    details=describe(changes, EMP_FIELDS, request) if changes else h.T(request)("ново досие"),
                    employee_id=emp_id)
        if emp["status"] == "left" and d.assets(employee_id=emp_id):
            h.flash(request, "Записано. Внимание: служителят е напуснал, но още има зачислена техника.", "error")
        else:
            h.flash(request, "Записано.")
        return RedirectResponse(f"/dossiers/{emp_id}", 303)

    @app.post("/dossiers/{emp_id}/delete")
    async def dossier_delete(request: Request, emp_id: int):
        u = require(request)
        await form_of(request)
        emp = d.employee(emp_id)
        if not emp:
            raise HTTPException(404)
        if not d.delete_employee(emp_id):
            h.flash(request, "Досието има техника или протоколи и не може да се изтрие - сменете статуса на „Напуснал“.",
                    "error")
            return RedirectResponse(f"/dossiers/{emp_id}", 303)
        h.audit(request, u, "employee_delete", target=f"{emp['emp_no']} {emp['name']}", employee_id=emp_id)
        h.flash_t(request, "Изтрито: {name}", name=emp["name"])
        return RedirectResponse("/dossiers", 303)

    @app.post("/dossiers/{emp_id}/issue")
    async def dossier_issue(request: Request, emp_id: int):
        u = require(request)
        form = await form_of(request)
        emp = d.employee(emp_id)
        if not emp:
            raise HTTPException(404)
        ids = [int(v) for v in form.getlist("asset") if str(v).isdigit()]
        hid = d.issue(emp_id, ids, clean_date(form.get("date")), u, str(form.get("notes") or ""))
        if not hid:
            h.flash(request, "Изберете свободна техника (на напуснал служител не се зачислява).", "error")
            return RedirectResponse(f"/dossiers/{emp_id}", 303)
        items = d.handover_items(hid)
        h.audit(request, u, "asset_issue", target=f"{emp['emp_no']} {emp['name']}",
                details=f"№ {hid}: " + ", ".join(a["inv_no"] for a in items), employee_id=emp_id)
        h.flash_t(request, "Зачислено. Разпечатайте протокол № {n} и го дайте за подпис.", n=hid)
        return RedirectResponse(f"/dossiers/{emp_id}#protocols", 303)

    @app.post("/dossiers/{emp_id}/return")
    async def dossier_return(request: Request, emp_id: int):
        u = require(request)
        form = await form_of(request)
        emp = d.employee(emp_id)
        if not emp:
            raise HTTPException(404)
        conds = {int(v): str(form.get(f"cond_{v}") or "used") for v in form.getlist("asset") if str(v).isdigit()}
        hid = d.take_back(emp_id, conds, clean_date(form.get("date")), u, str(form.get("notes") or ""))
        if not hid:
            h.flash(request, "Изберете техника за връщане.", "error")
            return RedirectResponse(f"/dossiers/{emp_id}", 303)
        items = d.handover_items(hid)
        h.audit(request, u, "asset_return", target=f"{emp['emp_no']} {emp['name']}",
                details=f"№ {hid}: " + ", ".join(a["inv_no"] for a in items), employee_id=emp_id)
        h.flash_t(request, "Върнато. Разпечатайте протокол № {n} за подпис.", n=hid)
        return RedirectResponse(f"/dossiers/{emp_id}#protocols", 303)

    # ---- assets ----------------------------------------------------------------------------

    @app.get("/assets", response_class=HTMLResponse)
    def assets(request: Request, q: str = "", kind: str = "", condition: str = "", holder: str = ""):
        u = require(request)
        rows = []
        for a in d.assets(q, kind, condition, holder):
            r = dict(a)
            dev = d.device_for(a) if a["kind"] in ("laptop", "desktop", "tablet") else None
            r["device"], r["mismatch"] = dev, d.user_mismatch(a, dev)
            rows.append(r)
        counts = s.db.one("SELECT COUNT(*) n, SUM(employee_id IS NOT NULL) given,"
                          " SUM(employee_id IS NULL AND condition NOT IN ('scrapped','repair')) free,"
                          " SUM(condition='repair') repair FROM assets WHERE condition<>'scrapped'")
        return h.render(request, "assets.html", u, assets=rows, counts=counts,
                        f={"q": q, "kind": kind, "condition": condition, "holder": holder})

    def asset_page(request, u, a, status_code=200):
        aid = a.get("id")
        dev = d.device_for(a) if aid else None
        hist = []
        if aid:
            hist = s.db.all("SELECT * FROM audit_log WHERE action IN ('asset_save','asset_delete') AND target=?"
                            " ORDER BY id DESC LIMIT 100", (a["inv_no"],))
        return h.render(request, "asset.html", u, a=a, status_code=status_code, device=dev,
                        mismatch=bool(aid) and d.user_mismatch(a, dev),
                        moves=d.asset_history(aid) if aid else [], history=hist)

    @app.get("/assets/new", response_class=HTMLResponse)
    def asset_new(request: Request, kind: str = "laptop"):
        u = require(request)
        kind = kind if kind in ASSET_KINDS else "laptop"
        a = {"id": None, "inv_no": "", "kind": kind, "model": "", "serial": "", "hostname": "", "os": "",
             "purchase_date": None, "supplier": "", "warranty_until": None, "price": None, "condition": "new",
             "encryption": "", "notes": "", "employee_id": None}
        return asset_page(request, u, a)

    @app.get("/assets/{asset_id}", response_class=HTMLResponse)
    def asset_view(request: Request, asset_id: int):
        u = require(request)
        a = d.asset(asset_id)
        if not a:
            raise HTTPException(404)
        return asset_page(request, u, dict(a))

    @app.post("/assets/save")
    async def asset_save(request: Request):
        u = require(request)
        form = await form_of(request)
        raw_id = str(form.get("id") or "")
        aid = int(raw_id) if raw_id.isdigit() and d.asset(int(raw_id)) else None
        data = d.asset_data(dict(form))
        errors = d.validate_asset(data, aid)
        if errors:
            request.session["flash"] = {"msg": " ".join(h.T(request)(e) for e in errors), "kind": "error"}
            cur = dict(d.asset(aid)) if aid else {"employee_id": None}
            return asset_page(request, u, {**cur, **data, "id": aid}, status_code=400)
        aid, changes = d.save_asset(data, aid)
        a = d.asset(aid)
        if changes or not raw_id:
            h.audit(request, u, "asset_save", target=a["inv_no"],
                    details=describe(changes, ASSET_FIELDS, request) if changes else h.T(request)("нова техника"),
                    employee_id=a["employee_id"])
        h.flash(request, "Записано.")
        if form.get("again"):
            return RedirectResponse(f"/assets/new?kind={a['kind']}", 303)
        return RedirectResponse(f"/assets/{aid}", 303)

    @app.post("/assets/{asset_id}/delete")
    async def asset_delete(request: Request, asset_id: int):
        u = require(request)
        await form_of(request)
        a = d.asset(asset_id)
        if not a:
            raise HTTPException(404)
        if not d.delete_asset(asset_id):
            h.flash(request, "Техниката вече е била зачислявана и не може да се изтрие - маркирайте я като „Бракувано“.",
                    "error")
            return RedirectResponse(f"/assets/{asset_id}", 303)
        h.audit(request, u, "asset_delete", target=a["inv_no"], details=f"{a['model']} {a['serial']}".strip())
        h.flash_t(request, "Изтрито: {name}", name=a["inv_no"])
        return RedirectResponse("/assets", 303)

    # ---- handover protocols ----------------------------------------------------------------

    @app.get("/handovers/{hid}", response_class=HTMLResponse)
    def handover_print(request: Request, hid: int):
        u = require(request)
        ho = d.handover(hid)
        if not ho:
            raise HTTPException(404)
        return h.render(request, "handover_print.html", u, ho=ho, emp=d.employee(ho["employee_id"]),
                        items=d.handover_items(hid))

    @app.post("/handovers/{hid}/signed")
    async def handover_signed(request: Request, hid: int):
        u = require(request)
        form = await form_of(request)
        ho = d.handover(hid)
        if not ho:
            raise HTTPException(404)
        f = form.get("file")
        if not f or not getattr(f, "filename", ""):
            h.flash(request, "Изберете файл.", "error")
            return RedirectResponse(f"/dossiers/{ho['employee_id']}#protocols", 303)
        err = d.store_signed(hid, f.filename, await f.read())
        if err:
            h.flash(request, err, "error")
        else:
            emp = d.employee(ho["employee_id"])
            h.audit(request, u, "handover_signed", target=f"{emp['emp_no']} {emp['name']}",
                    details=f"№ {hid}: {Path(f.filename).name[:120]}", employee_id=ho["employee_id"])
            h.flash_t(request, "Подписаният протокол № {n} е качен.", n=hid)
        return RedirectResponse(f"/dossiers/{ho['employee_id']}#protocols", 303)

    @app.get("/handovers/{hid}/signed")
    def handover_signed_file(request: Request, hid: int):
        require(request)
        ho = d.handover(hid)
        if not ho or not ho["signed_file"]:
            raise HTTPException(404)
        ext = Path(ho["signed_file"]).suffix.lower().lstrip(".")
        inline = ext in INLINE
        resp = FileResponse(s.cfg.upload_dir / ho["signed_file"],
                            media_type=INLINE[ext] if inline else "application/octet-stream",
                            filename=ho["signed_name"] or ho["signed_file"],
                            content_disposition_type="inline" if inline else "attachment")
        resp.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox"
        return resp
