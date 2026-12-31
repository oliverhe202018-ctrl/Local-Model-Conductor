<#
.SYNOPSIS
    U05.1 emergency recovery path, independent of the old Coordinator and of the
    reconstructed Coordinator/GateV2.
.DESCRIPTION
    STATUS: NEW IMPLEMENTATION in U05.1 (not original production source).

    Restores the 19000/19012/19090 entrypoints with the stateless
    emergency_gateway.py when the Coordinator is gone, WITHOUT touching any
    healthy process:
      1. llama-swap (19013)  -> started via llama_swap_start.ps1 only if closed
      2. active tier (19151) -> on-demand load via llama-swap only if closed
      3. emergency gateway   -> started only if 19090 is closed
    Never kills or restarts a process that is already listening.
    Does NOT re-enable Qwen4FinishMigration, does NOT change model/engine/ctx.
.NOTES
    The old Coordinator (pre-U05.1) is memory-only: once its process is gone it
    cannot be rolled back to "as it was".  This script is the rollback floor.
#>
[CmdletBinding()]
param(
    [string]$ProdRoot = "",
    [string]$RecoveryDir = "",
    [string]$Config = "",
    [string]$Python = "",
    [int]$WaitSeconds = 60,
    [switch]$DryRun
)
$ErrorActionPreference = "Continue"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $ScriptDir "launcher_common.ps1")

if (-not $ProdRoot) { $ProdRoot = Get-DefaultProdRoot }
if (-not $RecoveryDir) { $RecoveryDir = Split-Path -Parent $ScriptDir }
$Python = Resolve-PythonExe $Python
if (-not $Config) { $Config = Join-Path $ProdRoot "config\orchestrator_prod_p2.json" }
if (-not (Test-Path -LiteralPath $Config)) {
    Write-Output "emergency_recover: ERROR missing config $Config"
    exit 1
}
try { $cfg = Read-JsonFile $Config } catch {
    Write-Output "emergency_recover: ERROR parsing config $Config : $($_.Exception.Message)"
    exit 1
}

$apiPort = 19090; if ($cfg.service -and $cfg.service.port) { $apiPort = [int]$cfg.service.port }
$publicPort = 19000; if ($cfg.llm -and $cfg.llm.public_gate_port) { $publicPort = [int]$cfg.llm.public_gate_port }
$internalPort = 19012; if ($cfg.llm -and $cfg.llm.gate_port) { $internalPort = [int]$cfg.llm.gate_port }
$upstreamPort = 19013; if ($cfg.llm -and $cfg.llm.gateway_port) { $upstreamPort = [int]$cfg.llm.gateway_port }
$modelAlias = "local-coder"; if ($cfg.llm -and $cfg.llm.model) { $modelAlias = [string]$cfg.llm.model }
$logDir = Join-Path $ProdRoot "logs"
if ($cfg.service -and $cfg.service.log_dir) { $logDir = [string]$cfg.service.log_dir }
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

# Active tier port: prefer the tier that is already loaded, else the configured active tier.
$tierKey = "abliterated_vision256k"
if ($cfg.llm.active_tier) { $tierKey = [string]$cfg.llm.active_tier }
$tierPort = 0
if ($cfg.llm.tiers -and $cfg.llm.tiers.$tierKey -and $cfg.llm.tiers.$tierKey.upstream_port) {
    $tierPort = [int]$cfg.llm.tiers.$tierKey.upstream_port
}

$result = [ordered]@{
    ts = (Get-Date).ToString("o")
    mode = "emergency_recover"
    dry_run = [bool]$DryRun
    ports = [ordered]@{ api = $apiPort; public = $publicPort; internal = $internalPort; upstream = $upstreamPort; tier = $tierPort }
    steps = @()
    ok = $false
    note = "stateless emergency path; does not restore Coordinator state/usage/lifecycle"
}

function Add-Step([string]$Name, [string]$Action, [string]$Detail, [bool]$Ok) {
    $script:result.steps += [ordered]@{ step = $Name; action = $Action; detail = $Detail; ok = $Ok }
    Write-Output ("{0}: {1} {2}" -f $Name, $Action, $Detail)
}

# ---- 1. llama-swap (19013)
if (Test-TcpOpen -Port $upstreamPort -TimeoutMs 400) {
    Add-Step "llama_swap" "noop" "already listening pid=$(Get-PortOwner $upstreamPort)" $true
} elseif ($DryRun) {
    Add-Step "llama_swap" "would_start" "port $upstreamPort closed" $true
} else {
    $out = & (Join-Path $ScriptDir "llama_swap_start.ps1") -Config $Config -ProdRoot $ProdRoot 2>&1 | Out-String
    $up = Test-TcpOpen -Port $upstreamPort -TimeoutMs 400
    Add-Step "llama_swap" "started" ($out.Trim() -replace "\r?\n", " | ") $up
}

