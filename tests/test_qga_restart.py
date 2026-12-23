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


def _slow_clock(monkeypatch):
    clock = {'t': 0.0}

    def _time():
        clock['t'] += 5
        return clock['t']

    monkeypatch.setattr(px.time, 'time', _time)


@pytest.mark.parametrize('result', [Exception('exit code 1'), 'something else'])
def test_restart_is_scheduled_again_when_the_task_did_not_start(env, monkeypatch, result):
    env['once_result'] = result
    env['agent'].ping_fail_after = 10**6  # agent never drops by itself
    monkeypatch.setattr(px, '_qga_process_age', lambda vmid: 5000)
    _slow_clock(monkeypatch)
    px._restart_qemu_guest_agent(136)
    assert env['once'] == [px._qga_restart_command()] * 2
    assert env['agent'].exec_cmds == []  # never a restart by the agent's own child
    assert len(env['waits']) == 1


def test_restart_that_passed_unseen_is_not_repeated(env, monkeypatch):
    # VMID 155: the reply timed out, and the agent was back before the first ping.
    env['once_result'] = Exception("qga command 'guest-exec-status' failed - got timeout")
    env['agent'].ping_fail_after = 10**6
    monkeypatch.setattr(px, '_qga_process_age', lambda vmid: 12)
    _slow_clock(monkeypatch)
    px._restart_qemu_guest_agent(155)
    assert len(env['once']) == 1 and env['agent'].exec_cmds == []


@pytest.mark.parametrize('age', [None, -28800])
def test_an_unknown_agent_age_does_not_count_as_a_restart(env, monkeypatch, age):
    env['once_result'] = Exception('got timeout')
    env['agent'].ping_fail_after = 10**6
    monkeypatch.setattr(px, '_qga_process_age', lambda vmid: age)
    _slow_clock(monkeypatch)
    px._restart_qemu_guest_agent(155)
    assert len(env['once']) == 2


@pytest.mark.parametrize('out, age', [('GUESTOS_QGA_AGE 12\r\n', 12), ('GUESTOS_QGA_AGE -5', -5), ('', None), (Exception('got timeout'), None)])
def test_qga_process_age(env, out, age):
    env['once_result'] = out
    assert px._qga_process_age(155) == age
    assert 'QEMU-GA' in _decode_encoded_command(env['once'][0])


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
