<#
.SYNOPSIS
    Parameterized reconstruction of production ensure_base_services.ps1.
.DESCRIPTION
    Ensures the four always-on base services independently and idempotently:
      Coordinator+Gate, llama-swap, usage_api, Open WebUI.
    Uses a named mutex keyed by the configured Coordinator port so isolated
    tests and production invocations cannot race each other.

    Healthy services are never restarted.  Unhealthy port owners are reported
    and never killed.  Long-lived processes are spawned detached via WMI.
#>
[CmdletBinding()]
param(
    [string]$ProdRoot = "",
    [string]$RecoveryDir = "",
    [string]$Config = "",
    [string]$Python = "",
    [int]$WaitSeconds = 120,
    [switch]$NoEnsureLlm,
    [switch]$SkipCoordinator,
    [switch]$SkipLlamaSwap,
    [switch]$SkipUsageApi,
    [switch]$SkipOpenWebUi,
    [string]$OpenWebuiRoot = "E:\openwebui_prod"
)
$ErrorActionPreference = "Continue"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $ScriptDir "launcher_common.ps1")

if (-not $ProdRoot) { $ProdRoot = Get-DefaultProdRoot }
if (-not $RecoveryDir) { $RecoveryDir = Split-Path -Parent $ScriptDir }
$Python = Resolve-PythonExe $Python
if (-not $Config) { $Config = Join-Path $ProdRoot "config\orchestrator_prod_p2.json" }
if (-not (Test-Path -LiteralPath $Config)) {
    Write-Output "ensure_base_services: ERROR missing config $Config"
    exit 1
}
try { $cfg = Read-JsonFile $Config } catch {
    Write-Output "ensure_base_services: ERROR parsing config $Config : $($_.Exception.Message)"
    exit 1
}

$apiPort = 19090
if ($cfg.service -and $cfg.service.port) { $apiPort = [int]$cfg.service.port }
$publicPort = 19000
if ($cfg.llm -and $cfg.llm.public_gate_port) { $publicPort = [int]$cfg.llm.public_gate_port }
$internalPort = 19012
if ($cfg.llm -and $cfg.llm.gate_port) { $internalPort = [int]$cfg.llm.gate_port }
$usagePort = 19091
if ($cfg.service -and $cfg.service.usage_port) { $usagePort = [int]$cfg.service.usage_port }

$mutexName = "Local\LocalLLMManager.EnsureBaseServices.$apiPort"
$m = Acquire-NamedMutex -Name $mutexName -WaitMs 0
if (-not $m.Acquired) {
    Write-Output "SKIP: another ensure_base_services instance is already running for port $apiPort"
    exit 0
}

$logDir = Join-Path $ProdRoot "logs"
if ($cfg.service -and $cfg.service.log_dir) { $logDir = [string]$cfg.service.log_dir }
$baseLogDir = Join-Path $logDir "base_services"
New-Item -ItemType Directory -Force -Path $baseLogDir | Out-Null
$lines = New-Object System.Collections.Generic.List[string]
$overall = 0

function Write-LogLine([string]$Text) {
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Text
    Write-Output $Text
    $lines.Add($line) | Out-Null
}

function Test-CoordHealth {
    $apiCheck = { param($o) return [bool]($o.ok -and $o.state -and $o.tier -and $o.llm) }
    $gateCheck = { param($o) return [bool]$o.ok }
    return (Wait-HttpOk -Url "http://127.0.0.1:$apiPort/health" -Check $apiCheck -TimeoutSeconds 2) -and
           (Wait-HttpOk -Url "http://127.0.0.1:$publicPort/gate/health" -Check $gateCheck -TimeoutSeconds 2)
}

