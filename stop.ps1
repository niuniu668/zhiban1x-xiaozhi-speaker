$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$cfgPath = Join-Path $env:USERPROFILE '.zhiban-speaker\config.json'
if ($env:ZHI_BAN_CONFIG) { $cfgPath = $env:ZHI_BAN_CONFIG }
$port = 18082
if (Test-Path $cfgPath) {
    try { $port = [int](Get-Content $cfgPath -Raw | ConvertFrom-Json).control_port } catch {}
}

try {
    Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$port/api/stop" -TimeoutSec 5 | Out-Null
    Write-Output 'Stop command sent to robot'
} catch {
    Write-Output 'Service did not answer stop API (maybe already stopped)'
}

$pidFile = Join-Path $root 'server.pid'
$serverNeedle = (Join-Path $root 'server.py').ToLowerInvariant()
if (Test-Path $pidFile) {
    $procId = (Get-Content $pidFile -Raw).Trim()
    if ($procId -match '^\d+$') {
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
        if ($p -and $p.CommandLine -and $p.CommandLine.ToLowerInvariant().Contains($serverNeedle)) {
            Stop-Process -Id $procId
            Remove-Item $pidFile -Force
            Write-Output "Stopped service PID=$procId"
        } else {
            Write-Output 'PID file does not point to this service; nothing stopped'
        }
    }
}
