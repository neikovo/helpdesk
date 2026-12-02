"""Desktop agent: tray icon + "Подай ИТ заявка" window. Sends system info and an optional screenshot.

Config (first found): --config, agent.toml next to the program, %ProgramData%\\HelpdeskAgent\\agent.toml
    server_url = "http://helpdesk.corp.local:8080"
    enrollment_key = "..."
The device token is kept in %LOCALAPPDATA%\\HelpdeskAgent\\device.json.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import queue
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from pathlib import Path

from . import sysinfo
from .i18n import _, get_lang, set_lang

APP = "HelpdeskAgent"
HEARTBEAT_SECONDS = 15 * 60


def program_dir() -> Path:
    return Path(sys.executable).parent if getattr(sys, "frozen", False) else Path.cwd()


def state_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    p = Path(base) / APP
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_agent_config(path: str | None) -> dict:
    candidates = [Path(path)] if path else [
        program_dir() / "agent.toml",
        Path(os.environ.get("ProgramData", "C:/ProgramData")) / APP / "agent.toml",
    ]
    for c in candidates:
        if c.exists():
            return tomllib.loads(c.read_text(encoding="utf-8-sig"))
    raise SystemExit("Няма agent.toml (server_url, enrollment_key). Търсено в: " + ", ".join(map(str, candidates)))


class Client:
    def __init__(self, server_url: str, enrollment_key: str):
        self.base = server_url.rstrip("/")
        self.key = enrollment_key
        self.state_file = state_dir() / "device.json"
        self.token = None
        if self.state_file.exists():
            try:
                st = json.loads(self.state_file.read_text(encoding="utf-8"))
                if st.get("server") == self.base:
                    self.token = st.get("token")
            except ValueError:
                pass

    @property
    def host(self) -> str:
        return urllib.parse.urlparse(self.base).hostname or "8.8.8.8"

    def _req(self, method: str, path: str, data: bytes | None = None, ctype: str | None = None,
             auth: bool = True, timeout: int = 20, headers: dict | None = None) -> dict:
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers or {})
        if ctype:
            req.add_header("Content-Type", ctype)
        if auth and self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def _json(self, method, path, obj, auth=True):
        return self._req(method, path, json.dumps(obj).encode(), "application/json", auth)

    def ensure_enrolled(self) -> None:
        if self.token:
            return
        info = sysinfo.collect(self.host, slow=True)
        res = self._json("POST", "/api/agent/enroll",
                         {"enrollment_key": self.key, "hostname": info["hostname"], "info": info}, auth=False)
        self.token = res["device_token"]
        self.state_file.write_text(json.dumps({"server": self.base, "token": self.token}), encoding="utf-8")

    def call(self, fn):
        """Run fn(); on 401 re-enrol once (device removed on the server) and retry."""
        self.ensure_enrolled()
        try:
            return fn()
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise
            self.token = None
            self.ensure_enrolled()
            return fn()

    def config(self) -> dict:
        return self.call(lambda: self._req("GET", "/api/agent/config?" + urllib.parse.urlencode({"lang": get_lang()})))

    def heartbeat(self) -> None:
        info = sysinfo.collect(self.host, slow=False)
        self.call(lambda: self._json("POST", "/api/agent/heartbeat", {"info": info}))

    @property
    def user_token(self) -> str:
        """Secret of this Windows profile (kept in %LOCALAPPDATA%, which other users cannot read).
        Tickets are tagged with it, and only this profile can list them in "My requests"."""
        f = state_dir() / "user.json"
        try:
            tok = json.loads(f.read_text(encoding="utf-8")).get("token", "")
        except (OSError, ValueError):
            tok = ""
        if len(tok) < 20:
            import secrets
            tok = secrets.token_urlsafe(32)
            f.write_text(json.dumps({"token": tok}), encoding="utf-8")
        return tok

    def my_tickets(self, username: str) -> list[dict]:
        q = urllib.parse.urlencode({"username": username, "lang": get_lang()})
        return self.call(lambda: self._req("GET", f"/api/agent/tickets?{q}",
                                           headers={"X-User-Token": self.user_token}))["tickets"]

    def submit(self, fields: dict, screenshot_png: bytes | None) -> dict:
        fields = {**fields, "user_token": self.user_token}
        boundary = uuid.uuid4().hex
        buf = io.BytesIO()
        for k, v in fields.items():
            buf.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n".encode())
            buf.write(str(v).encode("utf-8") + b"\r\n")
        if screenshot_png:
            buf.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"screenshot\"; "
                      f"filename=\"screenshot.png\"\r\nContent-Type: image/png\r\n\r\n".encode())
            buf.write(screenshot_png + b"\r\n")
        buf.write(f"--{boundary}--\r\n".encode())
        body = buf.getvalue()
        return self.call(lambda: self._req("POST", "/api/agent/tickets", body,
                                           f"multipart/form-data; boundary={boundary}", timeout=60))


def grab_screen() -> bytes | None:
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab(all_screens=True)
        img.thumbnail((2560, 2560))
        out = io.BytesIO()
        img.save(out, "PNG", optimize=True)
        return out.getvalue()
    except Exception:  # noqa: BLE001
        return None


# ---- GUI -----------------------------------------------------------------------------------

class AgentUI:
    def __init__(self, client: Client):
        import tkinter as tk
        self.tk = tk
        self.client = client
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(_("ИТ Helpdesk"))
        self.jobs: queue.Queue = queue.Queue()
        self.cfg_cache: dict | None = None
        self.root.after(200, self._pump)

    def _pump(self):
        try:
            while True:
                self.jobs.get_nowait()()
        except queue.Empty:
            pass
        self.root.after(200, self._pump)

    def post(self, fn):
        """Thread-safe: schedule fn on the Tk thread."""
        self.jobs.put(fn)

    def _server_cfg(self) -> dict:
        if self.cfg_cache is None:
            try:
                self.cfg_cache = self.client.config()
            except Exception:  # noqa: BLE001
                self.cfg_cache = {"categories": ["Друго"], "category_labels": [_("Друго")],
                                  "priorities": [{"id": "P3", "name": _("Нормален")}]}
        return self.cfg_cache

    def open_form(self):
        from tkinter import messagebox, ttk
        tk = self.tk
        shot = grab_screen()  # before our window covers the screen
        info = sysinfo.collect(self.client.host, slow=False)  # serial no. goes in at enrolment
        scfg = self._server_cfg()

        w = tk.Toplevel(self.root)
        w.title(_("Подай ИТ заявка"))
        w.geometry("560x600")
        w.attributes("-topmost", True)
        w.after(500, lambda: w.attributes("-topmost", False))
        frm = ttk.Frame(w, padding=14)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text=_("Подай заявка към ИТ"), font=("Segoe UI", 14, "bold")).pack(anchor="w")
        ttk.Label(frm, text=f"{info['display_name'] or info['user']} · {info['hostname']} · {info['ip']}",
                  foreground="#667085").pack(anchor="w", pady=(0, 8))

        ttk.Label(frm, text=_("Кратко описание *")).pack(anchor="w")
        subj = ttk.Entry(frm)
        subj.pack(fill="x")
        subj.focus_set()
        ttk.Label(frm, text=_("Подробности")).pack(anchor="w", pady=(8, 0))
        desc = tk.Text(frm, height=9, wrap="word", font=("Segoe UI", 10))
        desc.pack(fill="both", expand=True)

        row = ttk.Frame(frm)
        row.pack(fill="x", pady=(8, 0))
        ttk.Label(row, text=_("Категория")).grid(row=0, column=0, sticky="w")
        ttk.Label(row, text=_("Спешност")).grid(row=0, column=1, sticky="w", padx=(10, 0))
        cat_values = scfg["categories"]
        cat_labels = scfg.get("category_labels") or cat_values
        cat = ttk.Combobox(row, values=cat_labels, state="readonly")
        cat.set(cat_labels[-1])
        cat.grid(row=1, column=0, sticky="ew")
        pr_vals = [f"{p['id']} - {p['name']}" for p in scfg["priorities"]]
        pr = ttk.Combobox(row, values=pr_vals, state="readonly")
        pr.set(next((v for v in pr_vals if v.startswith("P3")), pr_vals[0]))
        pr.grid(row=1, column=1, sticky="ew", padx=(10, 0))
        row.columnconfigure(0, weight=1)
        row.columnconfigure(1, weight=1)

        row2 = ttk.Frame(frm)
        row2.pack(fill="x", pady=(8, 0))
        ttk.Label(row2, text=_("Телефон за връзка")).grid(row=0, column=0, sticky="w")
        ttk.Label(row2, text=_("Имейл")).grid(row=0, column=1, sticky="w", padx=(10, 0))
        phone = ttk.Entry(row2)
        phone.grid(row=1, column=0, sticky="ew")
        email = ttk.Entry(row2)
        email.insert(0, sysinfo.upn_email())
        email.grid(row=1, column=1, sticky="ew", padx=(10, 0))
        row2.columnconfigure(0, weight=1)
        row2.columnconfigure(1, weight=1)

        attach = tk.BooleanVar(value=shot is not None)
        cb = ttk.Checkbutton(frm, text=_("Приложи снимка на екрана"), variable=attach)
        cb.pack(anchor="w", pady=(8, 0))
        if shot is None:
            cb.state(["disabled"])
        ttk.Label(frm, text=_("Към заявката автоматично се добавят името на компютъра, IP, ОС и хардуер."),
                  foreground="#667085", font=("Segoe UI", 8)).pack(anchor="w")

        btns = ttk.Frame(frm)
        btns.pack(fill="x", pady=(12, 0))
        send = ttk.Button(btns, text=_("Изпрати"))
        send.pack(side="right")
        ttk.Button(btns, text=_("Отказ"), command=w.destroy).pack(side="right", padx=6)

        def do_send():
            if not subj.get().strip():
                messagebox.showwarning(_("ИТ Helpdesk"), _("Моля, опишете накратко проблема."), parent=w)
                return
            send.state(["disabled"])
            fields = {
                "subject": subj.get().strip(), "description": desc.get("1.0", "end").strip(),
                "category": cat_values[cat_labels.index(cat.get())] if cat.get() in cat_labels else "",
                "priority": pr.get().split(" ")[0], "lang": get_lang(),
                "username": info["user"], "display_name": info["display_name"],
                "email": email.get().strip(), "phone": phone.get().strip(),
                "info": json.dumps(info, ensure_ascii=False),
            }
            png = shot if attach.get() else None

            def worker():
                try:
                    res = self.client.submit(fields, png)
                    msg = (_("Заявката е приета под номер {n}.").format(n=res["number"]) + "\n"
                           + _("ИТ отделът ще се свърже с вас."))
                    self.post(lambda: (w.destroy(), messagebox.showinfo(_("ИТ Helpdesk"), msg)))
                except Exception as e:  # noqa: BLE001
                    # capture now: `e` is unbound once the except block ends, before the lambda runs
                    err = (f"{_('Неуспешно изпращане:')}\n{e}\n\n"
                           f"{_('Опитайте отново или се обадете на ИТ.')}")
                    self.post(lambda: (send.state(["!disabled"]),
                                       messagebox.showerror(_("ИТ Helpdesk"), err, parent=w)))
            threading.Thread(target=worker, daemon=True).start()

        send.configure(command=do_send)
        w.bind("<Control-Return>", lambda _e: do_send())

    def open_list(self):
        from tkinter import messagebox, ttk
        tk = self.tk
        user = sysinfo.windows_user()
        try:
            rows = self.client.my_tickets(user)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror(_("ИТ Helpdesk"), _("Няма връзка със сървъра:") + f"\n{e}")
            return
        w = tk.Toplevel(self.root)
        w.title(_("Моите ИТ заявки"))
        w.geometry("640x360")
        tv = ttk.Treeview(w, columns=("n", "s", "st", "u"), show="headings")
        for col, txt, width in (("n", _("Номер"), 90), ("s", _("Тема"), 300), ("st", _("Статус"), 110), ("u", _("Обновена"), 120)):
            tv.heading(col, text=txt)
            tv.column(col, width=width, anchor="w")
        for r in rows:
            tv.insert("", "end", iid=str(r["id"]), values=(r["number"], r["subject"], r["status_label"], r["updated"]))
        tv.pack(fill="both", expand=True, padx=8, pady=8)
        base = self.client.base

        def open_web(_e=None):
            sel = tv.selection()
            webbrowser.open(f"{base}/tickets/{sel[0]}" if sel else base)
        tv.bind("<Double-1>", open_web)
        ttk.Button(w, text=_("Отвори в браузъра"), command=open_web).pack(pady=(0, 8))
        if not rows:
            ttk.Label(w, text=_("Нямате заявки, подадени от този компютър.\nВсички заявки се виждат в портала.")).place(relx=0.5, rely=0.4, anchor="center")

    def run(self):
        self.root.mainloop()


def make_icon_image():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((2, 2, 62, 62), fill=(31, 95, 191, 255))
    d.rectangle((28, 14, 36, 40), fill="white")
    d.rectangle((28, 45, 36, 52), fill="white")
    return img


def heartbeat_loop(client: Client):
    while True:
        try:
            client.heartbeat()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(HEARTBEAT_SECONDS)


def main(argv=None):
    p = argparse.ArgumentParser(prog="helpdesk-agent")
    p.add_argument("--config")
    p.add_argument("--tray", action="store_true", help="работи в системния трей (за автоматичен старт)")
    p.add_argument("--list", action="store_true", help="покажи моите заявки")
    p.add_argument("--info", action="store_true", help="отпечатай събраната информация и излез")
    p.add_argument("--info-file", help="запиши събраната информация в този файл и излез")
    args = p.parse_args(argv)
    if args.info_file:  # for scripts / checks: write the collected data and exit, no window
        Path(args.info_file).write_text(json.dumps(sysinfo.collect(), ensure_ascii=False, indent=2), encoding="utf-8")
        return
    if args.info:
        text = json.dumps(sysinfo.collect(), ensure_ascii=False, indent=2)
        if sys.stdout is not None:
            print(text)
        else:  # the .exe has no console: save to a file and open it
            out = state_dir() / "info.json"
            out.write_text(text, encoding="utf-8")
            os.startfile(out)  # noqa: S606 (opens in the default viewer)
        return
    cfg = load_agent_config(args.config)
    set_lang(cfg.get("language"))  # "bg" | "en"; empty = Windows display language
    client = Client(cfg["server_url"], cfg.get("enrollment_key", ""))
    ui = AgentUI(client)

    if not args.tray:
        if args.list:
            ui.open_list()
        else:
            ui.open_form()
        # quit when the last window closes
        def check():
            if not ui.root.winfo_children():
                ui.root.quit()
            else:
                ui.root.after(500, check)
        ui.root.after(1000, check)
        ui.run()
        return

    threading.Thread(target=heartbeat_loop, args=(client,), daemon=True).start()
    try:
        import pystray
    except ImportError:
        raise SystemExit("За --tray е нужен pystray (pip install pystray pillow)")
    icon = pystray.Icon(APP, make_icon_image(), _("ИТ Helpdesk"), menu=pystray.Menu(
        pystray.MenuItem(_("Подай ИТ заявка"), lambda: ui.post(ui.open_form), default=True),
        pystray.MenuItem(_("Моите заявки"), lambda: ui.post(ui.open_list)),
        pystray.MenuItem(_("Отвори портала"), lambda: webbrowser.open(client.base)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(_("Изход"), lambda: (icon.stop(), ui.post(ui.root.quit))),
    ))
    icon.run_detached()
    ui.run()


if __name__ == "__main__":
    main()
