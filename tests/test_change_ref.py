"""Change reference on starts, batches and jobs (docs/CHANGE_CONTRACT.md)."""
from __future__ import annotations

import contextlib
import json

import pytest
from sqlalchemy import inspect, text

from app import db
from app.models import BatchRequest, Task

pytestmark = pytest.mark.api

TOKEN = 'change-token'
AUTH = {'Authorization': f'Bearer {TOKEN}'}


@pytest.fixture()
def api(app):
    app.config['API_TOKENS'] = frozenset({TOKEN})
    app.config['LOCAL_ADMIN_SECRETS'] = {'lab-default': 'Server-Held-Pw1!'}
    yield app
    app.config['LOCAL_ADMIN_SECRETS'] = {}


def _capture_sysprep(monkeypatch):
    captured = []

    class _Task:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            captured.append({'task_id': args[0], 'data': dict(args[1])})

    monkeypatch.setattr('app.routes.sysprep_workflow_task', _Task)
    monkeypatch.setattr('app.routes.require_sysprep_template', lambda vmid, **kw: 'win11')
    monkeypatch.setattr('app.routes.classify_windows_guest_family', lambda vmid: 'win11')
    return captured


def _win_body(**extra):
    body = {
        'template_vmid': 100,
        'hostname': 'CHG01',
        'cores': 2,
        'ram': 4096,
        'network_mode': 'dhcp',
        'timezone': 'UTC',
        'join_domain': False,
        'admin_secret': 'lab-default',
    }
    body.update(extra)
    return body


def _start_win(client, body=None, **headers):
    return client.post('/start_sysprep_workflow', json=body or _win_body(), headers=dict(AUTH, **headers))


# --- single starts ---------------------------------------------------------------

