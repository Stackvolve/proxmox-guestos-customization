# Post-Sysprep configuration applied by GuestOS-Setup (SYSTEM AtStartup task).
# Launcher: C:\Windows\System32\GuestOS-FirstLogon.cmd (extracts SetupPs1B64).
#
# NOTE: this file is NOT autoescaped by Jinja (it is not HTML/XML). Every value
# interpolated below is validated server-side before rendering:
#   * IPv4 addresses, an integer prefix length and a DNS list (network),
#   * a MAC address (adapter selection),
#   * domain-join credentials are passed as a Base64-encoded JSON blob so no
#     credential bytes are ever interpolated into PowerShell syntax.
# Do not add unvalidated fields.

$ErrorActionPreference = 'Stop'

$pagefileLetter = $null

New-Item -ItemType Directory -Force -Path 'C:\ProgramData\GuestOS' | Out-Null
try {
    Start-Transcript -Path 'C:\ProgramData\GuestOS\setup.log' -Append | Out-Null
} catch {}

# SetupComplete.cmd must NOT invoke this script as the primary runner. After a
# successful run (or intentional reboot for pagefile/domain), skip heavy work.
function Test-GuestOsAlreadyDone {
    if (Test-Path -LiteralPath 'C:\ProgramData\GuestOS\setup.done') { return $true }
    if (Test-Path -LiteralPath 'C:\Windows\GuestOS\setup.done') { return $true }
    try {
        $st = (Get-ItemProperty -Path 'HKLM:\SOFTWARE\GuestOS' -Name SetupStatus -ErrorAction Stop).SetupStatus
        if ([string]$st -eq 'done') { return $true }
    } catch {}
    return $false
}
function Test-GuestOsPendingReboot {
    if (Test-Path -LiteralPath 'C:\ProgramData\GuestOS\setup.pending_reboot') { return $true }
    if (Test-Path -LiteralPath 'C:\Windows\GuestOS\setup.pending_reboot') { return $true }
    try {
        $st = (Get-ItemProperty -Path 'HKLM:\SOFTWARE\GuestOS' -Name SetupStatus -ErrorAction Stop).SetupStatus
        if ([string]$st -eq 'pending_reboot') { return $true }
    } catch {}
    return $false
}
if (Test-GuestOsAlreadyDone) {
    Write-Output "setup.ps1: setup already completed -- skipping."
    try { Stop-Transcript | Out-Null } catch {}
    exit 0
}

function Test-GuestOsRunningAsSystem {
    try {
        return ([Security.Principal.WindowsIdentity]::GetCurrent().User.Value -eq 'S-1-5-18')
    } catch {
        return $false
    }
}

function Invoke-GuestOsSessionEnd {
    # SYSTEM AtStartup has no interactive desktop to log off; leave the login screen.
    if (Test-GuestOsRunningAsSystem) {
        Write-Output "setup.ps1: SYSTEM runner finished; leaving login screen."
        return
    }
    Write-Output "setup.ps1: Logging off interactive session to end at lock screen."
    shutdown /l /f
}

