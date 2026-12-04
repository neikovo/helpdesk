"""SQLite storage. One connection per call site; WAL so web + workers can share the file."""
from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    email TEXT UNIQUE COLLATE NOCASE,
    username TEXT UNIQUE COLLATE NOCASE,      -- AD sAMAccountName / Windows login
    name TEXT NOT NULL,
    department TEXT DEFAULT '',
    phone TEXT DEFAULT '',
    role TEXT NOT NULL DEFAULT 'requester',   -- requester | agent | admin
    password_hash TEXT,
    source TEXT NOT NULL DEFAULT 'local',     -- local | ldap | email | agent
    lang TEXT NOT NULL DEFAULT '',            -- '' = system default, 'bg' | 'en'
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS login_codes (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL COLLATE NOCASE,
    code_hash TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    used INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS login_failures (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL,                        -- acct:<login> | ip:<address> | code:<email>
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_login_failures_key ON login_failures(key, created_at);

CREATE TABLE IF NOT EXISTS devices (
    id INTEGER PRIMARY KEY,
    hostname TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    last_user TEXT DEFAULT '',
    ip TEXT DEFAULT '',
    os TEXT DEFAULT '',
    info_json TEXT DEFAULT '{}',
    enrolled_at TEXT NOT NULL,
    last_seen_at TEXT
);

CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY,
    subject TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'Друго',
    priority TEXT NOT NULL DEFAULT 'P3',
    status TEXT NOT NULL DEFAULT 'new',
    source TEXT NOT NULL DEFAULT 'web',       -- web | email | phone | agent
    requester_id INTEGER NOT NULL REFERENCES users(id),
    assignee_id INTEGER REFERENCES users(id),
    created_by_id INTEGER REFERENCES users(id),
    device_id INTEGER REFERENCES devices(id),
    device_snapshot TEXT DEFAULT '',          -- JSON system info at submit time
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    first_response_at TEXT,
    resolved_at TEXT,
    closed_at TEXT,
    response_due TEXT,
    resolve_due TEXT,
    response_breached INTEGER NOT NULL DEFAULT 0,
    resolve_breached INTEGER NOT NULL DEFAULT 0,
    paused_seconds INTEGER NOT NULL DEFAULT 0, -- time spent in 'waiting' (SLA clock stopped)
    paused_since TEXT
);
CREATE INDEX IF NOT EXISTS ix_tickets_status ON tickets(status);
CREATE INDEX IF NOT EXISTS ix_tickets_requester ON tickets(requester_id);
CREATE INDEX IF NOT EXISTS ix_tickets_assignee ON tickets(assignee_id);

CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    author_id INTEGER REFERENCES users(id),
    body TEXT NOT NULL,
    internal INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'web',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_comments_ticket ON comments(ticket_id);

CREATE TABLE IF NOT EXISTS attachments (
    id INTEGER PRIMARY KEY,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    comment_id INTEGER REFERENCES comments(id),
    filename TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    size INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    actor_id INTEGER REFERENCES users(id),
    kind TEXT NOT NULL,                       -- created | status | assign | priority | category | sla
    old_value TEXT,
    new_value TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_ticket ON events(ticket_id);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    to_addr TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    ticket_id INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | sent | stored | failed
    error TEXT DEFAULT '',
    tries INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    sent_at TEXT
);

CREATE TABLE IF NOT EXISTS monitors (            -- task 41: watched systems
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,                       -- ping | http
    target TEXT NOT NULL,                     -- host/IP or URL
    interval_s INTEGER NOT NULL DEFAULT 60,
    retries INTEGER NOT NULL DEFAULT 3,       -- consecutive failures before "down"
    timeout_s INTEGER NOT NULL DEFAULT 5,
    verify_tls INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    priority TEXT NOT NULL DEFAULT 'P1',
    category TEXT NOT NULL DEFAULT '',
    assignee_id INTEGER REFERENCES users(id),
    status TEXT NOT NULL DEFAULT 'unknown',   -- unknown | up | down
    fail_count INTEGER NOT NULL DEFAULT 0,
    last_check_at TEXT,
    last_change_at TEXT,
    last_ms INTEGER,
    last_error TEXT DEFAULT '',
    open_ticket_id INTEGER REFERENCES tickets(id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS monitor_checks (      -- recent results (pruned after a few days)
    id INTEGER PRIMARY KEY,
    monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    ts TEXT NOT NULL,
    ok INTEGER NOT NULL,
    ms INTEGER,
    error TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_monitor_checks ON monitor_checks(monitor_id, ts);

CREATE TABLE IF NOT EXISTS monitor_events (      -- up/down changes (kept)
    id INTEGER PRIMARY KEY,
    monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    ts TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT DEFAULT '',
    ticket_id INTEGER
);
CREATE INDEX IF NOT EXISTS ix_monitor_events ON monitor_events(monitor_id, ts);

CREATE TABLE IF NOT EXISTS audit_log (           -- task 25: who changed what (append-only from the UI)
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    actor_id INTEGER,
    actor_name TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    details TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_audit_ts ON audit_log(ts);

CREATE TABLE IF NOT EXISTS kb_articles (         -- task 15: knowledge base
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    public INTEGER NOT NULL DEFAULT 1,        -- 1 = everyone, 0 = IT only
    views INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS canned_responses (    -- task 15: ready replies for IT
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_by INTEGER,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,                     -- section:<name> (JSON) or a plain state value
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS employees (           -- task 47: employee dossier (IT data only, no personal ID/pay)
    id INTEGER PRIMARY KEY,
    emp_no TEXT NOT NULL UNIQUE COLLATE NOCASE,  -- EMP-0001
    name TEXT NOT NULL,
    position TEXT DEFAULT '',
    department TEXT DEFAULT '',
    manager_id INTEGER REFERENCES employees(id) ON DELETE SET NULL,
    location TEXT DEFAULT '',
    email TEXT DEFAULT '',
    phone TEXT DEFAULT '',
    start_date TEXT,                             -- YYYY-MM-DD (local date)
    end_date TEXT,
    status TEXT NOT NULL DEFAULT 'active',       -- active | leave | left
    employment TEXT NOT NULL DEFAULT 'contract', -- contract | civil | external
    user_id INTEGER UNIQUE REFERENCES users(id) ON DELETE SET NULL,  -- helpdesk / AD account, if any
    notes TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assets (              -- task 47: IT equipment register
    id INTEGER PRIMARY KEY,
    inv_no TEXT NOT NULL UNIQUE COLLATE NOCASE,  -- IT-LT-0012
    kind TEXT NOT NULL,
    model TEXT DEFAULT '',
    serial TEXT DEFAULT '',
    hostname TEXT DEFAULT '',
    os TEXT DEFAULT '',
    purchase_date TEXT,
    supplier TEXT DEFAULT '',
    warranty_until TEXT,
    price REAL,
    condition TEXT NOT NULL DEFAULT 'new',       -- new | used | repair | scrapped
    encryption TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    employee_id INTEGER REFERENCES employees(id),  -- who has it now
    assigned_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handovers (           -- task 47: one handover protocol (issue or return)
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,                          -- issue | return
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    date TEXT NOT NULL,
    by_id INTEGER REFERENCES users(id),
    by_name TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    signed_file TEXT,                            -- scan of the signed protocol (stored name)
    signed_name TEXT,
    signed_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handover_items (
    handover_id INTEGER NOT NULL REFERENCES handovers(id),
    asset_id INTEGER NOT NULL REFERENCES assets(id),
    condition TEXT DEFAULT '',
    PRIMARY KEY (handover_id, asset_id)
);

CREATE TABLE IF NOT EXISTS ad_accounts (         -- task 48: user accounts as seen at the last AD sync
    sam TEXT PRIMARY KEY COLLATE NOCASE,
    dn TEXT DEFAULT '',
    upn TEXT DEFAULT '',
    mail TEXT DEFAULT '',
    display_name TEXT DEFAULT '',
    created TEXT,
    expires TEXT,                                -- account expiry (UTC ISO) or NULL = never
    pwd_last_set TEXT,
    pwd_expires TEXT,                            -- NULL = never / unknown
    pwd_never INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    locked INTEGER NOT NULL DEFAULT 0,
    last_logon TEXT,
    groups_json TEXT NOT NULL DEFAULT '[]',      -- effective groups (nested included)
    direct_json TEXT NOT NULL DEFAULT '[]',      -- groups the account is directly in
    seen_at TEXT,
    gone INTEGER NOT NULL DEFAULT 0              -- no longer found in AD
);

CREATE TABLE IF NOT EXISTS shares (              -- task 48: optional details of a shared folder
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,    -- as in DL_Share_<name>_RW
    path TEXT DEFAULT '',
    owner TEXT DEFAULT '',
    backup TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS employee_shares (     -- task 48: folder access entered by hand
    id INTEGER PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    share TEXT NOT NULL,                         -- folder name or path
    access TEXT NOT NULL DEFAULT 'rw',           -- rw | ro
    notes TEXT DEFAULT '',
    by_name TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dossier_alerts (      -- task 48: alerts already mailed (not sent twice)
    key TEXT PRIMARY KEY,
    sent_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS processes (           -- task 49: onboarding / change / offboarding
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,                          -- onboard | change | offboard
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    ticket_id INTEGER REFERENCES tickets(id),
    status TEXT NOT NULL DEFAULT 'request',      -- request (waiting for the manager's form) | open | done | cancelled
    manager_id INTEGER REFERENCES employees(id), -- who fills in / approves the form
    due_date TEXT,                               -- start date / date of the change / last working day
    form_json TEXT NOT NULL DEFAULT '{}',        -- the manager's answers
    token_hash TEXT,                             -- link of the manager's form (only while it is open)
    token_expires TEXT,
    reminded_at TEXT,
    submitted_by TEXT DEFAULT '',
    submitted_at TEXT,
    created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_processes_ticket ON processes(ticket_id);

CREATE TABLE IF NOT EXISTS process_items (       -- task 49: checklist
    id INTEGER PRIMARY KEY,
    process_id INTEGER NOT NULL REFERENCES processes(id),
    sort INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL,
    auto TEXT NOT NULL DEFAULT '',               -- rule ticked by the system ('' = by hand), see processes.py
    state TEXT NOT NULL DEFAULT 'open',          -- open | done | na
    note TEXT DEFAULT '',
    done_by TEXT DEFAULT '',
    done_at TEXT
);

CREATE TABLE IF NOT EXISTS catalog_items (       -- task 49: what a manager can ask for
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,                          -- access | software
    name TEXT NOT NULL,
    ad_group TEXT DEFAULT '',                    -- access: AD group that gives it (ticked when AD shows it)
    notes TEXT DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    sort INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS licenses (            -- task 50: software licences / subscriptions
    id INTEGER PRIMARY KEY,
    product TEXT NOT NULL,
    seats INTEGER,                               -- NULL = unlimited / not counted
    supplier TEXT DEFAULT '',
    renew_date TEXT,                             -- YYYY-MM-DD
    price REAL,
    notes TEXT DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ext_systems (         -- task 50: business systems outside AD
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    owner TEXT DEFAULT '',
    url TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS employee_records (    -- task 50: licences, accounts, access, documents, trainings, KEP
    id INTEGER PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    kind TEXT NOT NULL,                          -- license | system | access | document | training | kep
    ref_id INTEGER,                              -- licenses.id / ext_systems.id
    name TEXT NOT NULL DEFAULT '',
    identifier TEXT DEFAULT '',                  -- user name, number, serial
    role TEXT DEFAULT '',
    issued TEXT,                                 -- YYYY-MM-DD: given / signed / passed
    expires TEXT,                                -- YYYY-MM-DD: next training, KEP expiry ...
    ended TEXT,                                  -- YYYY-MM-DD: released / disabled / returned
    file TEXT, file_name TEXT,                   -- scan (stored name)
    notes TEXT DEFAULT '',
    by_name TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_records_employee ON employee_records(employee_id);

CREATE TABLE IF NOT EXISTS reviews (             -- task 51: access review campaign
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,                          -- e.g. "Q1 2027"
    status TEXT NOT NULL DEFAULT 'open',         -- open | closed
    due_date TEXT NOT NULL,
    created_by TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS review_managers (     -- task 51: one reviewer per campaign (NULL manager = IT)
    id INTEGER PRIMARY KEY,
    review_id INTEGER NOT NULL REFERENCES reviews(id),
    manager_id INTEGER REFERENCES employees(id),
    token_hash TEXT,
    token_expires TEXT,
    sent_at TEXT,
    reminded_at TEXT,
    submitted_at TEXT,
    submitted_by TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS review_lines (        -- task 51: one access to confirm or remove
    id INTEGER PRIMARY KEY,
    review_id INTEGER NOT NULL REFERENCES reviews(id),
    rm_id INTEGER NOT NULL REFERENCES review_managers(id),
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    kind TEXT NOT NULL,                          -- member | folder | group | record
    ref TEXT NOT NULL DEFAULT '',                -- folder / group name, record id
    label TEXT NOT NULL DEFAULT '',
    privileged INTEGER NOT NULL DEFAULT 0,       -- needs a second confirmation by an administrator
    decision TEXT NOT NULL DEFAULT '',           -- '' | keep | remove (member: keep | not_mine)
    note TEXT DEFAULT '',
    decided_by TEXT DEFAULT '',
    decided_at TEXT,
    admin_decision TEXT NOT NULL DEFAULT '',     -- privileged: '' | keep | remove
    admin_by TEXT DEFAULT '',
    process_id INTEGER REFERENCES processes(id)  -- removal work for IT
);
CREATE INDEX IF NOT EXISTS ix_review_lines ON review_lines(review_id, rm_id);

CREATE TABLE IF NOT EXISTS processed_mail (
    message_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
"""


@lru_cache(maxsize=512)
def _like_regex(pattern: str) -> re.Pattern:
    parts = []
    for ch in pattern:
        parts.append(".*" if ch == "%" else "." if ch == "_" else re.escape(ch))
    return re.compile("".join(parts), re.S | re.IGNORECASE)


def _unicode_like(pattern, value) -> bool:
    if pattern is None or value is None:
        return None
    return _like_regex(str(pattern).casefold()).fullmatch(str(value).casefold()) is not None


def now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def parse(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        # SQLite's LIKE ignores case only for A-Z; make it ignore case for Cyrillic too ("иван" finds "Иван").
        conn.create_function("like", 2, _unicode_like, deterministic=True)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    @contextmanager
    def tx(self):
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init(self) -> None:
        with self.tx() as c:
            c.executescript(SCHEMA)
            # Additive migrations for databases created by older versions.
            cols = {r["name"] for r in c.execute("PRAGMA table_info(users)")}
            if "lang" not in cols:
                c.execute("ALTER TABLE users ADD COLUMN lang TEXT NOT NULL DEFAULT ''")
            if "level" not in cols:
                # task 39: seniority of IT staff (1 = first line ... 3 = lead); admins rank above all
                c.execute("ALTER TABLE users ADD COLUMN level INTEGER NOT NULL DEFAULT 1")
            if "session_ver" not in cols:
                # grows on sign-out, password or role change: every older session cookie stops working
                c.execute("ALTER TABLE users ADD COLUMN session_ver INTEGER NOT NULL DEFAULT 0")
            if "dossier_access" not in cols:
                # task 47: IT staff allowed to see employee dossiers (administrators always are)
                c.execute("ALTER TABLE users ADD COLUMN dossier_access INTEGER NOT NULL DEFAULT 0")
            ecols = {r["name"] for r in c.execute("PRAGMA table_info(employees)")}
            if "ad_username" not in ecols:  # task 48: AD account (sAMAccountName) when not taken from the user
                c.execute("ALTER TABLE employees ADD COLUMN ad_username TEXT DEFAULT ''")
            acols = {r["name"] for r in c.execute("PRAGMA table_info(audit_log)")}
            if "employee_id" not in acols:  # task 47: dossier history
                c.execute("ALTER TABLE audit_log ADD COLUMN employee_id INTEGER")
            c.execute("CREATE INDEX IF NOT EXISTS ix_audit_employee ON audit_log(employee_id)")
            tcols = {r["name"] for r in c.execute("PRAGMA table_info(tickets)")}
            if "agent_token_hash" not in tcols:
                # Secret of the Windows profile that submitted the ticket through the agent (task 23).
                c.execute("ALTER TABLE tickets ADD COLUMN agent_token_hash TEXT")
            c.execute("CREATE INDEX IF NOT EXISTS ix_tickets_agent_token ON tickets(agent_token_hash)")
            if "merged_into" not in tcols:
                c.execute("ALTER TABLE tickets ADD COLUMN merged_into INTEGER")  # task 29
            if "rating" not in tcols:  # task 14: satisfaction survey
                c.execute("ALTER TABLE tickets ADD COLUMN rating INTEGER")
                c.execute("ALTER TABLE tickets ADD COLUMN rating_comment TEXT DEFAULT ''")
                c.execute("ALTER TABLE tickets ADD COLUMN rated_at TEXT")

    def one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self.tx() as c:
            return c.execute(sql, args).fetchone()

    def all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self.tx() as c:
            return c.execute(sql, args).fetchall()

    def run(self, sql: str, args: tuple = ()) -> int:
        with self.tx() as c:
            return c.execute(sql, args).lastrowid
