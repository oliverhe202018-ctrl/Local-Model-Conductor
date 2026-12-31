<#
.SYNOPSIS
    Idempotent detached launcher for llama-swap v275 (19013 production contract).
.DESCRIPTION
    Does not load any model.  Keeps ttl=0 / globalTTL=0 semantics from the
    production YAML; model lifecycle remains owned by the Coordinator.
#>
[CmdletBinding()]
param(
    [string]$Config = "",
    [string]$ProdRoot = "",
    [int]$WaitSeconds = 25
)
$ErrorActionPreference = "Continue"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $ScriptDir "launcher_common.ps1")

if (-not $ProdRoot) { $ProdRoot = Get-DefaultProdRoot }
if (-not $Config) { $Config = Join-Path $ProdRoot "config\orchestrator_prod_p2.json" }
if (-not (Test-Path -LiteralPath $Config)) {
    Write-Output "llama_swap: ERROR missing config $Config"
    exit 1
}
try { $cfg = Read-JsonFile $Config } catch {
    Write-Output "llama_swap: ERROR parsing config $Config : $($_.Exception.Message)"
    exit 1
}
if ($cfg.llm -and $cfg.llm.manage_swap -eq $false) {
    Write-Output "llama_swap: SKIP (llm.manage_swap=false)"
    exit 0
}

$port = 19013
if ($cfg.llm.gateway_port) { $port = [int]$cfg.llm.gateway_port }
$swapExe = [string]$cfg.llm.swap_exe
$swapCfg = [string]$cfg.llm.swap_config
$apiKey = [string]$cfg.llm.swap_api_key
$logDir = Join-Path $ProdRoot "logs"
if ($cfg.service -and $cfg.service.log_dir) { $logDir = [string]$cfg.service.log_dir }
$outLog = Join-Path $logDir "llama-swap.out.log"
$errLog = Join-Path $logDir "llama-swap.err.log"
if ($cfg.llm.log_out) { $outLog = [string]$cfg.llm.log_out }
if ($cfg.llm.log_err) { $errLog = [string]$cfg.llm.log_err }
New-Item -ItemType Directory -Force -Path $logDir, (Join-Path $logDir "launchers"), (Split-Path -Parent $outLog), (Split-Path -Parent $errLog) | Out-Null

$headers = @{}
if ($apiKey) {
    $headers["Authorization"] = "Bearer $apiKey"
    $headers["x-api-key"] = $apiKey
}
$healthUrl = "http://127.0.0.1:$port/v1/models"
$check = { param($o) return $true }
if (Wait-HttpOk -Url $healthUrl -Check $check -TimeoutSeconds 2 -Headers $headers) {
    Write-Output "llama_swap_${port}: ALREADY_RUNNING pid=$(Get-PortOwner $port)"
    exit 0
}
$owner = Get-PortOwner $port
if ($owner -gt 0) {
    Write-Output "llama_swap_${port}: ERROR port occupied by unhealthy pid=$owner (not killed)"
    exit 1
}
if (-not $swapExe -or -not (Test-Path -LiteralPath $swapExe)) {
    Write-Output "llama_swap_${port}: ERROR missing swap_exe $swapExe"
    exit 1
}
if (-not $swapCfg -or -not (Test-Path -LiteralPath $swapCfg)) {
    Write-Output "llama_swap_${port}: ERROR missing swap_config $swapCfg"
    exit 1
}

$swapDir = Split-Path -Parent $swapExe
$wrapper = Join-Path $logDir "launchers\run_llama_swap_$port.cmd"
$cmd = "`"$swapExe`" -config `"$swapCfg`" -listen 127.0.0.1:$port > `"$outLog`" 2> `"$errLog`""
try {
    $wrapperPid = Start-DetachedCmd -WrapperPath $wrapper -WorkingDir $swapDir -CommandLine $cmd
} catch {
    Write-Output "llama_swap_${port}: ERROR $($_.Exception.Message)"
    exit 1
}
if (Wait-HttpOk -Url $healthUrl -Check $check -TimeoutSeconds $WaitSeconds -Headers $headers) {
    $pidOnPort = Get-PortOwner $port
    Write-Output "llama_swap_${port}: STARTED pid=$pidOnPort wrapper_pid=$wrapperPid"
    exit 0
}
Write-Output "llama_swap_${port}: ERROR health check failed after start"
exit 1
