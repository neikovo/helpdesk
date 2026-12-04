"""Web pages of stage 4b (task 51): access review campaigns, the manager's review form, report and Excel."""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import exports
from .dossier import clean_date
from .dossier_web import can_dossiers
from .reviews import DECISIONS, LINE_KINDS


def register(app: FastAPI, s, h: SimpleNamespace) -> None:
    V = s.reviews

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

    def load(rid: int):
        rev = V.get(rid)
        if not rev:
            raise HTTPException(404)
        return rev

    @app.get("/reviews", response_class=HTMLResponse)
    def reviews(request: Request):
        u = require(request)
        today = date.today()
        return h.render(request, "reviews.html", u, rows=V.all(), conf=s.cfg["review"],
                        suggested=f"Q{(today.month - 1) // 3 + 1} {today.year}")

    @app.post("/reviews/start")
    async def review_start(request: Request):
        u = require_admin(request)
        form = await form_of(request)
        rid = V.start(str(form.get("name") or ""), clean_date(form.get("due_date")), u["name"])
        rev = V.get(rid)
        h.audit(request, u, "review_start", target=rev["name"], details=f"due={rev['due_date']}")
        h.flash(request, "Прегледът е започнат. Ръководителите получиха линкове по имейл.")
        return RedirectResponse(f"/reviews/{rid}", 303)

    @app.post("/reviews/settings")
    async def review_settings(request: Request):
        u = require_admin(request)
        form = await form_of(request)
        months = sorted({int(m) for m in form.getlist("months") if str(m).isdigit() and 1 <= int(m) <= 12})
        due, rem = str(form.get("due_days") or "14"), str(form.get("remind_days") or "5")
        vals = {"auto": bool(form.get("auto")), "months": months or [1, 4, 7, 10],
                "due_days": min(90, max(1, int(due))) if due.isdigit() else 14,
                "remind_days": min(60, max(1, int(rem))) if rem.isdigit() else 5}
        s.settings.save("review", vals)
        h.audit(request, u, "settings", target="review", details=str(vals))
        h.flash(request, "Записано.")
        return RedirectResponse("/reviews", 303)

    @app.get("/reviews/{rid}", response_class=HTMLResponse)
    def review_view(request: Request, rid: int, export: str = ""):
        u = require(request)
        rev = load(rid)
        if export == "xlsx":
            return h.xlsx_response(exports.review_workbook(s.db, rev, h.lang_of(request)), f"review-{rid}")
        s.processes.refresh_all()
        return h.render(request, "review.html", u, rev=rev, reviewers=V.reviewers(rid), st=V.stats(rid),
                        priv=V.privileged_pending(rid), procs=V.removal_processes(rid))

    @app.post("/reviews/{rid}/close")
    async def review_close(request: Request, rid: int):
        u = require_admin(request)
        await form_of(request)
        rev = load(rid)
        if V.close(rid):
            h.audit(request, u, "review_close", target=rev["name"], details=str(V.stats(rid)))
            h.flash(request, "Прегледът е затворен.")
        return RedirectResponse(f"/reviews/{rid}", 303)

    @app.post("/reviews/{rid}/send/{rm_id}")
    async def review_send(request: Request, rid: int, rm_id: int):
        require(request)
        await form_of(request)
        rm = V.reviewer(rm_id)
        if rm and rm["review_id"] == rid and V.send(rm_id):
            h.flash_t(request, "Изпратен е нов линк на {to}. Старият линк вече не работи.", to=rm["manager_email"])
        else:
            h.flash(request, "Няма имейл или вече е отговорено - попълнете прегледа вместо ръководителя.", "error")
        return RedirectResponse(f"/reviews/{rid}", 303)

    @app.post("/reviews/{rid}/privileged/{line_id}")
    async def review_privileged(request: Request, rid: int, line_id: int):
        u = require_admin(request)
        form = await form_of(request)
        if not V.admin_decide(line_id, str(form.get("decision") or ""), u):
            h.flash(request, "Решението вече е взето.", "error")
        return RedirectResponse(f"/reviews/{rid}#privileged", 303)

    def form_page(request, user, rm, public: bool, action: str):
        return h.render(request, "review_form.html", user, rm=rm, groups=V.lines(rm["id"]), public=public,
                        action=action, LINE_KINDS=LINE_KINDS)

    @app.get("/reviews/{rid}/fill/{rm_id}", response_class=HTMLResponse)
    def review_fill(request: Request, rid: int, rm_id: int):
        u = require(request)
        rm = V.reviewer(rm_id)
        if not rm or rm["review_id"] != rid:
            raise HTTPException(404)
        if rm["submitted_at"] or rm["review_status"] != "open":
            return RedirectResponse(f"/reviews/{rid}/answers/{rm_id}", 303)
        return form_page(request, u, rm, False, f"/reviews/{rid}/fill/{rm_id}")

    @app.post("/reviews/{rid}/fill/{rm_id}")
    async def review_fill_save(request: Request, rid: int, rm_id: int):
        u = require(request)
        form = await form_of(request)
        rm = V.reviewer(rm_id)
        if not rm or rm["review_id"] != rid:
            raise HTTPException(404)
        who = h.T(request)("{name} (ИТ)").format(name=u["name"]) if not rm["manager_id"] else \
            h.T(request)("{name} (ИТ, вместо ръководителя)").format(name=u["name"])
        if V.submit(rm_id, form, who):
            h.flash(request, "Прегледът е записан.")
        else:
            h.flash(request, "Формата вече е попълнена.", "error")
        return RedirectResponse(f"/reviews/{rid}", 303)

    @app.get("/reviews/{rid}/answers/{rm_id}", response_class=HTMLResponse)
    def review_answers(request: Request, rid: int, rm_id: int):
        u = require(request)
        rm = V.reviewer(rm_id)
        if not rm or rm["review_id"] != rid:
            raise HTTPException(404)
        return h.render(request, "review_answers.html", u, rm=rm, groups=V.lines(rm_id), DECISIONS=DECISIONS)

    # ---- the manager's link (no sign-in) ---------------------------------------------------

    @app.get("/review/{token}", response_class=HTMLResponse)
    def public_review(request: Request, token: str):
        rm = V.by_token(token)
        if not rm:
            return h.render(request, "process_form_done.html", None, status_code=404, expired=True)
        return form_page(request, None, rm, True, f"/review/{token}")

    @app.post("/review/{token}")
    async def public_review_save(request: Request, token: str):
        form = await form_of(request)
        rm = V.by_token(token)
        if not rm:
            return h.render(request, "process_form_done.html", None, status_code=404, expired=True)
        V.submit(rm["id"], form, f"{rm['manager_name']} ({h.T(request)('ръководител, по линк')})")
        return h.render(request, "review_done.html", None, rm=rm)
