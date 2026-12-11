"""Presentation helpers for the job progress page.

The workflows report a fixed progress value per step (``update_task_progress``
in ``celery_app``). This module turns that number into named stages, an
elapsed time and, once the job has finished, a short result summary parsed
from the verify message. Nothing here changes how a job runs.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

# (key, label, first progress value of the stage, hint shown while active)
_WINDOWS_STAGES = (
    ('clone', 'Clone template', 0,
     'Proxmox copies the template; a full clone of a large disk takes longer.'),
    ('boot', 'Boot and readiness', 50,
     'Waits until Windows reports no pending reboot and no servicing work. '
     'A template captured with pending updates adds a few minutes here and '
     'one restart.'),
    ('prepare', 'Prepare Sysprep', 72,
     'Blocks Store auto-updates on Windows 10/11 and writes the answer file '
     'and setup script through the guest agent.'),
    ('sysprep', 'Run Sysprep', 88,
     'Sysprep generalizes the clone and shuts it down, usually 2–5 minutes.'),
    ('setup', 'First boot, setup and verify', 95,
     'Windows finishes OOBE, then GuestOS-Setup applies the network, removes '
     'template accounts and joins the domain. A Windows 11 domain join '
     'usually takes 5–10 minutes here, with one or two reboots.'),
)

_LINUX_STAGES = (
    ('clone', 'Clone template', 0,
     'Proxmox copies the template; a full clone of a large disk takes longer.'),
    ('cloudinit', 'Apply cloud-init', 50,
     'Writes hostname, network and user settings to the cloud-init drive.'),
    ('boot', 'Boot and guest agent', 60,
     'Boots the clone and waits for the QEMU guest agent.'),
    ('verify', 'Verify', 90,
     'Checks hostname and network through the guest agent.'),
)

_APPLIANCE_STAGES = (
    ('clone', 'Clone template', 0,
     'Proxmox copies the template.'),
    ('boot', 'Boot and guest agent', 50,
     'Boots the firewall and waits for the guest agent.'),
    ('configure', 'Configure', 80,
     'Sets WAN, LAN and outbound NAT.'),
)

_FINISHED = ('SUCCESS', 'FAILURE', 'CANCELLED')


def workflow_kind(task_name):
    name = (task_name or '').lower()
    if 'linux' in name:
        return 'linux'
    if 'appliance' in name:
        return 'appliance'
    if 'sysprep' in name:
        return 'windows'
    return None


def _stage_table(kind):
    return {
        'windows': _WINDOWS_STAGES,
        'linux': _LINUX_STAGES,
        'appliance': _APPLIANCE_STAGES,
    }.get(kind)


def build_stages(kind, progress, status):
    """Return the stage list with a state per stage.

    States: ``done``, ``active``, ``failed``, ``pending``. A finished SUCCESS
    marks every stage done; FAILURE / CANCELLED marks the stage the job was in.
    """
    table = _stage_table(kind)
    if not table:
        return []
    try:
        pct = int(progress or 0)
    except (TypeError, ValueError):
        pct = 0
    current = 0
    for i, (_key, _label, start, _hint) in enumerate(table):
        if pct >= start:
            current = i
    out = []
    for i, (key, label, _start, hint) in enumerate(table):
        if status == 'SUCCESS' or i < current:
            state = 'done'
        elif i == current:
            state = 'failed' if status in ('FAILURE', 'CANCELLED') else 'active'
        else:
            state = 'pending'
        out.append({'key': key, 'label': label, 'state': state, 'hint': hint})
    return out


def _as_utc(ts):
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def elapsed_seconds(started, updated, status, now=None):
    """Seconds since the job started; frozen at the last update once finished."""
    start = _as_utc(started)
    if start is None:
        return None
    if status in _FINISHED:
        end = _as_utc(updated) or start
    else:
        end = _as_utc(now) or datetime.now(timezone.utc)
    return max(0, int((end - start).total_seconds()))


def format_duration(seconds):
    if seconds is None:
        return '—'
    seconds = int(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f'{hours}:{minutes:02d}:{secs:02d}'
    return f'{minutes}:{secs:02d}'


_VERIFY_SPLIT = re.compile(r'\bVerify:\s*', re.I)
_DOMAIN_RE = re.compile(r'domain\[(?P<domain>[^\]]+)\]:\s*(?P<state>joined|not joined|unknown)', re.I)
_DC_RE = re.compile(r'secure channel ok via \\*(?P<dc>[^\s,)]+)', re.I)
_METHOD_RE = re.compile(r'\b(odj|add-computer)\b', re.I)
_BAD_WORDS = ('warning', 'not assigned', 'failed', 'missing', 'mismatch', 'not joined', 'broken')


def _check_ok(text):
    low = text.lower()
    return not any(word in low for word in _BAD_WORDS)


_METHOD_LABEL = {'odj': 'Offline Domain Join', 'add-computer': 'Add-Computer'}


def _check_text(part, ok):
    """Readable text for one verify check.

    A successful domain check comes back as e.g. ``domain[lab.test]: joined
    (lab.test, add-computer, host DC unreachable, ou=(empty), secure channel ok
    via \\\\DC01)``; the card shows ``Joined lab.test with Add-Computer, secure
    channel OK (DC01)``. Failed checks keep the raw text, which is the
    diagnosis. The full message stays under "Full result message".
    """
    if not ok:
        return part
    m = _DOMAIN_RE.match(part)
    if not m or m.group('state').lower() != 'joined':
        return part
    text = f"Joined {m.group('domain')}"
    method = _METHOD_RE.search(part[m.end():])
    if method:
        text += f" with {_METHOD_LABEL[method.group(1).lower()]}"
    dc = _DC_RE.search(part)
    if dc:
        text += f", secure channel OK ({dc.group('dc')})"
    return text


def result_summary(message, status):
    """Split a finished job's message into headline facts and per-check rows."""
    message = message or ''
    head, tail = _split_verify(message)
    checks = []
    if tail:
        for part in [p.strip() for p in tail.split('; ') if p.strip()]:
            ok = _check_ok(part)
            checks.append({'text': _check_text(part, ok), 'ok': ok})
    domain = None
    m = _DOMAIN_RE.search(message)
    if m:
        dc = _DC_RE.search(message)
        method = _METHOD_RE.search(message[m.end():])
        domain = {
            'name': m.group('domain'),
            'joined': m.group('state').lower() == 'joined' and 'WARNING' not in message,
            'dc': dc.group('dc') if dc else None,
            'method': method.group(1).lower() if method else None,
        }
    warnings = any(not c['ok'] for c in checks) or 'WARNING' in message
    if status == 'SUCCESS':
        outcome = 'warning' if warnings else 'success'
    elif status == 'CANCELLED':
        outcome = 'cancelled'
    else:
        outcome = 'failure'
    return {
        'outcome': outcome,
        'headline': head.strip(),
        'checks': checks,
        'domain': domain,
    }


def _split_verify(message):
    parts = _VERIFY_SPLIT.split(message, maxsplit=1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return message, ''


def job_view(task, now=None):
    """Everything the progress page needs beyond ``Task.to_dict``."""
    kind = workflow_kind(task.name)
    elapsed = elapsed_seconds(task.timestamp, task.updated_at, task.status, now=now)
    view = {
        'kind': kind,
        'stages': build_stages(kind, task.progress, task.status),
        'elapsed_seconds': elapsed,
        'elapsed': format_duration(elapsed),
        'finished': task.status in _FINISHED,
        'summary': None,
        'join': task.join_view() if hasattr(task, 'join_view') else None,
    }
    if task.status in _FINISHED:
        view['summary'] = result_summary(task.message, task.status)
    return view
