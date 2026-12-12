"""Signed completion callbacks (docs/CHANGE_CONTRACT.md).

A start may name a ``callback_url``. When the job reaches a final status,
GuestOS POSTs a signed JSON message to that URL, so the caller does not have
to poll. Callbacks are off unless the operator sets both
``CALLBACK_ALLOWED_HOSTS`` and ``CALLBACK_SECRET``:

- Only https URLs (http only with ``CALLBACK_ALLOW_HTTP=true``), with no
  credentials and a host on the allowlist, so a caller cannot make GuestOS
  send requests to arbitrary internal addresses.
- Redirects are never followed.
- Each message is signed with HMAC-SHA256 over ``<timestamp>.<body>``.

Every transition to a final status triggers the callback, whichever code path
sets it (workers, janitor, cancel): a SQLAlchemy attribute event marks the job,
and the delivery is queued after the transaction commits.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import uuid
from urllib.parse import urlsplit

import requests
from sqlalchemy import event
from sqlalchemy.orm import Session, object_session

from app import app, celery, db
from app.models import Task, _timestamp_iso, _utcnow
from app.task_progress import append_task_log

log = logging.getLogger(__name__)

EVENT = 'job.finished'
SIGNATURE_HEADER = 'X-GuestOS-Signature'
TERMINAL_STATUSES = frozenset({'SUCCESS', 'FAILURE', 'CANCELLED', 'REJECTED'})
MIN_SECRET_LENGTH = 32
MAX_URL_LENGTH = 2048
MAX_RETRIES = 6            # 7 attempts in all
QUEUE = 'verify_queue'     # light HTTP work; the clone workers stay free
_PENDING_KEY = 'guestos_pending_callbacks'
_DEFAULT_PORTS = {'https': 443, 'http': 80}


class CallbackError(ValueError):
    """A callback URL that this server will not call."""


# --- configuration and URL checks ------------------------------------------------

def _secret() -> str:
    return (app.config.get('CALLBACK_SECRET') or '').strip()


def _allowed_entries():
    """Parsed ``CALLBACK_ALLOWED_HOSTS``: ``(host, port_or_None)`` pairs."""
    raw = app.config.get('CALLBACK_ALLOWED_HOSTS') or ''
    entries = []
    for item in raw.split(','):
        item = item.strip().lower()
        if not item:
            continue
        try:
            parts = urlsplit('//' + item)
            host, port = parts.hostname, parts.port
        except ValueError:
            log.warning('CALLBACK_ALLOWED_HOSTS: ignoring invalid entry %r', item)
            continue
        if host:
            entries.append((host, port))
    return entries


def callbacks_enabled() -> bool:
    return bool(_allowed_entries()) and len(_secret()) >= MIN_SECRET_LENGTH


def _host_matches(entry_host, entry_port, host, port) -> bool:
    if entry_port != port:
        return False
    if entry_host.startswith('*.'):
        suffix = entry_host[1:]          # ".example.com": subdomains only
        return host.endswith(suffix) and len(host) > len(suffix)
    return host == entry_host


def validate_callback_url(url) -> str:
    """Return ``url`` when this server may call it, else raise CallbackError."""
    if not callbacks_enabled():
        raise CallbackError(
            'Completion callbacks are not enabled on this server '
            '(set CALLBACK_ALLOWED_HOSTS and CALLBACK_SECRET).'
        )
    url = str(url or '').strip()
    if not url or len(url) > MAX_URL_LENGTH or any(c.isspace() or ord(c) < 32 for c in url):
        raise CallbackError('callback_url is not a valid URL.')
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        raise CallbackError('callback_url is not a valid URL.') from e
    scheme = parts.scheme.lower()
    if scheme != 'https' and not (scheme == 'http' and app.config.get('CALLBACK_ALLOW_HTTP')):
        raise CallbackError('callback_url must use https.')
    if '@' in parts.netloc:
        raise CallbackError('callback_url must not contain credentials.')
    if parts.fragment:
        raise CallbackError('callback_url must not contain a fragment.')
    host = (parts.hostname or '').lower()
    if not host:
        raise CallbackError('callback_url is not a valid URL.')
    if port == _DEFAULT_PORTS[scheme]:
        port = None
    if not any(_host_matches(h, p, host, port) for h, p in _allowed_entries()):
        shown = f'{host}:{port}' if port else host
        raise CallbackError(f'callback_url host {shown} is not in CALLBACK_ALLOWED_HOSTS.')
    return url


def callback_host(url) -> str | None:
    try:
        return urlsplit(url or '').hostname
    except ValueError:
        return None


def sign(timestamp: str, body: bytes, secret: str | None = None) -> str:
    key = (secret if secret is not None else _secret()).encode()
    return hmac.new(key, timestamp.encode() + b'.' + body, hashlib.sha256).hexdigest()


# --- trigger: any transition to a final status ----------------------------------

@event.listens_for(Task.status, 'set', active_history=True)
def _on_status_set(target, value, oldvalue, initiator):
    if value not in TERMINAL_STATUSES or oldvalue in TERMINAL_STATUSES:
        return
    if not target.callback_url or target.callback_status:
        return
    target.callback_status = 'pending'
    session = object_session(target) or db.session()
    session.info.setdefault(_PENDING_KEY, set()).add(target.id)


@event.listens_for(Session, 'after_commit')
def _after_commit(session):
    for task_id in session.info.pop(_PENDING_KEY, ()) or ():
        try:
            deliver_job_callback.apply_async(args=(task_id, str(uuid.uuid4())), queue=QUEUE)
        except Exception:  # noqa: BLE001 - a broker outage must not fail the job's own commit
            log.exception('could not queue the completion callback for task %s', task_id)


@event.listens_for(Session, 'after_rollback')
def _after_rollback(session):
    session.info.pop(_PENDING_KEY, None)


# --- delivery ---------------------------------------------------------------------

def _finish(task, status, message):
    task.callback_status = status
    append_task_log(task, message)
    db.session.commit()


@celery.task(bind=True, max_retries=MAX_RETRIES, ignore_result=True)
def deliver_job_callback(self, task_id, delivery_id):
    task = db.session.get(Task, task_id)
    if task is None or not task.callback_url:
        return 'skipped'
    try:
        # Checked again at send time: the allowlist may have changed since the start.
        url = validate_callback_url(task.callback_url)
    except CallbackError as e:
        _finish(task, 'failed', f'Callback not sent: {e}')
        return 'failed'

    attempt = self.request.retries + 1
    body = json.dumps(
        {
            'event': EVENT,
            'delivery_id': delivery_id,
            'attempt': attempt,
            'sent_at': _timestamp_iso(_utcnow()),
            'task': task.to_dict(),
        },
        separators=(',', ':'),
        sort_keys=True,
        default=str,
    ).encode()
    timestamp = str(int(time.time()))
    headers = {
        'Content-Type': 'application/json',
        'User-Agent': f"Stackvolve-GuestOS/{app.config.get('APP_VERSION', '0')}",
        'X-GuestOS-Event': EVENT,
        'X-GuestOS-Delivery': delivery_id,
        SIGNATURE_HEADER: f't={timestamp},v1={sign(timestamp, body)}',
    }
    host = callback_host(url)
    status_code, problem = None, None
    try:
        resp = requests.post(
            url,
            data=body,
            headers=headers,
            timeout=(5, 15),
            allow_redirects=False,
            verify=bool(app.config.get('CALLBACK_VERIFY_SSL', True)),
        )
        status_code = resp.status_code
    except requests.RequestException as e:
        problem = type(e).__name__

    if status_code is not None and 200 <= status_code < 300:
        _finish(task, 'delivered', f'Callback delivered to {host} (HTTP {status_code}, attempt {attempt}).')
        return 'delivered'

    what = f'HTTP {status_code}' if status_code is not None else problem
    retryable = status_code is None or status_code >= 500 or status_code in (408, 429)
    if retryable and self.request.retries < MAX_RETRIES:
        append_task_log(task, f'Callback to {host} failed ({what}) on attempt {attempt}; will retry.')
        db.session.commit()
        raise self.retry(countdown=min(30 * 2 ** self.request.retries, 1800))
    _finish(task, 'failed', f'Callback to {host} failed ({what}) after {attempt} attempt(s).')
    return 'failed'


if _allowed_entries() and len(_secret()) < MIN_SECRET_LENGTH:
    log.warning(
        'CALLBACK_ALLOWED_HOSTS is set but CALLBACK_SECRET is missing or shorter than %d '
        'characters: completion callbacks stay off.', MIN_SECRET_LENGTH,
    )
