"""Tests for the sysprep template rendering and network validation.

These lock in the behaviour that the sysprep workflow actually applies the
hostname (unattend ComputerName) and static network config (setup.ps1), and
that untrusted values are validated before being rendered into the non-escaped
PowerShell script.
"""
import base64
import json
import re
import runpy
import shutil
import subprocess
from pathlib import Path
from xml.etree import ElementTree

import pytest

from app import app as flask_app
from app.celery_app import (
    _validate_sysprep_network,
    _prepare_domain_join,
    _render_sysprep_files,
)
from app.sysprep_render import _decide_skip_oobe, _specialize_cmd_bytes
from app.validators import ValidationError


def _base_data():
    return {
        'hostname': 'WINSRV19-01',
        'timezone': 'Central European Standard Time',
        'administrator_password': 'Sup3r$ecret',
        'ip_address': '10.0.5.20',
        'netmask_cidr': '24',
        'gateway': '10.0.5.1',
        'dns_servers': '10.0.5.1, 8.8.8.8',
        'primary_mac_address': 'BC:24:11:AA:BB:CC',
    }


def test_validate_builds_dns_list_and_normalizes():
    data = _base_data()
    data['hostname'] = 'web-01.corp.local'
    _validate_sysprep_network(data)
    assert data['dns_list'] == ['10.0.5.1', '8.8.8.8']
    assert data['netmask_cidr'] == 24  # coerced to int
    assert data['hostname'] == 'web-01'  # first DNS label only


@pytest.mark.parametrize('field,value', [
    ('ip_address', '10.0.5.999'),
    ('ip_address', "1.2.3.4'; Remove-Item C:\\ #"),  # injection attempt
    ('gateway', 'not-an-ip'),
    ('netmask_cidr', '40'),
    ('dns_servers', '10.0.5.1, bogus'),
    ('primary_mac_address', 'ZZ:ZZ'),
])
def test_validate_rejects_bad_input(field, value):
    data = _base_data()
    data[field] = value
    with pytest.raises(ValidationError):
        _validate_sysprep_network(data)


def test_unattend_sets_hostname_and_timezone():
    data = _base_data()
    with flask_app.app_context():
        _validate_sysprep_network(data)
        xml, _ps1, _cmd = _render_sysprep_files(data)
    xml = xml.decode()
    assert '<ComputerName>WINSRV19-01</ComputerName>' in xml
    assert '<TimeZone>Central European Standard Time</TimeZone>' in xml
    assert '<InputLocale>en-US</InputLocale>' in xml
    assert 'GuestOS-RegisterSetup.cmd' in xml
    assert 'GuestOS-Specialize.cmd' in xml
    assert 'GuestOS-RunHidden.vbs' in xml
    assert 'wscript.exe //B //nologo' in xml
    assert 'register SYSTEM AtStartup setup task' in xml
    assert '<FirstLogonCommands>' not in xml
    assert '<AutoLogon>' not in xml
    assert 'GUESTOS_SETUP_B64' not in xml  # must NOT embed huge blob in unattend (hangs Sysprep)

    assert 'Microsoft-Windows-Setup' not in xml
    assert '<WillShowUI>' not in xml
    assert '<ProductKey>' not in xml
    assert 'SetupDisplayedProductKey' not in xml  # VL / non-eval path
    # Long specialize work is in GuestOS-Specialize.cmd (Path ≳259 → 0x80220005).
    assert 'net user Administrator /active:yes' not in xml
    assert all(
        'EnableFirstLogonAnimation' not in p and 'FilterAdministratorToken' not in p
        for p in re.findall(r'<Path>([^<]*)</Path>', xml)
    )
    spec = _specialize_cmd_bytes(False).decode()
    assert 'net user Administrator /active:yes' in spec
    assert 'UnattendCreatedUser' in spec
    assert 'SetupDisplayedProductKey' not in spec
    assert 'EnableFirstLogonAnimation' in spec
    assert 'FilterAdministratorToken' in spec
    # Client OOBE needs LocalAccounts when AutoLogon is absent (Server-only HideLocalAccountScreen).
    assert '<LocalAccounts>' in xml
    assert '<Name>GuestOSOobe</Name>' in xml
    assert '<HideOEMRegistrationScreen>true</HideOEMRegistrationScreen>' in xml


def test_unattend_evaluation_skips_product_key_and_marks_oobe():
    data = _base_data()
    data['windows_evaluation'] = True
    data['product_key'] = 'N69G4-B89J2-4G8F4-WWYCC-J464C'  # must be ignored for Eval
    with flask_app.app_context():
        _validate_sysprep_network(data)
        xml, _ps1, _cmd = _render_sysprep_files(data)
    xml = xml.decode()
    assert '<ProductKey>' not in xml
    assert 'SetupDisplayedProductKey' not in xml
    assert 'GuestOS-Specialize.cmd' in xml
    spec = _specialize_cmd_bytes(True).decode()
    assert 'SetupDisplayedProductKey' in spec
    assert 'UnattendCreatedUser' in spec
    assert 'mark unattend-created user for OOBE' not in xml
    assert 'GuestOS: enable Administrator, OOBE/UAC specialize regs' in xml
    assert 'GuestOS-RegisterSetup.cmd' in xml
    assert '<LocalAccounts>' in xml
    assert '<Name>GuestOSOobe</Name>' in xml
    assert '<AutoLogon>' not in xml
    assert '<FirstLogonCommands>' not in xml
    assert 'EnableFirstLogonAnimation' in spec
    assert 'FilterAdministratorToken' in spec


