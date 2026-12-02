<#
  ИТ Helpdesk - инсталиране или обновяване на сървъра с една команда.

  Най-лесно: двоен клик на install.cmd (до този файл). Пита 2-3 неща (Enter приема предложението):
  име на сървъра, порт, сертификат от вашия CA или самоподписан. После сам:
    - копира програмата в C:\Program Files\ITHelpdesk (без да пипа config.toml и data\ при обновяване)
    - пише config.toml, прави/внася сертификата за HTTPS
    - инсталира и пуска Windows услугата "IT Helpdesk" с автоматичен рестарт при срив
    - отваря порта в защитната стена
    - отваря браузъра на страницата за първия администратор
  Повторно пускане на новата версия = обновяване. Премахване: install.cmd -Uninstall

  Без въпроси (за скрипт):  install.cmd -Unattended -HostName helpdesk.firma.local -Port 8443 [-Pfx C:\cert.pfx -PfxPassword ...]
#>
[CmdletBinding()]
param(
    [string]$Target = (Join-Path $env:ProgramFiles "ITHelpdesk"),
    [string]$HostName = "",
    [int]$Port = 0,
    [string]$Pfx = "",
    [string]$PfxPassword = "",
    [switch]$Unattended,
    [switch]$Uninstall,
    [switch]$NoService,
    [switch]$NoFirewall,
    [switch]$NoBrowser
)
$ErrorActionPreference = "Stop"
$ServiceName = "ITHelpdesk"
$src = $PSScriptRoot

function Say([string]$msg, [string]$color = "Gray") { Write-Host $msg -ForegroundColor $color }
function Step([string]$msg) { Write-Host ""; Write-Host "==> $msg" -ForegroundColor Cyan }
function Ask([string]$question, [string]$default) {
    if ($Unattended) { return $default }
    $a = Read-Host "$question [$default]"
    if ([string]::IsNullOrWhiteSpace($a)) { return $default }
    return $a.Trim()
}
function Finish([int]$code) {
    if (-not $Unattended) { Write-Host ""; Read-Host "Натиснете Enter за край" | Out-Null }
    exit $code
}

