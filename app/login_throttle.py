"""Failed-login throttling for the single operator account.

GuestOS has one UI user, so the password is the only thing between an attacker
and the app. After ``LOGIN_MAX_FAILURES`` failed attempts from one client IP
within ``LOGIN_LOCKOUT_SECONDS``, further attempts from that IP are refused
(HTTP 429) until the window expires, without running the deliberately slow
password-hash check. A successful login clears the counter. Setting either
value to 0 disables throttling.

Counters live in Redis when the Celery broker is Redis (shared by all gunicorn
workers), otherwise in this process (unit tests, single-process dev).

The client IP is ``request.remote_addr``. Behind Caddy set
``BEHIND_REVERSE_PROXY=True`` so ProxyFix supplies the real client address;
otherwise every client shares the proxy's address and one counter.
"""
from __future__ import annotations

import logging
import time
from threading import Lock

from flask import request

from app import app
from app.util import sanitize_log_fragment

_log = logging.getLogger(__name__)
_KEY_PREFIX = 'guestos:login:fail:'

_local: dict[str, tuple[int, float]] = {}  # ip -> (failures, window_expires_at)
_local_lock = Lock()


def _limits() -> tuple[int, int]:
    try:
        max_failures = int(app.config.get('LOGIN_MAX_FAILURES', 5))
        window = int(app.config.get('LOGIN_LOCKOUT_SECONDS', 300))
    except (TypeError, ValueError):
        return 5, 300
    return max(0, max_failures), max(0, window)


def enabled() -> bool:
    max_failures, window = _limits()
    return max_failures > 0 and window > 0


def client_key() -> str:
    # remote_addr comes from X-Forwarded-For behind ProxyFix, so it is
    # client-controlled: collapse control characters and bound its length
    # before it is used as a Redis key or written to the log.
    return sanitize_log_fragment(request.remote_addr or 'unknown', max_len=64) or 'unknown'


def _redis_client():
    url = (app.config.get('CELERY_BROKER_URL') or '').strip()
    if not url.startswith('redis'):
        return None
    try:
        import redis  # type: ignore

        return redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)
    except Exception as e:  # noqa: BLE001
        _log.warning('Login throttle Redis unavailable: %s', type(e).__name__)
        return None


def retry_after(key: str) -> int:
    """Seconds until ``key`` may try again; 0 when not blocked."""
    if not enabled():
        return 0
    max_failures, _window = _limits()
    client = _redis_client()
    if client is not None:
        try:
            raw = client.get(_KEY_PREFIX + key)
            if raw is not None and int(raw) >= max_failures:
                ttl = client.ttl(_KEY_PREFIX + key)
                return max(1, int(ttl)) if ttl and ttl > 0 else 1
            return 0
        except Exception as e:  # noqa: BLE001
            _log.warning('Login throttle Redis read failed: %s', type(e).__name__)
    now = time.time()
    with _local_lock:
        failures, expires = _local.get(key, (0, 0.0))
        if expires <= now:
            _local.pop(key, None)
            return 0
        if failures >= max_failures:
            return max(1, int(expires - now))
    return 0


def record_failure(key: str) -> None:
    if not enabled():
        return
    max_failures, window = _limits()
    count = None
    client = _redis_client()
    if client is not None:
        try:
            pipe = client.pipeline()
            pipe.incr(_KEY_PREFIX + key)
            pipe.ttl(_KEY_PREFIX + key)
            count, ttl = pipe.execute()
            if ttl is None or ttl < 0:
                # First failure in this window: start the clock.
                client.expire(_KEY_PREFIX + key, window)
        except Exception as e:  # noqa: BLE001
            _log.warning('Login throttle Redis write failed: %s', type(e).__name__)
            count = None
    if count is None:
        now = time.time()
        with _local_lock:
            failures, expires = _local.get(key, (0, 0.0))
            if expires <= now:
                failures, expires = 0, now + window
            failures += 1
            _local[key] = (failures, expires)
            count = failures
    if count == max_failures:
        # Inline newline strip so CodeQL recognizes py/log-injection sanitization
        # (it does not trace through sanitize_log_fragment).
        safe_key = str(key).replace('\r', '').replace('\n', '')[:64]
        _log.warning(
            'Login throttled for client %s after %d failed attempts (%ds window).',
            safe_key, count, window,
        )


def reset(key: str) -> None:
    client = _redis_client()
    if client is not None:
        try:
            client.delete(_KEY_PREFIX + key)
        except Exception as e:  # noqa: BLE001
            _log.warning('Login throttle Redis reset failed: %s', type(e).__name__)
    with _local_lock:
        _local.pop(key, None)


def reset_all_local() -> None:
    """Clear in-process counters (unit tests)."""
    with _local_lock:
        _local.clear()
