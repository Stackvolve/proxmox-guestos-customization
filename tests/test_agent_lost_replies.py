"""The guest agent did the work and only its reply was lost (Server 2022, VMID 155)."""
import base64
import hashlib
import re

import pytest
import requests

import app.proxmox as px

PATH = r'C:\Windows\System32\GuestOS-RegisterSetup.ps1'
CLOSE_TIMEOUT = "500 Internal Server Error: VM 155 qga command 'guest-file-close' failed - got timeout"
LOCKED = "500: Agent error: failed to open file 'x': The process cannot access the file because it is being used by another process."


@pytest.fixture
def guest(monkeypatch):
    """Counts writes and restarts; ``states`` is what the guest says about the file, in turn."""
    seen = {'writes': 0, 'restarts': 0, 'exec': 0, 'errors': [], 'states': []}

    def _write(vmid, raw, path):
        seen['writes'] += 1
        if seen['errors'] and (err := seen['errors'].pop(0)):
            raise Exception(err)

    monkeypatch.setattr(px, '_agent_file_write_once', _write)
    monkeypatch.setattr(px, '_guest_file_state', lambda *a: seen['states'].pop(0) if seen['states'] else None)
    monkeypatch.setattr(px, '_restart_qemu_guest_agent', lambda vmid: seen.__setitem__('restarts', seen['restarts'] + 1))
    monkeypatch.setattr(px, '_write_file_to_guest_via_exec_once', lambda *a: seen.__setitem__('exec', seen['exec'] + 1))
    monkeypatch.setattr(px, '_ensure_guest_parent_dir', lambda *a: None)
    monkeypatch.setattr(px, 'wait_for_guest_agent', lambda *a, **k: None)
    monkeypatch.setattr(px.time, 'sleep', lambda s: None)
    return seen


def _counts(seen):
    return seen['writes'], seen['restarts'], seen['exec']


def test_a_complete_file_is_not_sent_again(guest):
    guest.update(errors=[CLOSE_TIMEOUT], states=['complete'])
    px.write_file_to_guest(155, b'x', PATH)
    assert _counts(guest) == (1, 0, 0)


def test_a_held_file_is_enough_when_only_needed_after_the_restart(guest):
    guest.update(errors=[CLOSE_TIMEOUT], states=['held'])
    px.write_file_to_guest(155, b'x', PATH, held_ok=True)
    assert _counts(guest) == (1, 0, 0)


def test_a_held_file_that_is_used_at_once_is_released_first(guest):
    guest.update(errors=[CLOSE_TIMEOUT, LOCKED], states=['held', 'held', 'complete'])
    px.write_file_to_guest(155, b'x', PATH)
    assert _counts(guest) == (2, 1, 0)  # the restart dropped the handle; nothing is sent again


@pytest.mark.parametrize('state', ['other', None])
def test_a_file_that_did_not_arrive_is_sent_again(guest, state):
    guest.update(errors=[CLOSE_TIMEOUT], states=[state])
    px.write_file_to_guest(155, b'x', PATH, held_ok=True)
    assert _counts(guest) == (2, 0, 0)


def test_an_open_that_timed_out_wrote_nothing(guest):
    guest.update(errors=["qga command 'guest-file-open' failed - got timeout"], states=['complete'])
    px.write_file_to_guest(155, b'x', PATH)
    assert _counts(guest) == (2, 1, 0)


def _decoded(command):
    return base64.b64decode(re.search(r'-EncodedCommand (\S+)', command)[1]).decode('utf-16-le')


def _answer(content, handle):
    """A guest that holds ``content``: it answers as the script on it would."""

    def _once(vmid, command):
        script = _decoded(command)
        assert PATH in script
        salt = base64.b64decode(re.search(r"FromBase64String\('([^']+)'\), (\d+)", script)[1])
        value = hashlib.pbkdf2_hmac('sha1', content, salt, px._FILE_CHECK_ROUNDS, 20).hex().upper()
        return f'GUESTOS_FILE {value} {handle}\r\n'

    return _once


@pytest.mark.parametrize(
    'content, handle, state',
    [(b'abc', 'free', 'complete'), (b'abc', 'held', 'held'), (b'ab', 'free', 'other'), (b'', 'held', 'other')],
)
def test_the_guest_compares_the_content(monkeypatch, content, handle, state):
    monkeypatch.setattr(px, '_run_command_in_guest_once', _answer(content, handle))
    assert px._guest_file_state(155, b'abc', PATH) == state


@pytest.mark.parametrize('out, state', [('GUESTOS_FILE none\r\n', 'other'), ('', None), (Exception('got timeout'), None)])
def test_a_missing_file_and_no_answer(monkeypatch, out, state):
    def _once(vmid, command):
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(px, '_run_command_in_guest_once', _once)
    assert px._guest_file_state(155, b'abc', PATH) == state


