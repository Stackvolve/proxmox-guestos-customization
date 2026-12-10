"""Store-app guard around Sysprep (app/appx_guard.py)."""
import base64

import pytest

import app.appx_guard as ag


def _decode(cmd):
    return base64.b64decode(cmd.rsplit(' ', 1)[-1]).decode('utf-16-le')


PKG = 'Microsoft.Copilot_1.2.3.0_x64__8wekyb3d8bbwe'
BUNDLE = 'Microsoft.WindowsCalculator_2024.401.618.0_neutral_~_8wekyb3d8bbwe'
PANTHER = (
    '2026-12-10 20:00:01, Error SYSPRP Package ' + PKG + ' was installed for a user, '
    'but not provisioned for all users. This package will not function properly in the '
    'sysprep image.\r\n'
    '2026-12-10 20:00:01, Error SYSPRP Failed to remove apps for the current user: 0x80073cf2.\r\n'
    '2026-12-10 20:00:02, Error SYSPRP Package ' + BUNDLE + ' was installed for a user, '
    'but not provisioned for all users.\r\n'
)


def test_block_command_is_client_only_and_keeps_previous_policy():
    cmd = ag.build_block_command()
    assert cmd.startswith('powershell.exe -NoProfile -NonInteractive')
    script = _decode(cmd)
    assert '$os.ProductType -ne 1' in script
    assert r'HKLM:\SOFTWARE\Policies\Microsoft\WindowsStore' in script
    assert 'AutoDownload -Value 2' in script
    assert r'HKLM:\SOFTWARE\GuestOSAppxGuard' in script and 'PrevAutoDownload' in script
    assert 'if (-not (Test-Path $policy)) { New-Item -Path $policy -Force' in script
    assert 'Stop-Service -Name InstallService' in script
    # Prevention only: nothing is removed before Sysprep.
    assert 'Remove-AppxPackage' not in script


def test_parse_block_output():
    r = ag.parse_block_output('GUESTOS_APPX policy=set prev=absent\r\n')
    assert r == {'ran': True, 'skipped': None, 'policy': 'set', 'prev': 'absent', 'error': None}
    assert 'blocked' in ag.summarize_block(r)
    r = ag.parse_block_output('GUESTOS_APPX skipped=server')
    assert r['skipped'] == 'server' and 'skipped (server' in ag.summarize_block(r)
    r = ag.parse_block_output('GUESTOS_APPX policy=error prev=4 err=Access is denied.')
    assert r['policy'] == 'error' and r['prev'] == '4' and r['error'] == 'Access is denied.'
    assert 'could not block' in ag.summarize_block(r)
    assert 'no answer' in ag.summarize_block(ag.parse_block_output('noise'))
    assert 'no answer' in ag.summarize_block(None)