def test_specialize_deletes_markers_left_in_the_template():
    for evaluation in (False, True):
        lines = _specialize_cmd_bytes(evaluation).decode().split('\r\n')
        deleted = [ln for ln in lines if ln.startswith('del ')]
        cleared = [ln for ln in lines if ln.startswith('reg delete ')]
        assert deleted == [
            f'del /f /q "{folder}\\GuestOS\\{name}" 2>nul'
            for folder in (r'C:\ProgramData', r'C:\Windows')
            for name in ('setup.done', 'setup.failed', 'setup.pending_reboot', 'join-diag.txt')
        ]
        assert cleared == [
            f'reg delete "HKLM\\SOFTWARE\\GuestOS" /v {name} /f >nul 2>&1'
            for name in (
                'SetupStatus', 'SetupDetail', 'SetupJoinMethod', 'SetupJoinError', 'SetupUtc',
            )
        ]
        assert lines[0] == '@echo off' and lines[1:9] == deleted and lines[9:14] == cleared
        assert lines[-2:] == ['exit /b 0', '']
    with flask_app.app_context():
        xml, _ps1, _cmd = _render_sysprep_files(_base_data())
    xml = xml.decode()
    # Before the setup task exists, so a new marker is never deleted.
    assert xml.index('GuestOS-Specialize.cmd</Path>') < xml.index('GuestOS-RegisterSetup.cmd</Path>')


def test_old_markers_are_deleted_before_sysprep(monkeypatch):
    import app.sysprep_render as sr

    sent = []
    monkeypatch.setattr(sr, 'run_command_in_guest', lambda vmid, cmd, **_k: sent.append((vmid, cmd)))
    sr._delete_old_markers(7)
    (vmid, command), = sent
    # A list keeps the quoted paths; a string would be shlex-split by proxmoxer.
    assert vmid == 7 and command[:2] == ['cmd.exe', '/c'] and len(command) == 3
    assert command[2].split(' & ') == [
        f'del /f /q "{folder}\\GuestOS\\{name}" 2>nul'
        for folder in (r'C:\ProgramData', r'C:\Windows')
        for name in ('setup.done', 'setup.failed', 'setup.pending_reboot', 'join-diag.txt')
    ] + [
        f'reg delete "HKLM\\SOFTWARE\\GuestOS" /v {name} /f 2>nul'
        for name in (
            'SetupStatus', 'SetupDetail', 'SetupJoinMethod', 'SetupJoinError', 'SetupUtc',
        )
    ] + ['exit 0']

    def _lost(*_a, **_k):
        raise Exception('QEMU guest agent is not running')

    monkeypatch.setattr(sr, 'run_command_in_guest', _lost)
    sr._delete_old_markers(7)  # specialize deletes them again: not worth failing the build


def test_unattend_runsynchronous_paths_fit_specialize_limit():
    for evaluation in (False, True):
        data = _base_data()
        data['windows_evaluation'] = evaluation
        with flask_app.app_context():
            _validate_sysprep_network(data)
            xml, _ps1, _cmd = _render_sysprep_files(data)
        paths = re.findall(r'<Path>([^<]*)</Path>', xml.decode())
        assert paths, evaluation
        for p in paths:
            assert len(p) <= 259, (evaluation, len(p), p)


def test_unattend_includes_product_key_when_set():
    from app.windows_product_keys import _SERVER_GVLK

    key = _SERVER_GVLK[(2022, 'standard')]
    data = _base_data()
    data['product_key'] = key
    data['windows_evaluation'] = False
    with flask_app.app_context():
        _validate_sysprep_network(data)
        xml, _ps1, _cmd = _render_sysprep_files(data)
    xml = xml.decode()
    assert f'<ProductKey>{key}</ProductKey>' in xml
    assert 'Microsoft-Windows-Setup' not in xml


def test_validate_rejects_bad_product_key():
    data = _base_data()
    data['product_key'] = 'short'
    with pytest.raises(ValidationError):
        _validate_sysprep_network(data)


def test_ensure_server_product_key_injects_gvlk(monkeypatch):
    from app.sysprep_render import _ensure_server_product_key
    from app.windows_product_keys import _SERVER_GVLK

    monkeypatch.setattr('app.proxmox.is_windows_server_template', lambda *a, **k: True)
    monkeypatch.setattr(
        'app.sysprep_render._read_guest_windows_edition',
        lambda vmid: ('ServerStandard', 'Microsoft Windows Server 2022 Standard', 20348),
    )
    monkeypatch.setattr(
        'app.sysprep_render._guess_server_year_from_template',
        lambda vmid: 2022,
    )
    data = {'template_vmid': 130, 'product_key': ''}
    with flask_app.app_context():
        _ensure_server_product_key(data, 999)
    assert data['product_key'] == _SERVER_GVLK[(2022, 'standard')]
    assert data['windows_evaluation'] is False


def test_ensure_server_product_key_skips_eval_gvlk(monkeypatch):
    from app.sysprep_render import _ensure_server_product_key

    monkeypatch.setattr('app.proxmox.is_windows_server_template', lambda *a, **k: True)
    monkeypatch.setattr(
        'app.sysprep_render._read_guest_windows_edition',
        lambda vmid: (
            'ServerStandardEval',
            'Microsoft Windows Server 2019 Standard Evaluation',
            17763,
        ),
    )
    monkeypatch.setattr(
        'app.sysprep_render._guess_server_year_from_template',
        lambda vmid: 2019,
    )
    data = {'template_vmid': 120, 'product_key': ''}
    with flask_app.app_context():
        _ensure_server_product_key(data, 999)
    assert data['product_key'] == ''
    assert data['windows_evaluation'] is True


def test_ensure_server_product_key_skips_non_server(monkeypatch):
    from app.sysprep_render import _ensure_server_product_key

    monkeypatch.setattr('app.proxmox.is_windows_server_template', lambda *a, **k: False)
    data = {'template_vmid': 100, 'product_key': ''}
    with flask_app.app_context():
        _ensure_server_product_key(data, 999)
    assert data.get('product_key', '') == ''
    assert data['windows_evaluation'] is False


