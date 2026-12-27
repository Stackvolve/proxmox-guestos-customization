# Runs from the GuestOS setup CD as a one-off SYSTEM scheduled task, so a lost
# guest agent reply or an agent restart cannot interrupt it (app/setup_cd.py).
#
# {{ base }}.state  what GuestOS reads: starting, copying, failed <why>, sysprep
# {{ base }}.claim  created once, either here ("sysprep") or by GuestOS ("agent").
#                   Whoever creates it decides how this build continues.
# Nothing here writes file contents to the log: they hold passwords.
$ErrorActionPreference = 'Stop'
$base = '{{ base }}'

function Set-State([string]$text) {
    $text = ($text -replace '\s+', ' ').Trim()
    [IO.File]::WriteAllText("$base.state", $text)
    ((Get-Date).ToString('s') + ' ' + $text) | Add-Content -LiteralPath "$base.log"
}

function Read-Checked([string]$name, [int]$size) {
    $bytes = [IO.File]::ReadAllBytes((Join-Path $PSScriptRoot $name))
    if ($bytes.Length -ne $size) { throw "$name on the CD has $($bytes.Length) bytes instead of $size" }
    return ,$bytes
}

function Write-Checked([byte[]]$bytes, [string]$path) {
    New-Item -ItemType Directory -Force -Path (Split-Path $path) | Out-Null
    for ($try = 1; ; $try++) {
        try {
            # Windows refuses to overwrite a read-only or hidden file.
            if (Test-Path -LiteralPath $path) { [IO.File]::SetAttributes($path, 'Normal') }
            [IO.File]::WriteAllBytes($path, $bytes)
            $same = [Convert]::ToBase64String([IO.File]::ReadAllBytes($path)) -ceq [Convert]::ToBase64String($bytes)
            if (-not $same) { throw "$path is not what was written" }
            return
        } catch {
            if ($try -ge 10) { throw }
            Start-Sleep -Seconds 3
        }
    }
}

try {
    Set-State 'copying'

    # A template that was itself customized can still run the old setup task.
    Unregister-ScheduledTask -TaskName 'GuestOS-Setup' -Confirm:$false -ErrorAction SilentlyContinue
    Get-CimInstance Win32_Process | Where-Object {
        $_.ProcessId -ne $PID -and
        $_.Name -match 'powershell|pwsh|cmd|wscript|cscript' -and
        $_.CommandLine -like '*GuestOS-RegisterSetup.ps1*'
    } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
{% for f in files %}
    Write-Checked (Read-Checked '{{ f.name }}' {{ f.size }}) '{{ f.path }}'
{%- endfor %}

    # The copy that survives specialize (see _write_sysprep_files).
    $setup = [Convert]::ToBase64String((Read-Checked '{{ setup.name }}' {{ setup.size }}))
    New-Item -Path 'HKLM:\SOFTWARE\GuestOS' -Force | Out-Null
    foreach ($name in 'SetupStatus', 'SetupDetail', 'SetupJoinMethod', 'SetupJoinError', 'SetupUtc') {
        Remove-ItemProperty -Path 'HKLM:\SOFTWARE\GuestOS' -Name $name -ErrorAction SilentlyContinue
    }
    New-ItemProperty -Path 'HKLM:\SOFTWARE\GuestOS' -Name SetupPs1B64 -PropertyType String -Value $setup -Force | Out-Null

    $claim = [IO.File]::Open("$base.claim", 'CreateNew')
    $word = [Text.Encoding]::ASCII.GetBytes('sysprep')
    $claim.Write($word, 0, $word.Length)
    $claim.Close()
} catch {
    Set-State ('failed ' + $_.Exception.Message)
    Unregister-ScheduledTask -TaskName '{{ task }}' -Confirm:$false -ErrorAction SilentlyContinue
    exit 1
}

Set-State 'sysprep'
# The task must not end up in the generalized image. Deleting it does not stop this run.
Unregister-ScheduledTask -TaskName '{{ task }}' -Confirm:$false -ErrorAction SilentlyContinue
$run = Start-Process -FilePath '{{ program }}' -ArgumentList '{{ arguments }}' -PassThru -Wait
((Get-Date).ToString('s') + ' Sysprep ended with exit code ' + $run.ExitCode) | Add-Content -LiteralPath "$base.log"
