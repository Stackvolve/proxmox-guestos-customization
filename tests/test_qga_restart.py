"""qemu-ga restart via a SYSTEM scheduled task (app.proxmox._restart_qemu_guest_agent)."""
import base64
import re

import pytest

import app.proxmox as px


def _decode_encoded_command(cmd):
    m = re.search(r'-EncodedCommand (\S+)', cmd)
    return base64.b64decode(m.group(1)).decode('utf-16-le')


class _Agent:
    def __init__(self, ping_fail_after=1):
        self.pings = 0
        self.ping_fail_after = ping_fail_after
        self.exec_cmds = []

    # proxmox.nodes(node).qemu(vmid).agent.ping.post()
    @property
    def ping(self):
        agent = self

        class _P:
            def post(self_inner):
                agent.pings += 1
                if agent.ping_fail_after is not None and agent.pings > agent.ping_fail_after:
                    raise Exception('QEMU guest agent is not running')
                return {}
        return _P()

    @property
    def exec(self):
        agent = self

        class _E:
            def post(self_inner, command=None):
                agent.exec_cmds.append(command)
                return {'pid': 1}
        return _E()


class _Proxmox:
    def __init__(self, agent):
        self._agent = agent

    def nodes(self, node):
        px_self = self

        class _N:
            def qemu(self_inner, vmid):
                class _Q:
                    agent = px_self._agent
                return _Q()
        return _N()


@pytest.fixture
def env(monkeypatch):
    agent = _Agent()
    state = {'agent': agent, 'once': [], 'waits': [], 'once_result': 'GUESTOS_QGA_RESTART scheduled\r\n'}
    monkeypatch.setattr(px, 'get_proxmox_api', lambda: _Proxmox(agent))
    monkeypatch.setattr(px, '_get_vm_node', lambda vmid: 'pve')
    monkeypatch.setattr(px.time, 'sleep', lambda s: None)

    def _once(vmid, command):
        state['once'].append(command)
        res = state['once_result']
        if isinstance(res, Exception):
            raise res
        return res

    monkeypatch.setattr(px, '_run_command_in_guest_once', _once)
    monkeypatch.setattr(px, 'wait_for_guest_agent', lambda vmid, **kw: state['waits'].append(kw))
    return state


def test_restart_schedules_system_task_and_waits(env):
    px._restart_qemu_guest_agent(136)
    assert len(env['once']) == 1
    assert env['agent'].exec_cmds == []  # no direct Restart-Service through the agent
    assert env['agent'].pings >= 2  # waited until the agent dropped
    assert env['waits'] == [{'timeout': 120, 'stable_for': 8, 'poll': 4, 'drop_reset': 24}]


def test_restart_command_runs_outside_the_agent():
    outer = _decode_encoded_command(px._qga_restart_command())
    assert "-UserId 'SYSTEM'" in outer and '-LogonType ServiceAccount' in outer
    assert "Register-ScheduledTask -TaskName 'GuestOS-RestartQGA'" in outer
    assert "Start-ScheduledTask -TaskName 'GuestOS-RestartQGA'" in outer
    assert 'GUESTOS_QGA_RESTART scheduled' in outer
    assert 'Restart-Service' not in outer  # the agent's own child never stops it
    inner = _decode_encoded_command(outer)
    # Let the scheduling exec finish before the agent goes away.
    assert inner.index('Start-Sleep -Seconds 3') < inner.index('Stop-Service')
    assert 'Stop-Service -Name QEMU-GA -Force -NoWait' in inner
    # A hung agent stays STOP_PENDING: wait (clock-jump safe), then kill it.
    assert 'Stopwatch' in inner and 'TotalSeconds -lt 20' in inner
    assert 'Get-Process -Name qemu-ga' in inner and 'Stop-Process -Force' in inner
    # Keeps trying to start the service, logs, then removes its own task.
    assert "Status -eq 'Running'" in inner and 'Start-Service -Name QEMU-GA' in inner
    assert 'GuestOS-RestartQGA.log' in inner
    assert inner.rstrip().endswith("-ErrorAction SilentlyContinue")
    assert "Unregister-ScheduledTask -TaskName 'GuestOS-RestartQGA'" in inner
    assert len(px._qga_restart_command()) < 16000


@pytest.mark.parametrize('result', [Exception('exit code 1'), 'something else'])
def test_restart_falls_back_to_direct_restart_when_task_did_not_start(env, monkeypatch, result):
    env['once_result'] = result
    env['agent'].ping_fail_after = 10**6  # agent never drops by itself
    clock = {'t': 0.0}

    def _time():
        clock['t'] += 5
        return clock['t']

    monkeypatch.setattr(px.time, 'time', _time)
    px._restart_qemu_guest_agent(136)
    assert env['agent'].exec_cmds == [px._qga_legacy_restart_command()]
    assert len(env['waits']) == 1


def test_restart_no_fallback_when_exec_timed_out_but_agent_dropped(env):
    # Busy agent: guest-exec times out, but the task ran and the agent drops.
    env['once_result'] = Exception("qga command 'guest-exec' failed - got timeout")
    px._restart_qemu_guest_agent(136)
    assert env['agent'].exec_cmds == []  # no second, racing restart
    assert len(env['waits']) == 1


def test_restart_still_waits_when_drop_not_seen(env, monkeypatch):
    env['agent'].ping_fail_after = None  # agent never visibly drops
    clock = {'t': 0.0}

    def _time():
        clock['t'] += 5
        return clock['t']

    monkeypatch.setattr(px.time, 'time', _time)
    px._restart_qemu_guest_agent(136)
    assert len(env['waits']) == 1


def test_restart_unknown_vm(env, monkeypatch):
    monkeypatch.setattr(px, '_get_vm_node', lambda vmid: None)
    with pytest.raises(Exception, match='not found'):
        px._restart_qemu_guest_agent(999)
