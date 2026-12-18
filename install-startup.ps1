$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$startup = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup'
New-Item -ItemType Directory -Force -Path $startup | Out-Null
$lnk = Join-Path $startup 'zhiban-speaker.lnk'
$ps = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'

$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut($lnk)
$sc.TargetPath = $ps
$sc.Arguments = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + (Join-Path $root 'start.ps1') + '"'
$sc.WorkingDirectory = $root
$sc.Description = 'Zhiban Speaker local web UI'
$sc.Save()
Write-Output "Startup shortcut installed: $lnk"
Write-Output 'To disable, delete this shortcut.'
