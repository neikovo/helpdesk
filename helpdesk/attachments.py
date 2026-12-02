"""Attachment checks (task 24): allowed file types, size limit, executable sniffing, Windows Defender scan."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

from .i18n import N_

log = logging.getLogger("helpdesk.attachments")

DEFAULT_ALLOWED = ["png", "jpg", "jpeg", "gif", "bmp", "webp", "heic", "pdf", "txt", "log", "csv", "json", "xml",
                   "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "rtf", "eml", "msg", "zip", "7z"]
# never accepted, whatever the list says
ALWAYS_BLOCKED = {"exe", "dll", "com", "scr", "bat", "cmd", "ps1", "psm1", "vbs", "vbe", "js", "jse", "wsf", "wsh",
                  "msi", "msp", "hta", "cpl", "lnk", "reg", "jar", "sys", "pif", "application", "gadget", "iso",
                  "img", "vhd", "vhdx", "docm", "xlsm", "pptm", "html", "htm", "svg"}


def _defender() -> str | None:
    if sys.platform != "win32":
        return None
    base = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Microsoft" / "Windows Defender" / "Platform"
    found = sorted(base.glob("*/MpCmdRun.exe")) if base.exists() else []
    if found:
        return str(found[-1])
    legacy = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Windows Defender" / "MpCmdRun.exe"
    return str(legacy) if legacy.exists() else None


def defender_scan(path: Path, timeout: int = 120) -> tuple[bool | None, str]:
    """(clean?, message). None = could not scan."""
    exe = _defender()
    if not exe:
        return None, "Windows Defender not found"
    try:
        r = subprocess.run([exe, "-Scan", "-ScanType", "3", "-File", str(path), "-DisableRemediation"],
                           capture_output=True, timeout=timeout, creationflags=0x08000000)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, str(e)
    if r.returncode == 0:
        return True, ""
    if r.returncode == 2:
        out = r.stdout.decode("utf-8", errors="replace")
        threat = next((ln.split(":", 1)[1].strip() for ln in out.splitlines() if ln.strip().lower().startswith("threat")), "")
        return False, threat or "threat found"
    return None, f"MpCmdRun exit {r.returncode}"


class AttachmentPolicy:
    def __init__(self, cfg):
        self.cfg = cfg

    @property
    def conf(self) -> dict:
        return self.cfg["attachments"]

    def allowed(self) -> set[str]:
        return {e.strip().lower().lstrip(".") for e in (self.conf.get("allowed") or DEFAULT_ALLOWED)} - ALWAYS_BLOCKED

    def max_bytes(self) -> int:
        return int(float(self.conf.get("max_mb", 15)) * 1024 * 1024)

    def check(self, filename: str, data: bytes) -> str:
        """Bulgarian source error text, or '' when the file may be stored (before the antivirus scan)."""
        ext = Path(filename or "").suffix.lower().lstrip(".")
        if not data:
            return N_("Файлът е празен.")
        if len(data) > self.max_bytes():
            return N_("Файлът е твърде голям.")
        if ext in ALWAYS_BLOCKED or ext not in self.allowed():
            return N_("Този тип файл не е разрешен.")
        if data[:2] == b"MZ":  # a Windows program renamed to look harmless
            return N_("Файлът е програма и не е разрешен.")
        return ""

    def scan(self, path: Path) -> str:
        """'' if clean or scanning is off/unavailable (logged); error text if a threat was found."""
        mode = self.conf.get("antivirus", "auto")
        if mode == "off":
            return ""
        ok, msg = defender_scan(path)
        if ok is False:
            log.warning("attachment %s rejected by antivirus: %s", path.name, msg)
            return N_("Антивирусната проверка откри заплаха - файлът е отхвърлен.")
        if ok is None:
            log.warning("attachment %s not scanned: %s", path.name, msg)
            if mode == "required":
                return N_("Файлът не може да бъде проверен с антивирус и не е приет.")
        return ""
