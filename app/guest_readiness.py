"""Event-driven Windows readiness before Sysprep.

Replaces the fixed "sleep 180s, then hold the guest agent for 60s" with a check
of what the wait was really for: Windows has finished booting (including any
reboot the clone triggers) and has no servicing work in flight that would make
``sysprep /generalize`` fail.

The guest is ready when, on two consecutive probes without a reboot between:
  * uptime >= ``min_uptime`` seconds,
  * no pending reboot (CBS ``RebootPending`` / Windows Update ``RebootRequired``),
  * TiWorker (Windows Modules Installer worker) is not running.

Uptime comes from the monotonic tick counter, not ``now - LastBootUpTime``: the
guest clock is often corrected by hours right after boot (RTC/timezone), which
made the wall-clock difference negative. As a second guard the worker also
counts its own elapsed time since the agent answered and uses the larger value.

An uptime that goes down between probes means the guest rebooted: the check
starts over. If a pending-reboot flag or TiWorker never clears, readiness is
declared anyway after ``pending_grace`` seconds of uptime so the workflow is
never slower than the previous fixed wait; Sysprep's own validation (Panther
probe) still catches a genuinely broken guest.
"""
from __future__ import annotations

import logging
import re
import time

from app.proxmox import (
    _run_command_in_guest_once,
    run_shutdown_command_in_guest,
    wait_for_guest_agent,
)

_log = logging.getLogger(__name__)

# One line, parsed below. Single quotes only inside, so it nests in "...".
_PROBE_PS = (
    "powershell -NoProfile -Command \""
    "$up = [long][Math]::Floor(([long][Environment]::TickCount -band 4294967295) / 1000); "
    "$cbs = Test-Path 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\"
    "Component Based Servicing\\RebootPending'; "
    "$wu = Test-Path 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\"
    "WindowsUpdate\\Auto Update\\RebootRequired'; "
    "$ti = [bool](Get-Process -Name TiWorker -ErrorAction SilentlyContinue); "
    "Write-Output ('GUESTOS_READY uptime=' + $up + "
    "' pending=' + [int]($cbs -or $wu) + ' tiworker=' + [int]$ti)\""
)

_PROBE_RE = re.compile(
    r'GUESTOS_READY uptime=(?P<uptime>-?\d+) '
    r'pending=(?P<pending>[01]) tiworker=(?P<ti>[01])'
)


def parse_probe(output):
    """Return dict(uptime, pending, tiworker) or None if unparseable."""
    m = _PROBE_RE.search(output or '')
    if not m:
        return None
    return {
        'uptime': int(m.group('uptime')),
        'pending': m.group('pending') == '1',
        'tiworker': m.group('ti') == '1',
    }


def probe_windows_readiness(vmid):
    """Run the readiness probe once; None when the agent or command fails."""
    try:
        return parse_probe(_run_command_in_guest_once(vmid, _PROBE_PS))
    except Exception as e:  # noqa: BLE001
        _log.info('VM %s readiness probe failed: %s', vmid, type(e).__name__)
        return None


