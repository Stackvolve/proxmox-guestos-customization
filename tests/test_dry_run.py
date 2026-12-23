"""Dry run for starts (docs/CHANGE_CONTRACT.md): every check, nothing started."""
from __future__ import annotations

import contextlib

import pytest

from app.models import BatchRequest, Task

pytestmark = pytest.mark.api

TOKEN = 'dry-token'
AUTH = {'Authorization': f'Bearer {TOKEN}'}
SERVER_PW = 'Server-Held-Pw1!'


@pytest.fixture()
def api(app, monkeypatch):
    app.config['API_TOKENS'] = frozenset({TOKEN})
    app.config['LOCAL_ADMIN_SECRETS'] = {'lab-default': SERVER_PW}
    stashed = []
    real_stash = __import__('app.routes', fromlist=['stash_task_secrets']).stash_task_secrets

    def _stash(task_id, data):
        stashed.append(task_id)
        return real_stash(task_id, data)

    monkeypatch.setattr('app.routes.stash_task_secrets', _stash)
    app.stashed = stashed
    yield app
    app.config['LOCAL_ADMIN_SECRETS'] = {}


def _task_count(app):
    with app.app_context():
        return Task.query.count()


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
        'template_vmid': 100, 'hostname': 'DRY01', 'cores': 2, 'ram': 4096,
        'network_mode': 'dhcp', 'timezone': 'UTC', 'join_domain': False,
        'admin_secret': 'lab-default',
    }
    body.update(extra)
    return body


# --- single starts ---------------------------------------------------------------

