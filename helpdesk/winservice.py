"""HelpdeskServer.exe: the web server as a Windows service (task 10).

Built with PyInstaller (see build.ps1). Everything lives next to the exe: config.toml, data\\.

    HelpdeskServer.exe init                      first administrator (same as `helpdesk init`)
    HelpdeskServer.exe make-cert --host NAME     self-signed HTTPS certificate
    HelpdeskServer.exe serve                     run in this console window
    HelpdeskServer.exe --startup auto install    install the Windows service (as Administrator)
    HelpdeskServer.exe start | stop | restart | remove
Logs of the service: data\\logs\\helpdesk.log
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from pathlib import Path

SERVICE_NAME = "ITHelpdesk"
SERVICE_DISPLAY = "IT Helpdesk"
SERVICE_DESCRIPTION = "IT Helpdesk - web portal, e-mail intake, SLA, monitoring"
SERVICE_COMMANDS = {"install", "update", "remove", "start", "stop", "restart", "debug"}


def app_dir() -> Path:
    return Path(sys.executable).parent if getattr(sys, "frozen", False) else Path.cwd()


def load():
    from .config import load_config
    os.chdir(app_dir())  # services start in System32
    return load_config(app_dir() / "config.toml")


def file_logging(cfg) -> None:
    logs = cfg.data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(logs / "helpdesk.log", maxBytes=5_000_000, backupCount=5,
                                             encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(h)
    root.setLevel(logging.INFO)


try:
    import servicemanager
    import win32event
    import win32service
    import win32serviceutil

    class HelpdeskService(win32serviceutil.ServiceFramework):
        _svc_name_ = SERVICE_NAME
        _svc_display_name_ = SERVICE_DISPLAY
        _svc_description_ = SERVICE_DESCRIPTION

        def __init__(self, args):
            super().__init__(args)
            self.stop_event = win32event.CreateEvent(None, 0, 0, None)
            self.server = None

        def SvcStop(self):
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
            if self.server:
                self.server.should_exit = True
            win32event.SetEvent(self.stop_event)

        def SvcDoRun(self):
            import uvicorn

            from .cli import uvicorn_config
            servicemanager.LogMsg(servicemanager.EVENTLOG_INFORMATION_TYPE, servicemanager.PYS_SERVICE_STARTED,
                                  (self._svc_name_, ""))
            try:
                cfg = load()
                file_logging(cfg)
                # no console in a service: let uvicorn log through the root logger (file)
                self.server = uvicorn.Server(uvicorn_config(cfg, log_config=None))
                self.server.run()
            except Exception:  # noqa: BLE001
                logging.exception("service failed")
                raise
except ImportError:  # not on Windows / pywin32 missing: only console mode
    HelpdeskService = None


def main(argv=None) -> None:
    argv = list(sys.argv if argv is None else argv)
    frozen = getattr(sys, "frozen", False)
    if HelpdeskService and frozen and len(argv) == 1:
        # started by the Service Control Manager
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(HelpdeskService)
        servicemanager.StartServiceCtrlDispatcher()
        return
    if HelpdeskService and len(argv) > 1 and (argv[-1] in SERVICE_COMMANDS or argv[1] == "--startup"):
        win32serviceutil.HandleCommandLine(HelpdeskService, argv=argv)
        return
    from .cli import main as cli_main
    rest = argv[1:] or ["serve"]
    if "-c" not in rest and "--config" not in rest:
        os.chdir(app_dir())
        rest = ["-c", str(app_dir() / "config.toml")] + rest
    cli_main(rest)


if __name__ == "__main__":
    main()