def test_ensure_server_product_key_skips_unknown_edition(monkeypatch):
    """Fail closed: empty edition must not invent a Standard GVLK."""
    from app.sysprep_render import _ensure_server_product_key

    monkeypatch.setattr('app.proxmox.is_windows_server_template', lambda *a, **k: True)
    monkeypatch.setattr(
        'app.sysprep_render._read_guest_windows_edition',
        lambda vmid: ('', '', 0),
    )
    monkeypatch.setattr(
        'app.sysprep_render._guess_server_year_from_template',
        lambda vmid: 2022,
    )
    data = {'template_vmid': 130, 'product_key': ''}
    with flask_app.app_context():
        _ensure_server_product_key(data, 999)
    assert data['product_key'] == ''
    assert data['windows_evaluation'] is False


def test_ensure_server_product_key_keeps_override(monkeypatch):
    from app.sysprep_render import _ensure_server_product_key
    from app.windows_product_keys import _SERVER_GVLK

    key = _SERVER_GVLK[(2022, 'datacenter')]

    monkeypatch.setattr('app.proxmox.is_windows_server_template', lambda *a, **k: True)
    monkeypatch.setattr(
        'app.sysprep_render._read_guest_windows_edition',
        lambda vmid: ('ServerDatacenter', 'x', 20348),
    )
    data = {'template_vmid': 130, 'product_key': key}
    with flask_app.app_context():
        _ensure_server_product_key(data, 999)
    assert data['product_key'] == key
    assert data['windows_evaluation'] is False


def test_unattend_uses_selected_locale():
    data = _base_data()
    data['locale'] = 'de-DE'
    with flask_app.app_context():
        _validate_sysprep_network(data)
        xml, _ps1, _cmd = _render_sysprep_files(data)
    xml = xml.decode()
    assert '<UILanguage>de-DE</UILanguage>' in xml
    assert '<SystemLocale>de-DE</SystemLocale>' in xml


def test_setup_ps1_contains_network_config():
    data = _base_data()
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    ps1 = ps1.decode()
    assert 'nicsBlob' in ps1 or 'nics_b64' in ps1 or '$nicsBlob' in ps1
    blob_line = [ln for ln in ps1.splitlines() if '$nicsBlob' in ln][0]
    b64 = blob_line.split("'", 2)[1]
    nics = json.loads(base64.b64decode(b64))
    assert nics[0]['ip'] == '10.0.5.20'
    assert nics[0]['prefix'] == 24
    assert nics[0]['gateway'] == '10.0.5.1'
    assert nics[0]['dns'] == ['10.0.5.1', '8.8.8.8']
    assert nics[0]['mac'] == 'BC:24:11:AA:BB:CC'
    assert nics[0]['ipv6'] is False
    assert 'New-NetRoute' in ps1
    assert 'New-NetIPAddress' in ps1
    assert r"C:\ProgramData\GuestOS\setup.log" in ps1


def test_setup_ps1_resets_recycle_bin_on_data_volumes():
    data = _base_data()
    data['manage_disks'] = True
    data['disk_plan_b64'] = base64.b64encode(
        json.dumps(
            [
                {'role': 'os', 'serial': 'guestos-os'},
                {
                    'role': 'data',
                    'serial': 'guestos-data-0',
                    'drive_letter': 'D',
                    'label': 'Data',
                    'reformat': False,
                },
            ]
        ).encode('utf-8')
    ).decode('ascii')
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    if isinstance(ps1, bytes):
        ps1 = ps1.decode()
    assert 'Reset-GuestOsRecycleBin' in ps1
    assert 'pending_reboot' in ps1
    assert 'Ensure-GuestOsSetupTask' in ps1
    assert 'Invoke-GuestOsHidden' in ps1
    assert 'Disable-GuestOsSetupTask' in ps1
    assert 'Wait-GuestOsNetworkReady' in ps1
    assert 'Keep-GuestOsAutoLogonForReboot' not in ps1
    assert 'GuestOSFinalizeSetup' not in ps1
    assert 'AutoAdminLogon' in ps1  # scrub leftover only
    assert 'pending_reboot observed -- marking setup done' in ps1
    assert 'Invoke-GuestOsSessionEnd' in ps1
    assert 'Invoke-GuestOsLogoff' not in ps1
    assert 'Removing stale pagefile' in ps1
    assert 'function Reset-GuestOsRecycleBin' in ps1
    assert "Remove-Item -LiteralPath $path -Recurse -Force" in ps1
    assert 'Reset-GuestOsRecycleBin -Letter $Letter' in ps1
    assert 'function Test-GuestOsRecycleBinCorrupted' in ps1
    assert 'Repair-GuestOsSystemRecycleBinIfCorrupt' in ps1
    assert "C: Recycle Bin is corrupted; resetting." in ps1


def test_setup_ps1_repairs_corrupt_c_recycle_bin_without_disk_plan():
    data = _base_data()
    data['manage_disks'] = False
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    if isinstance(ps1, bytes):
        ps1 = ps1.decode()
    assert 'function Get-GuestOsMachineSid' in ps1
    assert 'function Test-GuestOsRecycleBinCorrupted' in ps1
    assert 'function Repair-GuestOsSystemRecycleBinIfCorrupt' in ps1
    assert "Repair-GuestOsSystemRecycleBinIfCorrupt" in ps1
    assert "name -notlike ($machineSid + '-*')" in ps1
    assert ps1.count('Repair-GuestOsSystemRecycleBinIfCorrupt') >= 3


def test_setup_complete_defers_to_scheduled_task():
    """SetupComplete must not run setup.ps1 (specialize cleanup drops ProgramData)."""
    data = _base_data()
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, _ps1, cmd = _render_sysprep_files(data)
    cmd = cmd.decode()
    assert 'deferring GuestOS setup.ps1 to GuestOS-Setup scheduled task' in cmd
    assert 'GuestOS-RegisterSetup.cmd' in cmd
    assert r'C:\ProgramData\GuestOS\setup.ps1' not in cmd
    assert 'powershell.exe -File' not in cmd


def test_setup_ps1_optional_ipv6():
    data = _base_data()
    data['enable_ipv6'] = True
    data['ipv6_address'] = '2001:db8::10'
    data['ipv6_prefix'] = 64
    data['ipv6_gateway'] = '2001:db8::1'
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    assert data['enable_ipv6'] is True
    blob_line = [ln for ln in ps1.decode().splitlines() if '$nicsBlob' in ln][0]
    nics = json.loads(base64.b64decode(blob_line.split("'", 2)[1]))
    assert nics[0]['ipv6'] is True
    assert nics[0]['ip6'] == '2001:db8::10'
    assert nics[0]['prefix6'] == 64


