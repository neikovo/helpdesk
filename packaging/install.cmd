@echo off
rem IT Helpdesk - install or update the server (double-click). Parameters are passed to install.ps1.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
