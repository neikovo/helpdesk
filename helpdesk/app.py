"""FastAPI web app: requester portal, IT console, dashboard, admin and the desktop-agent API."""
from __future__ import annotations

import hmac
import json
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from types import SimpleNamespace

from . import dossier_web, exports, processes_web, records_web, reviews_web
from .audit import ACTIONS as AUDIT_ACTIONS
from .audit import AuditLog
from .attachments import _defender as defender_path
from .adsync import ADSync
from .auth import AuthService
from .backup import BackupError, BackupService
from .config import Config, load_config
from .db import Database, iso, now, parse
from .dossier import ASSET_KINDS, CONDITIONS, EMP_STATUS, EMPLOYMENT, DossierService
from .i18n import LANGS, N_, category_label, fmt_hours, gettext, human_span, norm_lang, sla_name
from .kb import KnowledgeBase
from .mail_intake import MailIntake
from .monitor import KINDS as MONITOR_KINDS
from .processes import KINDS as PROCESS_KINDS
from .processes import STATES as PROCESS_STATES
from .processes import ProcessService
from .records import COMPANY_ALERTS, RECORD_ALERTS
from .records import KINDS as RECORD_KINDS
from .records import RecordService
from .reviews import DECISIONS as REVIEW_DECISIONS
from .reviews import ReviewService
from .monitor import MonitorRunner, MonitorService
from .mailer import Mailer
from .reports import Reports
from .security import check_csrf, csrf_token, new_token, token_hash
from .rating import make_token as make_rate_token
from .rating import read_token as read_rate_token
from .settings import Settings
from .sla_calendar import clock_for
from .tickets import SOURCES, STATUS_LABELS, STATUSES, TicketService, is_staff
from .webguard import MB, WebGuard
from .workers import Workers

log = logging.getLogger("helpdesk.web")
HERE = Path(__file__).parent
TZ = ZoneInfo("Europe/Sofia")
ROLE_LABELS = {"requester": N_("Потребител"), "agent": N_("ИТ специалист"), "admin": N_("Администратор")}
EVENT_LABELS = {"created": N_("създаде заявката"), "status": N_("смени статуса"),
                "assign": N_("смени отговорника"), "priority": N_("смени приоритета"),
                "category": N_("смени категорията"), "sla": N_("SLA просрочие"),
                "transfer": N_("прехвърли заявката"), "merge": N_("обедини заявката с"),
                "merged_from": N_("обедини в тази заявка"), "rated": N_("оцени обслужването")}
LEVELS = {1: N_("Ниво 1 (младши)"), 2: N_("Ниво 2 (старши)"), 3: N_("Ниво 3 (ръководител)")}
MON_STATUS = {"up": N_("Работи"), "down": N_("Недостъпна"), "unknown": N_("Без данни")}
INLINE_IMAGES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
                 "webp": "image/webp", "bmp": "image/bmp"}
USER_SOURCES = {"local": N_("локален"), "ldap": N_("AD"), "email": N_("имейл"), "agent": N_("агент")}


class Services:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.db = Database(cfg.db_path)
        self.db.init()
        self.settings = Settings(cfg, self.db)  # web-edited mail/backup settings over config.toml
        self.backup = BackupService(cfg, self.db, self.settings)
        self.mailer = Mailer(cfg, self.db)
        self.auth = AuthService(cfg, self.db, self.mailer)
        self.tickets = TicketService(cfg, self.db, self.mailer)
        self.intake = MailIntake(cfg, self.db, self.auth, self.tickets)
        self.reports = Reports(cfg, self.db)
        self.monitors = MonitorService(cfg, self.db, self.tickets)
        self.audit = AuditLog(self.db)
        self.kb = KnowledgeBase(self.db)
        self.dossier = DossierService(cfg, self.db)
        self.adsync = ADSync(cfg, self.db, self.mailer, self.settings, self.audit)
        self.records = RecordService(cfg, self.db, self.mailer, self.adsync)
        self.processes = ProcessService(cfg, self.db, self.tickets, self.dossier, self.adsync, self.mailer, self.audit)
        self.processes.records = self.records
        self.reviews = ReviewService(cfg, self.db, self.dossier, self.adsync, self.records, self.processes,
                                     self.mailer, self.audit)
        self.tickets.close_guard = self.processes.open_items
        self.adsync.on_synced = self.processes.refresh_all


class Redirect(Exception):
    def __init__(self, url: str):
        self.url = url


