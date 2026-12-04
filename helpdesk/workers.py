"""Background loop: SLA checks, auto-close, mail delivery, IMAP polling, scheduled backups."""
from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("helpdesk.workers")


class Workers:
    def __init__(self, services):
        self.s = services
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="helpdesk-workers", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _safe(self, name, fn):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            log.exception("worker task %s failed", name)

    def _run(self) -> None:
        last_imap = last_close = 0.0
        while not self._stop.is_set():
            t = time.monotonic()
            self._safe("sla", self.s.tickets.check_sla)
            self._safe("mail", self.s.mailer.flush)
            # read every round: the interval can be changed from the settings page
            poll = max(15, int(self.s.cfg["imap"].get("poll_seconds") or 60))
            if t - last_imap >= poll:
                self._safe("imap", self.s.intake.poll)
                last_imap = t
            if t - last_close >= 3600:
                self._safe("processes", self.s.processes.remind)  # task 49: reminders, automatic ticks
                self._safe("records", self.s.records.check_alerts)  # task 50: expiring KEP, trainings, licences
                self._safe("reviews", self.s.reviews.tick)  # task 51: access review reminders / quarterly start
                self._safe("autoclose", self.s.tickets.auto_close)
                self._safe("outbox-prune", self.s.mailer.prune)
                last_close = t
            self._safe("backup", self.s.backup.maybe_run_scheduled)
            self._safe("adsync", self.s.adsync.maybe_run)  # task 48: once a day, when switched on
            self._stop.wait(15)