try {
    # ---- administrator rights (re-start elevated if needed) ----------------------------------
    $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
               ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    $needsAdmin = $Uninstall -or -not ($NoService -and $NoFirewall) -or $Target.StartsWith($env:ProgramFiles)
    if ($needsAdmin -and -not $isAdmin) {
        Say "Нужни са администраторски права - отваря се нов прозорец..." "Yellow"
        $argList = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`"")
        foreach ($kv in $PSBoundParameters.GetEnumerator()) {
            if ($kv.Value -is [switch]) { if ($kv.Value) { $argList += "-$($kv.Key)" } }
            else { $argList += "-$($kv.Key)"; $argList += "`"$($kv.Value)`"" }
        }
        Start-Process powershell.exe -Verb RunAs -ArgumentList $argList
        exit 0
    }

    $existing = Get-Service $ServiceName -ErrorAction SilentlyContinue

    # ---- uninstall ----------------------------------------------------------------------------
    if ($Uninstall) {
        Step "Премахване на услугата"
        if ($existing) {
            if ($existing.Status -ne "Stopped") { Stop-Service $ServiceName -Force; Start-Sleep 2 }
            & sc.exe delete $ServiceName | Out-Null
            Say "Услугата е премахната." "Green"
        } else { Say "Услугата не е инсталирана." }
        Get-NetFirewallRule -DisplayName "IT Helpdesk*" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
        Say "Данните остават в $Target\data - изтрийте папката ръчно, ако не ви трябват." "Yellow"
        Finish 0
    }

    if (-not (Test-Path (Join-Path $src "HelpdeskServer.exe"))) {
        throw "HelpdeskServer.exe липсва до install.ps1 - пуснете скрипта от папката HelpdeskServer."
    }
    $TargetFull = [IO.Path]::GetFullPath($Target).TrimEnd('\')
    $srcFull = [IO.Path]::GetFullPath($src).TrimEnd('\')
    $isUpdate = Test-Path (Join-Path $TargetFull "config.toml")
    Say ""
    Say "ИТ Helpdesk - $(if ($isUpdate) { 'обновяване' } else { 'инсталиране' }) в $TargetFull" "White"

    # ---- 1. stop the running service ----------------------------------------------------------
    if ($existing -and $existing.Status -ne "Stopped") {
        Step "Спиране на услугата"
        Stop-Service $ServiceName -Force
        (Get-Service $ServiceName).WaitForStatus("Stopped", [TimeSpan]::FromSeconds(30))
    }

    # ---- 2. copy the program (never config.toml or data\) -----------------------------------
    if ($srcFull -ne $TargetFull) {
        Step "Копиране на програмата"
        New-Item -ItemType Directory -Force $TargetFull | Out-Null
        & robocopy.exe $srcFull $TargetFull /E /XD data /XF config.toml /NFL /NDL /NJH /NJS /NP | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "Копирането не успя (robocopy код $LASTEXITCODE)." }
        $global:LASTEXITCODE = 0
    }
    $exe = Join-Path $TargetFull "HelpdeskServer.exe"
    $configPath = Join-Path $TargetFull "config.toml"

    # ---- 3. config.toml (first install only) --------------------------------------------------
    if (-not $isUpdate) {
        Step "Настройки"
        $fqdn = try { [System.Net.Dns]::GetHostEntry($env:COMPUTERNAME).HostName } catch { $env:COMPUTERNAME }
        if (-not $HostName) { $HostName = Ask "Име на сървъра (така ще го отварят хората)" $fqdn.ToLower() }
        if (-not $Port) { $Port = [int](Ask "Порт" "8443") }
        $config = @"
# IT Helpdesk - created by install.ps1. All options: config.example.toml
# Mail, categories, SLA, backup etc. are set in the web interface (Settings).

[server]
host = "0.0.0.0"
port = $Port
base_url = "https://$($HostName):$Port"
ssl_certfile = "data/tls/helpdesk.crt"
ssl_keyfile = "data/tls/helpdesk.key"
default_language = "bg"

[agent]
enrollment_key = ""

# Sign-in with domain accounts (AD) - fill in and set enabled = true, then restart the service:
[ldap]
enabled = false
server = "ldaps://dc01.firma.local"
domain = "firma.local"
base_dn = "DC=firma,DC=local"
agent_group_dn = ""
admin_group_dn = ""
use_ssl = true
"@
        [IO.File]::WriteAllText($configPath, $config, (New-Object System.Text.UTF8Encoding $false))
        Say "config.toml е създаден." "Green"
    } else {
        $text = Get-Content $configPath -Raw
        if ($text -match '(?m)^\s*port\s*=\s*(\d+)') { $Port = [int]$Matches[1] }
        if ($text -match '(?m)^\s*base_url\s*=\s*"https?://([^:/"]+)') { $HostName = $Matches[1] }
        Say "Запазени са config.toml и данните (порт $Port)."
    }

    # ---- 3b. data\ only for SYSTEM and Administrators ------------------------------------------------
    # Program Files is readable by every user; data\ holds the database, secret.key (signs the sign-in
    # cookies), the certificate key and backups - nobody else on the server may read them.
    $dataDir = Join-Path $TargetFull "data"
    New-Item -ItemType Directory -Force $dataDir | Out-Null
    & icacls.exe $dataDir /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" /T /C /Q | Out-Null
    if ($LASTEXITCODE) { Say "Внимание: правата на $dataDir не можаха да бъдат ограничени (icacls код $LASTEXITCODE)." "Yellow" }
    $global:LASTEXITCODE = 0

    # ---- 4. HTTPS certificate -------------------------------------------------------------------
    if (-not (Test-Path (Join-Path $TargetFull "data\tls\helpdesk.crt"))) {
        Step "Сертификат за HTTPS"
        if (-not $Pfx -and -not $Unattended) {
            $Pfx = Read-Host "Сертификат от вашия CA (.pfx) - пълен път, или Enter за самоподписан"
        }
        if ($Pfx) {
            if (-not $PfxPassword -and -not $Unattended) {
                $sec = Read-Host "Парола на .pfx файла (Enter ако няма)" -AsSecureString
                $PfxPassword = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
                    [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
            }
            & $exe import-pfx $Pfx --password $PfxPassword
            if ($LASTEXITCODE) { throw "Сертификатът не можа да бъде внесен." }
        } else {
            $ips = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
                     Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } |
                     ForEach-Object { "--ip"; $_.IPAddress })
            & $exe make-cert --host $HostName @ips
            if ($LASTEXITCODE) { throw "Сертификатът не можа да бъде създаден." }
            Say "Самоподписан сертификат: браузърите ще предупредят веднъж. За да няма предупреждение," "Yellow"
            Say "разпространете $TargetFull\data\tls\helpdesk.crt с GPO като доверен (или ползвайте сертификат от CA)." "Yellow"
        }
    }

    # ---- 5. Windows service -------------------------------------------------------------------
    if (-not $NoService) {
        Step "Windows услуга"
        if (-not $existing) {
            & $exe --startup auto install
            if ($LASTEXITCODE) { throw "Услугата не можа да бъде инсталирана." }
        } else {
            & $exe --startup auto update | Out-Null   # points the service to this folder
        }
        & sc.exe failure $ServiceName reset= 86400 actions= restart/60000/restart/60000/restart/60000 | Out-Null
        Start-Service $ServiceName
        Say "Услугата IT Helpdesk работи и ще тръгва сама при стартиране на сървъра." "Green"
    }

    # ---- 6. firewall ----------------------------------------------------------------------------
    if (-not $NoFirewall) {
        Step "Защитна стена"
        $rule = "IT Helpdesk (TCP $Port)"
        Get-NetFirewallRule -DisplayName "IT Helpdesk*" -ErrorAction SilentlyContinue |
            Where-Object { $_.DisplayName -ne $rule } | Remove-NetFirewallRule
        if (-not (Get-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue)) {
            New-NetFirewallRule -DisplayName $rule -Direction Inbound -Protocol TCP -LocalPort $Port `
                -Action Allow -Profile Domain, Private | Out-Null
        }
        Say "Порт $Port е отворен (мрежи Domain и Private)." "Green"
    }

    # ---- 7. wait until it answers -------------------------------------------------------------
    if (-not $NoService) {
        Step "Проверка"
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        [Net.ServicePointManager]::ServerCertificateValidationCallback = { $true }
        $ok = $false
        for ($i = 0; $i -lt 40 -and -not $ok; $i++) {
            try { Invoke-WebRequest "https://localhost:$Port/healthz" -UseBasicParsing -TimeoutSec 3 | Out-Null; $ok = $true }
            catch { Start-Sleep 1 }
        }
        if ($ok) { Say "Сървърът отговаря." "Green" }
        else { Say "Сървърът още не отговаря - вижте $TargetFull\data\logs\helpdesk.log" "Red" }
    }

    # ---- 8. done ----------------------------------------------------------------------------------
    $url = "https://$($HostName):$Port"
    $tokenFile = Join-Path $TargetFull "data\setup-token.txt"
    Write-Host ""
    Say "Готово." "Green"
    Say "Адрес за потребителите:  $url" "White"
    if (Test-Path $tokenFile) {
        $token = (Get-Content $tokenFile -Raw).Trim()
        Say "Първи администратор:     $url/setup?token=$token" "White"
        Say "(на самия сървър ключът не е нужен: https://localhost:$Port/setup)"
        if (-not $NoBrowser -and -not $NoService) { Start-Process "https://localhost:$Port/setup" }
    } elseif (-not $NoBrowser -and -not $NoService) {
        Start-Process "https://localhost:$Port/"
    }
    Say "Подробности: INSTALL.md (в папката на инсталатора)."
    Finish 0
}
catch {
    Write-Host ""
    Write-Host "ГРЕШКА: $($_.Exception.Message)" -ForegroundColor Red
    Finish 1
}