def test_the_command_says_nothing_about_the_content(monkeypatch):
    # qemu-ga writes its commands to the event log, and the files hold passwords.
    ran = []
    monkeypatch.setattr(px, '_run_command_in_guest_once', lambda v, c: ran.append(_decoded(c)) or '')
    monkeypatch.setattr(px.os, 'urandom', lambda n: b'0' * n)
    px._guest_file_state(155, b'one', PATH)
    px._guest_file_state(155, b'two', PATH)
    assert ran[0] == ran[1]


def test_unlocking_a_file_does_not_end_its_own_process(monkeypatch):
    ran = []
    monkeypatch.setattr(px, 'run_command_in_guest', lambda vmid, command, **k: ran.append(command))
    px._unlock_guest_path(155, PATH)
    assert '$_.ProcessId -ne $PID' in ran[0]


# --- The result of a command -----------------------------------------------------


@pytest.fixture
def status(monkeypatch):
    """A guest whose exec-status answers come from ``answers``."""
    seen = {'answers': [], 'started': 0, 'clock': 0.0}

    class _Node:
        def __getattr__(self, name):
            return self

        def __call__(self, *a):
            return self

        def post(self, command=None):
            seen['started'] += 1
            return {'pid': 7}

        def get(self, pid=None):
            answer = seen['answers'].pop(0) if len(seen['answers']) > 1 else seen['answers'][0]
            if isinstance(answer, str):
                raise Exception(answer)
            return answer

    def _sleep(seconds):
        seen['clock'] += seconds

    monkeypatch.setattr(px, 'get_proxmox_api', lambda: _Node())
    monkeypatch.setattr(px, '_get_vm_node', lambda vmid: 'pve')
    monkeypatch.setattr(px.time, 'sleep', _sleep)
    monkeypatch.setattr(px.time, 'time', lambda: seen['clock'])
    return seen


TIMEOUT = "VM 155 qga command 'guest-exec-status' failed - got timeout"
DONE = {'exited': 1, 'exitcode': 0, 'out-data': 'ok'}


def test_a_lost_status_is_asked_again_without_running_the_command_twice(status):
    status['answers'] = [TIMEOUT, 'QEMU guest agent is not running', DONE]
    assert px._run_command_in_guest_once(155, 'x') == 'ok'
    assert status['started'] == 1


def test_a_result_that_was_lost_counts_as_an_agent_failure(status):
    status['answers'] = [TIMEOUT, 'Agent error: PID lld does not exist']
    with pytest.raises(Exception, match='lost the result') as failed:
        px._run_command_in_guest_once(155, 'x')
    assert px._is_transient_agent_error(failed.value)  # run_command_in_guest runs it again


def test_an_agent_that_stays_silent_is_given_up(status):
    status['answers'] = [TIMEOUT]
    with pytest.raises(Exception, match='got timeout'):
        px._run_command_in_guest_once(155, 'x')
    assert px._EXEC_STATUS_SILENCE <= status['clock'] <= px._EXEC_STATUS_SILENCE + 5


def test_a_command_that_was_ended_says_so(status):
    status['answers'] = [{'exited': 1}, 'Agent error: PID lld does not exist']
    with pytest.raises(Exception, match='without an exit code'):
        px._run_command_in_guest_once(155, 'x')


# --- Proxmox drops the connection (Windows 11, VMID 133) -------------------------

DROPPED = "('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"


def test_a_dropped_connection_does_not_end_the_build(monkeypatch):
    answers = [requests.exceptions.ConnectionError(DROPPED), 'done']

    def _once(vmid, command):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(px, '_run_command_in_guest_once', _once)
    monkeypatch.setattr(px, 'wait_for_guest_agent', lambda *a, **k: None)
    assert px.run_command_in_guest(133, 'hostname') == 'done'


def test_a_file_that_arrived_before_the_connection_dropped_is_not_sent_again(guest):
    guest.update(errors=[DROPPED], states=['complete'])
    px.write_file_to_guest(133, b'x', PATH)
    assert _counts(guest) == (1, 0, 0)


def test_a_read_only_file_is_made_writable_first(monkeypatch):
    sent = []
    monkeypatch.setattr(px, 'run_command_in_guest', lambda vmid, command: sent.append(command))
    px._ensure_guest_parent_dir(133, PATH)
    assert f"try {{ [IO.File]::SetAttributes('{PATH}', 'Normal') }} catch {{}}; exit 0\"" in sent[0]
    assert "$ErrorActionPreference='Stop'; New-Item" in sent[0]  # a folder that cannot be created still fails
