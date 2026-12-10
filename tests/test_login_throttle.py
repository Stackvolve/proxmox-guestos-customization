"""Failed-login throttling on /login."""
import re

import pytest

from app import login_throttle

pytestmark = pytest.mark.web


def _csrf(client):
    html = client.get('/login').data
    return re.search(rb'name="csrf_token" value="([^"]+)"', html).group(1).decode()


def _post_login(client, password, ip='203.0.113.7'):
    return client.post(
        '/login',
        data={'password': password, 'csrf_token': _csrf(client)},
        environ_overrides={'REMOTE_ADDR': ip},
    )


@pytest.fixture()
def limits(app):
    app.config['LOGIN_MAX_FAILURES'] = 3
    app.config['LOGIN_LOCKOUT_SECONDS'] = 300
    yield app
    app.config['LOGIN_MAX_FAILURES'] = 5
    app.config['LOGIN_LOCKOUT_SECONDS'] = 300


def test_wrong_password_below_limit_is_plain_failure(client, limits):
    for _ in range(2):
        resp = _post_login(client, 'wrong')
        assert resp.status_code == 200
        assert b'Invalid password' in resp.data


def test_lockout_after_max_failures_returns_429(client, limits):
    for _ in range(3):
        assert _post_login(client, 'wrong').status_code == 200
    resp = _post_login(client, 'wrong')
    assert resp.status_code == 429
    assert 0 < int(resp.headers['Retry-After']) <= 300
    assert b'Too many failed login attempts' in resp.data


def test_correct_password_is_refused_while_locked_out(client, limits, monkeypatch):
    for _ in range(3):
        _post_login(client, 'wrong')
    from app.models import User

    def _boom(self, _pw):  # the slow hash must not run while blocked
        raise AssertionError('check_password called while throttled')

    monkeypatch.setattr(User, 'check_password', _boom)
    resp = _post_login(client, 'changeme')
    assert resp.status_code == 429


def test_lockout_is_per_client_ip(client, limits):
    for _ in range(3):
        _post_login(client, 'wrong', ip='203.0.113.7')
    assert _post_login(client, 'wrong', ip='203.0.113.7').status_code == 429
    resp = _post_login(client, 'changeme', ip='198.51.100.9')
    assert resp.status_code == 302


def test_successful_login_resets_counter(client, limits):
    _post_login(client, 'wrong')
    _post_login(client, 'wrong')
    assert _post_login(client, 'changeme').status_code == 302
    client.get('/logout')
    for _ in range(2):
        assert _post_login(client, 'wrong').status_code == 200
    # Two fresh failures after the reset: still below the limit of 3.
    assert _post_login(client, 'wrong').status_code == 200


def test_lockout_expires_after_window(client, limits, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(login_throttle.time, 'time', lambda: now[0])
    for _ in range(3):
        _post_login(client, 'wrong')
    assert _post_login(client, 'wrong').status_code == 429
    now[0] += 301
    assert _post_login(client, 'changeme').status_code == 302


def test_throttling_can_be_disabled(client, app):
    app.config['LOGIN_MAX_FAILURES'] = 0
    try:
        for _ in range(10):
            assert _post_login(client, 'wrong').status_code == 200
    finally:
        app.config['LOGIN_MAX_FAILURES'] = 5


class _FakeRedis:
    """Just enough of redis.Redis for the throttle (get/ttl/incr/expire/delete)."""

    def __init__(self):
        self.data, self.ttls = {}, {}

    def get(self, k):
        v = self.data.get(k)
        return None if v is None else str(v).encode()

    def ttl(self, k):
        if k not in self.data:
            return -2
        return self.ttls.get(k, -1)

    def expire(self, k, s):
        self.ttls[k] = s

    def delete(self, k):
        self.data.pop(k, None)
        self.ttls.pop(k, None)

    def pipeline(self):
        outer, ops = self, []

        class _P:
            def incr(self, k):
                ops.append(('incr', k))

            def ttl(self, k):
                ops.append(('ttl', k))

            def execute(self):
                out = []
                for op, k in ops:
                    if op == 'incr':
                        outer.data[k] = int(outer.data.get(k, 0)) + 1
                        out.append(outer.data[k])
                    else:
                        out.append(outer.ttl(k))
                return out

        return _P()


def test_redis_backend_shares_counter_and_sets_window(client, limits, monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(login_throttle, '_redis_client', lambda: fake)
    for _ in range(3):
        _post_login(client, 'wrong')
    key = 'guestos:login:fail:203.0.113.7'
    assert fake.data[key] == 3
    assert fake.ttls[key] == 300  # window started on the first failure only
    # Another web worker sees the same Redis counter: clear local state.
    login_throttle.reset_all_local()
    resp = _post_login(client, 'wrong')
    assert resp.status_code == 429
    assert resp.headers['Retry-After'] == '300'
    fake.delete(key)
    assert _post_login(client, 'changeme').status_code == 302
    assert key not in fake.data


def test_client_key_strips_control_characters(app):
    forged = '203.0.113.7\nINFO forged log line\r\x00'
    with app.test_request_context('/login', environ_overrides={'REMOTE_ADDR': forged}):
        key = login_throttle.client_key()
    assert '\n' not in key and '\r' not in key and '\x00' not in key
    assert key == '203.0.113.7 INFO forged log line'
    with app.test_request_context('/login', environ_overrides={'REMOTE_ADDR': 'x' * 500}):
        assert len(login_throttle.client_key()) <= 64
