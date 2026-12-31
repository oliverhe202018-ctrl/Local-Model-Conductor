<#
.SYNOPSIS
    Idempotent Open WebUI launcher.  Reuses the existing production launcher
    E:\openwebui_prod\launch_open_webui.ps1 when targeting port 3001; falls back
    to bootstrap_serve.py for isolated ports or when the launcher is absent.
#>
[CmdletBinding()]
param(
    [int]$Port = 3001,
    [int]$WaitSeconds = 90,
    [string]$OpenWebuiRoot = "E:\openwebui_prod",
    [string]$ProdRoot = ""
)
$ErrorActionPreference = "Continue"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $ScriptDir "launcher_common.ps1")

if (-not $ProdRoot) { $ProdRoot = Get-DefaultProdRoot }
$healthUrl = "http://127.0.0.1:$Port/health"
$check = {
    param($o)
    if ($o -is [string]) { return $false }
    return [bool]$o.status
}
if (Wait-HttpOk -Url $healthUrl -Check $check -TimeoutSeconds 2) {
    Write-Output "openwebui_${Port}: ALREADY_RUNNING pid=$(Get-PortOwner $Port)"
    exit 0
}
$owner = Get-PortOwner $Port
if ($owner -gt 0) {
    Write-Output "openwebui_${Port}: ERROR port occupied by unhealthy pid=$owner (not killed)"
    exit 1
}

$existingLauncher = Join-Path $OpenWebuiRoot "launch_open_webui.ps1"
if ($Port -eq 3001 -and (Test-Path -LiteralPath $existingLauncher)) {
    try {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $existingLauncher | Out-Null
    } catch {
        Write-Output "openwebui_${Port}: ERROR invoking existing launcher: $($_.Exception.Message)"
        exit 1
    }
    if (Wait-HttpOk -Url $healthUrl -Check $check -TimeoutSeconds $WaitSeconds) {
        Write-Output "openwebui_${Port}: STARTED via existing launch_open_webui.ps1 pid=$(Get-PortOwner $Port)"
        exit 0
    }
    Write-Output "openwebui_${Port}: ERROR health check failed after existing launcher"
    exit 1
}

$venvPy = Join-Path $OpenWebuiRoot "venv\Scripts\python.exe"
$boot = Join-Path $OpenWebuiRoot "bootstrap_serve.py"
if (-not (Test-Path -LiteralPath $venvPy) -or -not (Test-Path -LiteralPath $boot)) {
    Write-Output "openwebui_${Port}: ERROR missing $venvPy or $boot"
    exit 1
}
$logDir = Join-Path $OpenWebuiRoot "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$stdout = Join-Path $logDir "uvicorn_stdout.log"
$stderr = Join-Path $logDir "uvicorn_stderr.log"
try {
    $proc = Start-Process -FilePath $venvPy -ArgumentList @($boot, "--host", "127.0.0.1", "--port", "$Port") `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr
} catch {
    Write-Output "openwebui_${Port}: ERROR $($_.Exception.Message)"
    exit 1
}
if (Wait-HttpOk -Url $healthUrl -Check $check -TimeoutSeconds $WaitSeconds) {
    Write-Output "openwebui_${Port}: STARTED pid=$($proc.Id)"
    exit 0
}
Write-Output "openwebui_${Port}: ERROR health check failed after start"
exit 1
