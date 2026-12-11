"""Store-app guard around Sysprep for Windows client clones.

Sysprep ``/generalize`` refuses an image in which a Store app is installed
for a user but not provisioned for all users (``SysprepGeneralizeValidate``,
0x80073cf2: "Package <full name> was installed for a user, but not
provisioned for all users"). On Windows 10/11 this happens when the Store
(or Copilot / Web Experience) updates an app for a user while the clone is
online before Sysprep, or when a template user updated or removed a
built-in app.

Two parts, both only on client editions (``ProductType == 1``):

1. ``block_store_updates`` (before Sysprep): set the Store ``AutoDownload``
   policy to 2 and stop the Store install service, remembering the previous
   policy under ``HKLM\\SOFTWARE\\GuestOSAppxGuard``. ``setup.ps1``
   restores it after Sysprep.
2. ``remediate_unprovisioned_apps`` (after Sysprep failed): remove only the
   packages Sysprep itself named in its Panther log, so the caller can run
   Sysprep once more. Nothing is guessed: matching installed packages
   against provisioned ones from outside is unreliable (provisioned apps are
   recorded as bundles with different versions), and a heuristic would
   remove dozens of healthy apps.

Neither part raises; errors are logged and the normal Sysprep failure
handling stays in place.
"""
from __future__ import annotations

import base64
import logging
import re

from app.proxmox import run_command_in_guest

_log = logging.getLogger(__name__)

_BLOCK_PS = r"""
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
$os = Get-CimInstance Win32_OperatingSystem
if ($os.ProductType -ne 1) { Write-Output 'GUESTOS_APPX skipped=server'; exit 0 }
$policy = 'HKLM:\SOFTWARE\Policies\Microsoft\WindowsStore'
# Own key, not under HKLM\SOFTWARE\GuestOS: writing the sysprep files later
# recreates that key (New-Item -Force) and would wipe the marker.
$mark = 'HKLM:\SOFTWARE\GuestOSAppxGuard'
$prev = 'absent'
try {
    if (Test-Path $mark) {
        $prev = [string](Get-ItemProperty -Path $mark -ErrorAction Stop).PrevAutoDownload
    } else {
        try {
            $prev = [string](Get-ItemProperty -Path $policy -Name AutoDownload -ErrorAction Stop).AutoDownload
        } catch { $prev = 'absent' }
        New-Item -Path $mark -Force | Out-Null
        New-ItemProperty -Path $mark -Name PrevAutoDownload -Value $prev -PropertyType String -Force | Out-Null
    }
    # Never New-Item -Force an existing key: that wipes its values.
    if (-not (Test-Path $policy)) { New-Item -Path $policy -Force | Out-Null }
    New-ItemProperty -Path $policy -Name AutoDownload -Value 2 -PropertyType DWord -Force | Out-Null
    Stop-Service -Name InstallService -Force -ErrorAction SilentlyContinue
    Write-Output ('GUESTOS_APPX policy=set prev=' + $prev)
} catch {
    Write-Output ('GUESTOS_APPX policy=error prev=' + $prev + ' err=' + (($_.Exception.Message -replace '[\r\n]+', ' ').Trim()))
}
"""

# __PACKAGES__ is replaced with a PowerShell array literal of validated names.
_REMEDIATE_PS = r"""
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
# Sysprep (without /quiet) keeps its error dialog open; end it before a rerun.
Get-Process -Name sysprep -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2
foreach ($name in @(__PACKAGES__)) {
    # Remove-AppxPackage reports success for a package that is not there, so
    # check before and after.
    if (-not (Get-AppxPackage -AllUsers -ErrorAction SilentlyContinue | Where-Object { $_.PackageFullName -eq $name })) {
        Write-Output ('GUESTOS_APPX_ABSENT ' + $name)
        continue
    }
    try {
        Remove-AppxPackage -Package $name -AllUsers -ErrorAction Stop
        if (Get-AppxPackage -AllUsers -ErrorAction SilentlyContinue | Where-Object { $_.PackageFullName -eq $name }) {
            Write-Output ('GUESTOS_APPX_FAILED ' + $name + ' still installed after removal')
        } else {
            Write-Output ('GUESTOS_APPX_REMOVED ' + $name)
        }
    } catch {
        Write-Output ('GUESTOS_APPX_FAILED ' + $name + ' ' + (($_.Exception.Message -replace '[\r\n]+', ' ').Trim()))
    }
}
# Keep the first run's Panther logs aside: the failure lines would otherwise
# still be in the tail and fail the rerun at once.
$pan = 'C:\Windows\System32\Sysprep\Panther'
foreach ($f in @('setupact.log', 'setuperr.log')) {
    $lp = Join-Path $pan $f
    if (Test-Path -LiteralPath $lp) {
        Move-Item -LiteralPath $lp -Destination ($lp + '.guestos-first-run') -Force -ErrorAction SilentlyContinue
    }
}
# Validation failed before generalize changed anything; make sure Sysprep's
# own state says "ready" so the rerun is accepted.
$st = 'HKLM:\SYSTEM\Setup\Status\SysprepStatus'
if (Test-Path $st) {
    Set-ItemProperty -Path $st -Name GeneralizationState -Value 7 -Type DWord -ErrorAction SilentlyContinue
    Set-ItemProperty -Path $st -Name CleanupState -Value 2 -Type DWord -ErrorAction SilentlyContinue
}
Write-Output 'GUESTOS_APPX remediate=done'
"""

