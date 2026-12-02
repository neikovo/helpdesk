"""Incoming mail (IMAP): new mails become tickets, replies with [HD-000123] become comments."""
from __future__ import annotations

import email
import email.policy
import imaplib
import logging
import re
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parseaddr

from .auth import AuthService
from .config import Config
from .db import Database, iso, now
from .i18n import gettext, norm_lang
from .tickets import TicketService

log = logging.getLogger("helpdesk.imap")

# Lines that start the quoted original in common mail clients.
_QUOTE_MARKERS = [
    re.compile(r"^-{2,}\s*Original Message\s*-{2,}", re.I),
    re.compile(r"^-{2,}\s*Оригинално съобщение", re.I),
    re.compile(r"^From:\s", re.I),
    re.compile(r"^От:\s", re.I),
    re.compile(r"^On .+ wrote:$", re.I),
    re.compile(r"^На .+ написа:$", re.I),
    re.compile(r"^_{10,}"),
]


def _decode(value: str | None) -> str:
    if not value:
        return ""
    value = str(value)
    if any("\udc80" <= ch <= "\udcff" for ch in value):
        # Raw 8-bit (usually UTF-8) header bytes that the parser kept as surrogate escapes.
        raw = value.encode("ascii", "surrogateescape")
        for enc in ("utf-8", "cp1251"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
    try:
        return str(make_header(decode_header(value)))
    except Exception:  # noqa: BLE001
        return value


def _html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style).*?</\1>", "", html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", html)
    text = re.sub(r"<[^>]+>", "", html)
    import html as h
    return re.sub(r"\n{3,}", "\n\n", h.unescape(text)).strip()


def extract_body(msg: Message) -> tuple[str, list[tuple[str, bytes, str]]]:
    """Return (plain text body, attachments[(filename, data, content_type)])."""
    text, html, files = None, None, []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.is_multipart():
            continue
        disp = (part.get("Content-Disposition") or "").lower()
        fname = _decode(part.get_filename())
        payload = part.get_payload(decode=True) or b""
        ctype = part.get_content_type()
        if fname or "attachment" in disp:
            files.append((fname or "attachment", payload, ctype))
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            decoded = payload.decode(charset, errors="replace")
        except LookupError:
            decoded = payload.decode("utf-8", errors="replace")
        if ctype == "text/plain" and text is None:
            text = decoded
        elif ctype == "text/html" and html is None:
            html = decoded
    body = text if text is not None else (_html_to_text(html) if html else "")
    return body.strip(), files


def strip_quoted(body: str) -> str:
    out = []
    for line in body.splitlines():
        if any(p.match(line.strip()) for p in _QUOTE_MARKERS):
            break
        if line.startswith(">"):
            continue
        out.append(line)
    return "\n".join(out).strip() or body.strip()


def clean_subject(subject: str) -> str:
    return re.sub(r"^\s*((re|fw|fwd|отг|преп)\s*:\s*)+", "", subject, flags=re.I).strip()


