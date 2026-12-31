<#
.SYNOPSIS
    Cold-start / idempotent recovery entry for the Qwen4 production control plane.
.DESCRIPTION
    Starts, in order and without restarting healthy peers:
      1. Coordinator + GateV2 (19090 / 19012 / 19000 contract)
      2. llama-swap gateway (19013 contract; zero VRAM standby, ttl=0)
      3. usage query API (19091 contract)
      4. Open WebUI (3001 contract; reuses existing launcher)

    -NoEnsureLlm starts Coordinator in LLM_STANDBY and does not load a model.
    -CoordinatorOnly starts only Coordinator+Gate (used by ensure_base_services).
    Isolated testing: pass -Config, -ProdRoot, -RecoveryDir, -Skip* switches.
#>
[CmdletBinding()]
param(
    [string]$ProdRoot = "",
    [string]$RecoveryDir = "",
    [string]$Config = "",
    [string]$Python = "",
    [int]$WaitSeconds = 120,
    [switch]$NoEnsureLlm,
    [switch]$CoordinatorOnly,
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
    Write-Output "ONE_CLICK_START: ERROR missing config $Config"
    exit 1
}
try { $cfg = Read-JsonFile $Config } catch {
    Write-Output "ONE_CLICK_START: ERROR parsing config $Config : $($_.Exception.Message)"
    exit 1
}

$apiPort = 19090
if ($cfg.service -and $cfg.service.port) { $apiPort = [int]$cfg.service.port }
$publicPort = 19000
if ($cfg.llm -and $cfg.llm.public_gate_port) { $publicPort = [int]$cfg.llm.public_gate_port }
$internalPort = 19012
if ($cfg.llm -and $cfg.llm.gate_port) { $internalPort = [int]$cfg.llm.gate_port }

$mutexName = "Local\LocalLLMManager.OneClickStart.$apiPort"
$m = Acquire-NamedMutex -Name $mutexName -WaitMs 0
if (-not $m.Acquired) {
    Write-Output "ONE_CLICK_START: SKIP another instance is running for port $apiPort"
    exit 0
}