def test_sysprep_dry_run_checks_and_starts_nothing(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    resp = client.post(
        '/start_sysprep_workflow',
        json=_win_body(dry_run=True, change_ref='CHG-DRY'),
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body['dry_run'] is True
    assert body['would_start'] is True
    assert body['workflow'] == 'Sysprep Workflow'
    assert body['hostname'] == 'DRY01'
    assert body['template_vmid'] == 100
    assert body['change_ref'] == 'CHG-DRY'
    assert body['family'] == 'win11'
    assert body['options']['network_mode'] == 'dhcp'
    assert 'task_id' not in body
    # Nothing queued, stored or stashed; the server-held password never leaks.
    assert captured == []
    assert _task_count(api) == 0
    assert api.stashed == []
    assert SERVER_PW not in resp.get_data(as_text=True)


def test_query_parameter_requests_a_dry_run(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    resp = client.post('/start_sysprep_workflow?dry_run=true', json=_win_body(), headers=AUTH)
    assert resp.get_json()['dry_run'] is True
    assert captured == []


def test_dry_run_false_starts_normally(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    resp = client.post('/start_sysprep_workflow', json=_win_body(dry_run=False), headers=AUTH)
    assert 'task_id' in resp.get_json()
    assert len(captured) == 1
    assert 'dry_run' not in captured[0]


def test_dry_run_returns_the_same_error_as_a_real_start(client, api, monkeypatch):
    _capture_sysprep(monkeypatch)
    bad = _win_body(cores=999)
    real = client.post('/start_sysprep_workflow', json=bad, headers=AUTH)
    dry = client.post('/start_sysprep_workflow', json=dict(bad, dry_run=True), headers=AUTH)
    assert real.status_code == dry.status_code == 400
    assert real.get_json() == dry.get_json()

    missing = {k: v for k, v in _win_body().items() if k != 'template_vmid'}
    dry_missing = client.post('/start_sysprep_workflow?dry_run=1', json=missing, headers=AUTH)
    assert dry_missing.status_code == 400
    assert 'template_vmid' in dry_missing.get_json()['errors']


def test_dry_run_does_not_use_up_the_idempotency_key(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    dry = client.post('/start_sysprep_workflow', json=_win_body(request_id='k-1', dry_run=True), headers=AUTH)
    assert dry.get_json()['request_id'] == 'k-1'
    real = client.post('/start_sysprep_workflow', json=_win_body(request_id='k-1'), headers=AUTH)
    assert real.get_json()['idempotent_replay'] is False
    assert len(captured) == 1


def test_dry_run_reports_an_idempotent_replay(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    first = client.post('/start_sysprep_workflow', json=_win_body(request_id='k-2'), headers=AUTH)
    dry = client.post('/start_sysprep_workflow', json=_win_body(request_id='k-2', dry_run=True), headers=AUTH)
    body = dry.get_json()
    assert body['dry_run'] is True
    assert body['would_start'] is False
    assert body['idempotent_replay'] is True
    assert body['task_id'] == first.get_json()['task_id']
    assert len(captured) == 1


def test_dry_run_needs_the_start_permission(client, api, monkeypatch):
    _capture_sysprep(monkeypatch)
    resp = client.post('/start_sysprep_workflow', json=_win_body(dry_run=True))
    assert resp.status_code == 401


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


def test_linux_dry_run(client, api, monkeypatch):
    captured = _patch_linux(monkeypatch)
    body = {
        'template_vmid': 102, 'hostname': 'dry-linux', 'cores': 2, 'ram': 2048,
        'network_mode': 'dhcp', 'ciuser': 'ops', 'sshkeys': 'ssh-ed25519 AAAA test',
        'dry_run': True,
    }
    resp = client.post('/start_linux_cloudinit_workflow', json=body, headers=AUTH)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    out = resp.get_json()
    assert out['dry_run'] is True and out['would_start'] is True
    assert out['workflow'] == 'Linux Cloud-Init Workflow'
    assert out['caps']['family'] == 'linux'
    assert captured == []
    assert _task_count(api) == 0


def test_appliance_dry_run(client, api, monkeypatch):
    captured = []

    class _Task:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            captured.append(args)

    monkeypatch.setattr('app.routes.appliance_workflow_task', _Task)
    monkeypatch.setattr('app.routes.is_proxmox_template', lambda vmid: True)
    monkeypatch.setattr('app.appliance.prepare_appliance_payload', lambda data: None)
    monkeypatch.setattr('app.routes.validate_resource_caps', lambda *a, **k: None)
    monkeypatch.setattr('app.routes.check_daily_quota', lambda **k: None)
    monkeypatch.setattr('app.routes.check_storage_for_template', lambda *a, **k: ('ok', {'level': 'ok'}))
    monkeypatch.setattr('app.routes.use_pve_override', contextlib.nullcontext)
    monkeypatch.setattr('app.remotes.attach_pve_override', lambda data: None)
    resp = client.post(
        '/start_appliance_workflow?dry_run=true',
        json={'template_vmid': 300, 'hostname': 'fw-dry'},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()['workflow'] == 'Appliance Workflow'
    assert captured == []
    assert _task_count(api) == 0


# --- batches ---------------------------------------------------------------------

def _bulk_ready(app, monkeypatch):
    app.config['BULK_MAX_ITEMS'] = 50
    app.config['BULK_MAX_CONCURRENT_GLOBAL'] = 500
    app.config['BULK_MAX_CONCURRENT_PER_REMOTE'] = 500
    app.config['BULK_MAX_INFLIGHT_BATCHES'] = 100
    app.config['PROVISION_MAX_PER_DAY'] = 500
    def _template(vmid, **kw):
        if int(vmid) == 999:
            raise ValueError('VM 999 is not a Windows template.')
        return 'win11'

    monkeypatch.setattr('app.routes.require_sysprep_template', _template)
    monkeypatch.setattr('app.routes.classify_windows_guest_family', lambda vmid: 'win11')
    monkeypatch.setattr('app.routes._admit_resource_and_quota', lambda *a, **k: (True, [], 'win11', {}))
    calls = []

    class _Task:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            calls.append(args)

    monkeypatch.setattr('app.routes.sysprep_workflow_task', _Task)
    return calls


def _bulk(**top):
    payload = {
        'shared': {
            'template_vmid': 120, 'cores': 2, 'ram': 4096, 'bridge': 'vmbr0',
            'network_mode': 'dhcp', 'administrator_password': SERVER_PW,
            'timezone': 'UTC', 'join_domain': False,
        },
        'items': [
            {'hostname': 'VDI-001'},
            {'hostname': 'VDI-002', 'template_vmid': 999},
            {'hostname': 'VDI-003'},
        ],
    }
    payload.update(top)
    return payload


def test_bulk_dry_run_reports_each_item_and_starts_nothing(client, api, monkeypatch):
    calls = _bulk_ready(api, monkeypatch)
    resp = client.post('/start_sysprep_bulk_workflow', json=_bulk(dry_run=True, change_ref='CHG-BD'), headers=AUTH)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body['dry_run'] is True and body['would_start'] is True
    assert body['change_ref'] == 'CHG-BD'
    assert body['accepted_count'] == 2
    assert body['rejected_count'] == 1
    assert [i['would_start'] for i in body['items']] == [True, False, True]
    assert body['items'][1]['hostname'] == 'VDI-002'
    assert body['items'][1]['error']
    assert 'options' not in body['items'][1]
    assert body['items'][0]['options']['bridge'] == 'vmbr0'
    assert 'request_id' not in body  # none was sent
    assert calls == []
    with api.app_context():
        assert BatchRequest.query.count() == 0
        assert Task.query.count() == 0
    assert SERVER_PW not in resp.get_data(as_text=True)


def test_bulk_dry_run_and_real_start_agree(client, api, monkeypatch):
    calls = _bulk_ready(api, monkeypatch)
    dry = client.post('/start_sysprep_bulk_workflow?dry_run=true', json=_bulk(request_id='b-1'), headers=AUTH)
    real = client.post('/start_sysprep_bulk_workflow', json=_bulk(request_id='b-1'), headers=AUTH)
    assert dry.get_json()['request_id'] == 'b-1'
    assert real.get_json()['idempotent_replay'] is False
    assert dry.get_json()['accepted_count'] == real.get_json()['accepted_count'] == 2
    assert dry.get_json()['rejected_count'] == real.get_json()['rejected_count'] == 1
    assert len(calls) == 2


def test_bulk_dry_run_reports_a_replay(client, api, monkeypatch):
    _bulk_ready(api, monkeypatch)
    first = client.post('/start_sysprep_bulk_workflow', json=_bulk(request_id='b-2'), headers=AUTH)
    dry = client.post('/start_sysprep_bulk_workflow', json=_bulk(request_id='b-2', dry_run=True), headers=AUTH)
    body = dry.get_json()
    assert body['would_start'] is False
    assert body['idempotent_replay'] is True
    assert body['batch_id'] == first.get_json()['batch_id']


@pytest.mark.parametrize('where', ['shared', 'item'])
def test_bulk_refuses_dry_run_below_the_top(client, api, monkeypatch, where):
    calls = _bulk_ready(api, monkeypatch)
    payload = _bulk()
    if where == 'shared':
        payload['shared']['dry_run'] = True
    else:
        payload['items'][0]['dry_run'] = True
    resp = client.post('/start_sysprep_bulk_workflow', json=payload, headers=AUTH)
    assert resp.status_code == 400
    assert 'dry_run' in resp.get_json()['errors']
    assert calls == []


def test_version_advertises_dry_run(client, api):
    assert 'dry_run' in client.get('/api/version').get_json()['change_contract']['features']


def test_bulk_item_errors_name_the_reason(app):
    from app.routes import _bulk_item_admit

    with app.test_request_context():
        data, reason = _bulk_item_admit({'template_vmid': 120}, {'hostname': ' '})
    assert data is None
    assert reason == 'hostname is required.'
