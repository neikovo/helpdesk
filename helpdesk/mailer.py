"""Outgoing mail: everything goes through the outbox table; a worker delivers it via SMTP."""
from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from .config import Config
from .db import Database, iso, now

log = logging.getLogger("helpdesk.mail")

STATUS_BG = {
    "new": "Нова",
    "open": "Отворена",
    "in_progress": "В работа",
    "waiting": "Чака отговор от вас",
    "resolved": "Решена",
    "closed": "Затворена",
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
            smtp = smtplib.SMTP(s["host"], int(s["port"]), timeout=20)
            if s.get("starttls"):
                smtp.starttls()
            if s.get("username"):
                smtp.login(s["username"], s["password"])
        except Exception as e:  # noqa: BLE001
            log.warning("SMTP connect failed: %s", e)
            for r in rows:
                self.db.run("UPDATE outbox SET tries=tries+1, error=? WHERE id=?", (str(e)[:500], r["id"]))
            return 0
        try:
            for r in rows:
                msg = EmailMessage()
                msg["From"] = formataddr((s["from_name"], s["from_addr"]))
                msg["To"] = r["to_addr"]
                msg["Subject"] = r["subject"]
                msg["Message-ID"] = make_msgid(domain=s["from_addr"].split("@")[-1])
                msg["Auto-Submitted"] = "auto-generated"
                msg.set_content(r["body"])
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

    # ---- templates -------------------------------------------------------------------------

    def _link(self, ticket_id: int) -> str:
        return f"{self.cfg['server']['base_url'].rstrip('/')}/tickets/{ticket_id}"

    def _footer(self) -> str:
        return ("\n\n--\nМоже да отговорите директно на това писмо - отговорът ще бъде добавен към заявката.\n"
                "Моля, запазете номера в квадратни скоби в темата.")

    def ticket_created(self, t, requester) -> None:
        body = (f"Здравейте, {requester['name']},\n\n"
                f"Регистрирахме вашата заявка {t['number']}: {t['subject']}\n"
                f"Приоритет: {t['priority']}  Категория: {t['category']}\n\n"
                f"Проследяване: {self._link(t['id'])}" + self._footer())
        self.queue(requester["email"], f"[{t['number']}] Заявката е приета: {t['subject']}", body, t["id"])

    def ticket_assigned(self, t, agent) -> None:
        body = (f"Възложена ви е заявка {t['number']}: {t['subject']}\n"
                f"Приоритет: {t['priority']}\nСрок за реакция: {t['response_due'] or '-'}\n"
                f"Срок за решаване: {t['resolve_due'] or '-'}\n\n{self._link(t['id'])}")
        self.queue(agent["email"], f"[{t['number']}] Възложена ви е: {t['subject']}", body, t["id"])

    def new_ticket_for_it(self, t, to_addr: str) -> None:
        body = (f"Нова заявка {t['number']} ({t['priority']}, {t['category']}): {t['subject']}\n\n"
                f"{t['description'][:1500]}\n\n{self._link(t['id'])}")
        self.queue(to_addr, f"[{t['number']}] Нова заявка: {t['subject']}", body, t["id"])

    def status_changed(self, t, requester, new_status: str) -> None:
        label = STATUS_BG.get(new_status, new_status)
        extra = ""
        if new_status == "resolved":
            extra = "\nАко проблемът не е решен, отговорете на това писмо и заявката ще бъде отворена отново."
        body = (f"Здравейте, {requester['name']},\n\nСтатусът на заявка {t['number']} ({t['subject']}) "
                f"е променен на: {label}.{extra}\n\n{self._link(t['id'])}" + self._footer())
        self.queue(requester["email"], f"[{t['number']}] {label}: {t['subject']}", body, t["id"])

    def comment_added(self, t, to_addr: str, author_name: str, text: str) -> None:
        body = (f"{author_name} написа по заявка {t['number']} ({t['subject']}):\n\n{text}\n\n"
                f"{self._link(t['id'])}" + self._footer())
        self.queue(to_addr, f"[{t['number']}] Нов отговор: {t['subject']}", body, t["id"])

    def sla_breach(self, t, to_addr: str, which: str) -> None:
        what = "реакция" if which == "response" else "решаване"
        body = (f"ПРОСРОЧЕН срок за {what} по заявка {t['number']} ({t['priority']}): {t['subject']}\n\n"
                f"{self._link(t['id'])}")
        self.queue(to_addr, f"[{t['number']}] SLA просрочие ({what})", body, t["id"])

    def login_code(self, to_addr: str, code: str) -> None:
        body = (f"Вашият код за вход в ИТ Helpdesk: {code}\n\nКодът е валиден 10 минути. "
                "Ако не сте поискали код, игнорирайте това писмо.")
        self.queue(to_addr, "Код за вход в ИТ Helpdesk", body)
