"""System monitoring (task 41): ping / HTTP checks, retries, automatic tickets on outage, recovery notes."""
from __future__ import annotations

import logging
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta

from .config import Config
from .db import Database, iso, now, parse
from .i18n import N_, gettext, human_span, norm_lang
from .tickets import ACTIVE_STATUSES, TicketService

log = logging.getLogger("helpdesk.monitor")

KINDS = ("ping", "http")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-:]{0,252}$")  # hostnames, IPv4, IPv6 - no spaces/options
URL_RE = re.compile(r"^https?://[^\s]+$", re.I)
SYSTEM_USERNAME = "helpdesk-monitor"
KEEP_CHECKS = timedelta(days=8)
FAST_RETRY_S = 20  # while failing (not yet "down"), re-check sooner than the normal interval


@dataclass
class CheckResult:
    ok: bool
    ms: int | None
    error: str = ""


# ---- checks ----------------------------------------------------------------------------------

def check_ping(host: str, timeout_s: int) -> CheckResult:
    if not HOST_RE.match(host or ""):
        return CheckResult(False, None, "invalid host")
    if sys.platform == "win32":
        cmd = ["ping", "-n", "1", "-w", str(int(timeout_s * 1000)), host]
        flags = 0x08000000  # CREATE_NO_WINDOW
    else:
        cmd = ["ping", "-c", "1", "-W", str(int(timeout_s)), host]
        flags = 0
    t = time.perf_counter()
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout_s + 5, creationflags=flags)
    except subprocess.TimeoutExpired:
        return CheckResult(False, None, "timeout")
    except OSError as e:
        return CheckResult(False, None, f"ping: {e}")
    ms = int((time.perf_counter() - t) * 1000)
    out = r.stdout.decode("utf-8", errors="replace") + r.stderr.decode("utf-8", errors="replace")
    return parse_ping(r.returncode, out, ms)


def parse_ping(returncode: int, output: str, elapsed_ms: int) -> CheckResult:
    """Windows ping returns 0 even for 'Destination host unreachable' - a real reply contains TTL=."""
    got_reply = returncode == 0 and ("ttl=" in output.lower() or sys.platform != "win32")
    if got_reply:
        m = re.search(r"(?:time|време)[=<]\s*([\d.,]+)\s*ms", output, re.I)
        ms = int(float(m.group(1).replace(",", "."))) if m else elapsed_ms
        return CheckResult(True, ms)
    line = next((ln.strip() for ln in output.splitlines()
                 if ln.strip() and not ln.lower().startswith(("pinging", "ping ", "packets", "ping statistics"))), "")
    return CheckResult(False, None, line[:200] or "no reply")


def check_http(url: str, timeout_s: int, verify_tls: bool = True) -> CheckResult:
    if not URL_RE.match(url or ""):
        return CheckResult(False, None, "invalid URL")
    ctx = ssl.create_default_context()
    if not verify_tls:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(url, headers={"User-Agent": "ITHelpdesk-Monitor/1.0"})
    t = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout_s, context=ctx) as r:
            r.read(1024)
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception as e:  # noqa: BLE001  (DNS, refused, TLS, timeout...)
        reason = getattr(e, "reason", e)
        return CheckResult(False, None, f"{type(reason).__name__}: {reason}"[:200])
    ms = int((time.perf_counter() - t) * 1000)
    if code >= 400:
        return CheckResult(False, ms, f"HTTP {code}")
    return CheckResult(True, ms)


def run_check(m) -> CheckResult:
    if m["kind"] == "ping":
        return check_ping(m["target"], m["timeout_s"])
    return check_http(m["target"], m["timeout_s"], bool(m["verify_tls"]))


# ---- service ---------------------------------------------------------------------------------