def test_workgroup_when_not_joining_domain():
    data = _base_data()
    data['workgroup'] = 'LABNET'
    _prepare_domain_join(data)
    assert data['join_domain'] is False
    assert data['workgroup'] == 'LABNET'
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    assert "Add-Computer -WorkGroupName $workgroup" in ps1.decode()


def test_setup_ps1_enables_admin_and_removes_other_local_users():
    data = _base_data()
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    ps1 = ps1.decode()
    assert "Enable-LocalUser -Name 'Administrator'" in ps1
    assert 'Remove-LocalUser' in ps1
    assert 'keepLocalUsers' in ps1
    keep_block = ps1.split('keepLocalUsers')[1].split('Get-LocalUser')[0]
    assert 'defaultuser0' not in keep_block
    assert 'GuestOSOobe' not in keep_block
    assert r"C:\Users" in ps1
    assert r'^defaultuser\d+$' in ps1


def test_write_sysprep_files_registers_task_launcher(monkeypatch):
    """Host writes RegisterSetup + FirstLogon launcher before Sysprep."""
    from app import sysprep_render as sr

    written = []
    strict = []

    def _write(vmid, content, path, *, held_ok=False):
        written.append(path)
        if not held_ok:
            strict.append(path)
        return None

    monkeypatch.setattr(sr, 'write_file_to_guest', _write)
    monkeypatch.setattr(
        sr,
        'run_command_in_guest',
        lambda *a, **k: None,
    )
    monkeypatch.setattr(sr, '_unlock_guest_path', lambda *a, **k: None)
    with flask_app.app_context():
        sr._write_sysprep_files(1, b'<xml/>', b'# ps1', b'@echo off')
    # Read before the restart, so a file the agent still holds open is not enough.
    assert strict == [
        r'C:\Windows\System32\Sysprep\unattended.xml',
        r'C:\Windows\Temp\GuestOS-setup.staged.ps1',
    ]
    assert r'C:\Windows\System32\GuestOS-FirstLogon.cmd' in written
    assert r'C:\Windows\System32\GuestOS-RegisterSetup.cmd' in written
    assert r'C:\Windows\System32\GuestOS-Specialize.cmd' in written
    assert r'C:\Windows\System32\GuestOS-RegisterSetup.ps1' in written
    assert r'C:\Windows\System32\GuestOS-RunHidden.vbs' in written
    assert r'C:\Windows\Setup\Scripts\SetupComplete.cmd' in written


def test_register_setup_ps1_has_startup_and_first_boot_triggers():
    """AtStartup alone is missed when registered during specialize; Once+repeat covers first boot."""
    from flask import render_template

    with flask_app.app_context():
        ps1 = render_template('sysprep/GuestOS-RegisterSetup.ps1')
    assert 'New-ScheduledTaskTrigger -AtStartup' in ps1
    assert 'RepetitionInterval' in ps1
    assert '-Once' in ps1
    assert 'Hours 24' in ps1
    assert 'first boot' in ps1.lower()
    # Fast first-boot catch-up: +30 s, then every minute (was +2 min / 2 min).
    assert '(Get-Date).AddSeconds(30)' in ps1
    assert 'RepetitionInterval (New-TimeSpan -Minutes 1)' in ps1
    assert 'AddMinutes(2)' not in ps1
    assert 'MultipleInstances IgnoreNew' in ps1
    assert "Execute 'wscript.exe'" in ps1
    assert 'GuestOS-RunHidden.vbs' in ps1
    assert "Execute 'cmd.exe'" not in ps1


def test_static_allows_empty_gateway():
    """Secondary / multi-homed NICs often omit a default gateway on purpose."""
    data = _base_data()
    data['gateway'] = ''
    _validate_sysprep_network(data)
    assert data['gateway'] == ''
    assert data['nics'][0]['gateway'] == ''


def test_multi_nic_second_without_gateway():
    data = _base_data()
    data['nics'] = [
        {
            'network_mode': 'static',
            'ip_address': '10.0.5.20',
            'netmask_cidr': '24',
            'gateway': '10.0.5.1',
            'dns_servers': '10.0.5.1',
            'bridge': 'vmbr0',
        },
        {
            'network_mode': 'static',
            'ip_address': '10.0.9.20',
            'netmask_cidr': '24',
            'gateway': '',
            'dns_servers': '',
            'bridge': 'vmbr1',
        },
    ]
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    assert data['nics'][0]['gateway'] == '10.0.5.1'
    assert data['nics'][1]['gateway'] == ''
    blob_line = [ln for ln in ps1.decode().splitlines() if '$nicsBlob' in ln][0]
    nics = json.loads(base64.b64decode(blob_line.split("'", 2)[1]))
    assert nics[1]['gateway'] == ''
    assert 'if ($gateway)' in ps1.decode()


# --- Network-ready wait -----------------------------------------------------

def test_setup_ps1_skips_network_ready_wait_for_static_only_plan():
    """Static-only NIC plans skip the pre-config wait (no routable IP yet)."""
    data = _base_data()
    with flask_app.app_context():
        _validate_sysprep_network(data)
        assert data['use_dhcp'] is False
        assert all(not n['use_dhcp'] for n in data['nics'])
        _xml, ps1, _cmd = _render_sysprep_files(data)
    ps1 = ps1.decode()
    assert 'function Wait-GuestOsNetworkReady' in ps1
    assert 'static plan; skipping network-ready wait' in ps1
    assert re.search(r'(?m)^Wait-GuestOsNetworkReady\s*$', ps1) is None


