"""Windows paths in guest agent commands must keep their backslashes.

proxmoxer runs ``shlex.split`` on the command string of ``agent/exec``, so a
backslash outside double quotes never reaches Windows.
"""
import ast
import re
import shlex
from pathlib import Path

import pytest

import app.sysprep_verify as sv

ROOT = Path(__file__).resolve().parent.parent
_WINDOWS_COMMAND = re.compile(r'(cmd|powershell|shutdown|reg|schtasks|wscript)(\.exe)?\s', re.I)


def _keeps_backslashes(command):
    return ''.join(shlex.split(command)).count('\\') == command.count('\\')


def _text(node):
    """The string a literal or f-string stands for, or None for anything else."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        return ''.join(
            part.value if isinstance(part, ast.Constant)
            else r'C:\dir\file' if 'path' in ast.unparse(part.value) else 'X'
            for part in node.values
        )
    return None


def _windows_commands():
    for folder in ('app', 'scripts'):
        for source in sorted((ROOT / folder).rglob('*.py')):
            nodes = list(ast.walk(ast.parse(source.read_text(encoding='utf-8'))))
            pieces = {id(part) for n in nodes if isinstance(n, ast.JoinedStr) for part in n.values}
            for node in nodes:
                text = None if id(node) in pieces else _text(node)
                if text and _WINDOWS_COMMAND.match(text):
                    yield pytest.param(text, id=f'{source.relative_to(ROOT)}:{node.lineno}')


def test_the_check_sees_the_measured_failure():
    assert not _keeps_backslashes(r'cmd.exe /c type C:\Windows\win.ini')
    assert _keeps_backslashes(r'cmd.exe /c "type C:\Windows\win.ini"')


@pytest.mark.parametrize('command', list(_windows_commands()))
def test_windows_command_keeps_its_backslashes(command):
    assert _keeps_backslashes(command)


def _sent(monkeypatch, read, answer):
    """What Windows gets as arguments when ``read`` runs, and what it returns."""
    sent = []

    def _run(_vmid, command, **_kw):
        sent.append(shlex.split(command))
        return answer

    monkeypatch.setattr(sv, 'run_command_in_guest', _run)
    monkeypatch.setattr(sv, '_guestos_reg_value', lambda _vmid, _name: None)
    monkeypatch.setattr(sv, 'read_guest_file_result', lambda *_a, **_k: (None, True))
    result = read(1)
    assert len(sent) == 1
    return sent[0], result


@pytest.mark.parametrize('answer, expected', [
    ('FAILED\r\nfail: no NIC\r\n', ('failed', 'fail: no NIC')),
    ('DONE\r\nok\r\n', ('done', 'ok')),
    ('PENDING\r\npagefile\r\n', ('pending_reboot', 'pagefile')),
    ('MISSING\r\n', (None, None)),
])
def test_setup_marker_file_fallback(monkeypatch, answer, expected):
    argv, result = _sent(monkeypatch, sv._guest_setup_marker, answer)
    assert result == expected
    assert argv[:2] == ['cmd.exe', '/c'] and len(argv) == 3
    for name in ('setup.failed', 'setup.done', 'setup.pending_reboot'):
        for folder in (r'C:\ProgramData\GuestOS', r'C:\Windows\GuestOS'):
            assert f'if exist {folder}\\{name} (' in argv[2]
            assert f'type {folder}\\{name})' in argv[2]


def test_missing_setup_status_is_not_logged_as_a_failure(monkeypatch, caplog):
    monkeypatch.setattr(
        sv, 'run_command_in_guest',
        lambda *_a, **_k: (_ for _ in ()).throw(
            Exception('Command failed with exit code 1: ERROR: The system was unable to find the specified registry key or value.')
        ),
    )
    with caplog.at_level('INFO'):
        assert sv._guestos_reg_value(1, 'SetupStatus') is None
    assert 'setup registry' not in caplog.text


def test_setup_marker_prefers_native_file_read(monkeypatch):
    files = {
        'C:/ProgramData/GuestOS/setup.done': 'ok-after-reboot\n',
    }
    monkeypatch.setattr(sv, '_guestos_reg_value', lambda *_a, **_k: None)
    monkeypatch.setattr(
        sv, 'read_guest_file_result',
        lambda _vmid, path: (files.get(path), False),
    )
    monkeypatch.setattr(
        sv, 'run_command_in_guest',
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError('exec fallback')),
    )
    assert sv._guest_setup_marker(1) == ('done', 'ok-after-reboot')


def test_join_diag_paths(monkeypatch):
    argv, result = _sent(monkeypatch, sv._read_join_diag, 'target_ou=(empty)\r\n')
    assert result == 'target_ou=(empty)'
    assert argv[:2] == ['cmd.exe', '/c'] and len(argv) == 3
    for folder in (r'C:\ProgramData\GuestOS', r'C:\Windows\GuestOS'):
        assert f'if exist {folder}\\join-diag.txt (type {folder}\\join-diag.txt)' in argv[2]
