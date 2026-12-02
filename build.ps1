# Builds dist\HelpdeskAgent.exe (one file, for the PCs) and dist\HelpdeskServer\ (the server + Windows service).
# Run from the project folder:  powershell -ExecutionPolicy Bypass -File build.ps1   [-Agent] [-Server]
param([switch]$Agent, [switch]$Server)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not $Agent -and -not $Server) { $Agent = $true; $Server = $true }
$root = $PSScriptRoot
$py = Join-Path $root ".venv\Scripts\python.exe"
$icon = Join-Path $root "packaging\helpdesk.ico"

& uv pip install -q "pyinstaller>=6" "pywin32>=306" pillow pystray
& $py (Join-Path $root "packaging\make_icon.py") | Out-Null

if ($Agent) {
    Remove-Item (Join-Path $root "dist\HelpdeskAgent.exe") -ErrorAction SilentlyContinue
    & $py -m PyInstaller --noconfirm --clean --onefile --windowed --name HelpdeskAgent `
        --icon $icon --distpath (Join-Path $root dist) --workpath (Join-Path $root build\agent) `
        --specpath (Join-Path $root build) --hidden-import pystray._win32 `
        (Join-Path $root "packaging\agent_entry.py")
    if ($LASTEXITCODE) { throw "agent build failed" }
    "Agent: dist\HelpdeskAgent.exe  (put agent.toml next to it)"
}

if ($Server) {
    Remove-Item (Join-Path $root "dist\HelpdeskServer") -Recurse -ErrorAction SilentlyContinue
    $tpl = Join-Path $root "helpdesk\templates"
    $static = Join-Path $root "helpdesk\static"
    & $py -m PyInstaller --noconfirm --clean --onedir --console --name HelpdeskServer `
        --icon $icon --distpath (Join-Path $root dist) --workpath (Join-Path $root build\server) `
        --specpath (Join-Path $root build) `
        --add-data "$tpl;helpdesk\templates" --add-data "$static;helpdesk\static" `
        --hidden-import win32timezone --collect-submodules uvicorn --collect-data tzdata `
        (Join-Path $root "packaging\server_entry.py")
    if ($LASTEXITCODE) { throw "server build failed" }
    $out = Join-Path $root "dist\HelpdeskServer"
    Copy-Item (Join-Path $root config.example.toml) $out -Force
    Copy-Item (Join-Path $root "packaging\install.ps1") $out -Force   # one-step install / update
    Copy-Item (Join-Path $root "packaging\install.cmd") $out -Force
    Copy-Item (Join-Path $root "docs\INSTALL.md") (Join-Path $out "INSTALL.md") -Force
    "Server: dist\HelpdeskServer\HelpdeskServer.exe  (copy the whole folder; config.toml next to the exe)"
}