def test_setup_ps1_keeps_network_ready_wait_for_dhcp_plan():
    """DHCP plans still wait for a lease before applying NIC config."""
    data = _base_data()
    data['network_mode'] = 'dhcp'
    data.pop('ip_address')
    data.pop('gateway')
    with flask_app.app_context():
        _validate_sysprep_network(data)
        assert data['use_dhcp'] is True
        _xml, ps1, _cmd = _render_sysprep_files(data)
    ps1 = ps1.decode()
    assert 'static plan; skipping network-ready wait' not in ps1
    assert re.search(r'(?m)^Wait-GuestOsNetworkReady\s*$', ps1)


# --- DHCP mode --------------------------------------------------------------

def test_dhcp_mode_skips_static_and_enables_dhcp():
    data = _base_data()
    data['network_mode'] = 'dhcp'
    # ip/gateway intentionally absent -> must NOT be required in DHCP mode.
    data.pop('ip_address'); data.pop('gateway')
    with flask_app.app_context():
        _validate_sysprep_network(data)
        assert data['use_dhcp'] is True
        _xml, ps1, _cmd = _render_sysprep_files(data)
    ps1 = ps1.decode()
    assert '-Dhcp Enabled' in ps1
    blob_line = [ln for ln in ps1.splitlines() if '$nicsBlob' in ln][0]
    nics = json.loads(base64.b64decode(blob_line.split("'", 2)[1]))
    assert nics[0]['dhcp'] is True
    assert 'ipconfig /renew' in ps1  # must re-acquire lease after clearing IPs


def test_dhcp_with_dns_override_sets_servers():
    data = _base_data()
    data['network_mode'] = 'dhcp'
    data['dns_servers'] = '10.0.0.9'
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    ps1 = ps1.decode()
    blob_line = [ln for ln in ps1.splitlines() if '$nicsBlob' in ln][0]
    nics = json.loads(base64.b64decode(blob_line.split("'", 2)[1]))
    assert nics[0]['dns'] == ['10.0.0.9']
    assert 'Set-DnsClientServerAddress' in ps1


# --- Domain join ------------------------------------------------------------

def test_setup_ps1_clears_autologon_before_domain_join_reboot():
    """win11-logonui-bad-password: OOBE's queued sign-in for the removed
    GuestOSOobe account must be cleared before the join reboot, not after."""
    data = _base_data()
    data.update(join_domain=True, domain_name='lab.test',
                domain_username='joiner@lab.test', domain_password='p')
    _prepare_domain_join(data)
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    ps1 = ps1.decode('utf-8-sig')
    body = ps1.split('function Clear-GuestOsWinlogonSecrets', 1)[1]
    remove_users = body.index('Remove-LocalUser')
    first_clear = body.index('Clear-GuestOsWinlogonSecrets', remove_users)
    join_reboot = body.index("$rebootDetail = 'domain-join'")
    assert remove_users < first_clear < join_reboot
    assert 'DefaultUserName' in ps1 and 'ForceAutoLogon' in ps1


def test_setup_ps1_waits_for_oobe_before_accounts_and_join():
    """Win11: account cleanup / Add-Computer under a running OOBE broke OOBE,
    failed the join with 0x52e and signed out the first logon."""
    data = _base_data()
    data.update(join_domain=True, domain_name='lab.test',
                domain_username='joiner@lab.test', domain_password='p')
    _prepare_domain_join(data)
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    ps1 = ps1.decode('utf-8-sig')
    assert "IMAGE_STATE_COMPLETE" in ps1 and 'OOBEInProgress' in ps1
    assert 'Stopwatch' in ps1  # clock jumps during OOBE must not end the wait
    assert '$null = Wait-GuestOsOobeComplete' not in ps1  # would swallow its log
    wait_call = ps1.index('\nWait-GuestOsOobeComplete\n')
    assert ps1.index('Network configuration complete') < wait_call
    assert wait_call < ps1.index('Close-GuestOsUserSessions -Names')
    # The OOBE (defaultuserN) session must end by itself before any sign-out.
    session_wait = ps1.index('\nWait-GuestOsOobeSessionEnd\n')
    assert wait_call < session_wait < ps1.index('Close-GuestOsUserSessions -Names')
    assert "'^defaultuser\\d+$'" in ps1
    # First real logon still starts User OOBE unless LaunchUserOOBE is cleared
    # after machine OOBE; that pass logs the session off.
    skip_user_oobe = ps1.index('\nDisable-GuestOsUserOobe\n', session_wait)
    assert session_wait < skip_user_oobe < ps1.index('Close-GuestOsUserSessions -Names')
    assert 'LaunchUserOOBE' in ps1
    # The post-reboot path exits before later definitions, so the helper
    # must already exist when that path runs.
    assert ps1.index('function Disable-GuestOsUserOobe') < ps1.index('pending_reboot observed')
    assert ps1.index('Close-GuestOsUserSessions -Names') < ps1.index('Remove-LocalUser -Name')
    assert wait_call < ps1.index('Add-Computer -DomainName')
    assert "cmd.exe /c 'quser 2>nul'" in ps1



@pytest.mark.skipif(not shutil.which('pwsh'), reason='needs PowerShell (the CI runners have it)')
@pytest.mark.parametrize('steps, last, looks', [
    # Each step is one look: the session users, and whether a restart was requested.
    ('none:0', 'OOBE session ended', 1),  # Windows Server
    ('defaultuser0:0 none:0 none:0', 'OOBE session ended', 3),
    # OOBE closes its session to restart Windows: wait until the restart ends the script.
    ('defaultuser0:0 none:1 none:1 none:1 killed:1', 'waiting for the restart by Windows', 5),
    ('defaultuser0:0 none:0 none:1 killed:1', 'waiting for the restart by Windows', 4),
])
def test_wait_for_the_oobe_session_in_powershell(tmp_path, steps, last, looks):
    ps1 = (Path(__file__).parents[1] / 'app/templates/sysprep/setup.ps1').read_text(encoding='utf-8')
    functions = ps1[ps1.index('function Test-GuestOsRestartStarted'):ps1.index('# Called bare: Write-Output inside them')]
    script = tmp_path / 'wait.ps1'
    script.write_text(functions + r"""
$steps = '%s' -split ' '
$script:look = 0
function Get-GuestOsSessionUsers {
    $script:user, $script:asked = $steps[$script:look] -split ':'
    $script:look++
    if ($script:user -eq 'killed') { Write-Host "looks=$($script:look)"; exit 0 }
    if ($script:user -ne 'none') { $script:user }
}
function Get-WinEvent($FilterHashtable, $MaxEvents, $ErrorAction) {
    if ($FilterHashtable.Id -eq 6005) { return [pscustomobject]@{ RecordId = 50 } }
    [pscustomobject]@{ RecordId = $(if ($script:asked -eq '1') { 51 } else { 49 }) }
}
function Start-Sleep {}
Wait-GuestOsOobeSessionEnd
Write-Host "looks=$($script:look)"
""" % steps, encoding='utf-8')
    done = subprocess.run(['pwsh', '-NoProfile', '-File', str(script)], capture_output=True, text=True, timeout=60, check=True)
    lines = done.stdout.strip().splitlines()
    assert last in lines[-2] and lines[-1] == f'looks={looks}'


