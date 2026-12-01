"""System information for tickets - stdlib only (ctypes on Windows), safe fallbacks elsewhere."""
from __future__ import annotations

import ctypes
import getpass
import os
import platform
import shutil
import socket
import string
import subprocess
import sys
import time
import uuid

IS_WIN = sys.platform == "win32"


def windows_user() -> str:
    dom = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME") or getpass.getuser()
    return f"{dom}\\{user}" if dom and dom.upper() != platform.node().upper() else user


def display_name() -> str:
    if IS_WIN:
        try:
            GetUserNameExW = ctypes.windll.secur32.GetUserNameExW
            size = ctypes.c_ulong(0)
            GetUserNameExW(3, None, ctypes.byref(size))  # 3 = NameDisplay
            buf = ctypes.create_unicode_buffer(size.value or 256)
            if GetUserNameExW(3, buf, ctypes.byref(size)):
                return buf.value
        except Exception:  # noqa: BLE001
            pass
    return ""


def upn_email() -> str:
    """userPrincipalName for domain users - usually equals their e-mail."""
    if IS_WIN:
        try:
            GetUserNameExW = ctypes.windll.secur32.GetUserNameExW
            size = ctypes.c_ulong(0)
            GetUserNameExW(8, None, ctypes.byref(size))  # 8 = NameUserPrincipal
            buf = ctypes.create_unicode_buffer(size.value or 256)
            if GetUserNameExW(8, buf, ctypes.byref(size)) and "@" in buf.value:
                return buf.value.lower()
        except Exception:  # noqa: BLE001
            pass
    return ""


def primary_ip(server_host: str = "8.8.8.8") -> str:
    """The local address used to reach the helpdesk server (falls back to the default route)."""
    try:
        for target in (server_host, "8.8.8.8"):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((target, 80))  # no packets sent for UDP connect
                ip = s.getsockname()[0]
            if not ip.startswith("127."):
                return ip
        return ip
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return ""


def memory() -> tuple[float | None, int | None]:
    if IS_WIN:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(st)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return round(st.ullTotalPhys / 2**30, 1), int(st.dwMemoryLoad)
    try:
        with open("/proc/meminfo") as fh:
            m = {l.split(":")[0]: int(l.split()[1]) for l in fh}
        return round(m["MemTotal"] / 2**20, 1), int(100 - 100 * m["MemAvailable"] / m["MemTotal"])
    except Exception:  # noqa: BLE001
        return None, None


def uptime_hours() -> float | None:
    if IS_WIN:
        return round(ctypes.windll.kernel32.GetTickCount64() / 3_600_000, 1)
    try:
        with open("/proc/uptime") as fh:
            return round(float(fh.read().split()[0]) / 3600, 1)
    except Exception:  # noqa: BLE001
        return None


def disks() -> list[dict]:
    out = []
    mounts = [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")] if IS_WIN else ["/"]
    for m in mounts:
        try:
            u = shutil.disk_usage(m)
            out.append({"mount": m.rstrip("\\"), "total_gb": round(u.total / 2**30), "free_gb": round(u.free / 2**30)})
        except OSError:
            pass
    return out


def cpu_name() -> str:
    if IS_WIN:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                return winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
        except OSError:
            pass
    return platform.processor()


def os_name() -> str:
    if IS_WIN:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as k:
                name = winreg.QueryValueEx(k, "ProductName")[0]
                build = int(winreg.QueryValueEx(k, "CurrentBuildNumber")[0])
                disp = winreg.QueryValueEx(k, "DisplayVersion")[0] if build >= 19041 else ""
                if build >= 22000:
                    name = name.replace("Windows 10", "Windows 11")
                return f"{name} {disp} (build {build})".replace("  ", " ")
        except OSError:
            pass
    return f"{platform.system()} {platform.release()}"


def serial_number() -> str:
    if not IS_WIN:
        return ""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_BIOS).SerialNumber"],
            capture_output=True, text=True, timeout=8, creationflags=0x08000000)  # CREATE_NO_WINDOW
        return r.stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def collect(server_host: str = "8.8.8.8", slow: bool = True) -> dict:
    ram, ram_pct = memory()
    info = {
        "hostname": platform.node(),
        "user": windows_user(),
        "display_name": display_name(),
        "ip": primary_ip(server_host),
        "mac": ":".join(f"{(uuid.getnode() >> s) & 0xff:02x}" for s in range(40, -1, -8)),
        "os": os_name(),
        "cpu": cpu_name(),
        "ram_gb": ram,
        "ram_used_pct": ram_pct,
        "uptime_h": uptime_hours(),
        "disks": disks(),
        "collected_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if slow:
        info["serial"] = serial_number()
    return info