def create_app(cfg: Config | None = None, start_workers: bool = True) -> FastAPI:
    cfg = cfg or load_config()
    s = Services(cfg)
    workers = Workers(s)
    monitor_runner = MonitorRunner(s.monitors)

    @asynccontextmanager
    async def lifespan(_app):
        if start_workers:
            workers.start()
            monitor_runner.start()
        yield
        workers.stop()
        monitor_runner.stop()

    app = FastAPI(title="ИТ Helpdesk", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.services = s

    def body_limit(scope) -> int:
        """Largest request body accepted: 1 MB for anyone not signed in, room for attachments for users and
        enrolled agents, and no practical limit only for an administrator uploading a backup."""
        sess = scope.get("session") or {}
        u = s.auth.get_user(sess["uid"]) if sess.get("uid") else None
        if u and sess.get("sv") != u["session_ver"]:
            u = None
        files = int(float(cfg["attachments"].get("max_mb", 15)) * MB) * 10 + 5 * MB
        if u:
            return 64 * 1024 * MB if scope["path"] == "/admin/backup/upload" and u["role"] == "admin" else files
        if scope["path"].startswith("/api/agent/"):
            auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
            if auth.lower().startswith("bearer ") and s.db.one(
                    "SELECT 1 FROM devices WHERE token_hash=?", (token_hash(auth[7:].strip()),)):
                return files
        return MB

    app.add_middleware(WebGuard, limit_for=body_limit)  # inside the session middleware (sees the session)
    app.add_middleware(SessionMiddleware, secret_key=cfg.secret_key, session_cookie="helpdesk_session",
                       # renewed with every page: signed out after 12 hours without activity
                       same_site="lax", max_age=12 * 3600,
                       https_only=cfg["server"]["base_url"].startswith("https"))
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")

    # ---- template helpers ------------------------------------------------------------------

    def fmt_dt(value, with_time=True):
        dt = parse(value) if isinstance(value, str) else value
        if not dt:
            return "-"
        dt = dt.astimezone(TZ)
        return dt.strftime("%d.%m.%Y %H:%M" if with_time else "%d.%m.%Y")

    def sla_state(t, which: str, lang: str = "bg"):
        """('ok'|'warn'|'breach'|'done'|'paused', text)."""
        _ = gettext(lang)
        if which == "response" and t["first_response_at"]:
            return ("breach" if t["response_breached"] else "done"), fmt_dt(t["first_response_at"])
        if which == "resolve" and t["resolved_at"]:
            return ("breach" if t["resolve_breached"] else "done"), fmt_dt(t["resolved_at"])
        if t["status"] in ("resolved", "closed"):
            return "done", "-"
        due = parse(t[f"{which}_due"])
        if t["status"] == "waiting":
            return "paused", _("на пауза")
        left = (due - now()).total_seconds()
        if left < 0 or t[f"{which}_breached"]:
            return "breach", _("просрочено с {t}").format(t=human_span(-left, lang))
        clock = clock_for(cfg, t["priority"])
        if clock.business:  # remaining working time, not wall-clock time
            left = clock.between(now(), due)
        total = float(s.cfg["sla"][t["priority"]][f"{which}_hours"]) * 3600
        return ("warn" if left < total * 0.25 else "ok"), _("остават {t}").format(t=human_span(left, lang))

    templates.env.globals.update(
        STATUS_LABELS=STATUS_LABELS, STATUSES=STATUSES, SOURCES=SOURCES, ROLE_LABELS=ROLE_LABELS,
        EVENT_LABELS=EVENT_LABELS, USER_SOURCES=USER_SOURCES, MON_STATUS=MON_STATUS, LEVELS=LEVELS,
        # changes with every update of the stylesheet, so browsers never keep an old copy
        static_v=int((HERE / "static" / "style.css").stat().st_mtime), LANGS=LANGS, cfg=cfg, fmt_dt=fmt_dt,
        is_staff=is_staff, can_dossiers=dossier_web.can_dossiers,
        EMP_STATUS=EMP_STATUS, EMPLOYMENT=EMPLOYMENT, ASSET_KINDS=ASSET_KINDS, CONDITIONS=CONDITIONS, AUDIT_ACTIONS=AUDIT_ACTIONS,
        process_of=lambda tid: s.processes.progress(tid), PROCESS_KINDS=PROCESS_KINDS, PROCESS_STATES=PROCESS_STATES,
        RECORD_KINDS=RECORD_KINDS, DECISIONS_LABELS=REVIEW_DECISIONS, RECORD_ALERTS=RECORD_ALERTS, COMPANY_ALERTS=COMPANY_ALERTS,
    )
    templates.env.filters["days_left"] = lambda v: (date.fromisoformat(v[:10]) - date.today()).days if v else None
    templates.env.filters["fmt_date"] = lambda v: (f"{v[8:10]}.{v[5:7]}.{v[0:4]}" if v and len(v) >= 10 else "-")
    templates.env.filters["fromjson"] = lambda v: json.loads(v) if v else {}

    def lang_of(request: Request) -> str:
        """Interface language: the signed-in user's choice, else the session's, else the system default."""
        cached = getattr(request.state, "lang", None)
        if cached:
            return cached
        default = norm_lang(cfg["server"].get("default_language"))
        lang = norm_lang(request.session.get("lang"), default)
        uid = request.session.get("uid")
        if uid:
            row = s.db.one("SELECT lang FROM users WHERE id=?", (uid,))
            if row and row["lang"]:
                lang = norm_lang(row["lang"], default)
        request.state.lang = lang
        return lang

    def T(request: Request):
        return gettext(lang_of(request))

    def render(request: Request, name: str, user=None, status_code: int = 200, **ctx):
        flash = request.session.pop("flash", None)
        lang = lang_of(request)
        helpers = {
            "_": gettext(lang),
            "lang": lang,
            "cat": lambda c: category_label(cfg, c, lang),
            "sla_name": lambda p: sla_name(cfg, p, lang),
            "sla_state": lambda t, w: sla_state(t, w, lang),
            "fmt_hours": lambda h: fmt_hours(h, lang),
            "source_label": lambda k: gettext(lang)(SOURCES.get(k, k)),
        }
        return templates.TemplateResponse(
            request, name, {"user": user, "csrf": csrf_token(request.session), "flash": flash, **helpers, **ctx},
            status_code=status_code)

    def flash(request: Request, msg: str, kind: str = "ok"):
        """msg is the Bulgarian source text, already .format()-ed values are not allowed here - use flash_t."""
        request.session["flash"] = {"msg": T(request)(msg), "kind": kind}

    def flash_t(request: Request, msg: str, kind: str = "ok", **values):
        request.session["flash"] = {"msg": T(request)(msg).format(**values), "kind": kind}

    @app.exception_handler(Redirect)
    async def _redirect(_req, exc: Redirect):
        return RedirectResponse(exc.url, status_code=303)

    # ---- first-run setup: create the first administrator in the browser ---------------------
    # While no administrator exists every page leads to /setup. To stop a stranger on the network from
    # claiming the server first, /setup needs the one-time token from data/setup-token.txt (install.ps1
    # opens the browser with it); requests from the server itself (localhost) do not need it.

    setup_state = {"done": False}
    setup_token_file = cfg.data_dir / "setup-token.txt"

    def needs_setup() -> bool:
        if setup_state["done"]:
            return False
        if s.db.one("SELECT 1 FROM users WHERE role='admin' AND active=1"):
            setup_state["done"] = True
            setup_token_file.unlink(missing_ok=True)
            return False
        return True

    if needs_setup() and not setup_token_file.exists():
        import secrets as _secrets
        setup_token_file.write_text(_secrets.token_urlsafe(24), encoding="utf-8")

    @app.middleware("http")
    async def first_run_redirect(request: Request, call_next):
        path = request.url.path
        if not path.startswith(("/static", "/setup", "/healthz", "/api/", "/lang/")) and needs_setup():
            return RedirectResponse("/setup" + (f"?{request.url.query}" if request.url.query else ""), 303)
        return await call_next(request)

    def setup_allowed(request: Request, token: str) -> bool:
        host = request.client.host if request.client else ""
        if host in ("127.0.0.1", "::1", "localhost"):
            return True
        expected = setup_token_file.read_text(encoding="utf-8").strip() if setup_token_file.exists() else ""
        return bool(expected and token and hmac.compare_digest(expected, token.strip()))

    @app.get("/setup", response_class=HTMLResponse)
    def setup_page(request: Request, token: str = ""):
        if not needs_setup():
            return RedirectResponse("/login", 303)
        return render(request, "setup.html", None, token=token, allowed=setup_allowed(request, token),
                      host_name=__import__("socket").getfqdn())

    @app.post("/setup")
    def setup_save(request: Request, token: str = Form(""), name: str = Form(""), email: str = Form(""),
                   password: str = Form(""), password2: str = Form(""), lang: str = Form(""),
                   csrf_t: str = Form(None, alias="csrf")):
        csrf(request, csrf_t)
        if not needs_setup():
            return RedirectResponse("/login", 303)
        from urllib.parse import quote
        back = f"/setup?token={quote(token)}"
        if not setup_allowed(request, token):
            flash(request, "Невалиден ключ за първоначална настройка.", "error")
            return RedirectResponse(back, 303)
        email = email.strip().lower()
        if not name.strip() or "@" not in email:
            flash(request, "Въведете име и имейл.", "error")
            return RedirectResponse(back, 303)
        if len(password) < 10 or password != password2:
            flash(request, "Паролата трябва да е поне 10 знака и двете полета да съвпадат.", "error")
            return RedirectResponse(back, 303)
        uid = s.auth.create_user(name=name.strip()[:100], email=email, role="admin", password=password, source="local")
        if lang in LANGS:
            s.db.run("UPDATE users SET lang=? WHERE id=?", (lang, uid))
        setup_state["done"] = True
        setup_token_file.unlink(missing_ok=True)
        user = s.auth.get_user(uid)
        sign_in(request, user)
        audit(request, user, "user_create", target=f"{name.strip()} <{email}>", details="first administrator (setup)")
        flash(request, "Готово! Сега настройте пощата, категориите и бекъпа.")
        return RedirectResponse("/admin/settings", 303)

    def client_ip(request: Request) -> str:
        # uvicorn already applies X-Forwarded-For from trusted proxies (proxy_headers=True)
        return request.client.host if request.client else "?"

    def audit(request: Request, actor, action: str, target: str = "", details: str = "",
              employee_id: int | None = None) -> None:
        s.audit.add(actor, action, target, details, client_ip(request), employee_id=employee_id)

    def tickets_workbook(rows, lang):
        return exports.tickets_workbook(cfg, rows, lang)

    def dashboard_workbook(d, lang, tech_user, req_user):
        return exports.dashboard_workbook(cfg, d, lang, tech_user, req_user)

    def xlsx_response(wb, name: str):
        from fastapi.responses import Response
        stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M")
        return Response(exports.to_bytes(wb),
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="helpdesk-{name}-{stamp}.xlsx"'})

    def parse_date(text: str):
        from datetime import date as _date
        try:
            return _date.fromisoformat((text or "").strip()) if text else None
        except ValueError:
            return None

    def current_user(request: Request):
        uid = request.session.get("uid")
        u = s.auth.get_user(uid) if uid else None
        # a cookie from before a sign-out, password change or role change is no longer accepted
        if u and request.session.get("sv") != u["session_ver"]:
            u = None
        if not u and uid:
            request.session.pop("uid", None)
            request.session.pop("sv", None)
        return u

    def require_user(request: Request):
        u = current_user(request)
        if not u:
            raise Redirect("/login?next=" + request.url.path)
        return u

    def require_staff(request: Request):
        u = require_user(request)
        if not is_staff(u):
            raise HTTPException(403, T(request)("Само за ИТ"))
        return u

    def require_admin(request: Request):
        u = require_user(request)
        if u["role"] != "admin":
            raise HTTPException(403, T(request)("Само за администратори"))
        return u

    def csrf(request: Request, token: str | None):
        if not check_csrf(request.session, token):
            raise HTTPException(400, T(request)("Невалидна форма (CSRF) - презаредете страницата"))

    def safe_next(nxt: str | None) -> str:
        return nxt if nxt and nxt.startswith("/") and not nxt.startswith("//") else "/"

    def sign_in(request: Request, user):
        lang = request.session.get("lang")
        request.session.clear()
        request.session["uid"] = user["id"]
        request.session["sv"] = user["session_ver"]
        if lang and not user["lang"]:
            s.db.run("UPDATE users SET lang=? WHERE id=?", (lang, user["id"]))
        s.auth.touch_login(user["id"])

    # ---- auth pages ------------------------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/", code_for: str = ""):
        if current_user(request):
            return RedirectResponse(safe_next(next), 303)
        return render(request, "login.html", next=next, code_for=code_for)

    @app.post("/login")
    def login_password(request: Request, login: str = Form(...), password: str = Form(...),
                       next: str = Form("/"), csrf_t: str = Form(None, alias="csrf")):
        csrf(request, csrf_t)
        keys = (s.auth.account_key(login), "ip:" + client_ip(request))
        wait = s.auth.blocked_for(*keys)
        if wait:
            # Do not even try (protects AD accounts from lockout through the helpdesk too).
            flash_t(request, "Твърде много неуспешни опита. Опитайте отново след {m} мин.", "error",
                    m=max(1, -(-wait // 60)))
            return RedirectResponse("/login?next=" + safe_next(next), 303)
        u = s.auth.login_password(login, password)
        if not u:
            s.auth.record_failure(*keys)
            log.warning("failed sign-in for %r from %s", login[:80], keys[1][3:])
            audit(request, None, "login_failed", target=login[:120])
            flash(request, "Грешно потребителско име или парола.", "error")
            return RedirectResponse("/login?next=" + safe_next(next), 303)
        s.auth.clear_failures(keys[0])
        sign_in(request, u)
        if is_staff(u):
            audit(request, u, "login", target=login[:120], details="password/AD")
        return RedirectResponse(safe_next(next), 303)

    @app.post("/login/code")
    def login_code_request(request: Request, email: str = Form(...), next: str = Form("/"),
                           csrf_t: str = Form(None, alias="csrf")):
        csrf(request, csrf_t)
        code_key = "code:" + email.strip().lower()
        ip_key = "ip:" + client_ip(request)
        wait = s.auth.blocked_for(code_key, ip_key)
        if wait:
            flash_t(request, "Твърде много заявки за код. Опитайте отново след {m} мин.", "error",
                    m=max(1, -(-wait // 60)))
            return RedirectResponse("/login", 303)
        s.auth.record_failure(code_key)  # counts code requests, so nobody can flood a mailbox
        s.auth.request_code(email)
        flash(request, "Ако адресът е регистриран, изпратихме код за вход. Проверете пощата си.")
        from urllib.parse import quote
        return RedirectResponse(f"/login?code_for={quote(email.strip())}&next={quote(safe_next(next))}", 303)

    @app.post("/login/verify")
    def login_code_verify(request: Request, email: str = Form(...), code: str = Form(...), next: str = Form("/"),
                          csrf_t: str = Form(None, alias="csrf")):
        csrf(request, csrf_t)
        from urllib.parse import quote
        keys = (s.auth.account_key(email), "ip:" + client_ip(request))
        wait = s.auth.blocked_for(*keys)
        if wait:
            flash_t(request, "Твърде много неуспешни опита. Опитайте отново след {m} мин.", "error",
                    m=max(1, -(-wait // 60)))
            return RedirectResponse(f"/login?code_for={quote(email.strip())}", 303)
        u = s.auth.verify_code(email, code)
        if not u:
            s.auth.record_failure(*keys)
            flash(request, "Невалиден или изтекъл код.", "error")
            return RedirectResponse(f"/login?code_for={quote(email.strip())}", 303)
        s.auth.clear_failures(keys[0])
        sign_in(request, u)
        return RedirectResponse(safe_next(next), 303)

    @app.post("/logout")
    def logout(request: Request, csrf_t: str = Form(None, alias="csrf")):
        csrf(request, csrf_t)
        u = current_user(request)
        if u:
            s.auth.end_sessions(u["id"])  # also a copied/stolen cookie stops working (on every device)
        request.session.clear()
        return RedirectResponse("/login", 303)

    @app.get("/lang/{code}")
    def set_language(request: Request, code: str, next: str = "/"):
        code = norm_lang(code)
        request.session["lang"] = code
        uid = request.session.get("uid")
        if uid:
            s.db.run("UPDATE users SET lang=? WHERE id=?", (code, uid))
        return RedirectResponse(safe_next(next), 303)

    # ---- tickets ---------------------------------------------------------------------------

    @app.get("/")
    def home(request: Request):
        u = require_user(request)
        return RedirectResponse("/tickets?status=active" if is_staff(u) else "/tickets", 303)

    @app.get("/tickets", response_class=HTMLResponse)
    def tickets_list(request: Request, status: str = "", assignee: str = "", priority: str = "",
                     category: str = "", q: str = "", source: str = "", sort: str = "", dir: str = "",
                     c_number: str = "", c_subject: str = "", c_requester: str = "", c_sla: str = "",
                     c_from: str = "", c_to: str = "", export: str = "", page: int = 1, per: int = 50):
        u = require_user(request)
        col = {"number": c_number, "subject": c_subject, "requester": c_requester if is_staff(u) else "",
               "sla": c_sla if is_staff(u) else "", "created_from": parse_date(c_from),
               "created_to": parse_date(c_to)}
        per = per if per in (25, 50, 100, 200) else 50
        page = max(1, page)
        common = dict(user=u, status=status or None, assignee=assignee or None, priority=priority or None,
                      category=category or None, q=q or None, source=source or None, sort=sort or None,
                      desc=(dir == "desc"), col=col)
        if export == "xlsx":  # task 16: the list exactly as filtered (all pages)
            rows = s.tickets.list(**common, limit=20000)
            return xlsx_response(tickets_workbook(rows, lang_of(request)), "tickets")
        rows, total = s.tickets.list(**common, limit=per, offset=(page - 1) * per, with_total=True)
        pages = max(1, -(-total // per))
        if page > pages:
            page = pages
            rows, total = s.tickets.list(**common, limit=per, offset=(page - 1) * per, with_total=True)
        f = {"status": status, "assignee": assignee, "priority": priority, "category": category, "q": q,
             "source": source, "sort": sort, "dir": dir, "c_number": c_number, "c_subject": c_subject,
             "c_requester": c_requester, "c_sla": c_sla, "c_from": c_from, "c_to": c_to}

        def page_url(n: int, per_page: int = per) -> str:
            from urllib.parse import urlencode
            params = {k: v for k, v in f.items() if v}
            return "/tickets?" + urlencode({**params, "page": n, "per": per_page})

        def sort_url(col: str) -> str:
            """Header link: same filters, sort by col; clicking the active column flips the direction."""
            from urllib.parse import urlencode
            new_dir = "asc" if (f["sort"] == col and f["dir"] == "desc") else \
                      ("desc" if f["sort"] == col else ("desc" if col in ("created", "number") else "asc"))
            params = {k: v for k, v in f.items() if v and k not in ("sort", "dir")}
            return "/tickets?" + urlencode({**params, "sort": col, "dir": new_dir, "per": per})

        return render(request, "tickets.html", u, tickets=rows, staff=s.tickets.staff() if is_staff(u) else [],
                      f=f, sort_url=sort_url, page_url=page_url, page=page, pages=pages, total=total, per=per)

    @app.get("/tickets/new", response_class=HTMLResponse)
    def ticket_new_page(request: Request):
        u = require_user(request)
        return render(request, "ticket_new.html", u, staff=s.tickets.staff() if is_staff(u) else [])

    @app.post("/tickets/new")
    async def ticket_new(request: Request, subject: str = Form(...), description: str = Form(""),
                         category: str = Form(""), priority: str = Form("P3"), source: str = Form("web"),
                         requester_email: str = Form(""), requester_name: str = Form(""),
                         requester_phone: str = Form(""), requester_department: str = Form(""),
                         assignee_id: str = Form(""), files: list[UploadFile] = File(default=[]),
                         csrf_t: str = Form(None, alias="csrf")):
        u = require_user(request)
        csrf(request, csrf_t)
        requester_id = u["id"]
        assignee = None
        if is_staff(u):
            if requester_email.strip():
                r = s.auth.find_by_email(requester_email)
                if not r:
                    rid = s.auth.create_user(name=requester_name.strip() or requester_email.split("@")[0],
                                             email=requester_email, phone=requester_phone.strip(),
                                             department=requester_department.strip(), source="local")
                    r = s.auth.get_user(rid)
                requester_id = r["id"]
            elif requester_name.strip():
                rid = s.auth.create_user(name=requester_name.strip(), phone=requester_phone.strip(),
                                         department=requester_department.strip(), source="local")
                requester_id = rid
            assignee = int(assignee_id) if assignee_id.isdigit() else None
        else:
            source = "web"
            if priority == "P1":
                priority = "P2"  # P1 is set by IT only
        t = s.tickets.create(requester_id=requester_id, subject=subject, description=description, category=category,
                             priority=priority, source=source, created_by_id=u["id"], assignee_id=assignee)
        refused = await save_uploads(request, t["id"], files)
        flash_t(request, "Заявка {n} е регистрирана.", n=t["number"])
        if refused:
            flash_refused(request, refused, prefix=T(request)("Заявка {n} е регистрирана.").format(n=t["number"]))
        return RedirectResponse(f"/tickets/{t['id']}", 303)

    async def save_uploads(request: Request, ticket_id: int, files, comment_id: int | None = None) -> list[str]:
        """Store uploaded files; returns 'name: reason' for each refused one (task 24)."""
        refused = []
        for f in files or []:
            if f.filename:
                _id, err = s.tickets.attach(ticket_id, f.filename, await f.read(), f.content_type, comment_id)
                if err:
                    refused.append(f"{f.filename}: {T(request)(err)}")
        return refused

    def flash_refused(request: Request, refused: list[str], prefix: str = "") -> None:
        msg = T(request)("Не са приети файлове: {list}").format(list="; ".join(refused))
        request.session["flash"] = {"msg": (prefix + " " + msg).strip(), "kind": "error"}

    def load_ticket(request: Request, ticket_id: int):
        u = require_user(request)
        t = s.tickets.get(ticket_id)
        if not t or not s.tickets.can_view(u, t):
            raise HTTPException(404, T(request)("Няма такава заявка"))
        return u, t

    @app.get("/tickets/{ticket_id}", response_class=HTMLResponse)
    def ticket_view(request: Request, ticket_id: int):
        u, t = load_ticket(request, ticket_id)
        staff_view = is_staff(u)
        users = {r["id"]: r for r in s.db.all("SELECT id, name, email, phone, department, username FROM users"
                                              " WHERE id IN (?,?)", (t["requester_id"], t["assignee_id"] or 0))}
        events = s.tickets.events(ticket_id) if staff_view else []
        names = {r["id"]: r["name"] for r in s.tickets.staff()}
        device = s.db.one("SELECT * FROM devices WHERE id=?", (t["device_id"],)) if t["device_id"] else None
        merged_into = s.tickets.get(t["merged_into"]) if t["merged_into"] else None
        merged_from = s.db.all("SELECT id FROM tickets WHERE merged_into=?", (ticket_id,)) if staff_view else []
        return render(request, "ticket.html", u, t=t, requester=users.get(t["requester_id"]),
                      assignee=users.get(t["assignee_id"]), comments=s.tickets.comments(ticket_id, staff_view),
                      attachments=s.tickets.attachments(ticket_id), events=events, names=names,
                      staff=s.tickets.staff() if staff_view else [], device=device,
                      can_reassign=staff_view and s.tickets.can_reassign(u, t),
                      rate_token=make_rate_token(cfg, t["id"]) if u["id"] == t["requester_id"] else "",
                      canned=s.kb.replies() if staff_view else [],
                      kb_articles=s.kb.search(include_internal=False, limit=300) if staff_view else [],
                      merged_into=merged_into, merged_from=[s.tickets.number(r["id"]) for r in merged_from])

    @app.post("/tickets/{ticket_id}/comment")
    async def ticket_comment(request: Request, ticket_id: int, body: str = Form(""), internal: str = Form(""),
                             new_status: str = Form(""), files: list[UploadFile] = File(default=[]),
                             csrf_t: str = Form(None, alias="csrf")):
        u, t = load_ticket(request, ticket_id)
        csrf(request, csrf_t)
        cid = s.tickets.add_comment(ticket_id, u, body, internal=bool(internal))
        refused = await save_uploads(request, ticket_id, files, cid)
        if refused:
            flash_refused(request, refused)
        if new_status:
            if not s.tickets.change_status(ticket_id, u, new_status) and                     new_status in ("resolved", "closed") and s.processes.open_items(ticket_id):
                flash(request, "Чеклистата на процеса не е завършена - заявката не може да се реши.", "error")
        return RedirectResponse(f"/tickets/{ticket_id}", 303)

    @app.post("/tickets/{ticket_id}/update")
    def ticket_update(request: Request, ticket_id: int, status: str = Form(""), priority: str = Form(""),
                      category: str = Form(""), assignee_id: str = Form("keep"), reason: str = Form(""),
                      csrf_t: str = Form(None, alias="csrf")):
        u, t = load_ticket(request, ticket_id)
        csrf(request, csrf_t)
        if not is_staff(u):
            raise HTTPException(403)
        changes: list = []  # task 40: everything changed here goes to the requester in one mail
        new_assignee = int(assignee_id) if assignee_id.isdigit() else None
        if assignee_id != "keep" and new_assignee != t["assignee_id"]:
            if not s.tickets.can_reassign(u, t):
                flash(request, "Заявката е на по-старши колега - не можете да я прехвърлите.", "error")
                return RedirectResponse(f"/tickets/{ticket_id}", 303)
            s.tickets.assign(ticket_id, u, new_assignee, reason=reason, changes=changes)
            if t["assignee_id"]:
                audit(request, u, "ticket_transfer", target=t["number"],
                      details=f"{t['assignee_id']} → {new_assignee}" + (f"; {reason.strip()}" if reason.strip() else ""))
        if priority:
            s.tickets.set_priority(ticket_id, u, priority, changes=changes)
        if category:
            s.tickets.set_category(ticket_id, u, category)
        if status:
            if not s.tickets.change_status(ticket_id, u, status, changes=changes) and                     status in ("resolved", "closed") and s.processes.open_items(ticket_id):
                flash(request, "Чеклистата на процеса не е завършена - заявката не може да се реши.", "error")
        s.tickets._notify_requester(ticket_id, u, changes)
        return RedirectResponse(f"/tickets/{ticket_id}", 303)

    @app.post("/tickets/{ticket_id}/take")
    def ticket_take(request: Request, ticket_id: int, csrf_t: str = Form(None, alias="csrf")):
        u, t = load_ticket(request, ticket_id)
        csrf(request, csrf_t)
        if is_staff(u):
            if not s.tickets.can_reassign(u, t):
                flash(request, "Заявката е на по-старши колега - не можете да я поемете.", "error")
                return RedirectResponse(f"/tickets/{ticket_id}", 303)
            changes: list = []
            s.tickets.assign(ticket_id, u, u["id"], changes=changes)
            if t["status"] in ("new", "open"):
                s.tickets.change_status(ticket_id, u, "in_progress", changes=changes)
            s.tickets._notify_requester(ticket_id, u, changes)
        return RedirectResponse(f"/tickets/{ticket_id}", 303)

    @app.post("/tickets/{ticket_id}/merge")
    def ticket_merge(request: Request, ticket_id: int, target: str = Form(""),
                     csrf_t: str = Form(None, alias="csrf")):
        u, t = load_ticket(request, ticket_id)
        csrf(request, csrf_t)
        if not is_staff(u):
            raise HTTPException(403)
        q = target.strip().upper()
        tid = s.tickets.parse_number(f"[{q}]") if "-" in q else (int(q) if q.isdigit() else None)
        ok, err = s.tickets.merge(ticket_id, tid or 0, u)
        if not ok:
            flash(request, err, "error")
            return RedirectResponse(f"/tickets/{ticket_id}", 303)
        audit(request, u, "ticket_merge", target=t["number"], details=f"→ {s.tickets.number(tid)}")
        flash_t(request, "Заявката е обединена с {n}.", n=s.tickets.number(tid))
        return RedirectResponse(f"/tickets/{tid}", 303)

    @app.post("/tickets/{ticket_id}/delete")
    def ticket_delete(request: Request, ticket_id: int, confirm: str = Form(""),
                      csrf_t: str = Form(None, alias="csrf")):
        u, t = load_ticket(request, ticket_id)
        csrf(request, csrf_t)
        if u["role"] != "admin":
            raise HTTPException(403)
        if confirm != "yes":
            flash(request, "Потвърдете изтриването.", "error")
            return RedirectResponse(f"/tickets/{ticket_id}", 303)
        s.tickets.delete(ticket_id, u)
        audit(request, u, "ticket_delete", target=t["number"], details=t["subject"])
        flash_t(request, "Заявка {n} е изтрита.", n=t["number"])
        return RedirectResponse("/tickets?status=active", 303)

    @app.post("/tickets/{ticket_id}/status")
    def ticket_requester_status(request: Request, ticket_id: int, status: str = Form(...),
                                csrf_t: str = Form(None, alias="csrf")):
        u, t = load_ticket(request, ticket_id)
        csrf(request, csrf_t)
        s.tickets.change_status(ticket_id, u, status)
        return RedirectResponse(f"/tickets/{ticket_id}", 303)

    @app.get("/attachments/{att_id}")
    def attachment(request: Request, att_id: int):
        u = require_user(request)
        a = s.db.one("SELECT * FROM attachments WHERE id=?", (att_id,))
        if not a:
            raise HTTPException(404)
        t = s.tickets.get(a["ticket_id"])
        if not s.tickets.can_view(u, t):
            raise HTTPException(404)
        path = s.cfg.upload_dir / a["stored_name"]
        # Shown in the browser only for plain raster pictures, judged by the extension (older rows may
        # carry a type the uploader chose). Everything else is a download. The file never runs scripts.
        ext = Path(a["filename"]).suffix.lower().lstrip(".")
        inline = ext in INLINE_IMAGES
        resp = FileResponse(path, media_type=INLINE_IMAGES[ext] if inline else "application/octet-stream",
                            filename=a["filename"], content_disposition_type="inline" if inline else "attachment")
        resp.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox"
        return resp

    # ---- dashboard & admin -----------------------------------------------------------------

    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard(request: Request, days: int = 30, date_from: str = "", date_to: str = "", tech: str = "",
                  requester: str = "", export: str = ""):
        u = require_staff(request)
        days = days if days in (7, 30, 90, 365) else 30
        tech_id = int(tech) if tech.isdigit() else None
        req_id = int(requester) if requester.isdigit() else None
        d = s.reports.dashboard(days, parse_date(date_from), parse_date(date_to), tech_id, req_id)
        tech_user = s.db.one("SELECT id, name FROM users WHERE id=?", (tech_id,)) if tech_id else None
        req_user = s.db.one("SELECT id, name, department, email FROM users WHERE id=?", (req_id,)) if req_id else None
        if export == "xlsx":
            return xlsx_response(dashboard_workbook(d, lang_of(request), tech_user, req_user), "dashboard")
        requesters = s.db.all("SELECT DISTINCT u.id, u.name, u.department FROM users u"
                              " JOIN tickets t ON t.requester_id=u.id ORDER BY u.name")
        all_staff = s.db.all("SELECT id, name, active FROM users WHERE role IN ('agent','admin') ORDER BY name")
        return render(request, "dashboard.html", u, d=d, staff=all_staff, requesters=requesters,
                      tech_user=tech_user, req_user=req_user,
                      f={"days": days, "date_from": date_from, "date_to": date_to, "tech": tech,
                         "requester": requester, "custom": bool(date_from or date_to)})

    @app.get("/admin/users", response_class=HTMLResponse)
    def admin_users(request: Request, q: str = "", c_name: str = "", c_account: str = "", c_dept: str = "",
                    c_source: str = "", c_role: str = "", c_active: str = ""):
        u = require_admin(request)
        where, args = [], []
        if q:
            where.append("(name LIKE ? OR email LIKE ? OR username LIKE ? OR department LIKE ?)")
            args += [f"%{q}%"] * 4
        # task 35: per-column filters from the table header
        if c_name:
            where.append("(name LIKE ? OR phone LIKE ?)")
            args += [f"%{c_name.strip()}%"] * 2
        if c_account:
            where.append("(email LIKE ? OR username LIKE ?)")
            args += [f"%{c_account.strip()}%"] * 2
        if c_dept:
            where.append("department = ?" if c_dept != "-" else "COALESCE(department, '') = ''")
            if c_dept != "-":
                args.append(c_dept)
        if c_source in USER_SOURCES:
            where.append("source = ?")
            args.append(c_source)
        if c_role in ROLE_LABELS:
            where.append("role = ?")
            args.append(c_role)
        elif c_role.startswith("level") and c_role[5:].isdigit():
            where.append("role = 'agent' AND level = ?")
            args.append(int(c_role[5:]))
        if c_active in ("1", "0"):
            where.append("active = ?")
            args.append(int(c_active))
        sql = "SELECT * FROM users" + (" WHERE " + " AND ".join(where) if where else "")
        users = s.db.all(sql + " ORDER BY CASE role WHEN 'admin' THEN 0 WHEN 'agent' THEN 1 ELSE 2 END, name",
                         tuple(args))
        departments = [r["department"] for r in s.db.all(
            "SELECT DISTINCT department FROM users WHERE COALESCE(department,'') <> '' ORDER BY department")]
        return render(request, "admin_users.html", u, users=users, q=q, departments=departments,
                      f={"c_name": c_name, "c_account": c_account, "c_dept": c_dept, "c_source": c_source,
                         "c_role": c_role, "c_active": c_active})

    @app.post("/admin/users")
    def admin_user_create(request: Request, name: str = Form(...), email: str = Form(""), username: str = Form(""),
                          role: str = Form("requester"), password: str = Form(""), department: str = Form(""),
                          phone: str = Form(""), lang: str = Form(""), csrf_t: str = Form(None, alias="csrf")):
        require_admin(request)
        csrf(request, csrf_t)
        if role not in ROLE_LABELS:
            role = "requester"
        if email and s.auth.find_by_email(email) or username and s.auth.find_by_username(username):
            flash(request, "Вече има потребител с този имейл или потребителско име.", "error")
        else:
            uid = s.auth.create_user(name=name.strip(), email=email.strip() or None,
                                     username=username.strip() or None, role=role, password=password or None,
                                     department=department.strip(), phone=phone.strip())
            if lang in LANGS:
                s.db.run("UPDATE users SET lang=? WHERE id=?", (lang, uid))
            audit(request, require_admin(request), "user_create", target=f"{name} <{email}>",
                  details=f"role={role}")
            flash_t(request, "Създаден е потребител {name}.", name=name)
        return RedirectResponse("/admin/users", 303)

    @app.post("/admin/users/{user_id}")
    def admin_user_update(request: Request, user_id: int, role: str = Form(...), active: str = Form(""),
                          password: str = Form(""), level: str = Form(""), dossier: str = Form(""),
                          csrf_t: str = Form(None, alias="csrf")):
        me = require_admin(request)
        csrf(request, csrf_t)
        if user_id == me["id"] and (role != "admin" or not active):
            flash(request, "Не можете да махнете собствените си администраторски права.", "error")
            return RedirectResponse("/admin/users", 303)
        before = s.db.one("SELECT * FROM users WHERE id=?", (user_id,))  # read before changing (audit diff)
        if role in ROLE_LABELS:
            s.db.run("UPDATE users SET role=?, active=? WHERE id=?", (role, 1 if active else 0, user_id))
        if level.isdigit() and int(level) in LEVELS:
            s.db.run("UPDATE users SET level=? WHERE id=?", (int(level), user_id))
        s.db.run("UPDATE users SET dossier_access=? WHERE id=?", (1 if dossier and role == "agent" else 0, user_id))
        after = s.db.one("SELECT * FROM users WHERE id=?", (user_id,))
        if before and after:
            diff = [f"{k}: {before[k]} → {after[k]}" for k in ("role", "active", "level", "dossier_access")
                    if before[k] != after[k]]
            if diff:
                s.auth.end_sessions(user_id)  # new rights apply at the next sign-in, old cookies stop
                audit(request, me, "user_update", target=f"{after['name']} <{after['email'] or after['username']}>",
                      details="; ".join(diff))
        if password:
            s.auth.set_password(user_id, password)
            if user_id == me["id"]:  # keep this browser signed in; all other sessions end
                request.session["sv"] = s.auth.get_user(me["id"])["session_ver"]
            audit(request, me, "user_password", target=f"{after['name'] if after else user_id}")
        flash(request, "Записано.")
        return RedirectResponse("/admin/users", 303)

    @app.get("/admin/outbox", response_class=HTMLResponse)
    def admin_outbox(request: Request):
        u = require_admin(request)
        mails = s.db.all("SELECT * FROM outbox ORDER BY id DESC LIMIT 200")
        return render(request, "admin_outbox.html", u, mails=mails, smtp=s.mailer.enabled)

    @app.get("/admin/devices", response_class=HTMLResponse)
    def admin_devices(request: Request):
        u = require_staff(request)
        devices = s.db.all(
            "SELECT d.*, (SELECT COUNT(*) FROM tickets t WHERE t.device_id=d.id) AS ticket_n"
            " FROM devices d ORDER BY d.last_seen_at DESC")
        return render(request, "admin_devices.html", u, devices=devices,
                      enrollment_key=s.cfg.enrollment_key if u["role"] == "admin" else None,
                      key_generated=s.cfg.enrollment_key_is_generated)

    @app.post("/admin/mail-test")
    async def admin_mail_test(request: Request, raw: UploadFile = File(...), csrf_t: str = Form(None, alias="csrf")):
        """Feed an .eml file through the intake (to try e-mail tickets without IMAP)."""
        require_admin(request)
        csrf(request, csrf_t)
        res = s.intake.handle_message(await raw.read())
        flash_t(request, "Обработено: {res}", res=res)
        return RedirectResponse("/admin/outbox", 303)

    # ---- settings: mail (task 36) ----------------------------------------------------------

    def int_in(value: str, lo: int, hi: int, default: int) -> int:
        try:
            return min(hi, max(lo, int(str(value).strip())))
        except ValueError:
            return default

    @app.get("/admin/settings", response_class=HTMLResponse)
    def admin_settings(request: Request):
        u = require_admin(request)
        bh = dict(cfg["business_hours"])
        bh["holidays_text"] = "\n".join(str(h) for h in bh.get("holidays") or [])
        return render(request, "admin_settings.html", u, smtp=cfg["smtp"], imap=cfg["imap"],
                      bh=bh, notify=cfg["notify"], outbox=cfg["outbox"],
                      att=cfg["attachments"], att_allowed=", ".join(sorted(s.tickets.policy.allowed())),
                      defender=bool(defender_path()),
                      smtp_security=s.mailer.security(),
                      smtp_has_pw=s.settings.has_secret("smtp", "password"),
                      imap_has_pw=s.settings.has_secret("imap", "password"))

    @app.post("/admin/settings/smtp")
    def admin_settings_smtp(request: Request, enabled: str = Form(""), host: str = Form(""), port: str = Form("587"),
                            security: str = Form("starttls"), username: str = Form(""), password: str = Form(""),
                            clear_password: str = Form(""), from_addr: str = Form(""), from_name: str = Form(""),
                            action: str = Form("save"), test_to: str = Form(""),
                            csrf_t: str = Form(None, alias="csrf")):
        u = require_admin(request)
        csrf(request, csrf_t)
        security = security if security in ("starttls", "ssl", "none") else "starttls"
        s.settings.save("smtp", {
            "enabled": bool(enabled), "host": host.strip(), "port": int_in(port, 1, 65535, 587),
            "security": security, "starttls": security == "starttls", "username": username.strip(),
            "password": password, "from_addr": from_addr.strip() or cfg["smtp"]["from_addr"],
            "from_name": from_name.strip() or cfg["smtp"]["from_name"]})
        if clear_password:
            s.settings.clear_secret("smtp", "password")
        audit(request, u, "settings", target="SMTP",
              details=f"enabled={bool(enabled)} host={host.strip()} port={port} security={security}"
                      + (" password changed" if password else "") + (" password cleared" if clear_password else ""))
        if action == "test":
            to = test_to.strip() or (u["email"] or "")
            try:
                s.mailer.send_test(to)
                flash_t(request, "Настройките са записани. Тестовото писмо е изпратено до {to}.", to=to)
            except Exception as e:  # noqa: BLE001
                flash_t(request, "Настройките са записани, но тестовото писмо не тръгна: {err}", "error",
                        err=str(e)[:300] or type(e).__name__)
        else:
            flash(request, "Записано.")
        return RedirectResponse("/admin/settings#smtp", 303)

    @app.post("/admin/settings/imap")
    def admin_settings_imap(request: Request, enabled: str = Form(""), host: str = Form(""), port: str = Form("993"),
                            use_ssl: str = Form(""), username: str = Form(""), password: str = Form(""),
                            clear_password: str = Form(""), folder: str = Form("INBOX"),
                            poll_seconds: str = Form("60"), action: str = Form("save"),
                            csrf_t: str = Form(None, alias="csrf")):
        require_admin(request)
        csrf(request, csrf_t)
        s.settings.save("imap", {
            "enabled": bool(enabled), "host": host.strip(), "port": int_in(port, 1, 65535, 993),
            "ssl": bool(use_ssl), "username": username.strip(), "password": password,
            "folder": folder.strip() or "INBOX", "poll_seconds": int_in(poll_seconds, 15, 3600, 60)})
        if clear_password:
            s.settings.clear_secret("imap", "password")
        audit(request, require_admin(request), "settings", target="IMAP",
              details=f"enabled={bool(enabled)} host={host.strip()} folder={folder.strip()}"
                      + (" password changed" if password else "") + (" password cleared" if clear_password else ""))
        if action == "test":
            try:
                n = s.intake.test_connection()
                flash_t(request, "Настройките са записани. Връзката с пощенската кутия е успешна ({n} непрочетени).",
                        n=n)
            except Exception as e:  # noqa: BLE001
                flash_t(request, "Настройките са записани, но връзката не успя: {err}", "error",
                        err=str(e)[:300] or type(e).__name__)
        else:
            flash(request, "Записано.")
        return RedirectResponse("/admin/settings#imap", 303)

    @app.post("/admin/settings/business-hours")
    async def admin_settings_bh(request: Request):
        require_admin(request)
        form = await request.form()
        csrf(request, form.get("csrf"))
        import re as _re
        start, end = str(form.get("start", "")).strip(), str(form.get("end", "")).strip()
        hhmm = r"([01]\d|2[0-3]):[0-5]\d"
        if not (_re.fullmatch(hhmm, start) and _re.fullmatch(hhmm, end)) or end <= start:
            flash(request, "Невалидно работно време - използвайте ЧЧ:ММ и край след началото.", "error")
            return RedirectResponse("/admin/settings#hours", 303)
        from .sla_calendar import parse_holidays
        raw_lines = [ln.strip() for ln in str(form.get("holidays", "")).splitlines() if ln.strip()]
        good = sorted(parse_holidays(raw_lines))
        days = sorted({int(d) for d in form.getlist("days") if str(d).isdigit() and 0 <= int(d) <= 6})
        s.settings.save("business_hours", {
            "enabled": bool(form.get("enabled")), "days": days, "start": start, "end": end,
            "holidays": [d.strftime("%d.%m.%Y") for d in good],
            "always_on": [p for p in form.getlist("always_on") if p in cfg["sla"]]})
        audit(request, require_admin(request), "settings", target="business hours",
              details=f"enabled={bool(form.get('enabled'))} days={days} {start}-{end} holidays={len(good)}")
        if len(good) < len(raw_lines):
            flash_t(request, "Записано. Пропуснати редове, които не са дата: {n}.", "error",
                    n=len(raw_lines) - len(good))
        else:
            flash(request, "Записано.")
        return RedirectResponse("/admin/settings#hours", 303)

    @app.post("/admin/settings/attachments")
    def admin_settings_attachments(request: Request, allowed: str = Form(""), max_mb: str = Form("15"),
                                   antivirus: str = Form("auto"), csrf_t: str = Form(None, alias="csrf")):
        u = require_admin(request)
        csrf(request, csrf_t)
        from .attachments import ALWAYS_BLOCKED
        exts = sorted({e.strip().lower().lstrip(".") for e in allowed.replace(";", ",").replace(" ", ",").split(",")
                       if e.strip()} - ALWAYS_BLOCKED)
        try:
            mb = min(200.0, max(0.1, float(max_mb.replace(",", "."))))
        except ValueError:
            mb = 15.0
        s.settings.save("attachments", {"allowed": exts, "max_mb": mb,
                                        "antivirus": antivirus if antivirus in ("auto", "required", "off") else "auto"})
        audit(request, u, "settings", target="attachments", details=f"max_mb={mb} antivirus={antivirus} types={len(exts)}")
        flash(request, "Записано.")
        return RedirectResponse("/admin/settings#files", 303)

    @app.post("/admin/settings/outbox")
    def admin_settings_outbox(request: Request, keep_sent_days: str = Form("90"), keep_failed_days: str = Form("365"),
                              csrf_t: str = Form(None, alias="csrf")):
        u = require_admin(request)
        csrf(request, csrf_t)
        sent = int_in(keep_sent_days, 1, 3650, 90)
        failed = max(sent, int_in(keep_failed_days, 1, 3650, 365))
        s.settings.save("outbox", {"keep_sent_days": sent, "keep_failed_days": failed})
        removed = s.mailer.prune()
        audit(request, u, "settings", target="outbox", details=f"sent={sent}d failed={failed}d removed={removed}")
        flash_t(request, "Записано. Изтрити стари писма: {n}.", n=removed)
        return RedirectResponse("/admin/settings#outbox", 303)

    @app.post("/admin/settings/notify")
    def admin_settings_notify(request: Request, new_ticket_staff: str = Form("all"),
                              csrf_t: str = Form(None, alias="csrf")):
        require_admin(request)
        csrf(request, csrf_t)
        s.settings.save("notify", {"new_ticket_staff": new_ticket_staff
                                   if new_ticket_staff in ("all", "high", "none") else "all"})
        audit(request, require_admin(request), "settings", target="notifications",
              details=f"new_ticket_staff={cfg['notify']['new_ticket_staff']}")
        flash(request, "Записано.")
        return RedirectResponse("/admin/settings#notify", 303)

    # ---- categories (task 26) --------------------------------------------------------------

    def category_usage() -> dict:
        return {r["category"]: r["n"] for r in s.db.all("SELECT category, COUNT(*) n FROM tickets GROUP BY category")}

    @app.get("/admin/categories", response_class=HTMLResponse)
    def admin_categories(request: Request):
        u = require_admin(request)
        bg = cfg.categories
        en = list(cfg["categories"].get("en") or [])
        en = en if len(en) == len(bg) else [category_label(cfg, c, "en") for c in bg]
        return render(request, "admin_categories.html", u, rows=list(zip(bg, en)), usage=category_usage())

    @app.post("/admin/categories")
    async def admin_categories_save(request: Request):
        u = require_admin(request)
        form = await request.form()
        csrf(request, form.get("csrf"))
        olds, bgs, ens = form.getlist("old"), form.getlist("bg"), form.getlist("en")
        new_bg, new_en, renames = [], [], []
        for old, bg, en in zip(olds, bgs, ens):
            bg, en = str(bg).strip()[:60], str(en).strip()[:60]
            if not bg:
                continue  # an empty new row
            if bg in new_bg:
                flash_t(request, "Категорията „{name}“ е въведена два пъти.", "error", name=bg)
                return RedirectResponse("/admin/categories", 303)
            new_bg.append(bg)
            new_en.append(en or bg)
            if old and old != bg:
                renames.append((old, bg))
        kept_old = {o for o in olds if o}
        missing = [c for c in cfg.categories if c not in kept_old]  # rows must be deleted with the delete button
        if not new_bg or missing:
            flash(request, "Категориите не са записани - опитайте отново.", "error")
            return RedirectResponse("/admin/categories", 303)
        with s.db.tx() as c:
            for old, new in renames:
                c.execute("UPDATE tickets SET category=? WHERE category=?", (new, old))
                c.execute("UPDATE monitors SET category=? WHERE category=?", (new, old))
        s.settings.save("categories", {"list": new_bg, "en": new_en})
        audit(request, u, "categories", details="; ".join(f"{a} → {b}" for a, b in renames) or ", ".join(new_bg))
        flash(request, "Записано.")
        return RedirectResponse("/admin/categories", 303)

    @app.post("/admin/categories/delete")
    def admin_category_delete(request: Request, name: str = Form(...), move_to: str = Form(""),
                              csrf_t: str = Form(None, alias="csrf")):
        u = require_admin(request)
        csrf(request, csrf_t)
        cats = cfg.categories
        en = list(cfg["categories"].get("en") or [])
        if name not in cats or len(cats) < 2:
            flash(request, "Трябва да остане поне една категория.", "error")
            return RedirectResponse("/admin/categories", 303)
        used = category_usage().get(name, 0)
        if used and (move_to not in cats or move_to == name):
            flash(request, "Изберете в коя категория да отидат заявките.", "error")
            return RedirectResponse("/admin/categories", 303)
        with s.db.tx() as c:
            c.execute("UPDATE tickets SET category=? WHERE category=?", (move_to, name))
            c.execute("UPDATE monitors SET category=? WHERE category=?", (move_to if move_to in cats else "", name))
        i = cats.index(name)
        new_bg = cats[:i] + cats[i + 1:]
        new_en = (en[:i] + en[i + 1:]) if len(en) == len(cats) else [category_label(cfg, c, "en") for c in new_bg]
        s.settings.save("categories", {"list": new_bg, "en": new_en})
        audit(request, u, "categories", target=name, details=f"deleted; {used} tickets → {move_to}" if used else "deleted")
        flash_t(request, "Категорията „{name}“ е изтрита.", name=name)
        return RedirectResponse("/admin/categories", 303)

    # ---- SLA targets (task 42) -------------------------------------------------------------

    @app.get("/admin/sla", response_class=HTMLResponse)
    def admin_sla(request: Request):
        u = require_admin(request)
        rows = [{"p": p, **cfg["sla"][p], "name_en": sla_name(cfg, p, "en")} for p in cfg.priorities]
        act = ",".join("?" * 4)
        active = s.db.one(f"SELECT COUNT(*) n FROM tickets WHERE status IN ({act})",
                          ("new", "open", "in_progress", "waiting"))["n"]
        return render(request, "admin_sla.html", u, rows=rows, active=active)

    @app.post("/admin/sla")
    async def admin_sla_save(request: Request):
        u = require_admin(request)
        form = await request.form()
        csrf(request, form.get("csrf"))
        new, errors = {}, []
        for p in cfg.priorities:
            name = str(form.get(f"name_{p}", "")).strip()[:40] or cfg["sla"][p]["name"]
            name_en = str(form.get(f"name_en_{p}", "")).strip()[:40]
            try:
                resp = float(str(form.get(f"resp_{p}", "")).replace(",", "."))
                res = float(str(form.get(f"res_{p}", "")).replace(",", "."))
            except ValueError:
                errors.append(p)
                continue
            if not (0 < resp <= res <= 24 * 365):
                errors.append(p)
                continue
            new[p] = {"name": name, "name_en": name_en, "response_hours": resp, "resolve_hours": res}
        if errors:
            flash_t(request, "Невалидни срокове за {list}: реакцията трябва да е по-голяма от 0 и не повече от решаването.",
                    "error", list=", ".join(errors))
            return RedirectResponse("/admin/sla", 303)
        old = {p: (cfg["sla"][p]["response_hours"], cfg["sla"][p]["resolve_hours"]) for p in cfg.priorities}
        s.settings.save("sla", new)
        changed = "; ".join(f"{p}: {old[p][0]}/{old[p][1]} → {new[p]['response_hours']}/{new[p]['resolve_hours']} h"
                            for p in new if old[p] != (new[p]["response_hours"], new[p]["resolve_hours"]))
        n = s.tickets.recompute_due() if form.get("recompute") else 0
        audit(request, u, "settings", target="SLA", details=(changed or "names") + (f"; recalculated {n}" if n else ""))
        if n:
            flash_t(request, "Записано. Сроковете на {n} активни заявки са преизчислени.", n=n)
        else:
            flash(request, "Записано.")
        return RedirectResponse("/admin/sla", 303)

    # ---- audit log (task 25) ---------------------------------------------------------------

    @app.get("/admin/audit", response_class=HTMLResponse)
    def admin_audit(request: Request, actor: str = "", action: str = "", q: str = "", date_from: str = "",
                    date_to: str = ""):
        u = require_admin(request)
        df, dt = parse_date(date_from), parse_date(date_to)
        rows = s.audit.search(actor_id=int(actor) if actor.isdigit() else None, action=action, q=q.strip(),
                              date_from=df, date_to=dt)
        return render(request, "admin_audit.html", u, rows=rows, actors=s.audit.actors(), ACTIONS=AUDIT_ACTIONS,
                      f={"actor": actor, "action": action, "q": q, "date_from": date_from, "date_to": date_to})

    # ---- backup (task 37) ------------------------------------------------------------------

    @app.get("/admin/backup", response_class=HTMLResponse)
    def admin_backup(request: Request):
        u = require_admin(request)
        try:
            backups, folder, folder_error = s.backup.list(), s.backup.folder(), ""
        except OSError as e:
            backups, folder, folder_error = [], cfg["backup"].get("folder", ""), str(e)
        return render(request, "admin_backup.html", u, b=cfg["backup"], backups=backups, folder=folder,
                      folder_error=folder_error, last_auto=s.settings.get_value("backup:last_auto"),
                      last_error=s.settings.get_value("backup:last_error"))

    @app.post("/admin/backup/settings")
    def admin_backup_settings(request: Request, enabled: str = Form(""), folder: str = Form(""),
                              time_: str = Form("02:00", alias="time"), keep: str = Form("14"),
                              include_uploads: str = Form(""), csrf_t: str = Form(None, alias="csrf")):
        require_admin(request)
        csrf(request, csrf_t)
        import re as _re
        if not _re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", time_.strip()):
            flash(request, "Невалиден час - използвайте ЧЧ:ММ, напр. 02:00.", "error")
            return RedirectResponse("/admin/backup", 303)
        old = dict(cfg["backup"])
        s.settings.save("backup", {"enabled": bool(enabled), "folder": folder.strip(), "time": time_.strip(),
                                   "keep": int_in(keep, 1, 365, 14), "include_uploads": bool(include_uploads)})
        try:
            probe = s.backup.folder() / ".write-test"
            probe.write_text("ok")
            probe.unlink()
        except OSError as e:
            s.settings.save("backup", old)
            flash_t(request, "Папката не може да се използва: {err}", "error", err=str(e)[:300])
            return RedirectResponse("/admin/backup", 303)
        audit(request, require_admin(request), "backup_settings",
              details=f"enabled={bool(enabled)} time={time_.strip()} keep={keep} folder={folder.strip() or 'data/backups'}")
        flash(request, "Записано.")
        return RedirectResponse("/admin/backup", 303)

    @app.post("/admin/backup/run")
    def admin_backup_run(request: Request, csrf_t: str = Form(None, alias="csrf")):
        require_admin(request)
        csrf(request, csrf_t)
        try:
            name = s.backup.create("manual")
            s.backup.prune()
            audit(request, require_admin(request), "backup_run", target=name)
            flash_t(request, "Бекъпът е готов: {name}", name=name)
        except Exception as e:  # noqa: BLE001
            log.exception("manual backup failed")
            flash_t(request, "Бекъпът не успя: {err}", "error", err=str(e)[:300])
        return RedirectResponse("/admin/backup", 303)

    @app.get("/admin/backup/download/{name}")
    def admin_backup_download(request: Request, name: str):
        require_admin(request)
        try:
            return FileResponse(s.backup.path_of(name), media_type="application/zip", filename=name)
        except BackupError:
            raise HTTPException(404)

    @app.post("/admin/backup/delete/{name}")
    def admin_backup_delete(request: Request, name: str, csrf_t: str = Form(None, alias="csrf")):
        require_admin(request)
        csrf(request, csrf_t)
        try:
            s.backup.delete(name)
            audit(request, require_admin(request), "backup_delete", target=name)
            flash_t(request, "Изтрит: {name}", name=name)
        except BackupError:
            raise HTTPException(404)
        return RedirectResponse("/admin/backup", 303)

    @app.post("/admin/backup/restore/{name}")
    def admin_backup_restore(request: Request, name: str, confirm: str = Form(""),
                             csrf_t: str = Form(None, alias="csrf")):
        me = require_admin(request)
        csrf(request, csrf_t)
        if confirm != "yes":
            flash(request, "Потвърдете, че искате да възстановите базата.", "error")
            return RedirectResponse("/admin/backup", 303)
        try:
            safety = s.backup.restore(name)
        except BackupError as e:
            flash_t(request, "Възстановяването не успя: {err}", "error", err=T(request)(str(e)))
            return RedirectResponse("/admin/backup", 303)
        log.warning("restore of %s started by %s", name, me["email"] or me["id"])
        audit(request, me, "backup_restore", target=name, details=f"safety copy: {safety}")
        # the restored database may not know this admin (or this session) any more
        if not s.auth.get_user(me["id"]) or s.auth.get_user(me["id"])["role"] != "admin":
            request.session.clear()
            return RedirectResponse("/login", 303)
        flash_t(request, "Базата е възстановена от {name}. Предишното състояние е запазено като {safety}.",
                name=name, safety=safety)
        return RedirectResponse("/admin/backup", 303)

    @app.post("/admin/backup/upload")
    async def admin_backup_upload(request: Request, file: UploadFile = File(...),
                                  csrf_t: str = Form(None, alias="csrf")):
        require_admin(request)
        csrf(request, csrf_t)
        try:
            name = s.backup.add_uploaded(await file.read())
            audit(request, require_admin(request), "backup_upload", target=name, details=file.filename or "")
            flash_t(request, "Файлът е качен като {name}. Може да го възстановите от списъка.", name=name)
        except BackupError as e:
            flash_t(request, "Файлът не е валиден бекъп: {err}", "error", err=T(request)(str(e)))
        return RedirectResponse("/admin/backup", 303)

    # ---- knowledge base and ready replies (task 15) ----------------------------------------

    @app.get("/kb", response_class=HTMLResponse)
    def kb_list(request: Request, q: str = "", category: str = ""):
        u = require_user(request)
        arts = s.kb.search(q, category if category in cfg.categories else "", include_internal=is_staff(u))
        return render(request, "kb_list.html", u, articles=arts, q=q, category=category)

    @app.get("/kb/suggest")
    def kb_suggest(request: Request, q: str = ""):
        require_user(request)
        return JSONResponse([{"id": r["id"], "title": r["title"]} for r in s.kb.suggest(q)])

    @app.get("/kb/replies", response_class=HTMLResponse)
    def kb_replies(request: Request, edit: int = 0):
        u = require_staff(request)
        return render(request, "kb_replies.html", u, replies=s.kb.replies(), editing=s.kb.reply(edit) if edit else None)

    @app.post("/kb/replies/save")
    def kb_reply_save(request: Request, id: str = Form(""), title: str = Form(""), body: str = Form(""),
                      csrf_t: str = Form(None, alias="csrf")):
        u = require_staff(request)
        csrf(request, csrf_t)
        if not title.strip() or not body.strip():
            flash(request, "Въведете заглавие и текст.", "error")
        else:
            s.kb.save_reply(title.strip()[:120], body.strip()[:5000], u["id"],
                            int(id) if id.isdigit() and s.kb.reply(int(id)) else None)
            flash(request, "Записано.")
        return RedirectResponse("/kb/replies", 303)

    @app.post("/kb/replies/{rid}/delete")
    def kb_reply_delete(request: Request, rid: int, csrf_t: str = Form(None, alias="csrf")):
        require_staff(request)
        csrf(request, csrf_t)
        s.kb.delete_reply(rid)
        flash(request, "Изтрито.")
        return RedirectResponse("/kb/replies", 303)

    @app.get("/kb/new", response_class=HTMLResponse)
    def kb_new(request: Request):
        u = require_staff(request)
        return render(request, "kb_edit.html", u, a={"id": None, "title": "", "body": "", "category": "", "public": 1})

    @app.get("/kb/{aid}", response_class=HTMLResponse)
    def kb_view(request: Request, aid: int):
        u = require_user(request)
        a = s.kb.get(aid)
        if not a or (not a["public"] and not is_staff(u)):
            raise HTTPException(404)
        s.kb.viewed(aid)
        return render(request, "kb_view.html", u, a=a)

    @app.get("/kb/{aid}/edit", response_class=HTMLResponse)
    def kb_edit(request: Request, aid: int):
        u = require_staff(request)
        a = s.kb.get(aid)
        if not a:
            raise HTTPException(404)
        return render(request, "kb_edit.html", u, a=dict(a))

    @app.post("/kb/save")
    def kb_save(request: Request, id: str = Form(""), title: str = Form(""), body: str = Form(""),
                category: str = Form(""), public: str = Form(""), csrf_t: str = Form(None, alias="csrf")):
        u = require_staff(request)
        csrf(request, csrf_t)
        data = {"title": title.strip()[:200], "body": body.strip()[:50000],
                "category": category if category in cfg.categories else "", "public": 1 if public else 0}
        if not data["title"] or not data["body"]:
            flash(request, "Въведете заглавие и текст.", "error")
            return render(request, "kb_edit.html", u, a={**data, "id": int(id) if id.isdigit() else None},
                          status_code=400)
        aid = s.kb.save(data, u["id"], int(id) if id.isdigit() and s.kb.get(int(id)) else None)
        flash(request, "Записано.")
        return RedirectResponse(f"/kb/{aid}", 303)

    @app.post("/kb/{aid}/delete")
    def kb_delete(request: Request, aid: int, csrf_t: str = Form(None, alias="csrf")):
        u = require_staff(request)
        csrf(request, csrf_t)
        a = s.kb.get(aid)
        if a:
            s.kb.delete(aid)
            audit(request, u, "kb_delete", target=a["title"])
        flash(request, "Изтрито.")
        return RedirectResponse("/kb", 303)

    # ---- satisfaction survey (task 14) -----------------------------------------------------

    @app.get("/rate/{token}", response_class=HTMLResponse)
    def rate_page(request: Request, token: str, score: int = 0):
        tid = read_rate_token(cfg, token)
        t = s.tickets.get(tid) if tid else None
        if not t:
            raise HTTPException(404)
        saved = False
        if 1 <= score <= 5:
            saved = s.tickets.rate(t["id"], score)
            t = s.tickets.get(t["id"])
        return render(request, "rate.html", current_user(request), t=t, token=token, saved=saved,
                      can_rate=t["status"] in ("resolved", "closed"))

    @app.post("/rate/{token}")
    def rate_save(request: Request, token: str, score: int = Form(0), comment: str = Form(""),
                  csrf_t: str = Form(None, alias="csrf")):
        csrf(request, csrf_t)
        tid = read_rate_token(cfg, token)
        t = s.tickets.get(tid) if tid else None
        if not t:
            raise HTTPException(404)
        if s.tickets.rate(t["id"], score or t["rating"] or 0, comment):
            flash(request, "Благодарим за оценката!")
        else:
            flash(request, "Оценка може да се даде само на решена заявка.", "error")
        return RedirectResponse(f"/rate/{token}", 303)

    # ---- systems monitoring (task 41) ------------------------------------------------------

    def monitor_rows():
        rows = []
        for m in s.monitors.all():
            d = dict(m)
            d["up24"] = s.monitors.uptime(m["id"], 24)
            d["up7d"] = s.monitors.uptime(m["id"], 24 * 7)
            d["recent"] = s.monitors.recent(m["id"], 40)
            d["ticket"] = s.tickets.get(m["open_ticket_id"]) if m["open_ticket_id"] else None
            rows.append(d)
        return rows

    @app.get("/systems", response_class=HTMLResponse)
    def systems(request: Request):
        u = require_staff(request)
        rows = monitor_rows()
        counts = {k: sum(1 for r in rows if r["enabled"] and r["status"] == k) for k in ("up", "down", "unknown")}
        return render(request, "systems.html", u, monitors=rows, counts=counts)

    def monitor_form_data(name, kind, target, interval_s, retries, timeout_s, verify_tls, enabled, priority,
                          category, assignee_id) -> dict:
        kind = kind if kind in MONITOR_KINDS else "ping"
        target = target.strip()
        if kind == "http" and target and "://" not in target:
            target = "http://" + target
        return {"name": name.strip()[:100], "kind": kind, "target": target[:500],
                "interval_s": int_in(interval_s, 10, 86400, 60), "retries": int_in(retries, 1, 10, 3),
                "timeout_s": int_in(timeout_s, 1, 60, 5), "verify_tls": 1 if verify_tls else 0,
                "enabled": 1 if enabled else 0, "priority": priority if priority in cfg["sla"] else "P1",
                "category": category if category in cfg.categories else "",
                "assignee_id": int(assignee_id) if assignee_id.isdigit() else None}

    @app.get("/systems/new", response_class=HTMLResponse)
    def system_new(request: Request):
        u = require_admin(request)
        default_cat = "Мрежа / интернет" if "Мрежа / интернет" in cfg.categories else ""
        m = {"id": None, "name": "", "kind": "ping", "target": "", "interval_s": 60, "retries": 3, "timeout_s": 5,
             "verify_tls": 1, "enabled": 1, "priority": "P1", "category": default_cat, "assignee_id": None}
        return render(request, "system_edit.html", u, m=m, staff=s.tickets.staff(), events=[], recent=[])

    @app.get("/systems/{mid}", response_class=HTMLResponse)
    def system_view(request: Request, mid: int):
        u = require_staff(request)
        m = s.monitors.get(mid)
        if not m:
            raise HTTPException(404)
        return render(request, "system_edit.html", u, m=dict(m), staff=s.tickets.staff(),
                      events=s.monitors.events(mid), recent=s.monitors.recent(mid, 60),
                      up24=s.monitors.uptime(mid, 24), up7d=s.monitors.uptime(mid, 24 * 7))

    @app.post("/systems/save")
    def system_save(request: Request, id: str = Form(""), name: str = Form(""), kind: str = Form("ping"),
                    target: str = Form(""), interval_s: str = Form("60"), retries: str = Form("3"),
                    timeout_s: str = Form("5"), verify_tls: str = Form(""), enabled: str = Form(""),
                    priority: str = Form("P1"), category: str = Form(""), assignee_id: str = Form(""),
                    csrf_t: str = Form(None, alias="csrf")):
        u = require_admin(request)
        csrf(request, csrf_t)
        data = monitor_form_data(name, kind, target, interval_s, retries, timeout_s, verify_tls, enabled, priority,
                                 category, assignee_id)
        mid = int(id) if id.isdigit() and s.monitors.get(int(id)) else None
        errors = s.monitors.validate(data)
        if errors:
            request.session["flash"] = {"msg": " ".join(T(request)(e) for e in errors), "kind": "error"}
            m = {**data, "id": mid}
            return render(request, "system_edit.html", u, m=m, staff=s.tickets.staff(), status_code=400,
                          events=s.monitors.events(mid) if mid else [], recent=[])
        mid = s.monitors.save(data, mid)
        audit(request, u, "system_save", target=data["name"], details=f"{data['kind']} {data['target']}")
        flash(request, "Записано.")
        return RedirectResponse(f"/systems/{mid}", 303)

    @app.post("/systems/{mid}/check")
    def system_check(request: Request, mid: int, csrf_t: str = Form(None, alias="csrf"), back: str = Form("")):
        require_staff(request)
        csrf(request, csrf_t)
        res = s.monitors.check_now(mid)
        if res is None:
            raise HTTPException(404)
        if res.ok:
            flash_t(request, "Проверката е успешна ({ms} ms).", ms=res.ms if res.ms is not None else "-")
        else:
            flash_t(request, "Проверката не успя: {err}", "error", err=res.error or "-")
        return RedirectResponse("/systems" if back == "list" else f"/systems/{mid}", 303)

    @app.post("/systems/{mid}/delete")
    def system_delete(request: Request, mid: int, csrf_t: str = Form(None, alias="csrf")):
        require_admin(request)
        csrf(request, csrf_t)
        m = s.monitors.get(mid)
        if not m:
            raise HTTPException(404)
        s.monitors.delete(mid)
        audit(request, require_admin(request), "system_delete", target=m["name"], details=m["target"])
        flash_t(request, "Изтрита: {name}", name=m["name"])
        return RedirectResponse("/systems", 303)

    # ---- employee dossier (task 47) - pages in dossier_web.py --------------------------------

    helpers = SimpleNamespace(render=render, require_user=require_user, csrf=csrf, flash=flash, flash_t=flash_t,
                              audit=audit, T=T, lang_of=lang_of, xlsx_response=xlsx_response)
    processes_web.register(app, s, helpers)  # task 49 - first: /dossiers/catalog before /dossiers/{id}
    records_web.register(app, s, helpers)  # task 50 - /dossiers/registers, /dossiers/expiring
    reviews_web.register(app, s, helpers)  # task 51 - /reviews, /review/{token}
    dossier_web.register(app, s, helpers)

    # ---- desktop agent API -----------------------------------------------------------------

    def device_from(request: Request):
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            raise HTTPException(401, "missing token")
        d = s.db.one("SELECT * FROM devices WHERE token_hash=?", (token_hash(auth[7:].strip()),))
        if not d:
            raise HTTPException(401, "unknown device")
        return d

    def update_device(d_id: int, info: dict, ip: str):
        s.db.run("UPDATE devices SET last_seen_at=?, ip=?, os=?, last_user=?, info_json=? WHERE id=?",
                 (iso(now()), info.get("ip") or ip, info.get("os", "")[:200], info.get("user", "")[:200],
                  json.dumps(info, ensure_ascii=False)[:20000], d_id))

    def agent_user(username: str, display: str, email: str):
        sam = username.split("\\")[-1].strip()
        if not sam:
            raise HTTPException(400, "username required")
        # Everything here is what the PC says - anyone with the enrolment key (it is on every PC) can send
        # any name. So the agent never changes an existing account: no linking by e-mail, no new username,
        # no e-mail that already belongs to someone. It only finds a user by Windows name or makes a new one.
        u = s.auth.find_by_username(sam)
        if not u:
            if email and ("@" not in email or s.auth.find_by_email(email)):
                email = ""
            uid = s.auth.create_user(name=display.strip()[:100] or sam, username=sam[:100], email=email or None,
                                     source="agent")
            u = s.auth.get_user(uid)
        if not u:
            raise HTTPException(403, "account disabled")
        return u

    @app.post("/api/agent/enroll")
    async def agent_enroll(request: Request):
        body = await request.json()
        if not hmac.compare_digest(str(body.get("enrollment_key", "")).encode(), s.cfg.enrollment_key.encode()):
            raise HTTPException(403, "bad enrollment key")
        hostname = str(body.get("hostname", "")).strip()[:100] or "unknown"
        token = new_token()
        did = s.db.run("INSERT INTO devices (hostname, token_hash, enrolled_at) VALUES (?,?,?)",
                       (hostname, token_hash(token), iso(now())))
        update_device(did, body.get("info") or {}, request.client.host if request.client else "")
        return {"device_token": token, "device_id": did}

    @app.get("/api/agent/config")
    def agent_config(request: Request, lang: str = ""):
        device_from(request)
        lang = norm_lang(lang, norm_lang(cfg["server"].get("default_language")))
        return {"categories": s.cfg.categories,
                "category_labels": [category_label(cfg, c, lang) for c in s.cfg.categories],
                "priorities": [{"id": p, "name": sla_name(cfg, p, lang)} for p in s.cfg.priorities if p != "P1"],
                "base_url": s.cfg["server"]["base_url"], "lang": lang}

    @app.post("/api/agent/heartbeat")
    async def agent_heartbeat(request: Request):
        d = device_from(request)
        info = (await request.json()).get("info") or {}
        update_device(d["id"], info, request.client.host if request.client else "")
        return {"ok": True}

    @app.post("/api/agent/tickets")
    async def agent_ticket(request: Request, subject: str = Form(...), description: str = Form(""), lang: str = Form(""),
                           category: str = Form(""), priority: str = Form("P3"), username: str = Form(...),
                           display_name: str = Form(""), email: str = Form(""), phone: str = Form(""),
                           info: str = Form("{}"), screenshot: UploadFile | None = File(None),
                           user_token: str = Form("")):
        d = device_from(request)
        try:
            info_d = json.loads(info) if info else {}
        except ValueError:
            info_d = {}
        update_device(d["id"], info_d, request.client.host if request.client else "")
        u = agent_user(username, display_name, email.strip().lower())
        if u["source"] == "agent":  # only accounts the agent itself created take details from it
            if lang in LANGS and not u["lang"]:
                s.db.run("UPDATE users SET lang=? WHERE id=?", (lang, u["id"]))
            if phone.strip() and not u["phone"]:
                s.db.run("UPDATE users SET phone=? WHERE id=?", (phone.strip()[:50], u["id"]))
        if phone.strip():
            description = (description or "").rstrip() + f"\n\n{T(request)('Телефон за връзка')}: {phone.strip()[:50]}"
        t = s.tickets.create(requester_id=u["id"], subject=subject, description=description, category=category,
                             priority="P2" if priority == "P1" else priority, source="agent",
                             device_id=d["id"], device_snapshot=info_d)
        if len(user_token) >= 20:
            # The agent keeps this secret in the Windows profile (%LOCALAPPDATA%); only that profile can
            # list these tickets later. A device token alone is not enough (task 23).
            s.db.run("UPDATE tickets SET agent_token_hash=? WHERE id=?", (token_hash(user_token), t["id"]))
        if screenshot is not None and screenshot.filename:
            _aid, err = s.tickets.attach(t["id"], screenshot.filename, await screenshot.read(), screenshot.content_type)
            if err:
                log.warning("agent screenshot for %s refused: %s", t["number"], err)
        return {"id": t["id"], "number": t["number"], "url": f"{s.cfg['server']['base_url'].rstrip('/')}/tickets/{t['id']}"}

    @app.get("/api/agent/tickets")
    def agent_my_tickets(request: Request, username: str, lang: str = ""):
        device_from(request)
        # Only tickets submitted from this Windows profile: the agent proves it with its per-profile secret.
        # Knowing a username is not enough to read someone else's tickets.
        user_token = request.headers.get("x-user-token", "")
        u = s.auth.find_by_username(username.split("\\")[-1].strip())
        if not u or len(user_token) < 20:
            return {"tickets": []}
        rows = s.db.all("SELECT id, subject, status, created_at, updated_at FROM tickets"
                        " WHERE requester_id=? AND agent_token_hash=? ORDER BY id DESC LIMIT 20",
                        (u["id"], token_hash(user_token)))
        return {"tickets": [{"id": r["id"], "number": s.tickets.number(r["id"]), "subject": r["subject"],
                             "status": r["status"],
                             "status_label": gettext(norm_lang(lang, norm_lang(cfg["server"].get("default_language"))))(
                                 STATUS_LABELS[r["status"]]),
                             "created": fmt_dt(r["created_at"]), "updated": fmt_dt(r["updated_at"])}
                            for r in rows]}

    @app.get("/healthz")
    def healthz():
        return JSONResponse({"ok": True, "time": datetime.now(TZ).isoformat()})

    return app
