"""Database backups: zip with a consistent SQLite snapshot (+ attachments), schedule, retention, restore."""
from __future__ import annotations

import json
import logging
import re
import secrets
import shutil
import sqlite3
import time
import zipfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import __version__
from .config import Config
from .db import Database
from .i18n import N_
from .settings import Settings

log = logging.getLogger("helpdesk.backup")
TZ = ZoneInfo("Europe/Sofia")
NAME_RE = re.compile(r"^helpdesk-(\d{8})-(\d{6})(?:-([a-z-]+))?\.zip$")
KINDS = ("manual", "auto", "before-restore", "uploaded")


class BackupError(Exception):
    pass


class BackupService:
    def __init__(self, cfg: Config, db: Database, settings: Settings):
        self.cfg = cfg
        self.db = db
        self.settings = settings

    @property
    def conf(self) -> dict:
        return self.cfg["backup"]

    def folder(self) -> Path:
        f = (self.conf.get("folder") or "").strip()
        p = Path(f) if f else self.cfg.data_dir / "backups"
        if not p.is_absolute():
            p = self.cfg.data_dir / p
        p.mkdir(parents=True, exist_ok=True)
        return p

    # ---- create ----------------------------------------------------------------------------

    def create(self, kind: str = "manual") -> str:
        """Make a backup now. Returns the file name."""
        folder = self.folder()
        while True:  # names are per second; never overwrite an existing backup
            name = f"helpdesk-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{kind}.zip"
            if not (folder / name).exists():
                break
            time.sleep(1)
        tmp_db = folder / f".snapshot-{secrets.token_hex(4)}.db"
        tmp_zip = folder / f".{name}.part"
        try:
            # SQLite online backup API: a consistent copy even while the system is writing
            with closing(sqlite3.connect(self.db.path)) as src, closing(sqlite3.connect(tmp_db)) as dst:
                src.backup(dst)
                stats = {t: dst.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                         for t in ("tickets", "users", "comments", "attachments")}
            uploads = list(self.cfg.upload_dir.iterdir()) if self.conf.get("include_uploads", True) else []
            manifest = {"created": datetime.now(TZ).isoformat(timespec="seconds"), "kind": kind,
                        "version": __version__, "counts": stats, "uploads": len(uploads)}
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as z:
                z.write(tmp_db, "helpdesk.db")
                for f in uploads:
                    if f.is_file():
                        z.write(f, f"uploads/{f.name}")
                z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            tmp_zip.replace(folder / name)
        finally:
            tmp_db.unlink(missing_ok=True)
            tmp_zip.unlink(missing_ok=True)
        log.info("backup created: %s", folder / name)
        return name

    # ---- list / files ----------------------------------------------------------------------

    def list(self) -> list[dict]:
        out = []
        for f in self.folder().iterdir():
            m = NAME_RE.match(f.name)
            if not m or not f.is_file():
                continue
            created = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").replace(tzinfo=TZ)
            info = {"name": f.name, "size": f.stat().st_size, "created": created, "kind": m.group(3) or "manual"}
            try:
                with zipfile.ZipFile(f) as z:
                    info["manifest"] = json.loads(z.read("manifest.json"))
            except (KeyError, zipfile.BadZipFile, ValueError):
                info["manifest"] = {}
            out.append(info)
        return sorted(out, key=lambda x: x["name"], reverse=True)

    def path_of(self, name: str) -> Path:
        """Only plain backup file names inside the backup folder - nothing else can be read or deleted."""
        if not NAME_RE.match(name or ""):
            raise BackupError(N_("Невалидно име на бекъп."))
        p = self.folder() / name
        if not p.is_file():
            raise BackupError(N_("Няма такъв бекъп."))
        return p

    def delete(self, name: str) -> None:
        self.path_of(name).unlink()

    def add_uploaded(self, data: bytes) -> str:
        """Store a backup uploaded through the web page (e.g. from another server) after checking it."""
        tmp = self.folder() / f".upload-{secrets.token_hex(4)}.zip"
        tmp.write_bytes(data)
        try:
            self._check_zip(tmp)
            name = f"helpdesk-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-uploaded.zip"
            tmp.replace(self.folder() / name)
            return name
        finally:
            tmp.unlink(missing_ok=True)

    def prune(self, keep: int | None = None) -> int:
        """Delete the oldest backups beyond `keep` (safety copies made before a restore are counted too)."""
        keep = max(1, int(keep if keep is not None else self.conf.get("keep", 14)))
        removed = 0
        for b in self.list()[keep:]:
            (self.folder() / b["name"]).unlink(missing_ok=True)
            removed += 1
        return removed

    # ---- restore ---------------------------------------------------------------------------

    def _check_zip(self, path: Path) -> None:
        try:
            with zipfile.ZipFile(path) as z:
                if "helpdesk.db" not in z.namelist():
                    raise BackupError(N_("В архива няма helpdesk.db."))
                tmp = path.with_suffix(".check.db")
                tmp.write_bytes(z.read("helpdesk.db"))
        except zipfile.BadZipFile as e:
            raise BackupError(N_("Файлът не е zip архив.")) from e
        try:
            c = sqlite3.connect(tmp)
            try:  # always close, or Windows keeps the file locked
                ok = c.execute("PRAGMA integrity_check").fetchone()[0]
                tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            finally:
                c.close()
            if ok != "ok" or not {"tickets", "users"} <= tables:
                raise BackupError(N_("Базата в архива е повредена или не е от ИТ Helpdesk."))
        except sqlite3.DatabaseError as e:
            raise BackupError(N_("Базата в архива не може да се прочете.")) from e
        finally:
            tmp.unlink(missing_ok=True)

    def restore(self, name: str) -> str:
        """Replace the live database (and attachments, if the backup has them) with a backup.
        A safety backup of the current state is made first; returns its name."""
        path = self.path_of(name)
        self._check_zip(path)
        safety = self.create("before-restore")
        folder = self.folder()
        tmp_db = folder / f".restore-{secrets.token_hex(4)}.db"
        try:
            with zipfile.ZipFile(path) as z:
                tmp_db.write_bytes(z.read("helpdesk.db"))
                upload_names = [n for n in z.namelist() if n.startswith("uploads/") and not n.endswith("/")]
                with closing(sqlite3.connect(tmp_db)) as src,                         closing(sqlite3.connect(self.db.path, timeout=30)) as dst:
                    src.backup(dst)  # page-by-page copy into the live database
                if upload_names:
                    up = self.cfg.upload_dir
                    for f in up.iterdir():
                        if f.is_file():
                            f.unlink()
                    for n in upload_names:
                        target = up / Path(n).name  # never trust paths inside the archive
                        with z.open(n) as srcf, open(target, "wb") as out:
                            shutil.copyfileobj(srcf, out)
        finally:
            tmp_db.unlink(missing_ok=True)
        self.db.init()        # migrations, in case the backup is from an older version
        self.settings.load()  # mail/backup settings come with the restored database
        log.warning("database restored from %s (safety copy: %s)", name, safety)
        return safety

    # ---- schedule --------------------------------------------------------------------------

    def maybe_run_scheduled(self) -> str | None:
        """Called by the worker loop: makes the daily backup once the configured time has passed."""
        if not self.conf.get("enabled"):
            return None
        now = datetime.now(TZ)
        try:
            hh, mm = (int(x) for x in str(self.conf.get("time", "02:00")).split(":"))
        except ValueError:
            hh, mm = 2, 0
        due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        today = now.strftime("%Y-%m-%d")
        if now < due or self.settings.get_value("backup:last_auto") == today:
            return None
        self.settings.set_value("backup:last_auto", today)
        try:
            name = self.create("auto")
            self.prune()
            self.settings.set_value("backup:last_error", "")
            return name
        except Exception as e:  # noqa: BLE001
            log.exception("scheduled backup failed")
            self.settings.set_value("backup:last_error", f"{now:%d.%m.%Y %H:%M} {e}"[:500])
            return None
