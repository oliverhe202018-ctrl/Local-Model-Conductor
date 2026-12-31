# Shared helpers for U05 reconstructed launchers (Windows PowerShell 5.1+).
# Reuses the proven WMI Win32_Process.Create detached-spawn pattern from the
# existing production ensure_base_services.ps1, plus named-mutex single-flight.

$script:Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Write-Utf8NoBom {
    param([string]$Path, [string]$Text)
    $dir = Split-Path -Parent $Path
    if ($dir -and -not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
    }
    [System.IO.File]::WriteAllText($Path, $Text, $script:Utf8NoBom)
}

function Read-Utf8Text {
    param([string]$Path)
    return [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
}

function Read-JsonFile {
    param([string]$Path)
    $raw = Read-Utf8Text $Path
    return ($raw | ConvertFrom-Json)
}

function Get-DefaultProdRoot {
    # Machine-neutral default (no embedded user name).  Override with -ProdRoot.
    return (Join-Path $env:USERPROFILE "Documents\ChatGPT\qwen4\local_ai_final_production")
}

function Get-PortOwner {
    param([int]$Port)
    $c = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($c) { return [int]$c.OwningProcess }
    return 0
}

function Test-TcpOpen {
    param([int]$Port, [int]$TimeoutMs = 400)
    if ($Port -le 0) { return $false }
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutMs, $false)) { return $false }
        $client.EndConnect($iar)
        return $true
    } catch {
        return $false
    } finally {
        try { $client.Close() } catch { }
    }
}

function Wait-TcpOpen {
    param([int]$Port, [int]$TimeoutSeconds = 20)
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-TcpOpen -Port $Port -TimeoutMs 300) { return $true }
        Start-Sleep -Milliseconds 250
    }
    return $false
}

function Wait-HttpOk {
    param(
        [string]$Url,
        [scriptblock]$Check,
        [int]$TimeoutSeconds = 20,
        [hashtable]$Headers = @{}
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 4 -Headers $Headers
            if ($r.StatusCode -eq 200) {
                if ($null -eq $Check) { return $true }
                $body = $r.Content
                try { $obj = $body | ConvertFrom-Json } catch { $obj = $body }
                if (& $Check $obj) { return $true }
            }
        } catch { }
        Start-Sleep -Milliseconds 300
    }
    return $false
}

function Start-DetachedCmd {
    param(
        [string]$WrapperPath,
        [string]$WorkingDir,
        [string]$CommandLine
    )
    if (-not (Test-Path -LiteralPath $WorkingDir)) {
        New-Item -ItemType Directory -Force -Path $WorkingDir | Out-Null
    }
    $body = @(
        "@echo off",
        "chcp 65001 >nul",
        "cd /d `"$WorkingDir`"",
        $CommandLine
    ) -join "`r`n"
    Write-Utf8NoBom -Path $WrapperPath -Text ($body + "`r`n")
    $startup = New-CimInstance -ClassName Win32_ProcessStartup -Property @{ ShowWindow = [uint16]0 } -ClientOnly
    $res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine = "cmd.exe /d /c `"$WrapperPath`""
        CurrentDirectory = $WorkingDir
        ProcessStartupInformation = $startup
    }
    if ($res.ReturnValue -ne 0) {
        throw "Win32_Process.Create failed code=$($res.ReturnValue)"
    }
    return [int]$res.ProcessId
}

function Acquire-NamedMutex {
    param([string]$Name, [int]$WaitMs = 0)
    $m = New-Object System.Threading.Mutex($false, $Name)
    $acquired = $false
    try {
        $acquired = $m.WaitOne($WaitMs)
    } catch [System.Threading.AbandonedMutexException] {
        $acquired = $true
    } catch {
        $acquired = $false
    }
    return @{ Mutex = $m; Acquired = $acquired }
}

function Release-NamedMutex {
    param($Handle)
    if ($null -eq $Handle) { return }
    try {
        if ($Handle.Acquired) { $Handle.Mutex.ReleaseMutex() | Out-Null }
    } catch { }
    try { $Handle.Mutex.Dispose() } catch { }
}

function Resolve-PythonExe {
    param([string]$Requested = "")
    if ($Requested -and (Test-Path -LiteralPath $Requested)) { return $Requested }
    $candidates = @(
        "G:\tools\python\cpython-3.12-windows-x86_64-none\python.exe",
        "python.exe"
    )
    foreach ($c in $candidates) {
        if ($c -eq "python.exe") {
            $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
            if ($cmd) { return $cmd.Source }
        } elseif (Test-Path -LiteralPath $c) {
            return $c
        }
    }
    throw "Python executable not found (use -Python)"
}