# Overlapping invocations: first writer wins the lock.
# SetupComplete must NOT run this script as primary (specialize can delete
# ProgramData\GuestOS after SetupComplete returns). Take over when the lock
# owner PID is gone or the lock is older than 15 minutes.
$lockPath = 'C:\ProgramData\GuestOS\setup.lock'
function Test-GuestOsSetupLockStale {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return $true }
    $owner = $null
    try { $owner = [int]((Get-Content -LiteralPath $Path -ErrorAction Stop | Select-Object -First 1).Trim()) } catch {}
    if ($owner -and $owner -gt 0) {
        try {
            $proc = Get-Process -Id $owner -ErrorAction Stop
            if ($proc) { return $false }
        } catch {
            return $true
        }
    }
    $ageMin = ((Get-Date) - (Get-Item -LiteralPath $Path).LastWriteTime).TotalMinutes
    return ($ageMin -ge 15)
}
function Write-GuestOsSetupMarker {
    param(
        [ValidateSet('done','failed','pending_reboot')][string]$Status,
        [string]$Detail = 'ok'
    )
    New-Item -ItemType Directory -Force -Path 'C:\ProgramData\GuestOS' | Out-Null
    New-Item -ItemType Directory -Force -Path 'C:\Windows\GuestOS' | Out-Null
    $reg = 'HKLM:\SOFTWARE\GuestOS'
    if (-not (Test-Path -LiteralPath $reg)) {
        New-Item -Path $reg -Force | Out-Null
    }
    Set-ItemProperty -Path $reg -Name SetupStatus -Value $Status -ErrorAction SilentlyContinue
    Set-ItemProperty -Path $reg -Name SetupDetail -Value $Detail -ErrorAction SilentlyContinue
    Set-ItemProperty -Path $reg -Name SetupUtc -Value ((Get-Date).ToUniversalTime().ToString('o')) -ErrorAction SilentlyContinue
    # Durable join path for verify/logs. Keep across pending_reboot → done.
    if ($Detail -eq 'already-joined') {
        Set-ItemProperty -Path $reg -Name SetupJoinMethod -Value 'odj' -ErrorAction SilentlyContinue
    } elseif ($Detail -eq 'domain-join') {
        Set-ItemProperty -Path $reg -Name SetupJoinMethod -Value 'add-computer' -ErrorAction SilentlyContinue
    }
    if ($Status -eq 'done') {
        $Detail | Set-Content -Path 'C:\ProgramData\GuestOS\setup.done' -Encoding ASCII
        $Detail | Set-Content -Path 'C:\Windows\GuestOS\setup.done' -Encoding ASCII
        Remove-Item -LiteralPath 'C:\ProgramData\GuestOS\setup.failed' -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath 'C:\Windows\GuestOS\setup.failed' -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath 'C:\ProgramData\GuestOS\setup.pending_reboot' -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath 'C:\Windows\GuestOS\setup.pending_reboot' -Force -ErrorAction SilentlyContinue
    } elseif ($Status -eq 'pending_reboot') {
        $Detail | Set-Content -Path 'C:\ProgramData\GuestOS\setup.pending_reboot' -Encoding ASCII
        $Detail | Set-Content -Path 'C:\Windows\GuestOS\setup.pending_reboot' -Encoding ASCII
        Remove-Item -LiteralPath 'C:\ProgramData\GuestOS\setup.done' -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath 'C:\Windows\GuestOS\setup.done' -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath 'C:\ProgramData\GuestOS\setup.failed' -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath 'C:\Windows\GuestOS\setup.failed' -Force -ErrorAction SilentlyContinue
    } else {
        $Detail | Set-Content -Path 'C:\ProgramData\GuestOS\setup.failed' -Encoding ASCII
        $Detail | Set-Content -Path 'C:\Windows\GuestOS\setup.failed' -Encoding ASCII
        Remove-Item -LiteralPath 'C:\ProgramData\GuestOS\setup.pending_reboot' -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath 'C:\Windows\GuestOS\setup.pending_reboot' -Force -ErrorAction SilentlyContinue
    }
}
function Clear-GuestOsWinlogonSecrets {
    # Scrub any leftover AutoLogon plaintext (should be absent with the SYSTEM runner).
    try {
        $winlogon = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
        Set-ItemProperty -Path $winlogon -Name AutoAdminLogon -Value '0' -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $winlogon -Name AutoLogonCount -Value 0 -Type DWord -ErrorAction SilentlyContinue
        Remove-ItemProperty -Path $winlogon -Name DefaultPassword -ErrorAction SilentlyContinue
        Remove-ItemProperty -Path $winlogon -Name ForceAutoLogon -ErrorAction SilentlyContinue
        Remove-ItemProperty -Path $winlogon -Name AutoLogonSID -ErrorAction SilentlyContinue
        # Win11 OOBE queues a first sign-in for the account it created
        # (GuestOSOobe). Once that account is removed, a stale DefaultUserName
        # makes LogonUI show "The user name or password is incorrect."
        $du = (Get-ItemProperty -Path $winlogon -Name DefaultUserName -ErrorAction SilentlyContinue).DefaultUserName
        if ($du -and -not (Get-LocalUser -Name $du -ErrorAction SilentlyContinue)) {
            Set-ItemProperty -Path $winlogon -Name DefaultUserName -Value 'Administrator' -ErrorAction SilentlyContinue
        }
    } catch {}
}
function Restore-GuestOsStorePolicy {
    # Undo the pre-Sysprep Store-app guard (app/appx_guard.py): put the Store
    # AutoDownload policy back to what the template had. Idempotent.
    $mark = 'HKLM:\SOFTWARE\GuestOSAppxGuard'
    if (-not (Test-Path $mark)) { return }
    $policy = 'HKLM:\SOFTWARE\Policies\Microsoft\WindowsStore'
    try {
        $prev = [string](Get-ItemProperty -Path $mark -ErrorAction Stop).PrevAutoDownload
        if ([string]::IsNullOrEmpty($prev) -or $prev -eq 'absent') {
            Remove-ItemProperty -Path $policy -Name AutoDownload -ErrorAction SilentlyContinue
            if ((Test-Path $policy) -and -not (Get-Item -Path $policy).Property -and
                -not (Get-ChildItem -Path $policy -ErrorAction SilentlyContinue)) {
                Remove-Item -Path $policy -Force -ErrorAction SilentlyContinue
            }
        } else {
            if (-not (Test-Path $policy)) { New-Item -Path $policy -Force | Out-Null }
            Set-ItemProperty -Path $policy -Name AutoDownload -Value ([int]$prev) -Type DWord
        }
        Remove-Item -Path $mark -Recurse -Force -ErrorAction SilentlyContinue
        Write-Output "setup.ps1: Store auto-update policy restored (AutoDownload was $prev)."
    } catch {
        Write-Output "setup.ps1: Store policy restore warning: $($_.Exception.Message)"
    }
}
function Remove-GuestOsOobeProfiles([int]$Attempts = 1) {
    # OOBE accounts' profiles (folder + ProfileList entry). Matched by path, so
    # it also works after the account is gone. A profile that was just signed
    # out can stay loaded for a while: retry, and run again after the reboot.
    for ($i = 1; $i -le $Attempts; $i++) {
        $left = @(Get-CimInstance Win32_UserProfile -ErrorAction SilentlyContinue |
            Where-Object { -not $_.Special -and $_.LocalPath -match '\\(defaultuser\d+|GuestOSOobe)$' })
        if ($left.Count -eq 0) { return }
        foreach ($prof in $left) {
            try {
                $prof | Remove-CimInstance -ErrorAction Stop
                Write-Output "setup.ps1: Removed OOBE profile $($prof.LocalPath)."
            } catch {
                Write-Output "setup.ps1: OOBE profile $($prof.LocalPath) busy (attempt $i/$Attempts): $($_.Exception.Message)"
            }
        }
        if ($i -lt $Attempts) { Start-Sleep -Seconds 10 }
    }
}
function Disable-GuestOsUserOobe {
    # Machine OOBE can already be complete while the first real logon still
    # starts CloudExperienceHost (LaunchUserOobe / FRX). That User OOBE pass
    # then logs the session off, so the operator has to sign in twice.
    # LaunchUserOOBE=0 skips that first-logon experience.
    # Defined here so the pending_reboot early-exit path can call it: that
    # path exits before later function definitions in this script.
    try {
        $oobe = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\OOBE'
        if (-not (Test-Path -LiteralPath $oobe)) {
            New-Item -Path $oobe -Force | Out-Null
        }
        Set-ItemProperty -Path $oobe -Name LaunchUserOOBE -Value 0 -Type DWord -ErrorAction Stop
        Write-Output "setup.ps1: User OOBE skipped for the first sign-in (LaunchUserOOBE=0)."
    } catch {
        Write-Output "setup.ps1: Could not skip User OOBE: $($_.Exception.Message)"
    }
}
function Invoke-GuestOsHidden([string]$CommandLine) {
    # wscript.exe is a Windows-subsystem host; Run style 0 creates no console.
    $vbs = 'C:\Windows\System32\GuestOS-RunHidden.vbs'
    $wscript = Join-Path $env:SystemRoot 'System32\wscript.exe'
    if ((Test-Path -LiteralPath $vbs) -and (Test-Path -LiteralPath $wscript)) {
        $p = Start-Process -FilePath $wscript -ArgumentList @('//B', '//nologo', $vbs, $CommandLine) -Wait -PassThru -WindowStyle Hidden
        return $p.ExitCode
    }
    cmd.exe /c $CommandLine | Out-Null
    return $LASTEXITCODE
}
function Get-GuestOsMachineSid {
    try {
        $acct = Get-CimInstance Win32_UserAccount -Filter "LocalAccount=True" -ErrorAction Stop |
            Where-Object { $_.SID -like 'S-1-5-21-*-500' } |
            Select-Object -First 1
        if ($acct -and $acct.SID) {
            return ([string]$acct.SID -replace '-500$', '')
        }
    } catch {}
    try {
        $admin = Get-LocalUser -ErrorAction Stop |
            Where-Object { $_.SID.Value -like 'S-1-5-21-*-500' } |
            Select-Object -First 1
        if ($admin) { return ($admin.SID.Value -replace '-500$', '') }
    } catch {}
    return ''
}
function Reset-GuestOsRecycleBin {
    param([string]$Letter)
    # After Format-Volume, drive-letter reassignment, or Sysprep SID change,
    # Explorer often reports a corrupted Recycle Bin ($RECYCLE.BIN). Drop it;
    # Windows recreates a clean one.
    $Letter = $Letter.Substring(0, 1).ToUpper()
    $path = ('{0}:\{1}' -f $Letter, '$RECYCLE.BIN')
    try {
        if (Test-Path -LiteralPath $path) {
            Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction Stop
            Write-Output "setup.ps1: Reset Recycle Bin on ${Letter}:"
        }
    } catch {
        Write-Output "setup.ps1: Recycle Bin reset skipped on ${Letter}:: $($_.Exception.Message)"
    }
}
function Test-GuestOsRecycleBinCorrupted {
    param([string]$Letter = 'C')
    $Letter = $Letter.Substring(0, 1).ToUpper()
    $path = ('{0}:\{1}' -f $Letter, '$RECYCLE.BIN')
    if (-not (Test-Path -LiteralPath $path)) { return $false }
    $machineSid = Get-GuestOsMachineSid
    try {
        $children = @(Get-ChildItem -LiteralPath $path -Force -ErrorAction Stop)
    } catch {
        return $true
    }
    foreach ($child in $children) {
        if (-not $child.PSIsContainer) { continue }
        $name = [string]$child.Name
        $ini = Join-Path $child.FullName 'desktop.ini'
        if ($name -eq 'S-1-5-18') {
            if (-not (Test-Path -LiteralPath $ini)) { return $true }
            continue
        }
        if ($name -like 'S-1-5-21-*') {
            if ($machineSid -and ($name -notlike ($machineSid + '-*'))) { return $true }
            if (-not (Test-Path -LiteralPath $ini)) { return $true }
        }
    }
    return $false
}
function Repair-GuestOsSystemRecycleBinIfCorrupt {
    if (Test-GuestOsRecycleBinCorrupted -Letter 'C') {
        Write-Output "setup.ps1: C: Recycle Bin is corrupted; resetting."
        Reset-GuestOsRecycleBin -Letter 'C'
    }
}
function Ensure-GuestOsSetupTask {
    # Leave / re-register GuestOS-Setup so AtStartup re-runs after pending_reboot.
    try {
        $existing = Get-ScheduledTask -TaskName 'GuestOS-Setup' -ErrorAction SilentlyContinue
        if (-not $existing) {
            $reg = 'C:\Windows\System32\GuestOS-RegisterSetup.cmd'
            if (Test-Path -LiteralPath $reg) {
                Invoke-GuestOsHidden $reg | Out-Null
            }
        } else {
            Enable-ScheduledTask -TaskName 'GuestOS-Setup' -ErrorAction SilentlyContinue | Out-Null
        }
        Write-Output "setup.ps1: GuestOS-Setup task left enabled for post-reboot run."
    } catch {
        Write-Output "setup.ps1: Ensure-GuestOsSetupTask warning: $($_.Exception.Message)"
    }
}
function Disable-GuestOsSetupTask {
    try {
        Unregister-ScheduledTask -TaskName 'GuestOS-Setup' -Confirm:$false -ErrorAction SilentlyContinue
        Write-Output "setup.ps1: Unregistered GuestOS-Setup scheduled task."
    } catch {
        Write-Output "setup.ps1: Disable-GuestOsSetupTask warning: $($_.Exception.Message)"
    }
}
function Scrub-GuestOsSetupArtifacts {
    # Remove durable setup.ps1 (may contain domain_join_b64). Keep SetupPs1B64
    # until final done so the AtStartup task can re-run after pending_reboot.
    try {
        Remove-ItemProperty -Path 'HKLM:\SOFTWARE\GuestOS' -Name SetupPs1B64 -ErrorAction SilentlyContinue
    } catch {}
    Remove-Item -LiteralPath 'C:\GuestOS\setup.ps1' -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath 'C:\Windows\Temp\GuestOS-setup.ps1' -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath "$env:TEMP\GuestOS-setup.ps1" -Force -ErrorAction SilentlyContinue
    if ($PSCommandPath) {
        Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
    }
    # The 2.13.0 release candidates offered a template task that ran any CD labeled
    # GUESTOS_* as SYSTEM. It must not stay in a finished VM.
    Unregister-ScheduledTask -TaskName 'GuestOS-CdWatch' -Confirm:$false -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath 'C:\Windows\System32\GuestOS-CdWatch.ps1' -Force -ErrorAction SilentlyContinue
}
function Wait-GuestOsNetworkReady {
    param([int]$TimeoutSeconds = 300)
    Write-Output "setup.ps1: Waiting for non-link-local IPv4 (up to ${TimeoutSeconds}s)..."
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $ips = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object {
                $_.IPAddress -and
                $_.IPAddress -notlike '127.*' -and
                $_.IPAddress -notlike '169.254.*'
            } |
            Select-Object -ExpandProperty IPAddress)
        if ($ips.Count -gt 0) {
            Write-Output "setup.ps1: network ready ($($ips[0]))."
            return
        }
        Start-Sleep -Seconds 5
    }
    Write-Output "setup.ps1: network wait timed out; continuing anyway."
}
# After an intentional pagefile/domain/agent-pin reboot, finalize done and exit (no re-run).
if (Test-GuestOsPendingReboot) {
    Write-Output "setup.ps1: pending_reboot observed -- marking setup done."
    Repair-GuestOsSystemRecycleBinIfCorrupt
    Remove-GuestOsOobeProfiles -Attempts 3
    Restore-GuestOsStorePolicy
    Disable-GuestOsUserOobe
    Write-GuestOsSetupMarker -Status done -Detail 'ok-after-reboot'
    Scrub-GuestOsSetupArtifacts
    Disable-GuestOsSetupTask
    Clear-GuestOsWinlogonSecrets
    try { Stop-Transcript | Out-Null } catch {}
    Invoke-GuestOsSessionEnd
    exit 0
}
if (Test-Path -LiteralPath $lockPath) {
    if (-not (Test-GuestOsSetupLockStale -Path $lockPath)) {
        Write-Output "setup.ps1: setup.lock held by live process -- exiting."
        try { Stop-Transcript | Out-Null } catch {}
        exit 0
    }
    Write-Output "setup.ps1: Removing stale setup.lock."
    Remove-Item -LiteralPath $lockPath -Force -ErrorAction SilentlyContinue
}
try {
    $fs = [System.IO.File]::Open($lockPath, 'CreateNew', 'Write', 'None')
    $bytes = [System.Text.Encoding]::ASCII.GetBytes("$PID`n")
    $fs.Write($bytes, 0, $bytes.Length)
    $fs.Close()
} catch {
    Write-Output "setup.ps1: setup.lock race -- another instance won; exiting."
    try { Stop-Transcript | Out-Null } catch {}
    exit 0
}

