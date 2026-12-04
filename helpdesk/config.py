"""Configuration: config.toml merged over built-in defaults."""
from __future__ import annotations

import copy
import os
import secrets
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULTS: dict = {
    "server": {
        "host": "127.0.0.1",
        "port": 8080,
        "base_url": "http://127.0.0.1:8080",
        "secret_key": "",
        "data_dir": "data",
        "ticket_prefix": "HD",
        "default_language": "bg",
        "ssl_certfile": "",   # task 10: HTTPS when both are set (paths relative to config.toml)
        "ssl_keyfile": "",
    },
    "auth": {
        "allow_password": True,
        "allow_email_code": True,
        "self_register_domains": [],
        # Brute-force protection: failed sign-ins within lockout_minutes
        "max_failures_per_account": 5,
        "max_failures_per_ip": 20,
        "max_codes_per_email": 5,
        "lockout_minutes": 15,
    },
    "ldap": {
        "enabled": False,
        "server": "",
        "domain": "",
        "base_dn": "",
        "agent_group_dn": "",
        "admin_group_dn": "",
        "use_ssl": False,
    },
    "smtp": {
        "enabled": False,
        "host": "",
        "port": 587,
        "starttls": True,
        "username": "",
        "password": "",
        "from_addr": "helpdesk@localhost",
        "from_name": "ИТ Helpdesk",
    },
    "imap": {
        "enabled": False,
        "host": "",
        "port": 993,
        "ssl": True,
        "username": "",
        "password": "",
        "folder": "INBOX",
        "poll_seconds": 60,
        # IT staff replying by e-mail to someone else's ticket: false = internal note only (the From: line can
        # be forged); true = public reply mailed to the requester - only if the mail server rejects forged senders
        "trust_staff_mail": False,
    },
    "agent": {"enrollment_key": ""},
    "business_hours": {         # task 13: SLA counted in working time
        "enabled": False,
        "days": [0, 1, 2, 3, 4],   # Monday..Friday
        "start": "08:00",
        "end": "17:00",
        "holidays": [],            # "DD.MM.YYYY"
        "always_on": ["P1"],       # priorities still counted 24/7
    },
    "adsync": {                 # task 48: nightly read-only AD sync for the employee dossiers
        "enabled": False,
        "bind_user": "",        # read-only service account (user@domain or DOMAIN\user)
        "bind_password": "",
        "search_base": "",      # where the user accounts are; empty = [ldap] base_dn
        "share_prefix": "DL_Share_",  # DL_Share_<folder>_RW / _RO
        "sync_hour": 6,
        "inactive_days": 60,
        "pwd_warn_days": [14, 7, 3, 1],
        "account_warn_days": [14, 7, 1],
    },
    "dossier_notify": {         # task 48: who gets each AD alert
        "it_emails": [],
        "rules": {},            # event -> {"it": bool, "employee": bool, "manager": bool}
    },
    "process_templates": {},
    "review": {                 # task 51: access review campaigns
        "auto": False,
        "months": [1, 4, 7, 10],  # started automatically on the 1st working check of these months
        "due_days": 14,
        "remind_days": 5,
    },
    "records": {                # task 50: documents, trainings, reminders
        "required_docs": ["Правила за ползване на ИТ", "Декларация за поверителност",
                          "Политика за киберсигурност"],
        "training_months": 12,
        "warn_days": [30, 7, 1],
        "license_warn_days": [30, 7],
    },    # task 49: checklist lines per process kind (empty = built-in list)
    "notify": {                 # task 27: who gets a mail about a new ticket
        "new_ticket_staff": "all",  # all | high (P1/P2) | none
    },
    "attachments": {            # task 24
        "allowed": [],          # empty = built-in list of documents/images/archives
        "max_mb": 15,
        "antivirus": "auto",    # auto (Defender if present) | required | off
    },
    "outbox": {                 # task 38: how long sent mails stay in Admin -> Mail
        "keep_sent_days": 90,
        "keep_failed_days": 365,
    },
    "backup": {
        "enabled": False,       # scheduled backup
        "folder": "",           # empty = data/backups
        "time": "02:00",        # daily, local time
        "keep": 14,             # how many backups to keep (oldest are deleted)
        "include_uploads": True,
    },
    "sla": {
        "P1": {"name": "Критичен", "response_hours": 0.5, "resolve_hours": 4},
        "P2": {"name": "Висок", "response_hours": 2, "resolve_hours": 8},
        "P3": {"name": "Нормален", "response_hours": 8, "resolve_hours": 40},
        "P4": {"name": "Нисък", "response_hours": 24, "resolve_hours": 120},
    },
    "categories": {
        "list": [
            "Хардуер", "Софтуер", "Мрежа / интернет", "Принтер",
            "Имейл / Outlook", "Достъп / пароли", "Телефония", "Друго",
        ]
    },
}


WEAK_ENROLLMENT_KEYS = {"", "change-me"}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class Config:
    raw: dict
    root: Path = field(default_factory=Path.cwd)

    def __getitem__(self, section: str) -> dict:
        return self.raw[section]

    def resolve(self, path: str) -> Path:
        """A path from the config: absolute as is, relative = next to config.toml."""
        p = Path(path)
        return p if p.is_absolute() else self.root / p

    @property
    def data_dir(self) -> Path:
        p = Path(self.raw["server"]["data_dir"])
        if not p.is_absolute():
            p = self.root / p
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def db_path(self) -> Path:
        return self.data_dir / "helpdesk.db"

    @property
    def upload_dir(self) -> Path:
        p = self.data_dir / "uploads"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def secret_key(self) -> str:
        key = self.raw["server"].get("secret_key") or ""
        if key:
            return key
        f = self.data_dir / "secret.key"
        if not f.exists():
            f.write_text(secrets.token_urlsafe(48), encoding="utf-8")
        return f.read_text(encoding="utf-8").strip()

    @property
    def enrollment_key_is_generated(self) -> bool:
        return (self.raw["agent"].get("enrollment_key") or "").strip() in WEAK_ENROLLMENT_KEYS

    @property
    def enrollment_key(self) -> str:
        """Key the desktop agents enrol with. A missing or default value ("change-me") is never accepted:
        a random key is generated once into data/enrollment.key instead (shown to admins on the Computers page)."""
        key = (self.raw["agent"].get("enrollment_key") or "").strip()
        if key not in WEAK_ENROLLMENT_KEYS:
            return key
        f = self.data_dir / "enrollment.key"
        if not f.exists():
            f.write_text(secrets.token_urlsafe(24), encoding="utf-8")
        return f.read_text(encoding="utf-8").strip()

    @property
    def priorities(self) -> list[str]:
        return sorted(self.raw["sla"].keys())

    @property
    def categories(self) -> list[str]:
        return list(self.raw["categories"]["list"])


def load_config(path: str | os.PathLike | None = None, overrides: dict | None = None) -> Config:
    path = Path(path or os.environ.get("HELPDESK_CONFIG", "config.toml"))
    data: dict = {}
    if path.exists():
        # utf-8-sig: tolerate the BOM that Notepad / PowerShell 5 put in front of the file.
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    raw = _merge(DEFAULTS, data)
    if overrides:
        raw = _merge(raw, overrides)
    root = path.resolve().parent if path.exists() else Path.cwd()
    return Config(raw=raw, root=root)
