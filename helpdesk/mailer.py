"""Outgoing mail: everything goes through the outbox table; a worker delivers it via SMTP."""
from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from .config import Config
from .db import Database, iso, now, parse
from .i18n import N_, category_label, gettext, norm_lang, sla_name

log = logging.getLogger("helpdesk.mail")
NL = "\n"

# Requester-facing status names in mails ("waiting" is phrased for the reader).
MAIL_STATUS = {
    "new": N_("Нова"),
    "open": N_("Отворена"),
    "in_progress": N_("В работа"),
    "waiting": N_("Чака отговор от вас"),
    "resolved": N_("Решена"),
    "closed": N_("Затворена"),
}


class Mailer:
    def __init__(self, cfg: Config, db: Database):
        self.cfg = cfg
        self.db = db

    @property
    def enabled(self) -> bool:
        return bool(self.cfg["smtp"]["enabled"])

    def queue(self, to_addr: str | None, subject: str, body: str, ticket_id: int | None = None) -> None:
        if not to_addr:
            return
        status = "pending" if self.enabled else "stored"
        self.db.run(
            "INSERT INTO outbox (to_addr, subject, body, ticket_id, status, created_at) VALUES (?,?,?,?,?,?)",
            (to_addr, subject, body, ticket_id, status, iso(now())),
        )

    def flush(self, limit: int = 20) -> int:
        """Send pending mails. Returns the number sent."""
        if not self.enabled:
            return 0
        rows = self.db.all(
            "SELECT * FROM outbox WHERE status='pending' AND tries < 5 ORDER BY id LIMIT ?", (limit,)
        )
        if not rows:
            return 0
        s = self.cfg["smtp"]
        sent = 0
        try:
            smtp = self._connect()
        except Exception as e:  # noqa: BLE001
            log.warning("SMTP connect failed: %s", e)
            for r in rows:
                self.db.run("UPDATE outbox SET tries=tries+1, error=? WHERE id=?", (str(e)[:500], r["id"]))
            return 0
        try:
            for r in rows:
                msg = self._message(r["to_addr"], r["subject"], r["body"])
                try:
                    smtp.send_message(msg)
                    self.db.run("UPDATE outbox SET status='sent', sent_at=?, tries=tries+1 WHERE id=?",
                                (iso(now()), r["id"]))
                    sent += 1
                except Exception as e:  # noqa: BLE001
                    st = "failed" if r["tries"] >= 4 else "pending"
                    self.db.run("UPDATE outbox SET status=?, tries=tries+1, error=? WHERE id=?",
                                (st, str(e)[:500], r["id"]))
        finally:
            try:
                smtp.quit()
            except Exception:  # noqa: BLE001
                pass
        return sent

    def prune(self) -> int:
        """Task 38: drop old outbox entries. Sent/stored after keep_sent_days, failed after keep_failed_days;
        pending ones are never touched. Tickets and their comments are not affected."""
        from datetime import timedelta
        o = self.cfg["outbox"]
        sent_days = max(1, int(o.get("keep_sent_days", 90)))
        failed_days = max(sent_days, int(o.get("keep_failed_days", 365)))
        with self.db.tx() as c:
            n = c.execute("DELETE FROM outbox WHERE status IN ('sent','stored') AND created_at < ?",
                          (iso(now() - timedelta(days=sent_days)),)).rowcount
            n += c.execute("DELETE FROM outbox WHERE status='failed' AND created_at < ?",
                           (iso(now() - timedelta(days=failed_days)),)).rowcount
        if n:
            log.info("outbox: %s old mails removed", n)
        return n

    # ---- SMTP connection -------------------------------------------------------------------

    def security(self) -> str:
        """'ssl' (implicit TLS, port 465) | 'starttls' (port 587) | 'none'."""
        s = self.cfg["smtp"]
        sec = (s.get("security") or "").lower()
        if sec in ("ssl", "starttls", "none"):
            return sec
        return "starttls" if s.get("starttls") else "none"

    def _connect(self) -> smtplib.SMTP:
        s = self.cfg["smtp"]
        ctx = ssl.create_default_context()
        if self.security() == "ssl":
            smtp = smtplib.SMTP_SSL(s["host"], int(s["port"]), timeout=20, context=ctx)
        else:
            smtp = smtplib.SMTP(s["host"], int(s["port"]), timeout=20)
            if self.security() == "starttls":
                smtp.starttls(context=ctx)
        if s.get("username"):
            smtp.login(s["username"], s.get("password") or "")
        return smtp

    def _message(self, to_addr: str, subject: str, body: str) -> EmailMessage:
        s = self.cfg["smtp"]
        msg = EmailMessage()
        msg["From"] = formataddr((s["from_name"], s["from_addr"]))
        msg["To"] = to_addr
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain=s["from_addr"].split("@")[-1])
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content(body)
        return msg

    def send_test(self, to_addr: str) -> None:
        """Send one mail right now (not through the outbox). Raises on any error."""
        _ = gettext(self.lang_for(to_addr))
        smtp = self._connect()
        try:
            smtp.send_message(self._message(
                to_addr, _("Тестово писмо от ИТ Helpdesk"),
                _("Ако четете това писмо, настройките за изходяща поща работят.")))
        finally:
            try:
                smtp.quit()
            except Exception:  # noqa: BLE001
                pass

    # ---- templates -------------------------------------------------------------------------
    # Each mail is written in the recipient's language (users.lang, else the system default).

    def lang_for(self, to_addr: str | None) -> str:
        default = norm_lang(self.cfg["server"].get("default_language"))
        if not to_addr:
            return default
        row = self.db.one("SELECT lang FROM users WHERE email=?", (to_addr.strip(),))
        return norm_lang(row["lang"], default) if row and row["lang"] else default

    def _link(self, ticket_id: int) -> str:
        return f"{self.cfg['server']['base_url'].rstrip('/')}/tickets/{ticket_id}"

    @staticmethod
    def _dt(value: str | None) -> str:
        if not value:
            return "-"
        from zoneinfo import ZoneInfo
        return parse(value).astimezone(ZoneInfo("Europe/Sofia")).strftime("%d.%m.%Y %H:%M")

    def _footer(self, _) -> str:
        return "\n\n--\n" + _("Може да отговорите директно на това писмо - отговорът ще бъде добавен към заявката.") + \
            "\n" + _("Моля, запазете номера в квадратни скоби в темата.")

    def ticket_created(self, t, requester) -> None:
        lang = self.lang_for(requester["email"])
        _ = gettext(lang)
        body = (_("Здравейте, {name},").format(name=requester["name"]) + "\n\n"
                + _("Регистрирахме вашата заявка {n}: {s}").format(n=t["number"], s=t["subject"]) + "\n"
                + _("Приоритет: {p}  Категория: {c}").format(
                    p=t["priority"], c=category_label(self.cfg, t["category"], lang)) + "\n\n"
                + _("Проследяване: {url}").format(url=self._link(t["id"])) + self._footer(_))
        self.queue(requester["email"], f"[{t['number']}] " + _("Заявката е приета: {s}").format(s=t["subject"]),
                   body, t["id"])

    def ticket_assigned(self, t, agent, reason: str = "", by: str | None = None) -> None:
        _ = gettext(self.lang_for(agent["email"]))
        lines = [_("Възложена ви е заявка {n}: {s}").format(n=t["number"], s=t["subject"])]
        if by:
            lines.append(_("Възложи: {name}").format(name=by))
        if reason:
            lines.append(_("Причина: {r}").format(r=reason))
        lines += [_("Приоритет: {p}").format(p=t["priority"]),
                  _("Срок за реакция: {d}").format(d=self._dt(t["response_due"])),
                  _("Срок за решаване: {d}").format(d=self._dt(t["resolve_due"])), "", self._link(t["id"])]
        self.queue(agent["email"], f"[{t['number']}] " + _("Възложена ви е: {s}").format(s=t["subject"]),
                   NL.join(lines), t["id"])

    def new_ticket_for_it(self, t, to_addr: str) -> None:
        lang = self.lang_for(to_addr)
        _ = gettext(lang)
        body = (_("Нова заявка {n} ({p}, {c}): {s}").format(
                    n=t["number"], p=t["priority"], c=category_label(self.cfg, t["category"], lang), s=t["subject"])
                + f"\n\n{t['description'][:1500]}\n\n{self._link(t['id'])}")
        self.queue(to_addr, f"[{t['number']}] " + _("Нова заявка: {s}").format(s=t["subject"]), body, t["id"])

    def ticket_changed(self, t, requester, changes: list) -> None:
        """Task 40: one mail with everything that changed, e.g. taken by + status + priority."""
        lang = self.lang_for(requester["email"])
        _ = gettext(lang)
        lines, resolved = [], False
        for kind, value in changes:
            if kind == "status":
                lines.append(_("Статус: {st}").format(st=_(MAIL_STATUS.get(value, value))))
                resolved = resolved or value == "resolved"
            elif kind == "taken":
                lines.append(_("Заявката е поета от {name}.").format(name=value))
            elif kind == "assigned":
                lines.append(_("Заявката е възложена на {name}.").format(name=value))
            elif kind == "transferred":
                lines.append(_("Заявката е прехвърлена на {name}.").format(name=value))
            elif kind == "priority":
                lines.append(_("Приоритет: {p} ({name})").format(p=value, name=sla_name(self.cfg, value, lang)))
        if not lines:
            return
        if len(changes) == 1 and changes[0][0] == "status":
            subject = f"[{t['number']}] {_(MAIL_STATUS.get(changes[0][1], changes[0][1]))}: {t['subject']}"
        else:
            subject = f"[{t['number']}] " + _("Промяна по заявката: {s}").format(s=t["subject"])
        body = (_("Здравейте, {name},").format(name=requester["name"]) + NL + NL
                + _("Има промяна по вашата заявка {n} ({s}):").format(n=t["number"], s=t["subject"]) + NL
                + NL.join("  - " + ln for ln in lines))
        if resolved:
            body += NL + NL + _("Ако проблемът не е решен, отговорете на това писмо и заявката ще бъде отворена отново.")
            if not t.get("rating"):  # task 14: one-click rating links, no sign-in needed
                from .rating import rate_url
                body += NL + NL + _("Как оценявате обслужването? Изберете оценка (5 = отлично):") + NL + NL.join(
                    f"  {'★' * n}{'☆' * (5 - n)}  {rate_url(self.cfg, t['id'], n)}" for n in range(5, 0, -1))
        body += NL + NL + self._link(t["id"]) + self._footer(_)
        self.queue(requester["email"], subject, body, t["id"])

    def low_rating(self, t, to_addr: str, score: int, comment: str) -> None:
        _ = gettext(self.lang_for(to_addr))
        body = (_("Потребителят даде ниска оценка ({score} от 5) на заявка {n}: {s}").format(
            score=score, n=t["number"], s=t["subject"]) + (NL + NL + comment if comment else "") + NL + NL
            + self._link(t["id"]))
        self.queue(to_addr, f"[{t['number']}] " + _("Ниска оценка: {score}/5").format(score=score), body, t["id"])

    def status_changed(self, t, requester, new_status: str) -> None:
        _ = gettext(self.lang_for(requester["email"]))
        label = _(MAIL_STATUS.get(new_status, new_status))
        extra = ""
        if new_status == "resolved":
            extra = "\n" + _("Ако проблемът не е решен, отговорете на това писмо и заявката ще бъде отворена отново.")
        body = (_("Здравейте, {name},").format(name=requester["name"]) + "\n\n"
                + _("Статусът на заявка {n} ({s}) е променен на: {st}.").format(
                    n=t["number"], s=t["subject"], st=label)
                + extra + "\n\n" + self._link(t["id"]) + self._footer(_))
        self.queue(requester["email"], f"[{t['number']}] {label}: {t['subject']}", body, t["id"])

    def comment_added(self, t, to_addr: str, author_name: str | None, text: str) -> None:
        _ = gettext(self.lang_for(to_addr))
        body = (_("{who} написа по заявка {n} ({s}):").format(who=author_name or _("ИТ"), n=t["number"],
                                                             s=t["subject"])
                + f"\n\n{text}\n\n{self._link(t['id'])}" + self._footer(_))
        self.queue(to_addr, f"[{t['number']}] " + _("Нов отговор: {s}").format(s=t["subject"]), body, t["id"])

    def sla_breach(self, t, to_addr: str, which: str) -> None:
        _ = gettext(self.lang_for(to_addr))
        what = _("реакция") if which == "response" else _("решаване")
        body = (_("ПРОСРОЧЕН срок за {what} по заявка {n} ({p}): {s}").format(
                    what=what, n=t["number"], p=t["priority"], s=t["subject"]) + f"\n\n{self._link(t['id'])}")
        self.queue(to_addr, f"[{t['number']}] " + _("SLA просрочие ({what})").format(what=what), body, t["id"])

    def login_code(self, to_addr: str, code: str) -> None:
        _ = gettext(self.lang_for(to_addr))
        body = (_("Вашият код за вход в ИТ Helpdesk: {code}").format(code=code) + "\n\n"
                + _("Кодът е валиден 10 минути. Ако не сте поискали код, игнорирайте това писмо."))
        self.queue(to_addr, _("Код за вход в ИТ Helpdesk"), body)
