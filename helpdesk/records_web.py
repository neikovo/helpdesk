"""Web pages of stage 4a (task 50): licences and systems registers, an employee's records, what expires."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from .dossier_web import can_dossiers
from .records import KINDS

INLINE = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}


def register(app: FastAPI, s, h: SimpleNamespace) -> None:
    R = s.records

    def require(request: Request):
        u = h.require_user(request)
        if not can_dossiers(u):
            raise HTTPException(403, h.T(request)("Нямате достъп до досиетата"))
        return u

    async def form_of(request: Request):
        form = await request.form()
        h.csrf(request, form.get("csrf"))
        return form

    # ---- registers & deadlines - before /dossiers/{emp_id} ---------------------------------

    @app.get("/dossiers/registers", response_class=HTMLResponse)
    def registers(request: Request):
        u = require(request)
        return h.render(request, "dossier_registers.html", u, licenses=R.licenses(), systems=R.systems())

    @app.post("/dossiers/licenses/save")
    async def license_save(request: Request):
        u = require(request)
        form = await form_of(request)
        if not str(form.get("product") or "").strip():
            h.flash(request, "Името е задължително.", "error")
            return RedirectResponse("/dossiers/registers", 303)
        raw = str(form.get("id") or "")
        lid = R.save_license(form, int(raw) if raw.isdigit() else None)
        h.audit(request, u, "license_save", target=str(form.get("product")).strip()[:200],
                details=f"seats={form.get('seats') or '-'} renew={form.get('renew_date') or '-'}")
        h.flash(request, "Записано.")
        return RedirectResponse(f"/dossiers/registers#lic{lid}", 303)

    @app.post("/dossiers/ext-systems/save")
    async def ext_system_save(request: Request):
        u = require(request)
        form = await form_of(request)
        if not str(form.get("name") or "").strip():
            h.flash(request, "Името е задължително.", "error")
            return RedirectResponse("/dossiers/registers#systems", 303)
        raw = str(form.get("id") or "")
        R.save_system(form, int(raw) if raw.isdigit() else None)
        h.audit(request, u, "ext_system_save", target=str(form.get("name")).strip()[:200],
                details=str(form.get("owner") or ""))
        h.flash(request, "Записано.")
        return RedirectResponse("/dossiers/registers#systems", 303)

    @app.get("/dossiers/expiring", response_class=HTMLResponse)
    def expiring(request: Request, days: int = 90):
        u = require(request)
        days = days if days in (30, 60, 90, 180, 365) else 90
        return h.render(request, "dossier_expiring.html", u, x=R.expiring(days), days=days)

    @app.post("/dossiers/settings/records")
    async def settings_records(request: Request):
        u = h.require_user(request)
        if u["role"] != "admin":
            raise HTTPException(403, h.T(request)("Само за администратори"))
        form = await form_of(request)

        def days(text, default):
            out = sorted({int(x) for x in str(text).replace(";", ",").split(",") if x.strip().isdigit()
                          and 0 < int(x) <= 365}, reverse=True)
            return out or default
        months = str(form.get("training_months") or "12")
        vals = {"required_docs": [ln.strip()[:200] for ln in str(form.get("required_docs") or "").splitlines()
                                  if ln.strip()][:50],
                "training_months": min(120, max(1, int(months))) if months.isdigit() else 12,
                "warn_days": days(form.get("warn_days") or "", [30, 7, 1]),
                "license_warn_days": days(form.get("license_warn_days") or "", [30, 7])}
        s.settings.save("records", vals)
        h.audit(request, u, "settings", target="records", details=str(vals)[:1000])
        h.flash(request, "Записано.")
        return RedirectResponse("/dossiers/settings#records", 303)

    # ---- an employee's records -------------------------------------------------------------

    @app.post("/dossiers/{emp_id}/records")
    async def record_add(request: Request, emp_id: int):
        u = require(request)
        form = await form_of(request)
        emp = s.dossier.employee(emp_id)
        if not emp:
            raise HTTPException(404)
        rid, err = R.add(emp_id, form, u)
        if err:
            h.flash(request, err, "error")
            return RedirectResponse(f"/dossiers/{emp_id}#records", 303)
        f = form.get("file")
        ferr = ""
        if f and getattr(f, "filename", ""):
            ferr = R.store_file(rid, f.filename, await f.read())
        r = R.record(rid)
        h.audit(request, u, "record_add", target=f"{emp['emp_no']} {emp['name']}",
                details=f"{h.T(request)(KINDS[r['kind']])}: {R.title(r)}"
                + (f" ({r['identifier']})" if r["identifier"] else "") + (f" → {r['expires']}" if r["expires"] else ""),
                employee_id=emp_id)
        if ferr:
            h.flash(request, ferr, "error")
        else:
            h.flash(request, "Записано.")
        return RedirectResponse(f"/dossiers/{emp_id}#records", 303)

    def own_record(emp_id: int, rid: int):
        r = R.record(rid)
        if not r or r["employee_id"] != emp_id:
            raise HTTPException(404)
        return r

    @app.post("/dossiers/{emp_id}/records/{rid}/end")
    async def record_end(request: Request, emp_id: int, rid: int):
        u = require(request)
        await form_of(request)
        r = own_record(emp_id, rid)
        emp = s.dossier.employee(emp_id)
        if R.end(rid):
            h.audit(request, u, "record_end", target=f"{emp['emp_no']} {emp['name']}",
                    details=f"{h.T(request)(KINDS[r['kind']])}: {R.title(r)}", employee_id=emp_id)
            s.processes.refresh_all()
        return RedirectResponse(f"/dossiers/{emp_id}#records", 303)

    @app.post("/dossiers/{emp_id}/records/{rid}/delete")
    async def record_delete(request: Request, emp_id: int, rid: int):
        u = require(request)
        await form_of(request)
        r = own_record(emp_id, rid)
        emp = s.dossier.employee(emp_id)
        R.delete(rid)
        h.audit(request, u, "record_delete", target=f"{emp['emp_no']} {emp['name']}",
                details=f"{h.T(request)(KINDS[r['kind']])}: {R.title(r)}", employee_id=emp_id)
        return RedirectResponse(f"/dossiers/{emp_id}#records", 303)

    @app.post("/dossiers/{emp_id}/records/{rid}/file")
    async def record_file(request: Request, emp_id: int, rid: int):
        u = require(request)
        form = await form_of(request)
        r = own_record(emp_id, rid)
        f = form.get("file")
        if not f or not getattr(f, "filename", ""):
            h.flash(request, "Изберете файл.", "error")
        else:
            err = R.store_file(rid, f.filename, await f.read())
            if err:
                h.flash(request, err, "error")
            else:
                emp = s.dossier.employee(emp_id)
                h.audit(request, u, "record_add", target=f"{emp['emp_no']} {emp['name']}",
                        details=f"{R.title(r)}: {Path(f.filename).name[:120]}", employee_id=emp_id)
                h.flash(request, "Записано.")
        return RedirectResponse(f"/dossiers/{emp_id}#records", 303)

    @app.get("/dossiers/{emp_id}/records/{rid}/file")
    def record_file_get(request: Request, emp_id: int, rid: int):
        require(request)
        r = own_record(emp_id, rid)
        if not r["file"]:
            raise HTTPException(404)
        ext = Path(r["file"]).suffix.lower().lstrip(".")
        inline = ext in INLINE
        resp = FileResponse(s.cfg.upload_dir / r["file"], media_type=INLINE[ext] if inline else "application/octet-stream",
                            filename=r["file_name"] or r["file"],
                            content_disposition_type="inline" if inline else "attachment")
        resp.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox"
        return resp