@pytest.mark.skipif(not shutil.which('pwsh'), reason='needs PowerShell (the CI runners have it)')
@pytest.mark.parametrize('done_after, recovery, last', [
    (0, 0, 'OOBE complete'),
    (3, 0, 'OOBE complete'),
    (3, 1, 'OOBE complete'),  # Windows recovered by itself
    (99, 0, 'FAILED: Windows did not finish its first start (OOBE) within 900s: ImageState=IMAGE_STATE_UNDEPLOYABLE'),
    (99, 1, 'FAILED: Windows did not finish its first start (OOBE) within 300s: '
            'ImageState=IMAGE_STATE_UNDEPLOYABLE, recovery page "Why did my PC restart?"'),
])
def test_unfinished_first_start_fails_the_setup_in_powershell(tmp_path, done_after, recovery, last):
    ps1 = (Path(__file__).parents[1] / 'app/templates/sysprep/setup.ps1').read_text(encoding='utf-8')
    functions = ps1[ps1.index('function Test-GuestOsOobeComplete'):ps1.index('function Close-GuestOsUserSessions')]
    # A clock that every wait moves on by a minute.
    functions = functions.replace('[System.Diagnostics.Stopwatch]::StartNew()', '$script:clock')
    script = tmp_path / 'wait.ps1'
    script.write_text(functions + r"""
$script:clock = [pscustomobject]@{ Elapsed = [pscustomobject]@{ TotalSeconds = 0 } }
$script:waits = 0
function Get-ItemProperty($Path, $ErrorAction) {
    $done = $script:waits -ge %d
    [pscustomobject]@{
        ImageState = $(if ($done) { 'IMAGE_STATE_COMPLETE' } else { 'IMAGE_STATE_UNDEPLOYABLE' })
        OOBEInProgress = [int](-not $done); SystemSetupInProgress = 0; RecoveryOOBEEnabled = %d
    }
}
function Start-Sleep { $script:waits++; $script:clock.Elapsed.TotalSeconds += 60 }
try { Wait-GuestOsOobeComplete } catch { Write-Output "FAILED: $($_.Exception.Message)" }
""" % (done_after, recovery), encoding='utf-8')
    done = subprocess.run(['pwsh', '-NoProfile', '-File', str(script)], capture_output=True, text=True, timeout=60, check=True)
    assert last in done.stdout.strip().splitlines()[-1]


def test_setup_ps1_does_not_go_on_with_an_unfinished_first_start():
    ps1 = _setup_ps1()
    wait = ps1.split('function Wait-GuestOsOobeComplete', 1)[1].split('\nfunction ', 1)[0]
    assert 'throw "Windows did not finish its first start' in wait and 'continuing anyway' not in wait
    # Inside the main try block, whose catch marks the setup failed.
    assert ps1.index('\ntry {\n\n') < ps1.index('\nWait-GuestOsOobeComplete\n') < ps1.index('-Status failed -Detail')


# --- Skip Windows' own first start (WINDOWS_SKIP_OOBE) -------------------------

def _oobe(data):
    with flask_app.app_context():
        xml = _render_sysprep_files(data)[0]
    ns = {'u': 'urn:schemas-microsoft-com:unattend'}
    return {e.tag.split('}')[1]: e.text for e in ElementTree.fromstring(xml).find('.//u:OOBE', ns)}


def test_unattend_skips_oobe_only_when_asked():
    usual = _oobe(_base_data())
    assert not [name for name in usual if name.startswith('Skip')]
    # Everything else stays: without the pages answered, a Windows that ignores the
    # setting would stop and ask.
    assert _oobe({**_base_data(), 'skip_oobe': True}) == {
        **usual, 'SkipMachineOOBE': 'true', 'SkipUserOOBE': 'true'}


@pytest.mark.parametrize('value, skip', [(None, True), ('', True), ('true', True), ('false', False)])
def test_oobe_is_skipped_unless_turned_off(monkeypatch, value, skip):
    if value is None:
        monkeypatch.delenv('WINDOWS_SKIP_OOBE', raising=False)
    else:
        monkeypatch.setenv('WINDOWS_SKIP_OOBE', value)
    assert runpy.run_path('config.py')['WINDOWS_SKIP_OOBE'] is skip


