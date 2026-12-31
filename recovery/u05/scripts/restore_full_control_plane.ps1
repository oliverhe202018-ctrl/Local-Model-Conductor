<#
.SYNOPSIS
    U05.2: leave the emergency floor and restore the full Coordinator/GateV2 control plane.
.DESCRIPTION
    NEW IMPLEMENTATION (not original production source).

    Only acts when the process listening on the Coordinator API port (19090) is
    the stateless emergency_gateway.py.  It then:
      1. pauses the service watchdog briefly (watchdog_maintenance.ps1 -PauseMinutes 3)
      2. stops ONLY that emergency gateway process (never llama-swap / Seppia / Open WebUI)
      3. runs ONE_CLICK_START.ps1 -NoEnsureLlm to bring back Coordinator + GateV2
         (usage_api and Open WebUI are ensured idempotently; healthy peers untouched)
      4. verifies /health is the full Coordinator shape (no `emergency` flag)
      5. resumes the watchdog
    Exit 0 = full control plane restored (or not in emergency mode to begin with).
#>
[CmdletBinding()]
param(
    [string]$ProdRoot = "",
    [string]$RecoveryDir = "",
    [string]$Config = "",
    [string]$Python = "",
    [int]$WaitSeconds = 120
)
$ErrorActionPreference = "Continue"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $ScriptDir "launcher_common.ps1")

if (-not $ProdRoot) { $ProdRoot = Get-DefaultProdRoot }
if (-not $RecoveryDir) { $RecoveryDir = Split-Path -Parent $ScriptDir }
$Python = Resolve-PythonExe $Python
if (-not $Config) { $Config = Join-Path $ProdRoot "config\orchestrator_prod_p2.json" }
try { $cfg = Read-JsonFile $Config } catch {
    Write-Output "restore_full_control_plane: ERROR parsing config $Config : $($_.Exception.Message)"
    exit 1
}
$apiPort = 19090; if ($cfg.service -and $cfg.service.port) { $apiPort = [int]$cfg.service.port }
$publicPort = 19000; if ($cfg.llm -and $cfg.llm.public_gate_port) { $publicPort = [int]$cfg.llm.public_gate_port }

$owner = Get-PortOwner $apiPort
if ($owner -le 0) {
    Write-Output "restore_full_control_plane: port $apiPort is closed; running ONE_CLICK_START.ps1 directly"
    $cmd = "emergency_gateway.py"
} else {
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$owner" -ErrorAction SilentlyContinue
    $cmd = if ($proc) { [string]$proc.CommandLine } else { "" }
}

if ($owner -gt 0 -and $cmd -notmatch "emergency_gateway\.py") {
    Write-Output "restore_full_control_plane: NOT_IN_EMERGENCY_MODE port $apiPort owned by pid=$owner (not emergency_gateway.py); nothing to do"
    exit 0
}

$pauseFile = Join-Path $ProdRoot "watchdog_maintenance.ps1"
$paused = $false
if ($owner -gt 0 -and (Test-Path -LiteralPath $pauseFile)) {
    try {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $pauseFile -PauseMinutes 3 | Out-Null
        $paused = $true
    } catch { }
}

if ($owner -gt 0) {
    Write-Output "restore_full_control_plane: stopping emergency gateway pid=$owner on port $apiPort"
    try { Stop-Process -Id $owner -Force -ErrorAction Stop } catch { Write-Output "restore_full_control_plane: stop failed: $($_.Exception.Message)" }
    $deadline = (Get-Date).AddSeconds(15)
    while ((Get-Date) -lt $deadline -and (Test-TcpOpen -Port $apiPort -TimeoutMs 300)) { Start-Sleep -Milliseconds 300 }
}

$oneClick = Join-Path $ScriptDir "ONE_CLICK_START.ps1"
$out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $oneClick `
    -ProdRoot $ProdRoot -RecoveryDir $RecoveryDir -Config $Config -Python $Python -NoEnsureLlm -WaitSeconds $WaitSeconds 2>&1
$rc = $LASTEXITCODE
Write-Output (($out | Select-Object -Last 25) -join "`n")

$healthy = $false
$detail = ""
try {
    $r = Invoke-WebRequest -Uri "http://127.0.0.1:$apiPort/health" -UseBasicParsing -TimeoutSec 5
    $j = $r.Content | ConvertFrom-Json
    $healthy = [bool]($j.ok -and $j.state -and $j.tier -and $j.llm -and -not $j.emergency -and $j.mode -ne "emergency_gateway")
    $detail = "state=$($j.state) tier=$($j.tier.tier) loaded=$($j.llm.loaded) emergency=$($j.emergency)"
} catch { $detail = $_.Exception.Message }

if ($paused) {
    try { & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $pauseFile -Resume | Out-Null } catch { }
}

if ($healthy) {
    Write-Output "restore_full_control_plane: RESTORED_FULL_CONTROL_PLANE pid=$(Get-PortOwner $apiPort) $detail"
    exit 0
}
Write-Output "restore_full_control_plane: FAILED rc=$rc $detail"
exit 1