try {
    Write-LogLine "=== ensure_base_services start (api=$apiPort public=$publicPort usage=$usagePort) ==="

    # 1. Coordinator + Gate
    $coordOk = $true
    if (-not $SkipCoordinator) {
        $coordOk = Test-CoordHealth
        if ($coordOk) {
            Write-LogLine "coordinator_${apiPort}_gate_${publicPort}: ALREADY_RUNNING"
        } else {
            $oneClick = Join-Path $ScriptDir "ONE_CLICK_START.ps1"
            try {
                $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $oneClick `
                    -ProdRoot $ProdRoot -RecoveryDir $RecoveryDir -Config $Config -Python $Python `
                    -CoordinatorOnly -NoEnsureLlm -WaitSeconds $WaitSeconds 2>&1
                $rc = $LASTEXITCODE
                $coordOk = Test-CoordHealth
                $emergencyActive = [bool](($out -join "`n") -match "EMERGENCY_FALLBACK_ACTIVE")
                if ($coordOk -and $emergencyActive) {
                    Write-LogLine "coordinator_${apiPort}_gate_${publicPort}: EMERGENCY_FALLBACK_ACTIVE (19000 served by emergency_gateway; full Coordinator down, run restore_full_control_plane.ps1)"
                } elseif ($coordOk) {
                    Write-LogLine "coordinator_${apiPort}_gate_${publicPort}: STARTED_OK"
                } else {
                    Write-LogLine "coordinator_${apiPort}_gate_${publicPort}: ERROR start failed rc=$rc $($out -join ' | ')"
                    $overall = 1
                }
            } catch {
                $coordOk = $false
                Write-LogLine "coordinator_${apiPort}_gate_${publicPort}: ERROR $($_.Exception.Message)"
                $overall = 1
            }
        }
    } else {
        Write-LogLine "coordinator_${apiPort}_gate_${publicPort}: skipped (-SkipCoordinator)"
    }

    # 2. llama-swap
    $swapOk = $true
    if (-not $SkipLlamaSwap) {
        $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $ScriptDir "llama_swap_start.ps1") `
            -Config $Config -ProdRoot $ProdRoot -WaitSeconds ([Math]::Max(10, [Math]::Min($WaitSeconds, 30))) 2>&1
        $rc = $LASTEXITCODE
        $swapOk = ($rc -eq 0)
        Write-LogLine (($out -join " | "))
        if (-not $swapOk) { $overall = 1 }
    } else {
        Write-LogLine "llama_swap: skipped (-SkipLlamaSwap)"
    }

    # 3. usage API
    $usageOk = $true
    if (-not $SkipUsageApi) {
        $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $ScriptDir "usage_api_start.ps1") `
            -Config $Config -ProdRoot $ProdRoot -RecoveryDir $RecoveryDir -Python $Python -WaitSeconds 15 2>&1
        $rc = $LASTEXITCODE
        $usageOk = ($rc -eq 0)
        Write-LogLine (($out -join " | "))
        if (-not $usageOk) { $overall = 1 }
    } else {
        Write-LogLine "usage_api: skipped (-SkipUsageApi)"
    }

    # 4. Open WebUI
    $owuiOk = $true
    if (-not $SkipOpenWebUi) {
        $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $ScriptDir "ensure_openwebui_3001.ps1") `
            -Port 3001 -WaitSeconds 90 -OpenWebuiRoot $OpenWebuiRoot -ProdRoot $ProdRoot 2>&1
        $rc = $LASTEXITCODE
        $owuiOk = ($rc -eq 0)
        Write-LogLine (($out -join " | "))
        if (-not $owuiOk) { $overall = 1 }
    } else {
        Write-LogLine "openwebui_3001: skipped (-SkipOpenWebUi)"
    }

    Write-LogLine "=== ensure_base_services done coordinator=$coordOk swap=$swapOk usage=$usageOk openwebui=$owuiOk exit=$overall ==="
    try { Write-Utf8NoBom -Path (Join-Path $baseLogDir "latest.log") -Text (($lines -join "`r`n") + "`r`n") } catch { }
    try {
        $summary = "[{0}] coord={1} swap={2} usage={3} owui={4} exit={5}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $coordOk, $swapOk, $usageOk, $owuiOk, $overall
        Add-Content -LiteralPath (Join-Path $baseLogDir "watchdog.log") -Value $summary -Encoding UTF8
    } catch { }
} finally {
    Release-NamedMutex -Handle $m
}

# ---------------------------------------------------------------- U05.2 emergency floor
# Last line of defence when the delegated start still left 19090 closed.
if ($overall -ne 0 -and -not $SkipCoordinator -and -not (Test-TcpOpen -Port $apiPort -TimeoutMs 400)) {
    Write-Output "ensure_base_services: port $apiPort still closed -> invoking emergency_recover.ps1"
    try {
        $emOut = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $ScriptDir "emergency_recover.ps1") `
            -ProdRoot $ProdRoot -RecoveryDir $RecoveryDir -Config $Config -Python $Python -WaitSeconds 60 2>&1
        $emRc = $LASTEXITCODE
        Write-Output (($emOut | Select-Object -Last 12) -join "`n")
        if ($emRc -eq 0 -and (Test-TcpOpen -Port $apiPort -TimeoutMs 400)) {
            Write-Output "ensure_base_services: EMERGENCY_FALLBACK_ACTIVE (19000 serving via emergency_gateway)"
            $overall = 0
        } else {
            Write-Output "ensure_base_services: EMERGENCY_FALLBACK_FAILED rc=$emRc"
        }
    } catch {
        Write-Output "ensure_base_services: EMERGENCY_FALLBACK_FAILED $($_.Exception.Message)"
    }
}
exit $overall