@pytest.mark.parametrize('setting, edition, template, skip', [
    (False, ('Enterprise', 'Microsoft Windows 11 Enterprise', 26200), ('win11', '', 'win11'), False),
    (True, ('Enterprise', 'Microsoft Windows 11 Enterprise', 26200), ('any', '', 'win11'), True),
    (True, ('Professional', 'Microsoft Windows 10 Pro', 19045), ('any', '', 'win10'), True),
    # The guest knows better than a wrong template name.
    (True, ('ServerStandard', 'Microsoft Windows Server 2022 Standard', 20348), ('win11', '', 'win11'), False),
    (True, ('ServerStandardEval', '', 0), ('any', '', 'win11'), False),
    # No answer from the guest: the template's name or tag, never its ostype.
    (True, None, ('Win11-templ2', '', 'win11'), True),
    (True, None, ('any', 'windows11', 'win10'), True),
    (True, None, ('any', '', 'win11'), False),
    (True, ('', '', 0), ('any', 'windowsserver2025', 'win11'), False),
    # Nothing can be read: the build goes on, without the skip.
    (True, None, None, False),
])
def test_oobe_is_skipped_on_windows_10_and_11_only(monkeypatch, setting, edition, template, skip):
    def read(_vmid):
        if edition is None:
            raise RuntimeError('agent gone')
        return edition
    monkeypatch.setitem(flask_app.config, 'WINDOWS_SKIP_OOBE', setting)
    monkeypatch.setattr('app.sysprep_render._read_guest_windows_edition', read)

    def name_tags(_vmid):
        if template is None:
            raise RuntimeError('Proxmox gone')
        return template
    monkeypatch.setattr('app.proxmox._template_name_tags', name_tags)
    data = {'template_vmid': 121, 'skip_oobe': 'true'}  # a request field does not win
    with flask_app.app_context():
        assert _decide_skip_oobe(data, 116) is skip
    assert data['skip_oobe'] is skip


def test_setup_ps1_workgroup_also_waits_for_oobe():
    data = _base_data()
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    ps1 = ps1.decode('utf-8-sig')
    assert ps1.index('\nWait-GuestOsOobeComplete\n') < ps1.index('Remove-LocalUser -Name')
    # Remove from a snapshot (live enumeration skipped later users such as "rl").
    assert 'foreach ($u in $removeLocalUsers)' in ps1
    assert 'Get-LocalUser | Where-Object { $keepLocalUsers -notcontains $_.Name } | ForEach-Object' not in ps1
    # OOBE profiles and the LogonUI last-user pointer are cleaned up.
    assert 'Remove-CimInstance' in ps1 and 'LastLoggedOnSAMUser' in ps1
    # A just-signed-out OOBE profile can be busy: retried, and again after reboot.
    assert 'Remove-GuestOsOobeProfiles -Attempts 6' in ps1
    after_reboot = ps1.split("pending_reboot observed", 1)[1].split('exit 0', 1)[0]
    assert 'Remove-GuestOsOobeProfiles' in after_reboot
    assert 'Disable-GuestOsUserOobe' in after_reboot
    assert ps1.index('function Disable-GuestOsUserOobe') < ps1.index('pending_reboot observed')


def test_domain_join_packs_credentials_as_base64_json():
    data = _base_data()
    data.update(join_domain=True, domain_name='CORP.Example.com',
                domain_username='svc-join@corp.example.com', domain_password='p@ss',
                domain_ou='OU=Servers,DC=corp')
    _prepare_domain_join(data)
    assert data['join_domain'] is True
    assert data['domain_name'] == 'corp.example.com'  # normalized
    assert data['domain_username'] == 'svc-join@corp.example.com'
    assert 'domain_password' not in data  # raw secret scrubbed from payload
    decoded = json.loads(base64.b64decode(data['domain_join_b64']))
    assert decoded == {'domain': 'corp.example.com', 'username': 'svc-join@corp.example.com',
                       'password': 'p@ss', 'ou': 'OU=Servers,DC=corp'}


