# Template watcher: start the GuestOS setup CD with no guest-agent command.
# Install once on the golden image (scripts/install_guestos_cd_watch.ps1).
# Polls for a CD labeled GUESTOS_* and runs RUN.PS1. The claim file on the
# guest stops a later agent start from running Sysprep twice.
$ErrorActionPreference = 'Stop'
$deadline = (Get-Date).AddHours(2)
while ((Get-Date) -lt $deadline) {
    $cd = Get-CimInstance Win32_LogicalDisk -Filter "DriveType=5" |
        Where-Object { $_.VolumeName -like 'GUESTOS_*' } |
        Select-Object -First 1
    if ($cd -and (Test-Path -LiteralPath (Join-Path $cd.DeviceID 'RUN.PS1'))) {
        $token = $cd.VolumeName.Substring(8)
        $base = "C:\Windows\Temp\GuestOS-SetupCD-$token"
        if ((Test-Path -LiteralPath "$base.claim") -or (Test-Path -LiteralPath "$base.state")) {
            exit 0
        }
        $run = Join-Path $cd.DeviceID 'RUN.PS1'
        & powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File $run
        exit $LASTEXITCODE
    }
    Start-Sleep -Seconds 5
}
