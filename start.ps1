$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$logDir = Join-Path $root 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$cfgPath = Join-Path $env:USERPROFILE '.zhiban-speaker\config.json'
if ($env:ZHI_BAN_CONFIG) { $cfgPath = $env:ZHI_BAN_CONFIG }
$port = 18082
if (Test-Path $cfgPath) {
    try { $port = [int](Get-Content $cfgPath -Raw | ConvertFrom-Json).control_port } catch {}
}

$server = Join-Path $root 'server.py'
$serverNeedle = $server.ToLowerInvariant()

$existing = Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue
if ($existing) {
    foreach ($procId in ($existing.OwningProcess | Select-Object -Unique)) {
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
        if ($p -and $p.CommandLine -and $p.CommandLine.ToLowerInvariant().Contains($serverNeedle)) {
            Write-Output "Service already running PID=$procId"
            exit 0
        }
    }
    throw "Control port $port is occupied by another process; not stopping it."
}

$py = $env:ZHI_BAN_PYTHONW
if (-not $py) {
    $pw = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($pw) { $py = $pw.Source }
}
if (-not $py) {
    $py = (Get-Command python.exe -ErrorAction Stop).Source
}
if (-not (Test-Path -LiteralPath $py)) { throw "Python executable not found: $py" }
$out = Join-Path $logDir 'stdout.log'
$err = Join-Path $logDir 'stderr.log'

$proc = Start-Process -FilePath $py -ArgumentList @($server) -WindowStyle Hidden `
    -RedirectStandardOutput $out -RedirectStandardError $err -PassThru
Set-Content -Path (Join-Path $root 'server.pid') -Value $proc.Id -Encoding ascii
Write-Output "Started PID=$($proc.Id)"
Write-Output "Open http://127.0.0.1:$port/"
