"""Windows readiness probe used before Sysprep."""
import pytest

from app import guest_readiness as gr


def _line(uptime=90, pending=0, ti=0):
    return f'GUESTOS_READY uptime={uptime} pending={pending} tiworker={ti}\r\n'


def test_parse_probe_reads_fields():
    st = gr.parse_probe('noise\n' + _line(uptime=123, pending=1, ti=0))
    assert st == {'uptime': 123, 'pending': True, 'tiworker': False}
    assert gr.parse_probe('garbage') is None
    assert gr.parse_probe(None) is None


@pytest.fixture()
def fake_guest(monkeypatch):
    """Feed a scripted sequence of probe outputs; None = agent/exec failure."""
    seq = []
    clock = {'t': 0.0}
    monkeypatch.setattr(gr.time, 'time', lambda: clock['t'])
    monkeypatch.setattr(gr.time, 'sleep', lambda s: clock.__setitem__('t', clock['t'] + s))
    monkeypatch.setattr(gr, 'wait_for_guest_agent', lambda *a, **k: None)

    def _exec(vmid, cmd):
        assert 'GUESTOS_READY' in cmd and 'RebootPending' in cmd and 'TiWorker' in cmd
        assert 'TickCount' in cmd and 'LastBootUpTime' not in cmd
        item = seq.pop(0) if seq else _line()
        if item is None:
            raise Exception('agent timeout')
        return item

    monkeypatch.setattr(gr, '_run_command_in_guest_once', _exec)
    return seq, clock


def test_ready_needs_two_consistent_probes(fake_guest):
    seq, clock = fake_guest
    seq += [_line(uptime=70), _line(uptime=80)]
    st = gr.wait_for_windows_ready(1, min_uptime=60, poll=10)
    assert st['uptime'] == 80
    assert clock['t'] == 10  # one poll interval, not 180s + 60s


def test_waits_for_min_uptime(fake_guest):
    seq, clock = fake_guest
    seq += [_line(uptime=20), _line(uptime=30), _line(uptime=65), _line(uptime=75)]
    st = gr.wait_for_windows_ready(1, min_uptime=60, poll=10)
    assert st['uptime'] == 75


def test_reboot_between_probes_restarts_check(fake_guest):
    seq, _ = fake_guest
    seq += [
        _line(uptime=90),
        _line(uptime=5),      # uptime went down: guest rebooted
        _line(uptime=70),
        _line(uptime=80),
    ]
    st = gr.wait_for_windows_ready(1, min_uptime=60, poll=10)
    assert st['uptime'] == 80


def test_pending_reboot_blocks_until_grace(fake_guest):
    seq, _ = fake_guest
    seq += [_line(uptime=100, pending=1), _line(uptime=150, pending=1),
            _line(uptime=190, pending=1), _line(uptime=200, pending=1)]
    st = gr.wait_for_windows_ready(1, min_uptime=60, pending_grace=180, poll=10)
    assert st['pending'] is True and st['uptime'] == 200


def test_tiworker_clears_then_ready(fake_guest):
    seq, _ = fake_guest
    seq += [_line(uptime=90, ti=1), _line(uptime=100, ti=0), _line(uptime=110, ti=0)]
    st = gr.wait_for_windows_ready(1, min_uptime=60, poll=10)
    assert st['tiworker'] is False and st['uptime'] == 110


def test_probe_failure_resets_confirmation(fake_guest):
    seq, _ = fake_guest
    seq += [_line(uptime=90), None, _line(uptime=100), _line(uptime=110)]
    st = gr.wait_for_windows_ready(1, min_uptime=60, poll=10)
    assert st['uptime'] == 110


def test_times_out(fake_guest):
    seq, _ = fake_guest
    seq += [_line(uptime=10)] * 500
    with pytest.raises(Exception, match='Timed out waiting for Windows'):
        gr.wait_for_windows_ready(1, timeout=120, min_uptime=600, poll=10)


def test_bad_guest_uptime_falls_back_to_worker_clock(fake_guest):
    """A guest reporting nonsense uptime still becomes ready on worker time."""
    seq, clock = fake_guest
    seq += [_line(uptime=-28771 + i) for i in range(0, 200, 13)]
    st = gr.wait_for_windows_ready(1, agent_stable=15, min_uptime=60, poll=10)
    # agent held 15s before probing; 60s needed, then one confirming probe
    assert st['uptime'] >= 60
    assert clock['t'] <= 60


def test_ready_state_keeps_raw_guest_uptime(fake_guest):
    seq, _ = fake_guest
    seq += [_line(uptime=70), _line(uptime=80)]
    st = gr.wait_for_windows_ready(1, min_uptime=60, poll=10)
    assert st['guest_uptime'] == 80


def test_restart_for_pending_reboot_waits_for_new_boot(fake_guest, monkeypatch):
    seq, _ = fake_guest
    issued = []
    monkeypatch.setattr(gr, 'run_shutdown_command_in_guest',
                        lambda vmid, cmd, **k: issued.append(cmd))
    seq += [
        _line(uptime=200, pending=1),  # restart not taken effect yet
        None,                          # agent down while rebooting
        _line(uptime=12),              # new boot detected
        _line(uptime=70), _line(uptime=80),  # normal readiness after restart
    ]
    st = gr.restart_windows_for_pending_reboot(
        1, {'uptime': 200, 'guest_uptime': 190, 'pending': True},
        poll=10, min_uptime=60,
    )
    assert issued == ['shutdown.exe /r /t 0 /f']
    assert st['pending'] is False and st['uptime'] == 80


def test_restart_for_pending_reboot_times_out(fake_guest, monkeypatch):
    seq, _ = fake_guest
    monkeypatch.setattr(gr, 'run_shutdown_command_in_guest', lambda *a, **k: None)
    seq += [_line(uptime=300, pending=1)] * 200
    with pytest.raises(Exception, match='did not come back'):
        gr.restart_windows_for_pending_reboot(
            1, {'uptime': 290, 'pending': True}, timeout=60, poll=10)
