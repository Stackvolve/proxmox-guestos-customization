# Install the GuestOS CD watcher on a Windows golden image.
# Run as Administrator on the template before converting it.
#   powershell -NoProfile -ExecutionPolicy Bypass -File install_guestos_cd_watch.ps1
# GuestOS-CdWatch.ps1 may sit next to this script, or in the repo layout.
$ErrorActionPreference = 'Stop'
$src = @(
    (Join-Path $PSScriptRoot 'GuestOS-CdWatch.ps1'),
    (Join-Path $PSScriptRoot '..\app\templates\sysprep\GuestOS-CdWatch.ps1')
) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $src) { throw 'GuestOS-CdWatch.ps1 not found next to this installer or in the repo' }
$dst = 'C:\Windows\System32\GuestOS-CdWatch.ps1'
Copy-Item -LiteralPath $src -Destination $dst -Force

$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument (
    '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $dst + '"')
$startup = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 3) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'GuestOS-CdWatch' -Action $action -Trigger $startup `
    -Principal $principal -Settings $settings -Force | Out-Null
Write-Output 'GuestOS-CdWatch installed. Convert the VM to a template after shutdown.'
