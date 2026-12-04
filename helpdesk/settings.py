"""Settings edited in the web UI (mail, backup). Stored in the `settings` table and applied over config.toml.

config.toml gives the starting values; anything saved from the web page wins. Passwords are encrypted with a
key derived from the server secret (data/secret.key), so a copy of the database alone does not reveal them.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import logging

from cryptography.fernet import Fernet, InvalidToken

from .config import Config
from .db import Database

log = logging.getLogger("helpdesk.settings")

SECTIONS = ("smtp", "imap", "backup", "business_hours", "notify", "categories", "attachments", "outbox", "sla",
            "adsync", "dossier_notify", "process_templates", "records", "review")
SECRET_FIELDS = {("smtp", "password"), ("imap", "password"), ("adsync", "bind_password")}
ENC_PREFIX = "enc:"


class Settings:
    def __init__(self, cfg: Config, db: Database):
        self.cfg = cfg
        self.db = db
        self.base = {sec: copy.deepcopy(cfg.raw.get(sec, {})) for sec in SECTIONS}  # from config.toml
        self._fernet = Fernet(base64.urlsafe_b64encode(
            hashlib.sha256(("helpdesk-settings:" + cfg.secret_key).encode()).digest()))
        self.load()

    # ---- crypto ----------------------------------------------------------------------------

    def _enc(self, value: str) -> str:
        return ENC_PREFIX + self._fernet.encrypt(value.encode()).decode() if value else ""

    def _dec(self, value: str) -> str:
        if not value or not value.startswith(ENC_PREFIX):
            return value or ""
        try:
            return self._fernet.decrypt(value[len(ENC_PREFIX):].encode()).decode()
        except InvalidToken:
            # e.g. database restored on a server with a different secret.key: password must be entered again
            log.warning("a stored password cannot be decrypted (different secret.key) - enter it again")
            return ""

    # ---- storage ---------------------------------------------------------------------------

    def stored(self, section: str) -> dict:
        row = self.db.one("SELECT value FROM settings WHERE key=?", (f"section:{section}",))
        return json.loads(row["value"]) if row else {}

    def load(self) -> None:
        """Apply saved values over config.toml into cfg.raw (decrypted, in memory only)."""
        for sec in SECTIONS:
            merged = copy.deepcopy(self.base[sec])
            for k, v in self.stored(sec).items():
                merged[k] = self._dec(v) if (sec, k) in SECRET_FIELDS else v
            self.cfg.raw[sec] = merged

    def save(self, section: str, values: dict) -> None:
        """Save a section. An empty password field means 'keep the current password'."""
        assert section in SECTIONS
        current = self.stored(section)
        out = dict(current)
        for k, v in values.items():
            if (section, k) in SECRET_FIELDS:
                if v:
                    out[k] = self._enc(v)
                elif k not in out and self.base[section].get(k):
                    pass  # keep using the config.toml password
            else:
                out[k] = v
        self.db.run("INSERT INTO settings (key, value) VALUES (?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (f"section:{section}", json.dumps(out, ensure_ascii=False)))
        self.load()

    def clear_secret(self, section: str, field: str) -> None:
        cur = self.stored(section)
        cur[field] = ""
        self.db.run("INSERT INTO settings (key, value) VALUES (?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (f"section:{section}", json.dumps(cur, ensure_ascii=False)))
        self.load()

    def has_secret(self, section: str, field: str) -> bool:
        return bool(self.cfg.raw[section].get(field))

    # small key/value state (e.g. last backup run)
    def get_value(self, key: str, default: str = "") -> str:
        row = self.db.one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else default

    def set_value(self, key: str, value: str) -> None:
        self.db.run("INSERT INTO settings (key, value) VALUES (?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
