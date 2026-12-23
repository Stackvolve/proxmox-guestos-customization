"""Signed completion callbacks (app/callbacks.py, docs/CHANGE_CONTRACT.md)."""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import uuid

import pytest
import requests
from sqlalchemy import inspect, text

from app import db
from app import callbacks
from app.callbacks import CallbackError, validate_callback_url
from app.models import Task

pytestmark = pytest.mark.api

TOKEN = 'cb-token'
AUTH = {'Authorization': f'Bearer {TOKEN}'}
SECRET = 'cb-' + 'x' * 40
GOOD_URL = 'https://gw.example.com/hooks/guestos?token=abc123secret'


@pytest.fixture()
def cb(app):
    saved = {k: app.config.get(k) for k in (
        'CALLBACK_ALLOWED_HOSTS', 'CALLBACK_SECRET', 'CALLBACK_ALLOW_HTTP', 'API_TOKENS', 'LOCAL_ADMIN_SECRETS',
    )}
    app.config.update(
        CALLBACK_ALLOWED_HOSTS='gw.example.com, Hooks.Example.org:8443, *.ci.example.net',
        CALLBACK_SECRET=SECRET,
        CALLBACK_ALLOW_HTTP=False,
        API_TOKENS=frozenset({TOKEN}),
        LOCAL_ADMIN_SECRETS={'lab-default': 'Server-Held-Pw1!'},
    )
    yield app
    app.config.update(saved)


@pytest.fixture()
def queued(monkeypatch):
    """Capture deliveries queued after commit instead of sending them to a broker.

    Eager ``apply()`` in the delivery tests needs a result backend; the test
    config's ``memory://`` is not one, so give the task a disabled one.
    """
    from celery.backends.base import DisabledBackend

    from app import celery as celery_app

    monkeypatch.setattr(callbacks.deliver_job_callback, '_backend', DisabledBackend(app=celery_app))
    calls = []
    monkeypatch.setattr(
        callbacks.deliver_job_callback, 'apply_async',
        lambda args=None, queue=None, **kw: calls.append({'args': args, 'queue': queue}),
    )
    return calls


# --- URL rules ---------------------------------------------------------------------

@pytest.mark.parametrize('url', [
    'https://gw.example.com/hook',
    'https://GW.example.com/hook?x=1',
    'https://gw.example.com:443/hook',
    'https://hooks.example.org:8443/a',
    'https://build.ci.example.net/x',
])
def test_allowed_urls(cb, url):
    assert validate_callback_url(url) == url


@pytest.mark.parametrize('url,reason', [
    ('http://gw.example.com/hook', 'https'),
    ('https://user:pw@gw.example.com/hook', 'credentials'),
    ('https://gw.example.com@evil.example/hook', 'credentials'),
    ('https://gw.example.com/hook#frag', 'fragment'),
    ('https://evil.example/hook', 'not in CALLBACK_ALLOWED_HOSTS'),
    ('https://gw.example.com:8443/hook', 'not in CALLBACK_ALLOWED_HOSTS'),
    ('https://hooks.example.org/hook', 'not in CALLBACK_ALLOWED_HOSTS'),
    ('https://ci.example.net/x', 'not in CALLBACK_ALLOWED_HOSTS'),
    ('https://evilci.example.net/x', 'not in CALLBACK_ALLOWED_HOSTS'),
    ('https://127.0.0.1/x', 'not in CALLBACK_ALLOWED_HOSTS'),
    ('https://169.254.169.254/latest', 'not in CALLBACK_ALLOWED_HOSTS'),
    ('https://gw.example.com/a b', 'not a valid URL'),
    ('https://gw.example.com/' + 'a' * 2100, 'not a valid URL'),
    ('//gw.example.com/hook', 'https'),
    ('ftp://gw.example.com/x', 'https'),
    ('https://gw.example.com:99999/x', 'not a valid URL'),
])
def test_refused_urls(cb, url, reason):
    with pytest.raises(CallbackError, match=reason):
        validate_callback_url(url)


def test_http_only_when_allowed(cb):
    cb.config['CALLBACK_ALLOW_HTTP'] = True
    assert validate_callback_url('http://gw.example.com/hook')


@pytest.mark.parametrize('hosts,secret', [('', SECRET), ('gw.example.com', ''), ('gw.example.com', 'short')])
def test_off_unless_hosts_and_a_long_secret(cb, hosts, secret):
    cb.config.update(CALLBACK_ALLOWED_HOSTS=hosts, CALLBACK_SECRET=secret)
    assert callbacks.callbacks_enabled() is False
    with pytest.raises(CallbackError, match='not enabled'):
        validate_callback_url(GOOD_URL)