def test_block_store_updates_never_raises(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError('agent gone')

    monkeypatch.setattr(ag, 'run_command_in_guest', _boom)
    r = ag.block_store_updates(5)
    assert r['ran'] is False and 'agent gone' in r['error']


def test_block_store_updates_reports_progress(monkeypatch):
    monkeypatch.setattr(ag, 'run_command_in_guest',
                        lambda *a, **k: 'GUESTOS_APPX policy=set prev=absent')
    progress = []
    r = ag.block_store_updates(5, on_progress=progress.append)
    assert r['policy'] == 'set'
    assert progress == ['Blocking Store app updates before Sysprep...']


def test_find_unprovisioned_packages_from_panther():
    assert ag.find_unprovisioned_packages(PANTHER) == [PKG, BUNDLE]
    # Duplicates across the failure message and the log tail collapse.
    assert ag.find_unprovisioned_packages(PANTHER, PANTHER) == [PKG, BUNDLE]
    assert ag.find_unprovisioned_packages('Sysprep failed: something else', '') == []


@pytest.mark.parametrize('bad', [
    "Evil';Remove-Item C:\\ -Recurse;'_1.0_x64__abc",
    'NoUnderscores',
    'Name_1.0_x64__PUBLISHER$(calc)',
    'Name_notaversion_x64__abc',
])
def test_unsafe_package_names_are_ignored(bad):
    text = f'Package {bad} was installed for a user, but not provisioned for all users.'
    assert ag.find_unprovisioned_packages(text) == []
    with pytest.raises(ValueError):
        ag.build_remediate_command([bad])


def test_remediate_command_removes_only_named_packages():
    script = _decode(ag.build_remediate_command([PKG, BUNDLE]))
    assert f"@('{PKG}', '{BUNDLE}')" in script
    assert 'Remove-AppxPackage -Package $name -AllUsers' in script
    assert 'Stop-Process' in script  # ends the Sysprep error dialog before a rerun
    assert 'GeneralizationState -Value 7' in script
    # The first run's failure lines must not fail the rerun.
    assert "'setupact.log', 'setuperr.log'" in script and '.guestos-first-run' in script
    assert script.index('Stop-Process') < script.index('Move-Item')
    # No discovery: Get-AppxPackage only checks the named packages before/after.
    assert script.count("$_.PackageFullName -eq $name") == 2
    assert 'GUESTOS_APPX_ABSENT' in script and 'still installed after removal' in script


def test_parse_remediate_output_absent_counts_as_resolved():
    removed, failed = ag.parse_remediate_output(
        f'GUESTOS_APPX_ABSENT {PKG}\r\nGUESTOS_APPX_FAILED {BUNDLE} still installed after removal\r\n')
    assert removed == [f'{PKG} (already gone)']
    assert failed == [f'{BUNDLE} still installed after removal']


def test_remediate_reads_panther_and_removes(monkeypatch):
    import app.sysprep_power as sp

    monkeypatch.setattr(sp, '_read_guest_log_tail', lambda vmid, path, lines=80: PANTHER)
    seen = {}

    def _run(vmid, cmd, retries=8, retry_delay=15):
        seen['script'] = _decode(cmd)
        return (f'GUESTOS_APPX_REMOVED {PKG}\r\nGUESTOS_APPX_FAILED {BUNDLE} Access is denied.\r\n'
                'GUESTOS_APPX remediate=done')

    monkeypatch.setattr(ag, 'run_command_in_guest', _run)
    progress = []
    pkgs, removed, failed = ag.remediate_unprovisioned_apps(
        9, 'Sysprep failed in guest', on_progress=progress.append)
    assert pkgs == [PKG, BUNDLE]
    assert removed == [PKG]
    assert failed == [f'{BUNDLE} Access is denied.']
    assert PKG in seen['script'] and BUNDLE in seen['script']
    assert progress and 'rejected 2 user-only Store app(s)' in progress[0]


def test_remediate_nothing_named_runs_nothing(monkeypatch):
    import app.sysprep_power as sp

    monkeypatch.setattr(sp, '_read_guest_log_tail', lambda *a, **k: 'Sysprep failed: other')
    monkeypatch.setattr(ag, 'run_command_in_guest', lambda *a, **k: pytest.fail('should not run'))
    assert ag.remediate_unprovisioned_apps(9, 'other failure') == ([], [], [])


def test_remediate_never_raises(monkeypatch):
    import app.sysprep_power as sp

    monkeypatch.setattr(sp, '_read_guest_log_tail', lambda *a, **k: PANTHER)

    def _boom(*a, **k):
        raise RuntimeError('agent gone')

    monkeypatch.setattr(ag, 'run_command_in_guest', _boom)
    pkgs, removed, failed = ag.remediate_unprovisioned_apps(9, '')
    assert pkgs == [PKG, BUNDLE] and removed == [] and len(failed) == 2


def test_marker_key_survives_sysprep_file_write():
    """Writing the sysprep files recreates HKLM\\SOFTWARE\\GuestOS with
    New-Item -Force (wiping subkeys); the restore marker must live elsewhere."""
    import inspect

    import app.sysprep_render as sr

    bs = chr(92)
    script = _decode(ag.build_block_command())
    assert "$mark = 'HKLM:" + bs + "SOFTWARE" + bs + "GuestOSAppxGuard'" in script
    assert "SOFTWARE" + bs + "GuestOS" + bs not in script
    src = inspect.getsource(sr)
    assert ("New-Item -Path 'HKLM:" + bs * 2 + "SOFTWARE" + bs * 2 + "GuestOS' -Force") in src
