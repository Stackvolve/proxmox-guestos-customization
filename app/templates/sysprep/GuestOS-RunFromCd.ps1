# Runs from the GuestOS setup CD as a one-off SYSTEM scheduled task, so a lost
# guest agent reply or an agent restart cannot interrupt it (app/setup_cd.py).
# A template watcher (GuestOS-CdWatch) can start the same script with no agent.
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

{% if decrypt %}
function Get-CdKey {
    # Server 2019 on i440fx leaves Win32_ComputerSystemProduct.SKUNumber empty.
    # The same SMBIOS string is in the BIOS registry key.
    $sku = ''
    try {
        $sku = [string](Get-ItemProperty -LiteralPath 'HKLM:\HARDWARE\DESCRIPTION\System\BIOS' -ErrorAction Stop).SystemSKU
    } catch {}
    if (-not $sku) {
        $sku = [string](Get-CimInstance Win32_ComputerSystemProduct).SKUNumber
    }
    $sku = $sku.Trim()
    if (-not $sku) { throw 'SMBIOS SKU is empty; the setup CD key is missing' }
    $pad = '=' * ((4 - ($sku.Length % 4)) % 4)
    return [Convert]::FromBase64String($sku + $pad)
}

function Unprotect-CdBytes([byte[]]$blob) {
    if ($blob.Length -lt 52) { throw 'encrypted setup file is too short' }
    $magic = [Text.Encoding]::ASCII.GetString($blob, 0, 4)
    if ($magic -ne 'GOS1') { throw 'setup file is not encrypted' }
    $iv = New-Object byte[] 16
    [Array]::Copy($blob, 4, $iv, 0, 16)
    $mac = New-Object byte[] 32
    [Array]::Copy($blob, $blob.Length - 32, $mac, 0, 32)
    $cipherLen = $blob.Length - 52
    $cipher = New-Object byte[] $cipherLen
    [Array]::Copy($blob, 20, $cipher, 0, $cipherLen)
    $signed = New-Object byte[] (16 + $cipherLen)
    [Array]::Copy($iv, 0, $signed, 0, 16)
    [Array]::Copy($cipher, 0, $signed, 16, $cipherLen)
    $hmac = New-Object Security.Cryptography.HMACSHA256 (,$key)
    $expect = $hmac.ComputeHash($signed)
    $diff = 0
    for ($i = 0; $i -lt 32; $i++) { $diff = $diff -bor ($mac[$i] -bxor $expect[$i]) }
    if ($diff -ne 0) { throw 'encrypted setup file MAC check failed' }
    $aes = [Security.Cryptography.Aes]::Create()
    $aes.Key = $key
    $aes.IV = $iv
    $aes.Mode = [Security.Cryptography.CipherMode]::CBC
    $aes.Padding = [Security.Cryptography.PaddingMode]::PKCS7
    try {
        return ,$aes.CreateDecryptor().TransformFinalBlock($cipher, 0, $cipher.Length)
    } finally {
        $aes.Dispose()
        $hmac.Dispose()
    }
}
$key = Get-CdKey
{% endif %}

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
    if (Test-Path -LiteralPath "$base.claim") { exit 0 }
    Set-State 'copying'

    # A template that was itself customized can still run the old setup task.
    Unregister-ScheduledTask -TaskName 'GuestOS-Setup' -Confirm:$false -ErrorAction SilentlyContinue
    Get-CimInstance Win32_Process | Where-Object {
        $_.ProcessId -ne $PID -and
        $_.Name -match 'powershell|pwsh|cmd|wscript|cscript' -and
        $_.CommandLine -like '*GuestOS-RegisterSetup.ps1*'
    } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
{% for f in files %}
    $raw = Read-Checked '{{ f.name }}' {{ f.size }}
{% if decrypt %}
    $raw = Unprotect-CdBytes $raw
{% endif %}
    Write-Checked $raw '{{ f.path }}'
{%- endfor %}

    # The copy that survives specialize (see _write_sysprep_files).
    $setupBytes = Read-Checked '{{ setup.name }}' {{ setup.size }}
{% if decrypt %}
    $setupBytes = Unprotect-CdBytes $setupBytes
{% endif %}
    $setup = [Convert]::ToBase64String($setupBytes)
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
    $who = [string](Get-Content -LiteralPath "$base.claim" -Raw -ErrorAction SilentlyContinue)
    if ($who -eq 'sysprep' -or $who -eq 'agent') { exit 0 }
    Set-State ('failed ' + $_.Exception.Message)
    Unregister-ScheduledTask -TaskName '{{ task }}' -Confirm:$false -ErrorAction SilentlyContinue
    exit 1
}

Set-State 'sysprep'
# The task must not end up in the generalized image. Deleting it does not stop this run.
Unregister-ScheduledTask -TaskName '{{ task }}' -Confirm:$false -ErrorAction SilentlyContinue
$run = Start-Process -FilePath '{{ program }}' -ArgumentList '{{ arguments }}' -PassThru -Wait
((Get-Date).ToString('s') + ' Sysprep ended with exit code ' + $run.ExitCode) | Add-Content -LiteralPath "$base.log"