def test_domain_join_password_is_not_interpolated_raw():
    # A password with a single quote and $ would break naive interpolation; it
    # must only ever appear inside the Base64 blob, never as raw PowerShell.
    nasty = "a'; Remove-Item C:\\ #$x"
    data = _base_data()
    data.update(join_domain=True, domain_name='corp.local',
                domain_username=r'CORP\svc', domain_password=nasty)
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _prepare_domain_join(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    ps1 = ps1.decode()
    assert nasty not in ps1  # raw secret never appears
    assert 'Add-Computer' in ps1
    assert 'w32tm /resync /force' in ps1
    assert 'Format-DomainJoinError' in ps1
    assert 'not_an_ou' in ps1
    assert 'Write-GuestOsJoinDiag' in ps1
    assert r'C:\ProgramData\GuestOS\join-diag.txt' in ps1
    assert 'oupath=' in ps1
    assert 'CurrentBuild' in ps1
    # The blob still round-trips to the correct password.
    decoded = json.loads(base64.b64decode(data['domain_join_b64']))
    assert decoded['password'] == nasty


def test_unattend_odj_blob_renders_provisioning_only():
    """An ODJ blob joins during specialize with no credentials in the answer file."""
    data = _base_data()
    data.pop('ip_address', None)
    data.pop('gateway', None)
    data.update(
        network_mode='dhcp',
        use_dhcp=True,
        join_domain=True,
        domain_name='lab.test',
        domain_username='administrator@lab.test',
        domain_password='p@ss',
        domain_ou='OU=Computers,DC=lab,DC=test',
    )
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _prepare_domain_join(data)
        data['odj_account_data'] = 'QUJDREVGRw=='
        xml, ps1, _cmd = _render_sysprep_files(data)
    xml = xml.decode()
    ps1 = ps1.decode()
    assert 'Microsoft-Windows-UnattendedJoin' in xml
    assert '<AccountData>QUJDREVGRw==</AccountData>' in xml
    ident = xml.split('<Identification>', 1)[1].split('</Identification>', 1)[0]
    assert '<Credentials>' not in ident
    assert '<JoinDomain>' not in ident
    assert 'p@ss' not in xml
    # setup.ps1 still carries the fallback, skips Add-Computer when already
    # joined, then reboots once so first interactive logon is a clean session.
    assert 'Add-Computer' in ps1
    assert 'Already domain-joined' in ps1
    assert 'join-path method=odj' in ps1
    assert "SetupJoinMethod -Value 'odj'" in ps1
    assert "SetupJoinMethod -Value 'add-computer'" in ps1
    assert 'Restarting so first interactive logon is a clean session.' in ps1
    assert 'Domain membership already in place; marking setup done.' not in ps1
    # The blob holds the machine account password; it must not linger in data.
    assert 'odj_account_data' not in data


def test_unattend_without_odj_blob_has_no_join_component():
    """Without a blob the component is omitted so specialize cannot stall."""
    for mode in ('dhcp', 'static'):
        data = _base_data()
        if mode == 'dhcp':
            data.pop('ip_address', None)
            data.pop('gateway', None)
            data.update(network_mode='dhcp', use_dhcp=True)
        data.update(
            join_domain=True,
            domain_name='lab.test',
            domain_username='administrator@lab.test',
            domain_password='p@ss',
        )
        with flask_app.app_context():
            _validate_sysprep_network(data)
            _prepare_domain_join(data)
            xml, ps1, _cmd = _render_sysprep_files(data)
        xml = xml.decode()
        ps1 = ps1.decode()
        assert 'Microsoft-Windows-UnattendedJoin' not in xml, mode
        assert 'Add-Computer' in ps1
        assert 'Already domain-joined' in ps1
        assert 'Restarting so first interactive logon is a clean session.' in ps1


def test_domain_join_rejects_bare_username():
    data = _base_data()
    data.update(join_domain=True, domain_name='corp.local',
                domain_username='svc-join', domain_password='p')
    with pytest.raises(ValidationError, match='bare names'):
        _prepare_domain_join(data)


def test_domain_join_requires_credentials():
    data = _base_data()
    data.update(join_domain=True, domain_name='corp.local', domain_username='', domain_password='')
    with pytest.raises(ValidationError):
        _prepare_domain_join(data)


@pytest.mark.parametrize('bad', ['not_a_domain', 'corp', '-bad.local', ''])
def test_domain_join_rejects_bad_domain(bad):
    data = _base_data()
    data.update(join_domain=True, domain_name=bad, domain_username='u@corp.local', domain_password='p')
    with pytest.raises(ValidationError):
        _prepare_domain_join(data)


def test_no_domain_join_leaves_flag_false():
    data = _base_data()
    _prepare_domain_join(data)  # join_domain not set
    assert data['join_domain'] is False
    assert 'domain_join_b64' not in data


@pytest.mark.parametrize('join', [False, True])
def test_setup_ps1_restores_store_policy_after_oobe(join):
    """The pre-Sysprep Store-app guard blocks Store auto-update; setup.ps1
    must put the template's setting back on every finishing path."""
    data = _base_data()
    if join:
        data.update(join_domain=True, domain_name='lab.test',
                    domain_username='joiner@lab.test', domain_password='p')
        _prepare_domain_join(data)
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    ps1 = ps1.decode('utf-8-sig')
    assert 'function Restore-GuestOsStorePolicy' in ps1
    assert "$mark = 'HKLM:\\SOFTWARE\\GuestOSAppxGuard'" in ps1
    main = ps1.index('\nRestore-GuestOsStorePolicy\n')
    # After OOBE has finished and accounts are cleaned up ...
    assert ps1.index('\nWait-GuestOsOobeSessionEnd\n') < main
    # ... and before the domain join / pagefile reboot.
    if join:
        assert main < ps1.index('Domain join starting')
    pending = ps1.index('pending_reboot observed -- marking setup done.')
    assert 'Restore-GuestOsStorePolicy' in ps1[pending:pending + 300]
    assert 'try { Restore-GuestOsStorePolicy } catch {}' in ps1


# --- Guest agent on one CPU (WINDOWS_AGENT_PIN) -------------------------------

@pytest.fixture()
def agent_pin(monkeypatch):
    monkeypatch.setitem(flask_app.config, 'WINDOWS_AGENT_PIN', True)


def _setup_ps1(join=False, **extra):
    data = _base_data()
    if join:
        data.update(join_domain=True, domain_name='lab.test',
                    domain_username='joiner@lab.test', domain_password='p')
        _prepare_domain_join(data)
    data.update(extra)
    with flask_app.app_context():
        _validate_sysprep_network(data)
        _xml, ps1, _cmd = _render_sysprep_files(data)
    return ps1.decode('utf-8-sig')


@pytest.mark.parametrize('join', [False, True])
def test_agent_pin_is_set_before_the_final_restart(agent_pin, join):
    ps1 = _setup_ps1(join)
    pin = ps1.index("TaskName = 'GuestOS-AgentPin'")
    assert ps1.index('\nRestore-GuestOsStorePolicy\n') < pin
    assert pin < ps1.index('Domain join starting' if join else '# Workgroup (non-domain) path.')
    # The here-string only ends when its closing mark starts the line.
    assert "\n'@ | Set-Content -Path 'C:\\Windows\\GuestOS\\agent-pin.ps1'" in ps1


@pytest.mark.parametrize('join', [False, True])
def test_agent_pin_off_changes_nothing(join, monkeypatch):
    monkeypatch.setitem(flask_app.config, 'WINDOWS_AGENT_PIN', False)
    ps1 = _setup_ps1(join, agent_pin=True)  # a request field does not win
    assert 'AgentPin' not in ps1 and 'agentPin' not in ps1 and "'agent-pin'" not in ps1


def test_agent_pin_restarts_a_workgroup_build_only_when_needed(agent_pin):
    ps1 = _setup_ps1()
    assert '$agentPinRestart = [Environment]::ProcessorCount -gt 2' in ps1
    end = ps1[ps1.index('# Workgroup (non-domain) path.'):]
    pagefile, pin, done = (end.index(s) for s in (
        'if ($pagefileLetter) {', '} elseif ($agentPinRestart) {', "-Status done -Detail 'ok'"))
    assert pagefile < pin < done
    assert "-Status pending_reboot -Detail 'agent-pin'" in end[pin:done]
    assert 'shutdown /r /t 5' in end[pin:done]


def test_agent_pin_never_hides_a_failed_domain_join(agent_pin):
    """The run after a restart reports "ok-after-reboot", so a failed join must
    end without the extra restart."""
    ps1 = _setup_ps1(join=True)
    assert '($agentPinRestart)' not in ps1
    assert '"domain-join-failed:"' in ps1