class MonitorService:
    def __init__(self, cfg: Config, db: Database, tickets: TicketService, checker=run_check):
        self.cfg = cfg
        self.db = db
        self.tickets = tickets
        self.checker = checker  # replaceable in tests

    def _lang(self) -> str:
        return norm_lang(self.cfg["server"].get("default_language"))

    def all(self):
        return self.db.all("SELECT m.*, u.name AS assignee_name FROM monitors m"
                           " LEFT JOIN users u ON u.id=m.assignee_id"
                           " ORDER BY CASE m.status WHEN 'down' THEN 0 WHEN 'unknown' THEN 1 ELSE 2 END, m.name")

    def get(self, mid: int):
        return self.db.one("SELECT * FROM monitors WHERE id=?", (mid,))

    def system_user_id(self) -> int:
        """Requester of automatic tickets: a built-in account that cannot sign in (no password, no e-mail)."""
        row = self.db.one("SELECT id FROM users WHERE username=?", (SYSTEM_USERNAME,))
        if row:
            return row["id"]
        _ = gettext(self._lang())
        return self.db.run(
            "INSERT INTO users (username, name, role, source, created_at) VALUES (?,?,?,?,?)",
            (SYSTEM_USERNAME, _("Наблюдение на системи"), "requester", "local", iso(now())))

    def validate(self, data: dict) -> list[str]:
        """Returns Bulgarian source error texts (translated by the caller)."""
        errors = []
        if not data["name"]:
            errors.append(N_("Въведете име."))
        if data["kind"] == "ping" and not HOST_RE.match(data["target"]):
            errors.append(N_("Невалиден адрес за пинг - въведете IP или име на хост."))
        if data["kind"] == "http" and not URL_RE.match(data["target"]):
            errors.append(N_("Невалиден URL - трябва да започва с http:// или https://."))
        return errors

    def save(self, data: dict, mid: int | None = None) -> int:
        cols = ("name", "kind", "target", "interval_s", "retries", "timeout_s", "verify_tls", "enabled",
                "priority", "category", "assignee_id")
        vals = tuple(data[c] for c in cols)
        if mid:
            old = self.get(mid)
            self.db.run(f"UPDATE monitors SET {', '.join(c + '=?' for c in cols)} WHERE id=?", (*vals, mid))
            if old and (old["target"] != data["target"] or old["kind"] != data["kind"]):
                # a different thing is watched now: start fresh
                self.db.run("UPDATE monitors SET status='unknown', fail_count=0, last_check_at=NULL WHERE id=?",
                            (mid,))
            return mid
        return self.db.run(
            f"INSERT INTO monitors ({', '.join(cols)}, created_at) VALUES ({', '.join('?' * len(cols))}, ?)",
            (*vals, iso(now())))

    def delete(self, mid: int) -> None:
        self.db.run("DELETE FROM monitors WHERE id=?", (mid,))

    # ---- stats for the page ------------------------------------------------------------

    def uptime(self, mid: int, hours: int) -> float | None:
        row = self.db.one("SELECT AVG(ok) a, COUNT(*) n FROM monitor_checks WHERE monitor_id=? AND ts >= ?",
                          (mid, iso(now() - timedelta(hours=hours))))
        return round(row["a"] * 100, 2) if row and row["n"] else None

    def recent(self, mid: int, n: int = 40):
        rows = self.db.all("SELECT ok, ms, ts, error FROM monitor_checks WHERE monitor_id=? ORDER BY id DESC LIMIT ?",
                           (mid, n))
        return list(reversed(rows))

    def events(self, mid: int, n: int = 30):
        return self.db.all("SELECT * FROM monitor_events WHERE monitor_id=? ORDER BY id DESC LIMIT ?", (mid, n))

    # ---- checking ----------------------------------------------------------------------

    def due(self):
        """Enabled monitors whose next check time has come."""
        out = []
        ts = now()
        for m in self.db.all("SELECT * FROM monitors WHERE enabled=1"):
            last = parse(m["last_check_at"])
            wait = m["interval_s"]
            if m["fail_count"] > 0 and m["status"] != "down":
                wait = min(wait, FAST_RETRY_S)
            if last is None or (ts - last).total_seconds() >= wait:
                out.append(m)
        return out

    def check_now(self, mid: int) -> CheckResult | None:
        m = self.get(mid)
        if not m:
            return None
        res = self.checker(m)
        self.apply(mid, res)
        return res

    def apply(self, mid: int, res: CheckResult) -> None:
        """Record one result and move the state machine: unknown/up -> (retries failures) -> down -> up."""
        m = self.get(mid)
        if not m:
            return
        ts = now()
        self.db.run("INSERT INTO monitor_checks (monitor_id, ts, ok, ms, error) VALUES (?,?,?,?,?)",
                    (mid, iso(ts), int(res.ok), res.ms, res.error[:300]))
        if res.ok:
            self.db.run("UPDATE monitors SET fail_count=0, last_check_at=?, last_ms=?, last_error='' WHERE id=?",
                        (iso(ts), res.ms, mid))
            if m["status"] != "up":
                self._went_up(m, ts)
            return
        fails = m["fail_count"] + 1
        self.db.run("UPDATE monitors SET fail_count=?, last_check_at=?, last_ms=NULL, last_error=? WHERE id=?",
                    (fails, iso(ts), res.error[:300], mid))
        if fails >= max(1, m["retries"]) and m["status"] != "down":
            self._went_down(self.get(mid), ts, res.error)

    def _went_down(self, m, ts, error: str) -> None:
        _ = gettext(self._lang())
        ticket_id = m["open_ticket_id"]
        t = self.tickets.get(ticket_id) if ticket_id else None
        if not t or t["status"] not in ACTIVE_STATUSES:
            kind = _("пинг") if m["kind"] == "ping" else _("уеб")
            desc = "\n".join([
                _("Системата не отговаря на автоматичната проверка."),
                "",
                _("Система: {name}").format(name=m["name"]),
                _("Адрес: {target} ({kind})").format(target=m["target"], kind=kind),
                _("Неуспешни проверки подред: {n}").format(n=m["fail_count"]),
                _("Последна грешка: {err}").format(err=error or "-"),
                "",
                _("Заявката е създадена автоматично от „Системи“. При възстановяване ще бъде добавена бележка."),
            ])
            category = m["category"] if m["category"] in self.cfg.categories else None
            assignee = m["assignee_id"]
            if assignee and not self.db.one("SELECT 1 FROM users WHERE id=? AND role IN ('agent','admin') AND active=1",
                                            (assignee,)):
                assignee = None
            t = self.tickets.create(requester_id=self.system_user_id(),
                                    subject=_("Недостъпна система: {name}").format(name=m["name"]),
                                    description=desc, category=category, priority=m["priority"], source="monitor",
                                    assignee_id=assignee)
            ticket_id = t["id"]
            log.warning("system %s is DOWN -> ticket %s", m["name"], t["number"])
        self.db.run("UPDATE monitors SET status='down', last_change_at=?, open_ticket_id=? WHERE id=?",
                    (iso(ts), ticket_id, m["id"]))
        self.db.run("INSERT INTO monitor_events (monitor_id, ts, status, error, ticket_id) VALUES (?,?,?,?,?)",
                    (m["id"], iso(ts), "down", error[:300], ticket_id))

    def _went_up(self, m, ts) -> None:
        _ = gettext(self._lang())
        was_down = m["status"] == "down"
        self.db.run("UPDATE monitors SET status='up', last_change_at=? WHERE id=?", (iso(ts), m["id"]))
        if not was_down and m["status"] == "unknown":
            return  # first successful check - not a recovery
        self.db.run("INSERT INTO monitor_events (monitor_id, ts, status, ticket_id) VALUES (?,?,?,?)",
                    (m["id"], iso(ts), "up", m["open_ticket_id"]))
        if was_down and m["open_ticket_id"]:
            t = self.tickets.get(m["open_ticket_id"])
            if t and t["status"] in ACTIVE_STATUSES:
                down_for = (ts - parse(m["last_change_at"])).total_seconds() if m["last_change_at"] else 0
                system = self.db.one("SELECT * FROM users WHERE id=?", (self.system_user_id(),))
                self.tickets.add_comment(t["id"], system, _("Системата отново е достъпна (след {t}).").format(
                    t=human_span(down_for, self._lang())), notify=True)
            log.info("system %s is UP again", m["name"])

    def prune(self) -> None:
        self.db.run("DELETE FROM monitor_checks WHERE ts < ?", (iso(now() - KEEP_CHECKS),))


class MonitorRunner:
    """Background thread: runs due checks in a small pool so one slow target never delays the others."""

    def __init__(self, service: MonitorService, workers: int = 8):
        self.s = service
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="monitor")
        self._busy: set[int] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_prune = 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="helpdesk-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _one(self, m) -> None:
        try:
            self.s.apply(m["id"], self.s.checker(m))
        except Exception:  # noqa: BLE001
            log.exception("check of %s failed", m["name"])
        finally:
            with self._lock:
                self._busy.discard(m["id"])

    def tick(self) -> int:
        started = 0
        for m in self.s.due():
            with self._lock:
                if m["id"] in self._busy:
                    continue
                self._busy.add(m["id"])
            self.pool.submit(self._one, m)
            started += 1
        if time.monotonic() - self._last_prune > 3600:
            self.s.prune()
            self._last_prune = time.monotonic()
        return started

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("monitor loop failed")
            self._stop.wait(2)