$overall = 0
try {
    $logDir = Join-Path $ProdRoot "logs"
    if ($cfg.service -and $cfg.service.log_dir) { $logDir = [string]$cfg.service.log_dir }
    New-Item -ItemType Directory -Force -Path $logDir, (Join-Path $logDir "launchers") | Out-Null

    # ------------------------------------------------------------ 1. Coordinator + Gate
    if (-not $SkipCoordinator) {
        $apiHealthUrl = "http://127.0.0.1:$apiPort/health"
        $gateHealthUrl = "http://127.0.0.1:$publicPort/gate/health"
        $apiCheck = { param($o) return [bool]($o.ok -and $o.state -and $o.tier -and $o.llm) }
        $gateCheck = { param($o) return [bool]$o.ok }
        $coordHealthy = (Wait-HttpOk -Url $apiHealthUrl -Check $apiCheck -TimeoutSeconds 2) -and
                        (Wait-HttpOk -Url $gateHealthUrl -Check $gateCheck -TimeoutSeconds 2)
        if ($coordHealthy) {
            Write-Output "coordinator_${apiPort}_gate_${publicPort}: ALREADY_RUNNING pid=$(Get-PortOwner $apiPort)"
        } else {
            $owners = @()
            foreach ($p in @($apiPort, $publicPort, $internalPort)) {
                $o = Get-PortOwner $p
                if ($o -gt 0) { $owners += "$p=$o" }
            }
            if ($owners.Count -gt 0) {
                Write-Output "coordinator_${apiPort}_gate_${publicPort}: ERROR port occupied by unhealthy process ($($owners -join ', ')) - not killed"
                $overall = 1
            } else {
                $entry = Join-Path $RecoveryDir "run_coordinator_v2.py"
                if (-not (Test-Path -LiteralPath $entry)) {
                    Write-Output "coordinator_${apiPort}_gate_${publicPort}: ERROR missing $entry"
                    $overall = 1
                } else {
                    $outLog = Join-Path $logDir "coordinator.out.log"
                    $errLog = Join-Path $logDir "coordinator.err.log"
                    $wrapper = Join-Path $logDir "launchers\run_coordinator_$apiPort.cmd"
                    $noEnsureArg = ""
                    if ($NoEnsureLlm) { $noEnsureArg = " --no-ensure-llm" }
                    $cmd = "`"$Python`" -u -B `"$entry`" --config `"$Config`" --wait-budget 20$noEnsureArg > `"$outLog`" 2> `"$errLog`""
                    try {
                        $wrapperPid = Start-DetachedCmd -WrapperPath $wrapper -WorkingDir $RecoveryDir -CommandLine $cmd
                    } catch {
                        Write-Output "coordinator_${apiPort}_gate_${publicPort}: ERROR $($_.Exception.Message)"
                        $overall = 1
                        $wrapperPid = 0
                    }
                    if ($wrapperPid -gt 0) {
                        $wait = [Math]::Max(5, $WaitSeconds)
                        $okApi = Wait-HttpOk -Url $apiHealthUrl -Check $apiCheck -TimeoutSeconds $wait
                        $okGate = $okApi -and (Wait-HttpOk -Url $gateHealthUrl -Check $gateCheck -TimeoutSeconds 10)
                        if ($okApi -and $okGate) {
                            $pidOnPort = Get-PortOwner $apiPort
                            Write-Output "coordinator_${apiPort}_gate_${publicPort}: STARTED pid=$pidOnPort wrapper_pid=$wrapperPid"
                            if (-not $NoEnsureLlm) {
                                try {
                                    $body = '{}'
                                    $r = Invoke-WebRequest -Uri "http://127.0.0.1:$apiPort/v1/llm/idle/load" -Method Post `
                                        -ContentType "application/json" -Body $body -UseBasicParsing -TimeoutSec ([Math]::Max(60, $WaitSeconds))
                                    $jo = $r.Content | ConvertFrom-Json
                                    if (-not $jo.ok) { throw "load returned ok=false" }
                                    Write-Output "coordinator_${apiPort}_gate_${publicPort}: LLM ensured"
                                } catch {
                                    Write-Output "coordinator_${apiPort}_gate_${publicPort}: ERROR ensure LLM failed: $($_.Exception.Message)"
                                    $overall = 1
                                }
                            }
                        } else {
                            Write-Output "coordinator_${apiPort}_gate_${publicPort}: ERROR health check failed after start (see $errLog)"
                            $overall = 1
                        }
                    }
                }
            }
        }
    } else {
        Write-Output "coordinator_${apiPort}_gate_${publicPort}: skipped (-SkipCoordinator)"
    }

    if (-not $CoordinatorOnly) {
        # -------------------------------------------------------- 2. llama-swap
        if (-not $SkipLlamaSwap) {
            $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $ScriptDir "llama_swap_start.ps1") `
                -Config $Config -ProdRoot $ProdRoot -WaitSeconds ([Math]::Max(10, [Math]::Min($WaitSeconds, 30))) 2>&1
            $rc = $LASTEXITCODE
            Write-Output ($out -join "`n")
            if ($rc -ne 0) { $overall = 1 }
        } else {
            Write-Output "llama_swap: skipped (-SkipLlamaSwap)"
        }

        # -------------------------------------------------------- 3. usage API
        if (-not $SkipUsageApi) {
            $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $ScriptDir "usage_api_start.ps1") `
                -Config $Config -ProdRoot $ProdRoot -RecoveryDir $RecoveryDir -Python $Python -WaitSeconds 15 2>&1
            $rc = $LASTEXITCODE
            Write-Output ($out -join "`n")
            if ($rc -ne 0) { $overall = 1 }
        } else {
            Write-Output "usage_api: skipped (-SkipUsageApi)"
        }

        # -------------------------------------------------------- 4. Open WebUI
        if (-not $SkipOpenWebUi) {
            $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $ScriptDir "ensure_openwebui_3001.ps1") `
                -Port 3001 -WaitSeconds 90 -OpenWebuiRoot $OpenWebuiRoot -ProdRoot $ProdRoot 2>&1
            $rc = $LASTEXITCODE
            Write-Output ($out -join "`n")
            if ($rc -ne 0) { $overall = 1 }
        } else {
            Write-Output "openwebui_3001: skipped (-SkipOpenWebUi)"
        }
    }
} finally {
    Release-NamedMutex -Handle $m
}

# ---------------------------------------------------------------- U05.2 emergency floor
# Requirement: when the FULL control plane fails to come up and nothing is serving
# 19090/19000/19012, fall back to the stateless emergency gateway so the 19000
# inference entrypoint is restored first; the full Coordinator is repaired later
# (scripts\restore_full_control_plane.ps1).  Only runs when the port is closed:
# a healthy or unhealthy process already on the port is never touched.
if ($overall -ne 0 -and -not (Test-TcpOpen -Port $apiPort -TimeoutMs 400)) {
    Write-Output "ONE_CLICK_START: full start failed (exit=$overall) and port $apiPort is closed -> invoking emergency_recover.ps1"
    $emScript = Join-Path $ScriptDir "emergency_recover.ps1"
    try {
        $emOut = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $emScript `
            -ProdRoot $ProdRoot -RecoveryDir $RecoveryDir -Config $Config -Python $Python -WaitSeconds 60 2>&1
        $emRc = $LASTEXITCODE
        Write-Output (($emOut | Select-Object -Last 12) -join "`n")
        if ($emRc -eq 0 -and (Test-TcpOpen -Port $apiPort -TimeoutMs 400)) {
            Write-Output "ONE_CLICK_START: EMERGENCY_FALLBACK_ACTIVE (19000 serving via emergency_gateway; run scripts\restore_full_control_plane.ps1 to restore the full Coordinator)"
            $overall = 0
        } else {
            Write-Output "ONE_CLICK_START: EMERGENCY_FALLBACK_FAILED rc=$emRc"
        }
    } catch {
        Write-Output "ONE_CLICK_START: EMERGENCY_FALLBACK_FAILED $($_.Exception.Message)"
    }
}
exit $overall