try {

{% if nics is defined and nics and not (nics | selectattr('use_dhcp') | list) %}
Write-Output "setup.ps1: static plan; skipping network-ready wait."
{% else %}
Wait-GuestOsNetworkReady
{% endif %}

{% if manage_disks and disk_plan_b64 %}
# --- Disk reconcile (optional) --------------------------------------------
# Runs BEFORE network so a DHCP renew failure cannot skip volumes/pagefile.
# Plan arrives as Base64(JSON) so serials/letters are never shell-interpolated
# as free text beyond the validated blob.
Write-Output "setup.ps1: Starting disk reconcile."
$diskPlan = ConvertFrom-Json ([System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{{ disk_plan_b64 }}')))

function Get-GuestOsDiskBySerial([string]$Serial) {
    Get-Disk | Where-Object {
        $_.SerialNumber -and ($_.SerialNumber.Trim() -eq $Serial)
    } | Select-Object -First 1
}

function Set-GuestOsDiskOnline {
    param($Disk, [int]$Retries = 5)
    if (-not $Disk) { return $null }
    $num = [int]$Disk.Number
    for ($i = 0; $i -lt $Retries; $i++) {
        $Disk = Get-Disk -Number $num -ErrorAction Stop
        $needOnline = [bool]$Disk.IsOffline -or ([string]$Disk.OperationalStatus -ne 'Online')
        $needRw = [bool]$Disk.IsReadOnly
        if (-not $needOnline -and -not $needRw) {
            return $Disk
        }
        # Write-Host (not Write-Output) so log lines are not mixed into the return value.
        Write-Host "setup.ps1: Bringing disk $num online (offline=$($Disk.IsOffline) status=$($Disk.OperationalStatus) readonly=$($Disk.IsReadOnly) attempt=$($i + 1))."
        try {
            if ($needOnline) {
                Set-Disk -Number $num -IsOffline $false -ErrorAction Stop
            }
            if ($needRw -or $needOnline) {
                Set-Disk -Number $num -IsReadOnly $false -ErrorAction SilentlyContinue
            }
        } catch {
            Write-Host "setup.ps1: Set-Disk online failed for disk ${num}: $($_.Exception.Message)"
        }
        Start-Sleep -Seconds 2
    }
    return (Get-Disk -Number $num -ErrorAction SilentlyContinue)
}

function Wait-GuestOsDiskBySerial([string]$Serial, [int]$TimeoutSec = 120) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    do {
        $disk = Get-GuestOsDiskBySerial $Serial
        if ($disk) {
            # New virtio disks often appear Offline until explicitly brought online.
            return (Set-GuestOsDiskOnline -Disk $disk)
        }
        Start-Sleep -Seconds 5
        # Rescan so newly attached virtio disks show SerialNumber.
        try { Update-HostStorageCache -ErrorAction SilentlyContinue } catch {}
        try { Get-Disk | Out-Null } catch {}
        # Opportunistically online any still-offline disks so serials/partitions appear.
        Get-Disk -ErrorAction SilentlyContinue | Where-Object { $_.IsOffline -or $_.IsReadOnly } | ForEach-Object {
            try { Set-GuestOsDiskOnline -Disk $_ | Out-Null } catch {}
        }
    } while ((Get-Date) -lt $deadline)
    return $null
}

function Clear-GuestOsDriveLetter([string]$Letter) {
    # Free the target letter from ANY volume (CD-ROM, leftover data, etc.).
    $L = $Letter.Substring(0, 1).ToUpper()
    Get-Volume -ErrorAction SilentlyContinue | Where-Object {
        $_.DriveLetter -and ($_.DriveLetter.ToString().ToUpper() -eq $L)
    } | ForEach-Object {
        Write-Output "setup.ps1: Freeing drive ${L}: ('$($_.FileSystemLabel)' type=$($_.DriveType))."
        Invoke-GuestOsHidden "cmd.exe /c mountvol ${L}: /d" | Out-Null
    }
}

function Ensure-GuestOsVolume {
    param(
        $Disk,
        [string]$Letter,
        [string]$Label,
        [bool]$Reformat,
        [bool]$Extend
    )
    $Disk = Set-GuestOsDiskOnline -Disk $Disk
    if (-not $Disk) { throw "Disk object missing after online attempt." }
    if ($Disk.IsOffline -or [string]$Disk.OperationalStatus -ne 'Online') {
        throw "Disk $($Disk.Number) is still offline after online attempts."
    }
    $Letter = $Letter.Substring(0, 1).ToUpper()
    Clear-GuestOsDriveLetter -Letter $Letter

    $part = Get-Partition -DiskNumber $Disk.Number -ErrorAction SilentlyContinue |
        Where-Object { $_.Type -ne 'Reserved' -and $_.Type -ne 'System' -and $_.Size -gt 1MB } |
        Sort-Object Size -Descending |
        Select-Object -First 1

    if (-not $part -or $Reformat) {
        if ($part -and $Reformat) {
            Write-Output "setup.ps1: Reformatting disk $($Disk.Number) as requested."
            Clear-Disk -Number $Disk.Number -RemoveData -Confirm:$false -ErrorAction SilentlyContinue
            $Disk = Get-Disk -Number $Disk.Number
        }
        if ($Disk.PartitionStyle -eq 'Raw') {
            Initialize-Disk -Number $Disk.Number -PartitionStyle GPT -ErrorAction Stop
        }
        # Create without a letter first, then assign -- avoids races with CD-ROM letters.
        $part = New-Partition -DiskNumber $Disk.Number -UseMaximumSize -ErrorAction Stop
        Set-Partition -DiskNumber $Disk.Number -PartitionNumber $part.PartitionNumber -NewDriveLetter $Letter[0] -ErrorAction Stop
        Format-Volume -DriveLetter $Letter[0] -FileSystem NTFS -NewFileSystemLabel $Label -Confirm:$false -ErrorAction Stop | Out-Null
        Write-Output "setup.ps1: Initialized disk $($Disk.Number) as ${Letter}:"
    } else {
        if (-not $part.DriveLetter) {
            Set-Partition -DiskNumber $Disk.Number -PartitionNumber $part.PartitionNumber -NewDriveLetter $Letter[0] -ErrorAction Stop
            $part = Get-Partition -DiskNumber $Disk.Number -PartitionNumber $part.PartitionNumber
        } elseif ($part.DriveLetter.ToString().ToUpper() -ne $Letter) {
            try {
                Remove-PartitionAccessPath -DiskNumber $Disk.Number -PartitionNumber $part.PartitionNumber -AccessPath ($part.DriveLetter.ToString() + ':') -ErrorAction SilentlyContinue
            } catch {}
            Clear-GuestOsDriveLetter -Letter $Letter
            Set-Partition -DiskNumber $Disk.Number -PartitionNumber $part.PartitionNumber -NewDriveLetter $Letter[0] -ErrorAction Stop
            $part = Get-Partition -DiskNumber $Disk.Number -PartitionNumber $part.PartitionNumber
        }
        if ($Extend) {
            try {
                $supported = Get-PartitionSupportedSize -DiskNumber $Disk.Number -PartitionNumber $part.PartitionNumber -ErrorAction Stop
                if ($supported.SizeMax -gt $part.Size) {
                    Resize-Partition -DiskNumber $Disk.Number -PartitionNumber $part.PartitionNumber -Size $supported.SizeMax -ErrorAction Stop
                    Write-Output "setup.ps1: Extended partition on disk $($Disk.Number)."
                }
            } catch {
                Write-Output "setup.ps1: Extend skipped on disk $($Disk.Number): $($_.Exception.Message)"
            }
        }
    }
    Reset-GuestOsRecycleBin -Letter $Letter
    return (Get-Partition -DiskNumber $Disk.Number -ErrorAction SilentlyContinue |
        Where-Object { $_.DriveLetter } | Select-Object -First 1)
}

$pagefileLetter = $null
foreach ($d in $diskPlan) {
    $role = [string]$d.role
    $serial = [string]$d.serial
    $letter = [string]$d.drive_letter
    $label = if ($d.label) { [string]$d.label } else { $role }
    $reformat = [bool]$d.reformat
    $extend = [bool]$d.extend
    Write-Output "setup.ps1: Disk role=$role serial=$serial letter=$letter"
    $disk = Wait-GuestOsDiskBySerial $serial -TimeoutSec 120
    if (-not $disk) {
        throw "Disk serial $serial not found after wait."
    }
    $disk = Set-GuestOsDiskOnline -Disk $disk
    if (-not $disk -or $disk.IsOffline -or [string]$disk.OperationalStatus -ne 'Online') {
        throw "Disk serial $serial could not be brought online."
    }
    if ($role -eq 'os') {
        # Extend C: if the PVE boot disk was grown.
        try {
            $cPart = Get-Partition -DriveLetter C -ErrorAction Stop
            if ($extend) {
                $supported = Get-PartitionSupportedSize -DiskNumber $cPart.DiskNumber -PartitionNumber $cPart.PartitionNumber
                if ($supported.SizeMax -gt $cPart.Size) {
                    Resize-Partition -DiskNumber $cPart.DiskNumber -PartitionNumber $cPart.PartitionNumber -Size $supported.SizeMax -ErrorAction Stop
                    Write-Output "setup.ps1: Extended OS volume C:."
                }
            }
        } catch {
            Write-Output "setup.ps1: OS extend skipped: $($_.Exception.Message)"
        }
        continue
    }
    try {
        $null = Ensure-GuestOsVolume -Disk $disk -Letter $letter -Label $label -Reformat $reformat -Extend $extend
        if ($role -eq 'pagefile' -and [bool]$d.ensure_pagefile) {
            $pagefileLetter = $letter.ToUpper()
        }
    } catch {
        throw "Disk role=$role failed: $($_.Exception.Message)"
    }
}

if ($pagefileLetter) {
    # Prefer registry over Win32_PageFileSetting/CIM: on Server 2019 under SetupComplete,
    # Set-CimInstance AutomaticManagedPagefile has been observed to abort the whole script
    # with no catch (process dies right after "Configuring pagefile").
    Write-Output "setup.ps1: Configuring pagefile on ${pagefileLetter}: via registry."
    try {
        $path = "${pagefileLetter}:\pagefile.sys"
        $mm = 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management'
        # Size from plan when available (min_size_gb), else 2048-8192.
        $maxMb = 8192
        foreach ($d in @($diskPlan)) {
            if ([string]$d.role -eq 'pagefile' -and $d.min_size_gb) {
                $maxMb = [Math]::Max(2048, ([int]$d.min_size_gb) * 1024)
            }
        }
        $minMb = [Math]::Min(2048, $maxMb)
        # Disable automatic pagefile management, then pin a single path.
        Set-ItemProperty -Path $mm -Name 'PagingFiles' -Value @("$path $minMb $maxMb") -Type MultiString -ErrorAction Stop
        try {
            Set-ItemProperty -Path $mm -Name 'AutomaticManagedPagefile' -Value 0 -ErrorAction SilentlyContinue
        } catch {}
        # Remove leftover pagefile.sys from other fixed volumes (old template paging disk).
        Get-Volume -ErrorAction SilentlyContinue | Where-Object {
            $_.DriveLetter -and ($_.DriveType -eq 'Fixed') -and
            ($_.DriveLetter.ToString().ToUpper() -ne $pagefileLetter.ToUpper())
        } | ForEach-Object {
            $other = ($_.DriveLetter.ToString().ToUpper() + ':\pagefile.sys')
            if (Test-Path -LiteralPath $other) {
                Write-Output "setup.ps1: Removing stale pagefile at $other"
                try {
                    attrib -s -h $other 2>$null
                    Remove-Item -LiteralPath $other -Force -ErrorAction Stop
                } catch {
                    Write-Output "setup.ps1: Could not remove $other : $($_.Exception.Message)"
                }
            }
        }
        Write-Output "setup.ps1: Pagefile set to $path $minMb-$maxMb (takes effect after reboot)."
    } catch {
        throw "Pagefile configuration failed: $($_.Exception.Message)"
    }
}
Write-Output "setup.ps1: Disk reconcile complete."
{% endif %}
Repair-GuestOsSystemRecycleBinIfCorrupt

# --- Network (one or more NICs from validated Base64 JSON) -----------------
# Each entry: mac, dhcp, ip, prefix, gateway, dns[], ipv6, ip6, prefix6, gw6
$nicsBlob = '{{ nics_b64 }}'
$nics = @(ConvertFrom-Json ([System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($nicsBlob))))
if (-not $nics -or $nics.Count -lt 1) {
    throw "No NIC configuration was provided to setup.ps1."
}

function Get-GuestOsAdapterByMac {
    param([string]$MacColon)
    $norm = ($MacColon -replace ':', '-').ToUpper()
    $adapter = $null
    if ($norm) {
        $adapter = Get-NetAdapter -Physical | Where-Object { $_.MacAddress.ToUpper() -eq $norm } | Select-Object -First 1
    }
    if (-not $adapter) {
        $adapter = Get-NetAdapter -Physical | Sort-Object ifIndex | Select-Object -First 1
    }
    return $adapter
}

function Set-GuestOsNicConfig {
    param($Nic, $Adapter)
    if (-not $Adapter) { throw "No physical network adapter found for NIC config." }
    $ifIndex = $Adapter.ifIndex
    Write-Output "setup.ps1: Using adapter '$($Adapter.Name)' (ifIndex $ifIndex, MAC $($Adapter.MacAddress))."

    if ($Nic.dhcp) {
        Get-NetIPAddress -InterfaceIndex $ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.IPAddress -notlike '127.*' -and $_.PrefixOrigin -eq 'Manual' } |
            ForEach-Object {
                Remove-NetIPAddress -InterfaceIndex $ifIndex -IPAddress $_.IPAddress -Confirm:$false -ErrorAction SilentlyContinue
            }
        Get-NetRoute -InterfaceIndex $ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.DestinationPrefix -eq '0.0.0.0/0' -and $_.NextHop -ne '0.0.0.0' } |
            ForEach-Object {
                if ($_.Protocol -eq 'NetMgmt' -or $_.Protocol -eq 'Local') {
                    Remove-NetRoute -InterfaceIndex $ifIndex -DestinationPrefix $_.DestinationPrefix -Confirm:$false -ErrorAction SilentlyContinue
                }
            }
        Write-Output "setup.ps1: Enabling DHCP on ifIndex $ifIndex."
        Set-NetIPInterface -InterfaceIndex $ifIndex -Dhcp Enabled
        $dns = @($Nic.dns)
        if ($dns.Count -gt 0) {
            Set-DnsClientServerAddress -InterfaceIndex $ifIndex -ServerAddresses $dns
        } else {
            Set-DnsClientServerAddress -InterfaceIndex $ifIndex -ResetServerAddresses
        }
        Write-Output "setup.ps1: Renewing DHCP lease on '$($Adapter.Name)' (60s timeout)."
        $renewLog = 'C:\ProgramData\GuestOS\dhcprenew.txt'
        $renewCmd = "cmd.exe /c ipconfig /renew `"$($Adapter.Name)`" >`"$renewLog`" 2>&1"
        $vbs = 'C:\Windows\System32\GuestOS-RunHidden.vbs'
        $wscript = Join-Path $env:SystemRoot 'System32\wscript.exe'
        if ((Test-Path -LiteralPath $vbs) -and (Test-Path -LiteralPath $wscript)) {
            $renewProc = Start-Process -FilePath $wscript -ArgumentList @('//B', '//nologo', $vbs, $renewCmd) -PassThru -WindowStyle Hidden
        } else {
            $renewProc = Start-Process -FilePath 'cmd.exe' -ArgumentList "/c ipconfig /renew `"$($Adapter.Name)`" >`"$renewLog`" 2>&1" -PassThru -WindowStyle Hidden
        }
        if (-not $renewProc.WaitForExit(60000)) {
            Write-Output "setup.ps1: WARNING: ipconfig /renew timed out after 60s; killing."
            try { Stop-Process -Id $renewProc.Id -Force -ErrorAction SilentlyContinue } catch {}
        }
        if (Test-Path -LiteralPath $renewLog) {
            Get-Content -LiteralPath $renewLog -ErrorAction SilentlyContinue | ForEach-Object { Write-Output $_ }
        }
    } else {
        Get-NetIPAddress -InterfaceIndex $ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.IPAddress -notlike '127.*' } |
            ForEach-Object {
                Remove-NetIPAddress -InterfaceIndex $ifIndex -IPAddress $_.IPAddress -Confirm:$false -ErrorAction SilentlyContinue
            }
        Get-NetRoute -InterfaceIndex $ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.DestinationPrefix -eq '0.0.0.0/0' -or $_.NextHop -ne '0.0.0.0' } |
            ForEach-Object {
                Remove-NetRoute -InterfaceIndex $ifIndex -DestinationPrefix $_.DestinationPrefix -Confirm:$false -ErrorAction SilentlyContinue
            }
        $ip = [string]$Nic.ip
        $prefix = [int]$Nic.prefix
        $gateway = [string]$Nic.gateway
        $dns = @($Nic.dns)
        Write-Output "setup.ps1: Static IP=$ip/$prefix GW=$(if ($gateway) { $gateway } else { '(none)' }) DNS=$($dns -join ',')"
        Set-NetIPInterface -InterfaceIndex $ifIndex -Dhcp Disabled -ErrorAction SilentlyContinue
        $configured = $false
        for ($i = 0; $i -lt 5 -and -not $configured; $i++) {
            try {
                $existing = Get-NetIPAddress -InterfaceIndex $ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
                    Where-Object { $_.IPAddress -eq $ip }
                if (-not $existing) {
                    New-NetIPAddress -InterfaceIndex $ifIndex -IPAddress $ip -PrefixLength $prefix -ErrorAction Stop | Out-Null
                }
                # Only set a default route when a gateway was provided. Extra NICs
                # commonly omit GW so Windows does not get competing defaults.
                if ($gateway) {
                    $route = Get-NetRoute -InterfaceIndex $ifIndex -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
                        Where-Object { $_.NextHop -eq $gateway } | Select-Object -First 1
                    if (-not $route) {
                        New-NetRoute -InterfaceIndex $ifIndex -DestinationPrefix '0.0.0.0/0' -NextHop $gateway -ErrorAction Stop | Out-Null
                    }
                }
                $configured = $true
                Write-Output "setup.ps1: Static addressing applied."
            } catch {
                Write-Output "setup.ps1: Static IP attempt $($i + 1) failed: $($_.Exception.Message)"
                Start-Sleep -Seconds 5
            }
        }
        if (-not $configured) {
            if ($gateway) {
                throw "Failed to apply static IP $ip/$prefix via gateway $gateway."
            }
            throw "Failed to apply static IP $ip/$prefix."
        }
        if ($dns.Count -gt 0) {
            Set-DnsClientServerAddress -InterfaceIndex $ifIndex -ServerAddresses $dns
        } else {
            Set-DnsClientServerAddress -InterfaceIndex $ifIndex -ResetServerAddresses
        }
    }

    if ($Nic.ipv6) {
        $ip6 = [string]$Nic.ip6
        $prefix6 = [int]$Nic.prefix6
        $gw6 = [string]$Nic.gw6
        Write-Output "setup.ps1: Configuring IPv6 $ip6/$prefix6 GW=$gw6"
        Get-NetIPAddress -InterfaceIndex $ifIndex -AddressFamily IPv6 -ErrorAction SilentlyContinue |
            Where-Object { $_.PrefixOrigin -eq 'Manual' } |
            ForEach-Object {
                Remove-NetIPAddress -InterfaceIndex $ifIndex -IPAddress $_.IPAddress -Confirm:$false -ErrorAction SilentlyContinue
            }
        $existing6 = Get-NetIPAddress -InterfaceIndex $ifIndex -AddressFamily IPv6 -ErrorAction SilentlyContinue |
            Where-Object { $_.IPAddress -eq $ip6 }
        if (-not $existing6) {
            New-NetIPAddress -InterfaceIndex $ifIndex -IPAddress $ip6 -PrefixLength $prefix6 -AddressFamily IPv6 -ErrorAction Stop | Out-Null
        }
        if ($gw6) {
            $route6 = Get-NetRoute -InterfaceIndex $ifIndex -DestinationPrefix '::/0' -ErrorAction SilentlyContinue |
                Where-Object { $_.NextHop -eq $gw6 } | Select-Object -First 1
            if (-not $route6) {
                New-NetRoute -InterfaceIndex $ifIndex -DestinationPrefix '::/0' -NextHop $gw6 -AddressFamily IPv6 -ErrorAction SilentlyContinue | Out-Null
            }
        }
    }
}