# --- starts ------------------------------------------------------------------------

def _capture_sysprep(monkeypatch):
    captured = []

    class _Task:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            captured.append(dict(args[1]))

    monkeypatch.setattr('app.routes.sysprep_workflow_task', _Task)
    monkeypatch.setattr('app.routes.require_sysprep_template', lambda vmid, **kw: 'win11')
    monkeypatch.setattr('app.routes.classify_windows_guest_family', lambda vmid: 'win11')
    return captured


def _win_body(**extra):
    body = {
        'template_vmid': 100, 'hostname': 'CB01', 'cores': 2, 'ram': 4096,
        'network_mode': 'dhcp', 'timezone': 'UTC', 'join_domain': False,
        'admin_secret': 'lab-default',
    }
    body.update(extra)
    return body


def test_start_stores_the_callback_but_never_returns_the_url(client, cb, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    resp = client.post('/start_sysprep_workflow', json=_win_body(callback_url=GOOD_URL), headers=AUTH)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    task_id = resp.get_json()['task_id']
    assert 'callback_url' not in captured[0]

    detail = client.get(f'/api/tasks/{task_id}', headers=AUTH)
    assert detail.get_json()['callback'] == {'host': 'gw.example.com', 'status': 'waiting'}
    listing = client.get('/api/tasks?kind=all', headers=AUTH)
    for r in (resp, detail, listing):
        assert 'abc123secret' not in r.get_data(as_text=True)
    with cb.app_context():
        assert db.session.get(Task, task_id).callback_url == GOOD_URL


def test_start_refuses_a_bad_callback(client, cb, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    resp = client.post(
        '/start_sysprep_workflow', json=_win_body(callback_url='https://evil.example/x'), headers=AUTH,
    )
    assert resp.status_code == 400
    assert 'callback_url' in resp.get_json()['errors']
    assert captured == []


def test_start_refuses_a_callback_when_callbacks_are_off(client, cb, monkeypatch):
    cb.config['CALLBACK_SECRET'] = ''
    _capture_sysprep(monkeypatch)
    resp = client.post('/start_sysprep_workflow', json=_win_body(callback_url=GOOD_URL), headers=AUTH)
    assert resp.status_code == 400
    assert 'not enabled' in resp.get_json()['errors']['callback_url']


def test_dry_run_names_the_callback_host(client, cb, monkeypatch):
    _capture_sysprep(monkeypatch)
    resp = client.post(
        '/start_sysprep_workflow?dry_run=true', json=_win_body(callback_url=GOOD_URL), headers=AUTH,
    )
    body = resp.get_json()
    assert body['callback_host'] == 'gw.example.com'
    assert 'abc123secret' not in resp.get_data(as_text=True)


def test_linux_start_takes_a_callback(client, cb, monkeypatch):
    class _Task:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            pass

    monkeypatch.setattr('app.routes.linux_cloudinit_workflow_task', _Task)
    monkeypatch.setattr('app.routes.require_linux_template', lambda vmid: 'l26')
    monkeypatch.setattr('app.routes.check_storage_for_template', lambda *a, **k: ('ok', {'level': 'ok'}))
    monkeypatch.setattr('app.routes.check_daily_quota', lambda **k: None)
    monkeypatch.setattr('app.routes.use_pve_override', contextlib.nullcontext)
    monkeypatch.setattr('app.remotes.attach_pve_override', lambda data: None)
    resp = client.post('/start_linux_cloudinit_workflow', json={
        'template_vmid': 102, 'hostname': 'cb-linux', 'cores': 2, 'ram': 2048,
        'network_mode': 'dhcp', 'ciuser': 'ops', 'sshkeys': 'ssh-ed25519 AAAA test',
        'callback_url': 'https://build.ci.example.net/done',
    }, headers=AUTH)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    with cb.app_context():
        assert db.session.get(Task, resp.get_json()['task_id']).callback_url.endswith('/done')


def _bulk_ready(app, monkeypatch):
    app.config.update(
        BULK_MAX_ITEMS=50, BULK_MAX_CONCURRENT_GLOBAL=500, BULK_MAX_CONCURRENT_PER_REMOTE=500,
        BULK_MAX_INFLIGHT_BATCHES=100, PROVISION_MAX_PER_DAY=500,
    )
    monkeypatch.setattr('app.routes.require_sysprep_template', lambda vmid, **kw: 'win11')
    monkeypatch.setattr('app.routes.classify_windows_guest_family', lambda vmid: 'win11')
    monkeypatch.setattr('app.routes._admit_resource_and_quota', lambda *a, **k: (True, [], 'win11', {}))

    class _Task:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            pass

    monkeypatch.setattr('app.routes.sysprep_workflow_task', _Task)


def _bulk(**top):
    payload = {
        'shared': {
            'template_vmid': 120, 'cores': 2, 'ram': 4096, 'bridge': 'vmbr0',
            'network_mode': 'dhcp', 'administrator_password': 'password123',
            'timezone': 'UTC', 'join_domain': False,
        },
        'items': [{'hostname': 'VDI-001'}, {'hostname': 'VDI-002'}],
    }
    payload.update(top)
    return payload


def test_batch_callback_reaches_every_job(client, cb, monkeypatch):
    _bulk_ready(cb, monkeypatch)
    resp = client.post('/start_sysprep_bulk_workflow', json=_bulk(callback_url=GOOD_URL), headers=AUTH)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    with cb.app_context():
        urls = {t.callback_url for t in Task.query.filter(Task.batch_id == resp.get_json()['batch_id'])}
    assert urls == {GOOD_URL}


@pytest.mark.parametrize('where', ['shared', 'item'])
def test_batch_refuses_a_callback_below_the_top(client, cb, monkeypatch, where):
    _bulk_ready(cb, monkeypatch)
    payload = _bulk()
    (payload['shared'] if where == 'shared' else payload['items'][0])['callback_url'] = GOOD_URL
    resp = client.post('/start_sysprep_bulk_workflow', json=payload, headers=AUTH)
    assert resp.status_code == 400
    assert 'callback_url' in resp.get_json()['errors']


def test_version_lists_the_callback_only_when_configured(client, cb):
    assert 'completion_callback' in client.get('/api/version').get_json()['change_contract']['features']
    cb.config['CALLBACK_ALLOWED_HOSTS'] = ''
    assert 'completion_callback' not in client.get('/api/version').get_json()['change_contract']['features']


# --- trigger -----------------------------------------------------------------------

def _task(url=GOOD_URL, status='PROGRESS'):
    task = Task(id=str(uuid.uuid4()), name='Sysprep Workflow', hostname='CB01', status=status,
                callback_url=url, change_ref='CHG-CB')
    db.session.add(task)
    db.session.commit()
    return task


def test_final_status_queues_one_delivery_after_commit(cb, queued):
    with cb.app_context():
        task = _task()
        task.update_status('PROGRESS', progress=50)
        assert queued == []
        task.status = 'SUCCESS'
        assert queued == []          # nothing before the commit
        db.session.commit()
        assert len(queued) == 1
        assert queued[0]['queue'] == 'verify_queue'
        assert queued[0]['args'][0] == task.id
        assert task.callback_status == 'pending'
        task.update_status('FAILURE')  # a later final status does not send again
        assert len(queued) == 1


def test_update_status_and_cancel_paths_trigger(cb, queued):
    with cb.app_context():
        one, two = _task(), _task()
        one.update_status('FAILURE', message='boom')
        two.status = 'CANCELLED'
        db.session.commit()
        assert sorted(c['args'][0] for c in queued) == sorted([one.id, two.id])


def test_no_callback_url_means_nothing_is_queued(cb, queued):
    with cb.app_context():
        task = _task(url=None)
        task.update_status('SUCCESS')
        assert queued == []
        assert task.callback_status is None


def test_rollback_queues_nothing(cb, queued):
    with cb.app_context():
        task = _task()
        task.status = 'SUCCESS'
        db.session.flush()
        db.session.rollback()
        db.session.commit()
        assert queued == []


# --- delivery ----------------------------------------------------------------------

class _Resp:
    def __init__(self, status_code):
        self.status_code = status_code


def _post_sequence(monkeypatch, outcomes):
    """Patch requests.post; each outcome is a status code or an exception."""
    sent = []
    seq = list(outcomes)

    def _post(url, data=None, headers=None, timeout=None, allow_redirects=True, verify=True):
        sent.append({'url': url, 'data': data, 'headers': headers,
                     'allow_redirects': allow_redirects, 'timeout': timeout})
        outcome = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(outcome, Exception):
            raise outcome
        return _Resp(outcome)

    monkeypatch.setattr('app.callbacks.requests.post', _post)
    return sent


def _deliver(task_id, delivery_id='d-1'):
    callbacks.deliver_job_callback.apply(args=(task_id, delivery_id))
    db.session.expire_all()
    return db.session.get(Task, task_id)


def test_delivery_is_signed_and_marks_the_job(cb, queued, monkeypatch):
    sent = _post_sequence(monkeypatch, [200])
    with cb.app_context():
        task = _task(status='SUCCESS')
        task = _deliver(task.id)
        assert task.callback_status == 'delivered'
        assert 'Callback delivered to gw.example.com (HTTP 200, attempt 1)' in task.event_log

    req = sent[0]
    assert req['url'] == GOOD_URL
    assert req['allow_redirects'] is False
    assert req['headers']['X-GuestOS-Event'] == 'job.finished'
    assert req['headers']['X-GuestOS-Delivery'] == 'd-1'
    sig = dict(p.split('=', 1) for p in req['headers']['X-GuestOS-Signature'].split(','))
    expected = hmac.new(SECRET.encode(), sig['t'].encode() + b'.' + req['data'], hashlib.sha256).hexdigest()
    assert hmac.compare_digest(sig['v1'], expected)

    body = json.loads(req['data'])
    assert body['event'] == 'job.finished'
    assert body['delivery_id'] == 'd-1'
    assert body['attempt'] == 1
    assert body['task']['id'] == task.id
    assert body['task']['change_ref'] == 'CHG-CB'
    assert body['task']['status'] == 'SUCCESS'
    assert 'abc123secret' not in req['data'].decode()


def test_server_errors_are_retried_with_the_same_delivery_id(cb, queued, monkeypatch):
    sent = _post_sequence(monkeypatch, [503, requests.ConnectionError('down'), 200])
    with cb.app_context():
        task = _deliver(_task(status='FAILURE').id)
        assert task.callback_status == 'delivered'
        assert 'attempt 3' in task.event_log
        assert 'will retry' in task.event_log
    assert len(sent) == 3
    assert {s['headers']['X-GuestOS-Delivery'] for s in sent} == {'d-1'}
    assert [json.loads(s['data'])['attempt'] for s in sent] == [1, 2, 3]


def test_gives_up_after_seven_attempts(cb, queued, monkeypatch):
    sent = _post_sequence(monkeypatch, [500])
    with cb.app_context():
        task = _deliver(_task(status='SUCCESS').id)
        assert task.callback_status == 'failed'
        assert 'failed (HTTP 500) after 7 attempt(s)' in task.event_log
    assert len(sent) == 7


@pytest.mark.parametrize('code', [302, 400, 401, 404])
def test_client_errors_and_redirects_are_not_retried(cb, queued, monkeypatch, code):
    sent = _post_sequence(monkeypatch, [code])
    with cb.app_context():
        task = _deliver(_task(status='SUCCESS').id)
        assert task.callback_status == 'failed'
        assert f'HTTP {code}' in task.event_log
    assert len(sent) == 1


def test_url_checked_again_at_send_time(cb, queued, monkeypatch):
    sent = _post_sequence(monkeypatch, [200])
    with cb.app_context():
        task = _task(status='SUCCESS')
        cb.config['CALLBACK_ALLOWED_HOSTS'] = 'other.example.com'
        task = _deliver(task.id)
        assert task.callback_status == 'failed'
        assert 'Callback not sent' in task.event_log
    assert sent == []


def test_job_page_shows_host_and_status(client, cb, monkeypatch):
    import re

    _capture_sysprep(monkeypatch)
    task_id = client.post(
        '/start_sysprep_workflow', json=_win_body(callback_url=GOOD_URL), headers=AUTH,
    ).get_json()['task_id']
    token = re.search(rb'name="csrf_token"[^>]*value="([^"]+)"', client.get('/login').data).group(1).decode()
    client.post('/login', data={'password': 'changeme', 'csrf_token': token})
    html = client.get(f'/workflow/{task_id}').get_data(as_text=True)
    assert '<code>gw.example.com</code>' in html
    assert 'abc123secret' not in html


def test_schema_upgrade_adds_callback_columns(app):
    from app.schema import ensure_task_schema

    with app.app_context():
        db.drop_all()
        db.session.execute(text(
            'CREATE TABLE task (id VARCHAR(36) PRIMARY KEY, name VARCHAR(128), '
            'status VARCHAR(64), timestamp DATETIME)'
        ))
        db.session.commit()
        ensure_task_schema()
        cols = {c['name'] for c in inspect(db.engine).get_columns('task')}
    assert {'callback_url', 'callback_status'} <= cols