class MailIntake:
    def __init__(self, cfg: Config, db: Database, auth: AuthService, tickets: TicketService):
        self.cfg = cfg
        self.db = db
        self.auth = auth
        self.tickets = tickets

    def _attach_all(self, ticket_id: int, files, comment_id: int | None = None) -> None:
        """Attach mail files; refused ones (task 24) are listed in an internal note so IT knows they existed."""
        refused = []
        for fname, data, ctype in files:
            _id, err = self.tickets.attach(ticket_id, fname, data, ctype, comment_id)
            if err:
                refused.append(f"{fname}: {err}")
        if refused:
            system = {"id": None, "role": "admin", "name": "", "email": None}
            lang_ = gettext(norm_lang(self.cfg["server"].get("default_language")))
            self.tickets.add_comment(ticket_id, system, lang_("Не са приети файлове от имейла: {list}").format(
                list="; ".join(f"{n.split(': ', 1)[0]}: {lang_(n.split(': ', 1)[1])}" for n in refused)),
                internal=True, source="email", notify=False)

    def handle_message(self, raw: bytes) -> str:
        """Process one RFC822 message. Returns what happened (for logs/tests)."""
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        msg_id = (msg.get("Message-ID") or "").strip()
        if msg_id and self.db.one("SELECT 1 FROM processed_mail WHERE message_id=?", (msg_id,)):
            return "duplicate"
        own = self.cfg["smtp"]["from_addr"].lower()
        name, addr = parseaddr(_decode(msg.get("From")))
        addr = addr.lower()
        auto = (msg.get("Auto-Submitted", "no").lower() != "no") or msg.get("X-Autoreply") or \
            (msg.get("Precedence", "").lower() in ("bulk", "junk", "auto_reply"))
        result = "ignored"
        if addr and addr != own and not auto:
            subject = _decode(msg.get("Subject"))
            body, files = extract_body(msg)
            user = self.auth.get_or_create_by_email(addr, name=name or None, source="email")
            tid = self.tickets.parse_number(subject)
            t = self.tickets.get(tid) if tid else None
            allowed_ids = {t["requester_id"]} if t else set()
            if t and t["merged_into"]:  # replies to a merged duplicate go to the ticket it was merged into
                t = self.tickets.get(t["merged_into"]) or t
                allowed_ids.add(t["requester_id"])
            staff_reply = t and user["id"] not in allowed_ids and user["role"] != "requester"
            if t and t["status"] != "closed" and staff_reply and not self.cfg["imap"].get("trust_staff_mail"):
                # The From: line can be forged from outside. A forged "IT" reply would go to the requester as an
                # official helpdesk mail (phishing), so by default it only becomes an internal note for IT.
                lang_ = gettext(norm_lang(self.cfg["server"].get("default_language")))
                note = lang_("Писмо от {addr} (подателят по имейл не е потвърден - не е изпратено на потребителя):"
                             ).format(addr=addr) + "\n\n" + strip_quoted(body)
                cid = self.tickets.add_comment(t["id"], user, note, internal=True, source="email", notify=False)
                self._attach_all(t["id"], files, cid)
                result = f"note:{t['id']}"
            elif t and t["status"] != "closed" and (user["id"] in allowed_ids or staff_reply):
                cid = self.tickets.add_comment(t["id"], user, strip_quoted(body), source="email")
                self._attach_all(t["id"], files, cid)
                result = f"comment:{t['id']}"
            else:
                desc = body
                if t:  # reply to a closed ticket -> new ticket that references it
                    desc = f"(Продължение на {t['number']})\n\n{body}"
                nt = self.tickets.create(requester_id=user["id"], subject=clean_subject(subject),
                                         description=desc, source="email")
                self._attach_all(nt["id"], files)
                result = f"ticket:{nt['id']}"
        if msg_id:
            self.db.run("INSERT OR IGNORE INTO processed_mail (message_id, created_at) VALUES (?,?)",
                        (msg_id, iso(now())))
        return result

    def _connect(self) -> imaplib.IMAP4:
        c = self.cfg["imap"]
        if c["ssl"]:
            imap = imaplib.IMAP4_SSL(c["host"], int(c["port"]), timeout=20)
        else:
            imap = imaplib.IMAP4(c["host"], int(c["port"]), timeout=20)
        imap.login(c["username"], c.get("password") or "")
        typ, _ = imap.select(c["folder"])
        if typ != "OK":
            imap.logout()
            raise RuntimeError(f"folder {c['folder']!r} not found")
        return imap

    def test_connection(self) -> int:
        """Log in and open the folder without touching any mail. Returns the number of unread mails."""
        with self._connect() as imap:
            typ, data = imap.search(None, "UNSEEN")
            return len(data[0].split()) if typ == "OK" and data and data[0] else 0

    def poll(self) -> int:
        c = self.cfg["imap"]
        if not c["enabled"]:
            return 0
        count = 0
        with self._connect() as imap:
            typ, data = imap.search(None, "UNSEEN")
            for num in (data[0].split() if typ == "OK" and data and data[0] else []):
                typ, msg_data = imap.fetch(num, "(RFC822)")
                if typ != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                    continue
                try:
                    res = self.handle_message(msg_data[0][1])
                    log.info("mail %s -> %s", num.decode(), res)
                    count += 1
                except Exception:  # noqa: BLE001
                    log.exception("failed to process mail %s", num)
                    continue
                imap.store(num, "+FLAGS", "\\Seen")
        return count