# Panther: "Package <PackageFullName> was installed for a user, but not
# provisioned for all users. This package will not function properly in the
# sysprep image."
_NOT_PROVISIONED_RE = re.compile(
    r'Package\s+(\S+?)\s+was installed for a user,\s*but not provisioned for all users',
    re.I,
)
# Package full name: Name_Version_Arch_ResourceId_PublisherId. Only these
# characters ever reach PowerShell.
_PACKAGE_FULL_NAME_RE = re.compile(
    r'^[A-Za-z0-9.\-]{1,100}_[0-9.]{1,40}_[A-Za-z0-9]{0,10}_[A-Za-z0-9.~\-]{0,40}_[a-z0-9]{1,20}$'
)
_SETUPACT = r'C:\Windows\System32\Sysprep\Panther\setupact.log'


def _encoded(script):
    b64 = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    return (
        'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass '
        f'-EncodedCommand {b64}'
    )


def build_block_command():
    """Guest command line that blocks Store auto-updates (client only)."""
    return _encoded(_BLOCK_PS)


def parse_block_output(raw):
    """Return ``{'ran', 'skipped', 'policy', 'prev', 'error'}``."""
    out = {'ran': False, 'skipped': None, 'policy': None, 'prev': None, 'error': None}
    for line in (raw or '').splitlines():
        line = line.strip()
        if line.startswith('GUESTOS_APPX skipped='):
            out.update(ran=True, skipped=line.split('=', 1)[1].strip() or 'unknown')
        elif line.startswith('GUESTOS_APPX policy='):
            out['ran'] = True
            rest = line[len('GUESTOS_APPX '):]
            head, _, err = rest.partition(' err=')
            for part in head.split():
                key, _, value = part.partition('=')
                if key in ('policy', 'prev'):
                    out[key] = value
            out['error'] = err.strip() or None
    return out


def summarize_block(result):
    if not result or not result.get('ran'):
        return 'Store-app guard: no answer from guest (continuing).'
    if result.get('skipped'):
        return f"Store-app guard: skipped ({result['skipped']} edition)."
    if result.get('policy') == 'set':
        return 'Store-app guard: Store auto-update blocked until setup finishes.'
    return f"Store-app guard: could not block Store auto-update ({result.get('error') or 'unknown'})."


def block_store_updates(vmid, on_progress=None):
    """Block Store auto-updates before Sysprep. Never raises."""
    if on_progress:
        on_progress('Blocking Store app updates before Sysprep...')
    try:
        raw = run_command_in_guest(vmid, build_block_command(), retries=3, retry_delay=10)
    except Exception as e:  # noqa: BLE001
        _log.warning('VM %s Store-app guard failed: %s', vmid, e)
        return {'ran': False, 'skipped': None, 'policy': None, 'prev': None, 'error': str(e)[:300]}
    result = parse_block_output(raw)
    _log.info('VM %s %s', vmid, summarize_block(result))
    return result


def find_unprovisioned_packages(*texts):
    """Package full names Sysprep reported as installed-but-not-provisioned.

    Only names that look like a valid package full name are returned (unique,
    in order of appearance).
    """
    seen = []
    for text in texts:
        for m in _NOT_PROVISIONED_RE.finditer(text or ''):
            name = m.group(1).strip().rstrip('.,;')
            if _PACKAGE_FULL_NAME_RE.match(name) and name not in seen:
                seen.append(name)
    return seen


def build_remediate_command(packages):
    """Guest command removing exactly ``packages`` (validated full names)."""
    names = [p for p in packages if _PACKAGE_FULL_NAME_RE.match(p or '')]
    if not names:
        raise ValueError('no valid package names')
    literal = ', '.join(f"'{n}'" for n in names)
    return _encoded(_REMEDIATE_PS.replace('__PACKAGES__', literal))


def parse_remediate_output(raw):
    """Return ``(removed, failed)``.

    A package Sysprep named that is no longer installed counts as resolved
    and is listed in ``removed`` with an "(already gone)" note.
    """
    removed, failed = [], []
    for line in (raw or '').splitlines():
        line = line.strip()
        if line.startswith('GUESTOS_APPX_REMOVED '):
            removed.append(line.split(' ', 1)[1].strip())
        elif line.startswith('GUESTOS_APPX_ABSENT '):
            removed.append(line.split(' ', 1)[1].strip() + ' (already gone)')
        elif line.startswith('GUESTOS_APPX_FAILED '):
            failed.append(line.split(' ', 1)[1].strip())
    return removed, failed


def remediate_unprovisioned_apps(vmid, failure_text='', on_progress=None):
    """After a Sysprep app-validation failure, remove the apps it named.

    Reads the Panther ``setupact.log`` tail for the full list (the failure
    message only carries an excerpt). Returns ``(packages, removed, failed)``;
    ``removed`` is empty when nothing was named or nothing could be removed,
    in which case the caller should not rerun Sysprep. Never raises.
    """
    from app.sysprep_power import _read_guest_log_tail

    tail = ''
    try:
        tail = _read_guest_log_tail(vmid, _SETUPACT, lines=600)
    except Exception as e:  # noqa: BLE001
        _log.info('VM %s could not read setupact.log for remediation: %s', vmid, e)
    packages = find_unprovisioned_packages(failure_text, tail)
    if not packages:
        return [], [], []
    if on_progress:
        on_progress(
            f"Sysprep rejected {len(packages)} user-only Store app(s); removing: "
            + ', '.join(packages[:5]) + (' …' if len(packages) > 5 else '')
        )
    try:
        raw = run_command_in_guest(vmid, build_remediate_command(packages), retries=3, retry_delay=10)
    except Exception as e:  # noqa: BLE001
        _log.warning('VM %s Store-app remediation failed: %s', vmid, e)
        return packages, [], [f'{p} {str(e)[:120]}' for p in packages]
    removed, failed = parse_remediate_output(raw)
    _log.info('VM %s Store-app remediation: removed=%s failed=%s', vmid, removed, failed)
    return packages, removed, failed