def wait_for_windows_ready(
    vmid,
    timeout=1200,
    agent_stable=15,
    min_uptime=60,
    pending_grace=180,
    poll=10,
    on_progress=None,
):
    """Block until the Windows guest is ready for Sysprep; raise on timeout."""
    deadline = time.time() + timeout
    last_msg = None

    def _progress(msg):
        nonlocal last_msg
        if on_progress and msg != last_msg:
            last_msg = msg
            on_progress(msg)

    def _remaining():
        return max(1, int(deadline - time.time()))

    wait_for_guest_agent(
        vmid, timeout=_remaining(), stable_for=agent_stable, on_progress=on_progress,
    )
    # Worker-side floor for uptime: the agent has answered for at least this long.
    agent_up_at = time.time() - agent_stable
    last_guest_uptime = None  # raw guest value, to detect a reboot
    prev = None  # last probe that met the ready condition
    while time.time() < deadline:
        state = probe_windows_readiness(vmid)
        if state is None:
            prev = None
            _progress('Waiting for Windows readiness probe (guest agent busy)...')
            if time.time() + poll >= deadline:
                break
            try:
                wait_for_guest_agent(
                    vmid, timeout=min(_remaining(), 300), stable_for=agent_stable,
                    on_progress=on_progress,
                )
            except Exception as e:  # noqa: BLE001
                _log.info('VM %s agent re-wait during readiness: %s', vmid, e)
            continue

        rebooted = last_guest_uptime is not None and state['uptime'] < last_guest_uptime
        last_guest_uptime = state['uptime']
        if rebooted:
            agent_up_at = time.time()
            prev = None
            _progress('Guest rebooted during boot; waiting for it to settle...')
            time.sleep(poll)
            continue

        state = dict(
            state,
            guest_uptime=state['uptime'],
            uptime=max(state['uptime'], int(time.time() - agent_up_at)),
        )
        busy = state['pending'] or state['tiworker']
        grace_over = busy and state['uptime'] >= pending_grace
        ready_now = state['uptime'] >= min_uptime and (not busy or grace_over)

        if ready_now and prev is not None:
            if grace_over:
                _log.warning(
                    'VM %s: proceeding with %s after %ss uptime (grace %ss).',
                    vmid,
                    'pending reboot' if state['pending'] else 'TiWorker running',
                    state['uptime'], pending_grace,
                )
                _progress(
                    f"Windows ready after {state['uptime']}s uptime "
                    "(servicing flag still set; continuing)."
                )
            else:
                _progress(f"Windows ready ({state['uptime']}s uptime).")
            return state

        if state['uptime'] < min_uptime:
            _progress(f"Windows booting ({state['uptime']}/{min_uptime}s uptime)...")
        elif busy:
            what = 'pending reboot' if state['pending'] else 'servicing (TiWorker)'
            _progress(f"Windows {what}; waiting ({state['uptime']}s uptime)...")
        else:
            _progress(f"Windows ready check {state['uptime']}s uptime; confirming...")
        prev = state if ready_now else None
        time.sleep(poll)

    raise Exception(
        f'Timed out waiting for Windows on VM {vmid} to become ready for Sysprep '
        f'(timeout={timeout}s).'
    )


_RESTART_CMD = 'shutdown.exe /r /t 0 /f'


def restart_windows_for_pending_reboot(
    vmid, state, timeout=900, poll=10, on_progress=None, **ready_kwargs,
):
    """Restart the guest once so pending servicing completes, then re-wait.

    A template captured with a reboot pending hands that state to every clone:
    Sysprep then generalizes half-finished servicing and OOBE's update check can
    hang ("Checking for updates"). ``state`` is what ``wait_for_windows_ready``
    returned; the restart counts as done only once the guest's own uptime is
    lower than before it. Returns the readiness state after the restart.
    """
    def _progress(msg):
        if on_progress:
            on_progress(msg)

    before = int(state.get('guest_uptime', state.get('uptime', 0)))
    _log.info('VM %s: pending reboot after %ss uptime; restarting once before Sysprep.',
              vmid, before)
    _progress('Windows still has a pending reboot; restarting once before Sysprep...')
    run_shutdown_command_in_guest(vmid, _RESTART_CMD)

    deadline = time.time() + timeout
    while True:
        cur = probe_windows_readiness(vmid)
        if cur is not None and cur['uptime'] < before:
            break
        if time.time() + poll >= deadline:
            raise Exception(
                f'VM {vmid} did not come back from the pre-Sysprep restart '
                f'within {timeout}s.'
            )
        _progress('Restarting Windows to finish pending servicing...')
        time.sleep(poll)

    return wait_for_windows_ready(vmid, on_progress=on_progress, **ready_kwargs)