$nicIndex = 0
foreach ($nic in $nics) {
    $nicIndex++
    Write-Output "setup.ps1: Configuring NIC $nicIndex of $($nics.Count)."
    $adapter = Get-GuestOsAdapterByMac -MacColon ([string]$nic.mac)
    if (-not $adapter -and $nicIndex -gt 1) {
        # For extra NICs without MAC match, pick unused physical adapters by ifIndex order.
        $used = @()
        # best-effort: take Nth physical adapter
        $adapter = Get-NetAdapter -Physical | Sort-Object ifIndex | Select-Object -Skip ($nicIndex - 1) -First 1
    }
    Set-GuestOsNicConfig -Nic $nic -Adapter $adapter
}
Write-Output "setup.ps1: Network configuration complete."

# --- Wait for Windows OOBE -------------------------------------------------
# The SYSTEM AtStartup task can start while client OOBE is still finishing
# (it signs in GuestOSOobe and may reboot once). Removing the OOBE accounts or
# joining the domain underneath it broke OOBE ("Something went wrong / REBOOT"),
# made Add-Computer fail with 0x52e, signed out the first interactive logon and
# left LogonUI retrying the deleted account. Network setup above is safe during
# OOBE; everything below waits for it. If OOBE needs its own reboot, this
# script is killed and the AtStartup task runs it again afterwards.
function Test-GuestOsOobeComplete {
    try {
        $state = (Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Setup\State' -ErrorAction Stop).ImageState
        $setup = Get-ItemProperty 'HKLM:\SYSTEM\Setup' -ErrorAction Stop
        return ($state -eq 'IMAGE_STATE_COMPLETE') -and
            ([int]$setup.OOBEInProgress -eq 0) -and ([int]$setup.SystemSetupInProgress -eq 0)
    } catch {
        return $true  # keys unreadable: do not block setup on it
    }
}
function Test-GuestOsOobeRecovery {
    # Windows sets this when its first-start app failed and it restarted by itself. The
    # console then shows "Why did my PC restart?" and waits for somebody to click.
    try {
        $oobe = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\OOBE' -ErrorAction Stop
        return ([int]$oobe.RecoveryOOBEEnabled -eq 1)
    } catch {
        return $false
    }
}
function Wait-GuestOsOobeComplete([int]$TimeoutSeconds = 900, [int]$RecoverySeconds = 300) {
    # Fails the build when OOBE does not finish: going on would report success for a
    # VM whose console still shows a first-start page.
    # Stopwatch, not Get-Date: the guest clock is often corrected during OOBE.
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $n = 0
    while (-not (Test-GuestOsOobeComplete)) {
        $st = (Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Setup\State' -ErrorAction SilentlyContinue).ImageState
        $recovery = Test-GuestOsOobeRecovery
        $limit = if ($recovery) { $RecoverySeconds } else { $TimeoutSeconds }
        if ($sw.Elapsed.TotalSeconds -ge $limit) {
            $page = if ($recovery) { ', recovery page "Why did my PC restart?"' } else { '' }
            throw "Windows did not finish its first start (OOBE) within ${limit}s: ImageState=$st$page"
        }
        if (($n % 6) -eq 0) {
            Write-Output "setup.ps1: waiting for Windows OOBE to finish (ImageState=$st, $([int]$sw.Elapsed.TotalSeconds)s)..."
        }
        $n++
        Start-Sleep -Seconds 10
    }
    Write-Output "setup.ps1: OOBE complete (waited $([int]$sw.Elapsed.TotalSeconds)s)."
}
function Close-GuestOsUserSessions([string[]]$Names) {
    # Sign out sessions of accounts about to be removed (e.g. OOBE's automatic
    # GuestOSOobe sign-in). quser exits non-zero with no sessions: run via cmd.
    try {
        $lines = @(cmd.exe /c 'quser 2>nul')
    } catch {
        return
    }
    foreach ($line in ($lines | Select-Object -Skip 1)) {
        $cols = @(($line.Trim() -replace '^>', '') -split '\s+')
        if ($cols.Count -lt 2 -or ($Names -notcontains $cols[0])) { continue }
        $sid = $cols[1..([Math]::Min(2, $cols.Count - 1))] | Where-Object { $_ -match '^\d+$' } | Select-Object -First 1
        if ($sid) {
            Write-Output "setup.ps1: Signing out session $sid of '$($cols[0])' before removing the account."
            try { cmd.exe /c "logoff $sid 2>nul" | Out-Null } catch {}
            Start-Sleep -Seconds 5
        }
    }
}
function Get-GuestOsSessionUsers {
    # User names with a session (quser exits non-zero with none: run via cmd).
    try { $lines = @(cmd.exe /c 'quser 2>nul') } catch { return @() }
    @($lines | Select-Object -Skip 1 | ForEach-Object {
        (($_.Trim() -replace '^>', '') -split '\s+')[0]
    } | Where-Object { $_ })
}
function Test-GuestOsRestartStarted {
    # True when a restart was requested since Windows started: event 1074 is
    # written before the sessions are closed, 6005 at every start. Compare record
    # numbers, not times: the guest clock is often corrected during OOBE.
    try {
        $ask = Get-WinEvent -FilterHashtable @{ LogName = 'System'; ProviderName = 'User32'; Id = 1074 } -MaxEvents 1 -ErrorAction Stop
        $start = Get-WinEvent -FilterHashtable @{ LogName = 'System'; ProviderName = 'EventLog'; Id = 6005 } -MaxEvents 1 -ErrorAction Stop
        return $ask.RecordId -gt $start.RecordId
    } catch {
        return $false  # no such event
    }
}
function Wait-GuestOsOobeSessionEnd([int]$TimeoutSeconds = 600) {
    # ImageState reads COMPLETE while Windows is still showing OOBE pages in its
    # own defaultuserN session. Signing that session out makes Windows start it
    # again and finish the rest at the first real sign-in (which then logs the
    # user out). Wait for it to end by itself; sign out only after the timeout.
    # The session also ends when OOBE restarts Windows and continues after that.
    # Changing anything then (LaunchUserOOBE=0) turned the continued session into
    # an ordinary desktop of defaultuserN that never ended. So change nothing while
    # a restart is on its way: it ends this script, and the next start runs it again.
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $n = 0
    $seen = $false
    $told = ''
    while ($true) {
        $oobe = @(Get-GuestOsSessionUsers | Where-Object { $_ -match '^defaultuser\d+$' })
        $restart = Test-GuestOsRestartStarted
        if ($oobe.Count -eq 0 -and -not $restart) {
            if (-not $seen) {
                Write-Output "setup.ps1: OOBE session ended (waited $([int]$sw.Elapsed.TotalSeconds)s)."
                return
            }
            $seen = $false  # look once more: the restart may be requested only now
            Start-Sleep -Seconds 10
            continue
        }
        if ($oobe.Count -gt 0) { $seen = $true }
        $what = if ($restart) { 'the restart by Windows' } else { "the OOBE session ($($oobe -join ', ')) to end" }
        if ($sw.Elapsed.TotalSeconds -ge $TimeoutSeconds) {
            Write-Output "setup.ps1: still waiting for $what after ${TimeoutSeconds}s; continuing anyway."
            return
        }
        if (($n % 6) -eq 0 -or $what -ne $told) {
            $told = $what
            Write-Output "setup.ps1: waiting for $what ($([int]$sw.Elapsed.TotalSeconds)s)..."
        }
        $n++
        Start-Sleep -Seconds 10
    }
}
# Called bare: Write-Output inside them is their log, which "$null =" would discard.
Wait-GuestOsOobeComplete
Wait-GuestOsOobeSessionEnd
Disable-GuestOsUserOobe

# --- Local accounts --------------------------------------------------------
# Sysprep /generalize does NOT remove accounts that existed on the template
# (e.g. an interactive "rl" user). Unattend also creates GuestOSOobe so client
# OOBE can finish without AutoLogon. Enable the built-in Administrator and drop
# every other local account so clones boot to a clean admin-only local state.
# Built-in / system accounts are left alone. Windows OOBE leftover
# defaultuser0 is removed (it is not a GuestOS account).
Write-Output "setup.ps1: Enabling built-in Administrator account."
try {
    Enable-LocalUser -Name 'Administrator' -ErrorAction Stop
} catch {
    # Fallback for editions where Enable-LocalUser is picky.
    net user Administrator /active:yes | Out-Null
}

$keepLocalUsers = @(
    'Administrator',
    'Guest',
    'DefaultAccount',
    'WDAGUtilityAccount'{% if local_admin_user %},
    '{{ local_admin_user }}'  # from local_admin_user; the answer file made it{% endif %}

)
# Snapshot first: removing users while Get-LocalUser is still enumerating
# ended the enumeration early and skipped later names (template user "rl").
$removeLocalUsers = @(Get-LocalUser | Where-Object { $keepLocalUsers -notcontains $_.Name } |
    Select-Object Name, @{n='Sid'; e={ $_.SID.Value }})
Close-GuestOsUserSessions -Names @($removeLocalUsers | ForEach-Object { $_.Name })
foreach ($u in $removeLocalUsers) {
    Write-Output "setup.ps1: Removing leftover local user '$($u.Name)'."
    try {
        Remove-LocalUser -Name $u.Name -ErrorAction Stop
    } catch {
        Write-Output "setup.ps1: Could not remove '$($u.Name)': $($_.Exception.Message)"
    }
}
# OOBE accounts (defaultuserN, GuestOSOobe): delete profile folder + ProfileList
# entry together. Template users' profile folders are left in place.
Remove-GuestOsOobeProfiles -Attempts 6
# LogonUI remembers the OOBE session's account (".\defaultuser0") as the last
# user; after the account is gone the sign-in screen would still offer it.
try {
    $logonUi = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Authentication\LogonUI'
    $removedNames = @($removeLocalUsers | ForEach-Object { $_.Name })
    $lu = Get-ItemProperty -Path $logonUi -ErrorAction Stop
    $lastName = ([string]$lu.LastLoggedOnSAMUser -split '\\')[-1]
    if (($removedNames -contains $lastName) -or
        ($removeLocalUsers | Where-Object { $_.Sid -and ($_.Sid -eq $lu.LastLoggedOnUserSID -or $_.Sid -eq $lu.SelectedUserSID) })) {
        Write-Output "setup.ps1: Clearing LogonUI last user ($($lu.LastLoggedOnSAMUser))."
        foreach ($v in 'LastLoggedOnUser', 'LastLoggedOnSAMUser', 'LastLoggedOnDisplayName',
                       'LastLoggedOnUserSID', 'SelectedUserSID') {
            Remove-ItemProperty -Path $logonUi -Name $v -ErrorAction SilentlyContinue
        }
    }
} catch {}
# Windows OOBE may leave a defaultuserN folder without a profile entry.
Get-ChildItem 'C:\Users' -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match '^defaultuser\d+$' } |
    ForEach-Object {
        Write-Output "setup.ps1: Removing leftover OOBE profile $($_.FullName)."
        Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
    }

# Drop any auto sign-in OOBE queued for the removed accounts now, before the
# domain-join / pagefile reboot below (win11-logonui-bad-password).
Clear-GuestOsWinlogonSecrets

# Store updates were blocked before Sysprep; OOBE is finished, so restore.
Restore-GuestOsStorePolicy

# Scrub plaintext admin password from answer files left on disk (Winlogon
# DefaultPassword should already be absent without AutoLogon).
Remove-Item -LiteralPath 'C:\Windows\System32\Sysprep\unattended.xml' -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath 'C:\Windows\Panther\unattend.xml' -Force -ErrorAction SilentlyContinue

{% if local_admin_user %}
# The person who asked for this VM gets this login, so a build without it has failed.
$localAdmin = Get-LocalUser -Name '{{ local_admin_user }}' -ErrorAction SilentlyContinue
if (-not $localAdmin) { throw "The local account '{{ local_admin_user }}' was not created." }
if (-not $localAdmin.Enabled) { $localAdmin | Enable-LocalUser -ErrorAction Stop }
# By SID: the group has another name on a Windows in another language.
try { Add-LocalGroupMember -SID 'S-1-5-32-544' -Member $localAdmin.SID -ErrorAction Stop }
catch { if ($_.FullyQualifiedErrorId -notlike 'MemberExists*') { throw } }
Write-Output "setup.ps1: Local account '{{ local_admin_user }}' is ready."
{% endif %}

{% if agent_pin %}
# --- Guest agent on one CPU (WINDOWS_AGENT_PIN) -----------------------------
# With more than two CPUs, the VirtIO serial driver refuses some agent replies.
# Likely cause, from its source: the agent answers on one CPU before another CPU
# has handled "host connected".
# Keep the driver's interrupt and the agent's threads on CPU 0. Threads, not the
# process: a process affinity would be inherited by every command the agent runs.
# Must not fail the build, and needs a restart to take effect.
$agentPinRestart = $false
try {
    $serial = @(Get-PnpDevice -PresentOnly -ErrorAction Stop |
        Where-Object { $_.InstanceId -match 'VEN_1AF4&DEV_1(003|043)' })
    if ($serial.Count -eq 0) { throw 'no VirtIO serial device found.' }
    # C:\Windows, because ordinary users can create files in ProgramData.
    New-Item -ItemType Directory -Force -Path 'C:\Windows\GuestOS' | Out-Null
    @'
# Installed by GuestOS (WINDOWS_AGENT_PIN), see docs/WINDOWS_TEMPLATE.md.
for ($i = 0; $i -lt 60; $i++) {
    $q = Get-Process qemu-ga -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($q -and ((Get-Date) - $q.StartTime).TotalSeconds -ge 2) { break }
    Start-Sleep -Seconds 1
}
$n = 0
foreach ($t in $q.Threads) { try { $t.ProcessorAffinity = [IntPtr]1; $n++ } catch {} }
"$((Get-Date).ToUniversalTime().ToString('s')) pid=$($q.Id) pinned=$n" | Set-Content 'C:\Windows\GuestOS\agent-pin.log'
'@ | Set-Content -Path 'C:\Windows\GuestOS\agent-pin.ps1' -Encoding ASCII
    # At startup, and whenever the agent service changes state (System event 7036).
    $svcName = (Get-Service QEMU-GA -ErrorAction Stop).DisplayName
    $onChange = New-CimInstance -ClientOnly -CimClass (
        Get-CimClass -Namespace ROOT/Microsoft/Windows/TaskScheduler -ClassName MSFT_TaskEventTrigger)
    $onChange.Enabled = $true
    $onChange.Subscription = "<QueryList><Query Id='0' Path='System'><Select Path='System'>" +
        "*[System[Provider[@Name='Service Control Manager'] and EventID=7036] and " +
        "EventData[Data[@Name='param1']='$svcName']]</Select></Query></QueryList>"
    $pinTask = @{
        TaskName = 'GuestOS-AgentPin'
        Action   = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File C:\Windows\GuestOS\agent-pin.ps1'
        Trigger  = (New-ScheduledTaskTrigger -AtStartup), $onChange
        # Queue: the run for "stopped" must not swallow the one for "running".
        Settings = New-ScheduledTaskSettingsSet -MultipleInstances Queue -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    }
    Register-ScheduledTask @pinTask -User 'SYSTEM' -RunLevel Highest -Force -ErrorAction Stop | Out-Null
    foreach ($dev in $serial) {
        $policy = "HKLM:\SYSTEM\CurrentControlSet\Enum\$($dev.InstanceId)\Device Parameters\Interrupt Management\Affinity Policy"
        if (-not (Test-Path -LiteralPath $policy)) { New-Item -Path $policy -Force -ErrorAction Stop | Out-Null }
        # 4 = IrqPolicySpecifiedProcessors; the override is a CPU bit mask.
        Set-ItemProperty -LiteralPath $policy -Name DevicePolicy -Value 4 -Type DWord -ErrorAction Stop
        Set-ItemProperty -LiteralPath $policy -Name AssignmentSetOverride -Value ([byte[]](1,0,0,0,0,0,0,0)) -Type Binary -ErrorAction Stop
    }
    # No reply was ever lost with two CPUs, so there the next ordinary restart is enough.
    $agentPinRestart = [Environment]::ProcessorCount -gt 2
    Write-Output "setup.ps1: Guest agent kept on CPU 0 from the next start (restart now: $agentPinRestart)."
} catch {
    Write-Output "setup.ps1: Guest agent CPU setting skipped: $($_.Exception.Message)"
}

{% endif %}
{% if join_domain %}
# --- Domain join -----------------------------------------------------------
# Credentials arrive as Base64(JSON{domain,username,password[,ou]}) so nothing
# sensitive is interpolated into PowerShell syntax and the password is never
# written to the log.
{% if domain_join_b64 %}
$blob = '{{ domain_join_b64 }}'
$j = ConvertFrom-Json ([System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($blob)))
$sec = ConvertTo-SecureString $j.password -AsPlainText -Force
$cred = New-Object System.Management.Automation.PSCredential($j.username, $sec)
{% else %}
# The join was prepared offline: Windows joined in specialize, there are no
# credentials here, and this script can only check the result.
$blob = '{{ offline_join_b64 }}'
$j = ConvertFrom-Json ([System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($blob)))
$j | Add-Member -NotePropertyName username -NotePropertyValue '(none, offline join)' -Force
{% endif %}

function Format-DomainJoinError([string]$msg) {
  $m = $msg.ToLowerInvariant()
  if ($m -match 'logon failure|username or password is incorrect|0x8007052e|52e') {
    return "invalid_credentials: $msg"
  }
  # 24H2 NetJoin treats CN=Computers as an OU, then refuses SAMR/downlevel (0x2).
  if ($m -match 'is not an ou|cannot retry downlevel|netpgetcomputerobjectdn|cannot find the file specified|0x80070002') {
    return "not_an_ou: $msg"
  }
  if ($m -match 'already a member|already exists|0x80071392|directory object') {
    return "computer_account: $msg"
  }
  if ($m -match 'network path|rpc server|domain controller|dns|timeout|unreachable|0x8007054b') {
    return "unreachable: $msg"
  }
  if ($m -match 'access is denied|insufficient|0x80070005|permission') {
    return "permission_denied: $msg"
  }
  if ($m -match 'account|locked|disabled|password expired|logon hours') {
    return "account_restricted: $msg"
  }
  return "other: $msg"
}

function Write-GuestOsJoinDiag {
  param([string]$LastErr)
  $lines = New-Object System.Collections.Generic.List[string]
  $cv = $null
  try { $cv = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion' } catch {}
  $caption = '?'
  try { $caption = [string](Get-CimInstance Win32_OperatingSystem).Caption } catch {}
  $cs = $null
  try { $cs = Get-CimInstance Win32_ComputerSystem } catch {}
  $ouVal = if ($j.ou) { [string]$j.ou } else { '(empty)' }
  $ouPath = if ($j.ou) { 'yes' } else { 'no' }
  $runner = if (Test-GuestOsRunningAsSystem) { 'SYSTEM' } else { 'interactive' }
  $display = if ($cv) { [string]$cv.DisplayVersion } else { '?' }
  $build = if ($cv) { [string]$cv.CurrentBuild } else { '?' }
  $ubr = if ($cv -and $null -ne $cv.UBR) { [string]$cv.UBR } else { '?' }
  $lines.Add("guestos-join-diag utc=$((Get-Date).ToUniversalTime().ToString('o'))")
  $lines.Add("hostname=$(if ($cs) { $cs.Name } else { '?' })")
  $lines.Add("runner=$runner")
  $lines.Add("part_of_domain=$(if ($cs) { [bool]$cs.PartOfDomain } else { '?' })")
  $lines.Add("workgroup_or_domain=$(if ($cs) { $cs.Domain } else { '?' })")
  $lines.Add("join_domain=$($j.domain)")
  $lines.Add("join_username=$($j.username)")
  $lines.Add("target_ou=$ouVal")
  $lines.Add("add_computer_oupath=$ouPath")
  $lines.Add("os_caption=$caption")
  $lines.Add("os_display=$display build=$build.$ubr")
  $lines.Add("last_error=$LastErr")
  $net = 'C:\Windows\Debug\NetSetup.LOG'
  if (Test-Path -LiteralPath $net) {
    $pat = 'is not an OU|CN=Computers|NetpGetComputerObjectDn|downlevel|0x2|NetpCreateComputerObject|LDAP creation failed|Account does not exist|Account already exists|NetpJoinDomain|NetpDoDomainJoin'
    try {
      $hits = @(Select-String -LiteralPath $net -Pattern $pat | Select-Object -Last 40)
      if ($hits.Count -eq 0) {
        $lines.Add('netsetup: (no matching lines; file present)')
      } else {
        foreach ($h in $hits) {
          $lines.Add(('netsetup: ' + ([string]$h.Line).Trim()))
        }
      }
    } catch {
      $lines.Add("netsetup: (read failed: $($_.Exception.Message))")
    }
  } else {
    $lines.Add('netsetup: (missing C:\Windows\Debug\NetSetup.LOG)')
  }
  foreach ($p in @(
      'C:\ProgramData\GuestOS\join-diag.txt',
      'C:\Windows\GuestOS\join-diag.txt'
  )) {
    try {
      New-Item -ItemType Directory -Force -Path ([IO.Path]::GetDirectoryName($p)) | Out-Null
      $lines | Set-Content -LiteralPath $p -Encoding ASCII
    } catch {}
  }
  $errStore = $LastErr
  if ($errStore.Length -gt 400) { $errStore = $errStore.Substring(0, 400) }
  try {
    $reg = 'HKLM:\SOFTWARE\GuestOS'
    if (-not (Test-Path -LiteralPath $reg)) { New-Item -Path $reg -Force | Out-Null }
    Set-ItemProperty -Path $reg -Name SetupJoinError -Value $errStore -ErrorAction SilentlyContinue
  } catch {}
  foreach ($ln in $lines) { Write-Output "setup.ps1: join-diag $ln" }
}

$ouVal = if ($j.ou) { [string]$j.ou } else { '(empty)' }
$ouPath = if ($j.ou) { 'yes' } else { 'no' }
$runner = if (Test-GuestOsRunningAsSystem) { 'SYSTEM' } else { 'interactive' }
$cv = $null
try { $cv = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion' } catch {}
$caption = '?'
try { $caption = [string](Get-CimInstance Win32_OperatingSystem).Caption } catch {}
$display = if ($cv) { [string]$cv.DisplayVersion } else { '?' }
$build = if ($cv) { [string]$cv.CurrentBuild } else { '?' }
$ubr = if ($cv -and $null -ne $cv.UBR) { [string]$cv.UBR } else { '?' }
Write-Output "setup.ps1: os caption=$caption display=$display build=$build.$ubr runner=$runner"
Write-Output "setup.ps1: Domain join starting domain=$($j.domain) username=$($j.username) ou=$ouVal oupath=$ouPath"

# Wait for the network/DNS to be usable, then join with a few retries.
# UnattendedJoin (DHCP specialize) may already have joined; skip Add-Computer.
$alreadyJoined = $false
try {
    $cs = Get-CimInstance Win32_ComputerSystem
    $alreadyJoined = [bool]$cs.PartOfDomain
    if ($alreadyJoined) {
        Write-Output "setup.ps1: Already domain-joined ($($cs.Domain)); skipping Add-Computer."
        Write-Output "setup.ps1: join-path method=odj"
        try {
            w32tm /resync /force 2>&1 | ForEach-Object { Write-Output "setup.ps1: w32tm: $_" }
        } catch {
            Write-Output "setup.ps1: w32tm /resync skipped: $($_.Exception.Message)"
        }
    }
} catch {
    Write-Output "setup.ps1: Could not read PartOfDomain: $($_.Exception.Message)"
}
$joined = $alreadyJoined
$lastJoinErr = ''
{% if not domain_join_b64 %}
# Windows may not answer yet this early after the start. "Not joined" is final.
for ($i = 0; $i -lt 10 -and -not $joined; $i++) {
    try {
        $joined = $alreadyJoined = [bool](Get-CimInstance Win32_ComputerSystem -ErrorAction Stop).PartOfDomain
        $lastJoinErr = 'offline_join: Windows did not join the domain during Sysprep.'
        break
    } catch {
        $lastJoinErr = "offline_join: could not read the domain membership: $($_.Exception.Message)"
        Start-Sleep -Seconds 15
    }
}
{% else %}
for ($i = 0; $i -lt 10 -and -not $joined; $i++) {
    try {
        {% if domain_ou %}
        Add-Computer -DomainName $j.domain -OUPath $j.ou -Credential $cred -Force -ErrorAction Stop
        {% else %}
        Add-Computer -DomainName $j.domain -Credential $cred -Force -ErrorAction Stop
        {% endif %}
        $joined = $true
        Write-Output "setup.ps1: Joined domain $($j.domain) as $($j.username)."
        Write-Output "setup.ps1: join-path method=add-computer"
        # Best-effort: pull time from the domain (PDC) before the membership reboot.
        # Does not fail the job if the DC clock/NTP is wrong — that is an AD/lab issue.
        try {
            w32tm /resync /force 2>&1 | ForEach-Object { Write-Output "setup.ps1: w32tm: $_" }
        } catch {
            Write-Output "setup.ps1: w32tm /resync skipped: $($_.Exception.Message)"
        }
    } catch {
        $lastJoinErr = Format-DomainJoinError $_.Exception.Message
        Write-Output "setup.ps1: Domain join attempt $($i + 1) failed ($lastJoinErr)"
        Start-Sleep -Seconds 15
    }
}
{% endif %}

# Do not scrub SetupPs1B64 before an intentional reboot — the AtStartup task must
# re-extract setup.ps1 to mark done. Scrub only on final done paths.
# Always reboot once after a successful join, including Offline Domain Join
# (already a member before this script). That second boot is the first
# interactive logon, so Explorer is not left queued on the OOBE session.
if ($joined) {
    if ($alreadyJoined) {
        Write-Output "setup.ps1: Restarting so first interactive logon is a clean session."
        $rebootDetail = 'already-joined'
    } else {
        Write-Output "setup.ps1: Restarting to finalize domain membership."
        $rebootDetail = 'domain-join'
    }
    Ensure-GuestOsSetupTask
    Write-GuestOsSetupMarker -Status pending_reboot -Detail $rebootDetail
    try { Stop-Transcript | Out-Null } catch {}
    shutdown /r /t 5
{# An offline join that did not take fails the build; a restart would only hide it. #}
} elseif ({% if not domain_join_b64 %}$false -and {% endif %}$pagefileLetter) {
    Write-Output "setup.ps1: Restarting so pagefile on ${pagefileLetter}: becomes active."
    Ensure-GuestOsSetupTask
    Write-GuestOsSetupMarker -Status pending_reboot -Detail 'pagefile'
    try { Stop-Transcript | Out-Null } catch {}
    shutdown /r /t 5
} else {
    # No restart for the agent CPU setting here: the run after a restart reports
    # "ok-after-reboot" and would hide the failed join.
    Write-Output "setup.ps1: Domain join FAILED after retries domain=$($j.domain) username=$($j.username) last=$lastJoinErr; leaving machine in workgroup."
    Write-GuestOsJoinDiag -LastErr $lastJoinErr
    $joinClass = 'other'
    if ($lastJoinErr -match '^([^:]+):') { $joinClass = $Matches[1] }
    Write-GuestOsSetupMarker -Status done -Detail ("domain-join-failed:" + $joinClass)
    Disable-GuestOsUserOobe
    Scrub-GuestOsSetupArtifacts
    Disable-GuestOsSetupTask
    Clear-GuestOsWinlogonSecrets
    try { Stop-Transcript | Out-Null } catch {}
    Invoke-GuestOsSessionEnd
}
{% else %}
# Workgroup (non-domain) path.
$workgroup = '{{ workgroup | default("WORKGROUP", true) }}'
if ($workgroup) {
    try {
        $current = (Get-CimInstance Win32_ComputerSystem).Workgroup
        if ($current -ne $workgroup) {
            Write-Output "setup.ps1: Setting workgroup to $workgroup (was $current)."
            Add-Computer -WorkGroupName $workgroup -Force -ErrorAction Stop
        } else {
            Write-Output "setup.ps1: Already in workgroup $workgroup."
        }
    } catch {
        Write-Output "setup.ps1: Workgroup set warning: $($_.Exception.Message)"
    }
}

if ($pagefileLetter) {
    Write-Output "setup.ps1: Restarting so pagefile on ${pagefileLetter}: becomes active."
    Ensure-GuestOsSetupTask
    Write-GuestOsSetupMarker -Status pending_reboot -Detail 'pagefile'
    try { Stop-Transcript | Out-Null } catch {}
    shutdown /r /t 5
{% if agent_pin %}
} elseif ($agentPinRestart) {
    Write-Output "setup.ps1: Restarting so the guest agent CPU setting becomes active."
    Ensure-GuestOsSetupTask
    Write-GuestOsSetupMarker -Status pending_reboot -Detail 'agent-pin'
    try { Stop-Transcript | Out-Null } catch {}
    shutdown /r /t 5
{% endif %}
} else {
    Write-GuestOsSetupMarker -Status done -Detail 'ok'
    Disable-GuestOsUserOobe
    Scrub-GuestOsSetupArtifacts
    Disable-GuestOsSetupTask
    Clear-GuestOsWinlogonSecrets
    try { Stop-Transcript | Out-Null } catch {}
    Invoke-GuestOsSessionEnd
}
{% endif %}
} catch {
    $msg = $_.Exception.Message
    Write-Output "setup.ps1: FATAL: $msg"
    try { Restore-GuestOsStorePolicy } catch {}
    try { Write-GuestOsSetupMarker -Status failed -Detail ("fail: " + $msg) } catch {
        New-Item -ItemType Directory -Force -Path 'C:\ProgramData\GuestOS' | Out-Null
        ("fail: " + $msg) | Set-Content -Path 'C:\ProgramData\GuestOS\setup.failed' -Encoding ASCII
    }
    try { Stop-Transcript | Out-Null } catch {}
    exit 1
} finally {
    Remove-Item -LiteralPath 'C:\ProgramData\GuestOS\setup.lock' -Force -ErrorAction SilentlyContinue
}
