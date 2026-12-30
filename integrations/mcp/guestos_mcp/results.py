"""Turn a GuestOS task payload into a compact result an agent can report.

The workflows write a single ``message`` when they finish, e.g.::

    Sysprep workflow for WEB01 completed. Verify: hostname WEB01 ok;
    IP 10.0.0.21 present; domain[lab.test]: joined (lab.test, add-computer,
    ou=OU=Servers,DC=lab,DC=test, secure channel ok via \\\\DC01)

This module splits that into checks and pulls out the domain and secure-channel
state. When the server already sends a parsed ``view.summary`` (newer
releases), that is passed through as ``server_summary``.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

FINISHED = ('SUCCESS', 'FAILURE', 'CANCELLED', 'REJECTED')
RUNNING = ('PENDING', 'STARTED', 'PROGRESS')

_VERIFY_SPLIT = re.compile(r'\bVerify:\s*', re.I)
_VERIFY_FAILED_SPLIT = re.compile(r'verification failed for [^:]+:\s*', re.I)
_DOMAIN_RE = re.compile(
    r'domain\[(?P<domain>[^\]]+)\]:\s*(?P<state>joined but secure channel|joined|not joined|unknown)',
    re.I,
)
_DC_RE = re.compile(r'secure channel ok via \\*(?P<dc>[^\s,)]+)', re.I)
_METHOD_RE = re.compile(r'\b(odj|add-computer)\b', re.I)
_CLASS_RE = re.compile(r'\bclass=(?P<cls>[a-z0-9_:-]+)', re.I)
_BAD_WORDS = ('warning', 'not assigned', 'not observed', 'failed', 'missing', 'mismatch',
              'not joined', 'broken', 'no dhcp')

# error_code → what it usually means and where to look (docs/FAILURE_RUNBOOK.md).
ERROR_HINTS: Dict[str, str] = {
    'validation': 'The request was rejected before cloning (hostname, IP, caps, disks). '
                  'Fix the field named in the message and start again with a new request_id.',
    'remote': 'The remote_id is unknown or its Proxmox credentials are incomplete on the server.',
    'domain_cred_probe': 'The join account could not bind to a DC from inside the clone '
                         '(VLAN/DHCP/DNS or the profile account). Read class=/guest_ip= in the '
                         'message; do not re-run Sysprep on that clone.',
    'offline_join_required': 'This GuestOS never puts the join password into a VM, and the offline '
                             'domain join could not be prepared. The message or the worker log says '
                             'why. A GuestOS administrator has to fix that.',
    'sysprep_guest_failed': 'Sysprep failed inside the guest (often AppX packages on Windows 11). '
                            'The template needs fixing; the message carries the Panther log excerpt.',
    'sysprep_timeout': 'Sysprep did not shut the clone down in time. Check the clone console '
                       'and the worker log [sysprep]: lines.',
    'verify': 'Sysprep ran but verification failed (hostname, IP or domain). The VM may be usable; '
              'see the checks and the event log join-diag: lines.',
    'verify_exception': 'The verify step crashed. Check verify-worker health and logs.',
    'time_limit': 'The workflow hit its time limit. Check the clone console and worker health.',
    'stale': 'The worker that ran the job is gone (restart, upgrade or crash), or the job made no '
             'progress for TASK_STALE_AFTER_SECONDS. The message says which.',
    'proxmox_unavailable': 'GuestOS could not read the template from Proxmox (connection or server '
                           'problem, not a wrong template). Start again with a new request_id once '
                           'Proxmox answers.',
    'secrets_stash': 'GuestOS could not stash secrets (Redis/database). Nothing was cloned.',
    'exception': 'Unexpected error in the workflow; check the worker logs.',
}

_PROGRESS_HINTS = (
    (60, 85, 'Waiting for the QEMU guest agent / Windows readiness. A pending reboot on the '
             'template adds one restart here.'),
    (88, 93, 'Sysprep is generalizing the clone and shutting it down (usually 2-5 minutes).'),
    (95, 99, 'First boot, setup and verify. A Windows 11 domain join usually takes 5-10 '
             'minutes here. If it stays at 95% for a long time, check verify-worker health.'),
)


def progress_hint(progress: Any) -> Optional[str]:
    try:
        pct = int(progress or 0)
    except (TypeError, ValueError):
        return None
    for low, high, hint in _PROGRESS_HINTS:
        if low <= pct <= high:
            return hint
    return None


def _split_checks(message: str) -> List[Dict[str, Any]]:
    parts = _VERIFY_SPLIT.split(message, maxsplit=1)
    tail = parts[1] if len(parts) == 2 else ''
    if not tail:
        failed = _VERIFY_FAILED_SPLIT.split(message, maxsplit=1)
        tail = failed[1] if len(failed) == 2 else ''
    checks = []
    for part in (p.strip() for p in tail.split('; ')):
        if not part:
            continue
        low = part.lower()
        checks.append({'text': part, 'ok': not any(w in low for w in _BAD_WORDS)})
    return checks


def parse_domain(message: str) -> Optional[Dict[str, Any]]:
    m = _DOMAIN_RE.search(message or '')
    if not m:
        return None
    state = m.group('state').lower()
    rest = message[m.end():]
    dc = _DC_RE.search(message)
    method = _METHOD_RE.search(rest)
    cls = _CLASS_RE.search(rest)
    warning_before = 'warning' in message[max(0, m.start() - 60):m.start()].lower()
    joined = state.startswith('joined') and not warning_before
    if state == 'joined but secure channel':
        secure_channel = 'broken'
    elif dc or 'secure channel ok' in rest.lower():
        secure_channel = 'ok'
    elif 'secure channel unknown' in rest.lower():
        secure_channel = 'unknown'
    else:
        secure_channel = None
    return {
        'name': m.group('domain'),
        'joined': joined,
        'method': method.group(1).lower() if method else None,
        'secure_channel': secure_channel,
        'dc': dc.group('dc') if dc else None,
        'failure_class': cls.group('cls') if cls else None,
    }


def workflow_kind(name: Optional[str]) -> Optional[str]:
    low = (name or '').lower()
    if 'linux' in low:
        return 'linux'
    if 'appliance' in low:
        return 'appliance'
    if 'sysprep' in low:
        return 'windows'
    return None


def public_options(options: Any) -> Any:
    """Job options without the join account name, which stays on the server."""
    if not isinstance(options, dict):
        return options
    return {k: v for k, v in options.items() if k != 'domain_username'}


def summarize_task(task: Dict[str, Any], include_log: bool = False,
                   log_tail_lines: int = 40) -> Dict[str, Any]:
    status = task.get('status') or 'PENDING'
    message = task.get('message') or ''
    checks = _split_checks(message)
    domain = parse_domain(message)
    finished = status in FINISHED
    warnings = any(not c['ok'] for c in checks) or 'WARNING' in message
    if status == 'SUCCESS':
        outcome = 'success_with_warnings' if warnings else 'success'
    elif status in ('CANCELLED', 'REJECTED'):
        outcome = status.lower()
    elif status == 'FAILURE':
        outcome = 'failure'
    else:
        outcome = 'running'
    out: Dict[str, Any] = {
        'task_id': task.get('id'),
        'workflow': workflow_kind(task.get('name')),
        'status': status,
        'outcome': outcome,
        'finished': finished,
        'progress': task.get('progress'),
        'message': message,
        'hostname': task.get('hostname'),
        'vmid': task.get('result_vmid'),
        'ip_address': task.get('result_ip_address'),
        'template_vmid': task.get('template_vmid'),
        'remote_id': task.get('remote_id'),
        'batch_id': task.get('batch_id'),
        'request_id': task.get('request_id'),
        'started_at': task.get('timestamp'),
        'updated_at': task.get('updated_at'),
    }
    if checks:
        out['checks'] = checks
    if domain:
        out['domain'] = domain
    if task.get('join_summary'):
        out['join_summary'] = task.get('join_summary')
    if task.get('options'):
        out['options'] = public_options(task.get('options'))
    if not finished:
        hint = progress_hint(task.get('progress'))
        if hint:
            out['stage_hint'] = hint
    code = task.get('error_code')
    if code or status == 'FAILURE':
        out['error'] = {
            'code': code,
            'details': task.get('error_details'),
            'hint': ERROR_HINTS.get(code or '', 'See docs/FAILURE_RUNBOOK.md for this symptom.'),
        }
        if task.get('result_vmid'):
            out['error']['clone_left_for_inspection'] = (
                f"VM {task.get('result_vmid')} is tagged failed-customization and renamed "
                "failed-<hostname>. GuestOS never deletes it; a human decides."
            )
    view = task.get('view')
    if isinstance(view, dict):
        if view.get('summary'):
            out['server_summary'] = view['summary']
        if view.get('stages'):
            out['stages'] = view['stages']
        if view.get('elapsed'):
            out['elapsed'] = view['elapsed']
    if include_log:
        log = task.get('event_log') or ''
        lines = log.splitlines()
        tail = max(1, min(int(log_tail_lines or 40), 400))
        out['event_log_tail'] = lines[-tail:]
        out['event_log_lines_total'] = len(lines)
    return out


def compact_task_row(task: Dict[str, Any]) -> Dict[str, Any]:
    return {
        'task_id': task.get('id'),
        'workflow': workflow_kind(task.get('name')),
        'hostname': task.get('hostname'),
        'status': task.get('status'),
        'progress': task.get('progress'),
        'vmid': task.get('result_vmid'),
        'ip_address': task.get('result_ip_address'),
        'batch_id': task.get('batch_id'),
        'request_id': task.get('request_id'),
        'error_code': task.get('error_code'),
        'started_at': task.get('timestamp'),
        'updated_at': task.get('updated_at'),
    }
