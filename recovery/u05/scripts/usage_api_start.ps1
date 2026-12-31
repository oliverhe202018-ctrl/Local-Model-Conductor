<#
.SYNOPSIS
    Idempotent launcher for the reconstructed usage query API (19091 contract).
.DESCRIPTION
    Compatible with the missing production_candidate\usage_api_start.ps1 name.
    Supports isolated ports/DB via -Config / -Port / -Db for cold-start tests.
#>
[CmdletBinding()]
param(
    [string]$Config = "",
    [string]$ProdRoot = "",
    [string]$RecoveryDir = "",
    [string]$Python = "",
    [int]$Port = 0,
    [string]$DbPath = "",
    [string]$ListenHost = "127.0.0.1",
    [int]$WaitSeconds = 12
)
$ErrorActionPreference = "Continue"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $ScriptDir "launcher_common.ps1")

if (-not $ProdRoot) { $ProdRoot = Get-DefaultProdRoot }
if (-not $RecoveryDir) { $RecoveryDir = Split-Path -Parent $ScriptDir }
$Python = Resolve-PythonExe $Python
if (-not $Config) { $Config = Join-Path $ProdRoot "config\orchestrator_prod_p2.json" }

$cfg = $null
if (Test-Path -LiteralPath $Config) {
    try { $cfg = Read-JsonFile $Config } catch { Write-Output "ERROR: cannot parse config $Config : $($_.Exception.Message)"; exit 1 }
}

if ($Port -le 0) {
    if ($cfg -and $cfg.service -and $cfg.service.usage_port) { $Port = [int]$cfg.service.usage_port }
    else { $Port = 19091 }
}
if (-not $DbPath) {
    if ($cfg -and $cfg.service -and $cfg.service.usage_db) { $DbPath = [string]$cfg.service.usage_db }
    else { $DbPath = Join-Path $ProdRoot "usage\usage.db" }
}
$LogDir = Join-Path $ProdRoot "logs"
if ($cfg -and $cfg.service -and $cfg.service.log_dir) { $LogDir = [string]$cfg.service.log_dir }
New-Item -ItemType Directory -Force -Path $LogDir, (Join-Path $LogDir "launchers") | Out-Null

$HealthUrl = "http://127.0.0.1:$Port/usage/health"
$check = { param($o) return [bool]$o.ok }
if (Wait-HttpOk -Url $HealthUrl -Check $check -TimeoutSeconds 2) {
    Write-Output "usage_api_${Port}: ALREADY_RUNNING pid=$(Get-PortOwner $Port)"
    exit 0
}
$owner = Get-PortOwner $Port
if ($owner -gt 0) {
    Write-Output "usage_api_${Port}: ERROR port occupied by unhealthy pid=$owner (not killed)"
    exit 1
}
if (-not (Test-Path -LiteralPath (Join-Path $RecoveryDir "usage_api.py"))) {
    Write-Output "usage_api_${Port}: ERROR missing usage_api.py in $RecoveryDir"
    exit 1
}

$outLog = Join-Path $LogDir "usage_api_$Port.out.log"
$errLog = Join-Path $LogDir "usage_api_$Port.err.log"
$wrapper = Join-Path $LogDir "launchers\run_usage_api_$Port.cmd"
$cmd = "`"$Python`" -u -B `"$(Join-Path $RecoveryDir 'usage_api.py')`" --host $ListenHost --port $Port --db `"$DbPath`" > `"$outLog`" 2> `"$errLog`""
try {
    $wrapperPid = Start-DetachedCmd -WrapperPath $wrapper -WorkingDir $RecoveryDir -CommandLine $cmd
} catch {
    Write-Output "usage_api_${Port}: ERROR $($_.Exception.Message)"
    exit 1
}
if (Wait-HttpOk -Url $HealthUrl -Check $check -TimeoutSeconds $WaitSeconds) {
    $pidOnPort = Get-PortOwner $Port
    Write-Output "usage_api_${Port}: STARTED pid=$pidOnPort wrapper_pid=$wrapperPid"
    exit 0
}
Write-Output "usage_api_${Port}: ERROR health check failed after start"
exit 1