# ---- 2. tier on-demand load (19151) via llama-swap
if ($tierPort -gt 0 -and (Test-TcpOpen -Port $tierPort -TimeoutMs 400)) {
    Add-Step "tier" "noop" "tier $tierKey already listening on $tierPort pid=$(Get-PortOwner $tierPort)" $true
} elseif ($DryRun) {
    Add-Step "tier" "would_load" "tier $tierKey port $tierPort closed" $true
} elseif (Test-TcpOpen -Port $upstreamPort -TimeoutMs 400) {
    $apiKey = [string]$cfg.llm.swap_api_key
    $headers = @{ "Content-Type" = "application/json" }
    if ($apiKey) { $headers["Authorization"] = "Bearer $apiKey"; $headers["x-api-key"] = $apiKey }
    $body = @{ model = $modelAlias; messages = @(@{ role = "user"; content = "Reply with OK." }); max_tokens = 1; temperature = 0; stream = $false } | ConvertTo-Json -Depth 6 -Compress
    $loaded = $false
    try {
        $null = Invoke-WebRequest -Uri "http://127.0.0.1:$upstreamPort/v1/chat/completions" -Method POST -Headers $headers -Body $body -ContentType "application/json" -UseBasicParsing -TimeoutSec ($WaitSeconds + 30)
        $loaded = Wait-TcpOpen -Port $tierPort -TimeoutSeconds $WaitSeconds
    } catch {
        $loaded = Wait-TcpOpen -Port $tierPort -TimeoutSeconds 5
    }
    Add-Step "tier" "load_via_llama_swap" "tier $tierKey port $tierPort open=$loaded" $loaded
} else {
    Add-Step "tier" "skipped" "llama-swap not listening" $false
}

# ---- 3. emergency gateway on 19090/19000/19012 (only if 19090 is closed)
if (Test-TcpOpen -Port $apiPort -TimeoutMs 400) {
    Add-Step "gateway" "noop" "port $apiPort already owned by pid=$(Get-PortOwner $apiPort) (not touched)" $true
} elseif ($DryRun) {
    Add-Step "gateway" "would_start" "port $apiPort closed; would start emergency_gateway.py" $true
} else {
    $gwScript = Join-Path $RecoveryDir "emergency\emergency_gateway.py"
    if (-not (Test-Path -LiteralPath $gwScript)) {
        Add-Step "gateway" "error" "missing $gwScript" $false
    } else {
        $wrapper = Join-Path $logDir "launchers\run_emergency_gateway.cmd"
        $cmd = "`"$Python`" -B `"$gwScript`" --config `"$Config`" --log-dir `"$logDir`" >> `"$logDir\emergency_gateway.out.log`" 2>&1"
        $wrapperPid = Start-DetachedCmd -WrapperPath $wrapper -WorkingDir $RecoveryDir -CommandLine $cmd
        $up = Wait-TcpOpen -Port $apiPort -TimeoutSeconds 20
        $pub = Wait-TcpOpen -Port $publicPort -TimeoutSeconds 10
        $int = Wait-TcpOpen -Port $internalPort -TimeoutSeconds 10
        Add-Step "gateway" "started_emergency" "wrapper_pid=$wrapperPid api=$up public=$pub internal=$int" ($up -and $pub -and $int)
    }
}

$allOk = $true
foreach ($s in $result.steps) { if (-not $s.ok) { $allOk = $false } }
$result.ok = $allOk
$result.final = [ordered]@{
    api_open = (Test-TcpOpen -Port $apiPort -TimeoutMs 300)
    public_open = (Test-TcpOpen -Port $publicPort -TimeoutMs 300)
    internal_open = (Test-TcpOpen -Port $internalPort -TimeoutMs 300)
    upstream_open = (Test-TcpOpen -Port $upstreamPort -TimeoutMs 300)
    tier_open = if ($tierPort -gt 0) { Test-TcpOpen -Port $tierPort -TimeoutMs 300 } else { $false }
}
$line = ($result | ConvertTo-Json -Depth 8 -Compress)
Add-Content -LiteralPath (Join-Path $logDir "emergency_recover.jsonl") -Value $line -Encoding UTF8
Write-Output $line
if ($allOk) { exit 0 } else { exit 1 }