def test_header_change_ref_is_stored_and_returned(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    resp = _start_win(client, **{'X-Change-Ref': 'CHG0031234'})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body['change_ref'] == 'CHG0031234'

    task = client.get(f"/api/tasks/{body['task_id']}", headers=AUTH).get_json()
    assert task['change_ref'] == 'CHG0031234'
    # Not passed to the worker, and not part of the job's options.
    assert 'change_ref' not in captured[0]['data']
    assert 'change_ref' not in task['options']


def test_body_change_ref_and_header_wins(client, api, monkeypatch):
    _capture_sysprep(monkeypatch)
    from_body = _start_win(client, _win_body(change_ref='OPS-1234'))
    assert from_body.get_json()['change_ref'] == 'OPS-1234'
    both = _start_win(client, _win_body(change_ref='OPS-1'), **{'X-Change-Ref': 'OPS-2'})
    assert both.get_json()['change_ref'] == 'OPS-2'


def test_start_without_change_ref_is_unchanged(client, api, monkeypatch):
    _capture_sysprep(monkeypatch)
    body = _start_win(client).get_json()
    assert 'change_ref' not in body
    task = client.get(f"/api/tasks/{body['task_id']}", headers=AUTH).get_json()
    assert task['change_ref'] is None


@pytest.mark.parametrize('bad', ['has space', '-leading-dash', 'x' * 129, 'semi;colon', 'quote"'])
def test_invalid_change_ref_is_rejected(client, api, monkeypatch, bad):
    captured = _capture_sysprep(monkeypatch)
    resp = _start_win(client, _win_body(change_ref=bad))
    assert resp.status_code == 400
    assert 'change_ref' in resp.get_json()['errors']
    assert captured == []


@pytest.mark.parametrize('good', ['CHG0031234', 'OPS-1234', 'github:Stackvolve/infra#42', 'a', 'x' * 128])
def test_valid_change_ref_shapes(client, api, monkeypatch, good):
    _capture_sysprep(monkeypatch)
    resp = _start_win(client, _win_body(change_ref=good))
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()['change_ref'] == good


def test_replay_keeps_change_ref_and_refuses_a_different_one(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    first = _start_win(client, _win_body(request_id='req-1', change_ref='CHG1'))
    same = _start_win(client, _win_body(request_id='req-1', change_ref='CHG1'))
    omitted = _start_win(client, _win_body(request_id='req-1'))
    other = _start_win(client, _win_body(request_id='req-1', change_ref='CHG2'))

    assert same.get_json()['idempotent_replay'] is True
    assert same.get_json()['change_ref'] == 'CHG1'
    assert omitted.get_json()['idempotent_replay'] is True
    assert omitted.get_json()['change_ref'] == 'CHG1'
    assert other.status_code == 409
    assert 'change_ref' in other.get_json()['errors']
    assert len(captured) == 1
    assert first.get_json()['task_id'] == same.get_json()['task_id']


def _patch_linux(monkeypatch):
    captured = []

    class _Task:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            captured.append(dict(args[1]))

    monkeypatch.setattr('app.routes.linux_cloudinit_workflow_task', _Task)
    monkeypatch.setattr('app.routes.require_linux_template', lambda vmid: 'l26')
    monkeypatch.setattr('app.routes.check_storage_for_template', lambda *a, **k: ('ok', {'level': 'ok'}))
    monkeypatch.setattr('app.routes.check_daily_quota', lambda **k: None)
    monkeypatch.setattr('app.routes.use_pve_override', contextlib.nullcontext)
    monkeypatch.setattr('app.remotes.attach_pve_override', lambda data: None)
    return captured


def test_linux_change_ref_and_task_filter(client, api, monkeypatch):
    captured = _patch_linux(monkeypatch)
    body = {
        'template_vmid': 102, 'hostname': 'chg-linux', 'cores': 2, 'ram': 2048,
        'network_mode': 'dhcp', 'ciuser': 'ops', 'sshkeys': 'ssh-ed25519 AAAA test',
    }
    tagged = client.post('/start_linux_cloudinit_workflow', json=dict(body, change_ref='CHG-L1'), headers=AUTH)
    assert tagged.status_code == 200, tagged.get_data(as_text=True)
    client.post('/start_linux_cloudinit_workflow', json=dict(body, hostname='other'), headers=AUTH)
    assert 'change_ref' not in captured[0]

    listed = client.get('/api/tasks?kind=all&change_ref=CHG-L1', headers=AUTH).get_json()
    assert listed['total'] == 1
    assert listed['tasks'][0]['id'] == tagged.get_json()['task_id']


def test_appliance_change_ref(client, api, monkeypatch):
    captured = []

    class _Task:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            captured.append(dict(args[1]))

    monkeypatch.setattr('app.routes.appliance_workflow_task', _Task)
    monkeypatch.setattr('app.routes.is_proxmox_template', lambda vmid: True)
    monkeypatch.setattr('app.appliance.prepare_appliance_payload', lambda data: None)
    monkeypatch.setattr('app.routes.validate_resource_caps', lambda *a, **k: None)
    monkeypatch.setattr('app.routes.check_daily_quota', lambda **k: None)
    monkeypatch.setattr('app.routes.check_storage_for_template', lambda *a, **k: ('ok', {'level': 'ok'}))
    monkeypatch.setattr('app.routes.use_pve_override', contextlib.nullcontext)
    monkeypatch.setattr('app.remotes.attach_pve_override', lambda data: None)

    resp = client.post(
        '/start_appliance_workflow',
        json={'template_vmid': 300, 'hostname': 'fw-01'},
        headers=dict(AUTH, **{'X-Change-Ref': 'CHG-FW'}),
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()['change_ref'] == 'CHG-FW'
    assert 'change_ref' not in captured[0]
    with api.app_context():
        assert db.session.get(Task, resp.get_json()['task_id']).change_ref == 'CHG-FW'


def test_appliance_rejects_invalid_change_ref(client, api):
    resp = client.post(
        '/start_appliance_workflow',
        json={'template_vmid': 300, 'hostname': 'fw-01', 'change_ref': 'bad ref'},
        headers=AUTH,
    )
    assert resp.status_code == 400
    assert 'change_ref' in resp.get_json()['errors']


# --- batches ---------------------------------------------------------------------

def _bulk_ready(app, monkeypatch):
    app.config['BULK_MAX_ITEMS'] = 50
    app.config['BULK_MAX_CONCURRENT_GLOBAL'] = 500
    app.config['BULK_MAX_CONCURRENT_PER_REMOTE'] = 500
    app.config['BULK_MAX_INFLIGHT_BATCHES'] = 100
    app.config['PROVISION_MAX_PER_DAY'] = 500
    monkeypatch.setattr('app.routes.require_sysprep_template', lambda vmid, **kw: 'win11')
    monkeypatch.setattr('app.routes.classify_windows_guest_family', lambda vmid: 'win11')
    monkeypatch.setattr('app.routes._admit_resource_and_quota', lambda *a, **k: (True, [], 'win11', {}))
    calls = []

    class _Task:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            calls.append(dict(args[1]))

    monkeypatch.setattr('app.routes.sysprep_workflow_task', _Task)
    return calls


def _bulk(**top):
    payload = {
        'request_id': 'bulk-chg-1',
        'shared': {
            'template_vmid': 120, 'cores': 2, 'ram': 4096, 'bridge': 'vmbr0',
            'network_mode': 'dhcp', 'administrator_password': 'password123',
            'timezone': 'UTC', 'join_domain': False,
        },
        'items': [{'hostname': 'VDI-001'}, {'hostname': 'VDI-002'}],
    }
    payload.update(top)
    return payload


def test_batch_change_ref_reaches_batch_and_every_job(client, api, monkeypatch):
    calls = _bulk_ready(api, monkeypatch)
    resp = client.post('/start_sysprep_bulk_workflow', json=_bulk(change_ref='CHG-B1'), headers=AUTH)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body['change_ref'] == 'CHG-B1'
    assert all('change_ref' not in c for c in calls)

    with api.app_context():
        assert db.session.get(BatchRequest, body['batch_id']).change_ref == 'CHG-B1'
        refs = {t.change_ref for t in Task.query.filter(Task.batch_id == body['batch_id'])}
        assert refs == {'CHG-B1'}

    batch = client.get(f"/api/batches/{body['batch_id']}", headers=AUTH).get_json()
    assert batch['batch']['change_ref'] == 'CHG-B1'
    assert {t['change_ref'] for t in batch['tasks']} == {'CHG-B1'}
    listed = client.get('/api/batches?change_ref=CHG-B1', headers=AUTH).get_json()
    assert listed['total'] == 1
    none = client.get('/api/batches?change_ref=CHG-OTHER', headers=AUTH).get_json()
    assert none['total'] == 0


def test_batch_header_change_ref(client, api, monkeypatch):
    _bulk_ready(api, monkeypatch)
    resp = client.post(
        '/start_sysprep_bulk_workflow', json=_bulk(), headers=dict(AUTH, **{'X-Change-Ref': 'CHG-H'}),
    )
    assert resp.get_json()['change_ref'] == 'CHG-H'


@pytest.mark.parametrize('where', ['shared', 'item'])
def test_batch_refuses_change_ref_below_the_top(client, api, monkeypatch, where):
    calls = _bulk_ready(api, monkeypatch)
    payload = _bulk()
    if where == 'shared':
        payload['shared']['change_ref'] = 'CHG-X'
    else:
        payload['items'][1]['change_ref'] = 'CHG-X'
    resp = client.post('/start_sysprep_bulk_workflow', json=payload, headers=AUTH)
    assert resp.status_code == 400
    assert 'change_ref' in resp.get_json()['errors']
    assert calls == []


def test_batch_replay_with_a_different_change_ref_conflicts(client, api, monkeypatch):
    calls = _bulk_ready(api, monkeypatch)
    first = client.post('/start_sysprep_bulk_workflow', json=_bulk(change_ref='CHG-B1'), headers=AUTH)
    same = client.post('/start_sysprep_bulk_workflow', json=_bulk(), headers=AUTH)
    other = client.post('/start_sysprep_bulk_workflow', json=_bulk(change_ref='CHG-B2'), headers=AUTH)
    assert first.status_code == 200
    assert same.get_json()['idempotent_replay'] is True
    assert same.get_json()['change_ref'] == 'CHG-B1'
    assert other.status_code == 409
    assert len(calls) == 2


# --- discovery and upgrade -------------------------------------------------------

def test_version_advertises_the_change_contract(client, api):
    body = client.get('/api/version').get_json()
    assert body['change_contract']['version'] == 1
    assert {'idempotency_key', 'change_ref'} <= set(body['change_contract']['features'])


def test_schema_upgrade_adds_change_ref_columns(app):
    from app.schema import ensure_task_schema

    with app.app_context():
        db.drop_all()
        db.session.execute(text('CREATE TABLE task (id VARCHAR(36) PRIMARY KEY, name VARCHAR(128), '
            'status VARCHAR(64), timestamp DATETIME)'))
        db.session.execute(text(
            'CREATE TABLE batch_request (id VARCHAR(36) PRIMARY KEY, request_id VARCHAR(64))'
        ))
        db.session.commit()

        ensure_task_schema()
        ensure_task_schema()  # a second run changes nothing

        insp = inspect(db.engine)
        assert 'change_ref' in {c['name'] for c in insp.get_columns('task')}
        assert 'change_ref' in {c['name'] for c in insp.get_columns('batch_request')}
        indexes = {i['name'] for i in insp.get_indexes('task')} | {
            i['name'] for i in insp.get_indexes('batch_request')
        }
        assert {'ix_task_change_ref', 'ix_batch_request_change_ref'} <= indexes


def test_jobs_pages_show_the_change_ref(client, api, monkeypatch):
    _capture_sysprep(monkeypatch)
    task_id = _start_win(client, **{'X-Change-Ref': 'CHG-UI-7'}).get_json()['task_id']
    import re

    token = re.search(rb'name="csrf_token"[^>]*value="([^"]+)"', client.get('/login').data).group(1).decode()
    client.post('/login', data={'password': 'changeme', 'csrf_token': token})
    assert b'CHG-UI-7' in client.get('/jobs').data
    assert b'CHG-UI-7' in client.get(f'/workflow/{task_id}').data


def test_task_options_never_carry_change_ref(app):
    from app.task_options import options_to_json

    assert 'change_ref' not in json.loads(options_to_json({'change_ref': 'CHG', 'hostname': 'x'}))
