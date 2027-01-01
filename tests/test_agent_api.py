"""Server pieces the agent integration needs: catalog endpoints, named admin
secrets and request_id idempotency on single starts."""
from __future__ import annotations

import contextlib

import pytest

pytestmark = [pytest.mark.api, pytest.mark.usefixtures('domain_profiles_on')]

TOKEN = 'agent-token'
AUTH = {'Authorization': f'Bearer {TOKEN}'}


@pytest.fixture()
def api(app):
    app.config['API_TOKENS'] = frozenset({TOKEN})
    app.config['LOCAL_ADMIN_SECRETS'] = {'lab-default': 'Server-Held-Pw1!'}
    app.config['DOMAIN_PROFILES'] = {
        'lab': {
            'domain_name': 'lab.test',
            'dns_servers': '10.0.0.10',
            'vlan': 20,
            'domain_ou': 'OU=Servers,DC=lab,DC=test',
            'domain_username': 'joiner',
            'domain_password': 'Join-Pw-1!',
        },
    }
    yield app
    app.config['LOCAL_ADMIN_SECRETS'] = {}
    app.config['DOMAIN_PROFILES'] = {}


class _FakeQemu:
    def __init__(self, configs, vmid):
        self._cfg = configs[int(vmid)]

    @property
    def config(self):
        cfg = self._cfg

        class _C:
            @staticmethod
            def get():
                return cfg
        return _C


class _FakeNode:
    def __init__(self, configs):
        self._configs = configs

    def qemu(self, vmid):
        return _FakeQemu(self._configs, vmid)


class _FakeProxmox:
    def __init__(self, resources, configs):
        self._resources = resources
        self._configs = configs
        outer = self

        class _Res:
            @staticmethod
            def get(type=None):
                return outer._resources

        class _Cluster:
            resources = _Res

        self.cluster = _Cluster

    def nodes(self, node):
        return _FakeNode(self._configs)


def _fake_pve():
    resources = [
        {'vmid': 100, 'name': 'win11-golden', 'node': 'pve1', 'template': 1, 'tags': ''},
        {'vmid': 101, 'name': 'srv-golden', 'node': 'pve1', 'template': 1, 'tags': 'windowsserver2022'},
        {'vmid': 102, 'name': 'ubuntu-24', 'node': 'pve1', 'template': 1, 'tags': ''},
        {'vmid': 103, 'name': 'prod-vm', 'node': 'pve1', 'template': 0, 'tags': ''},
        {'vmid': 104, 'name': 'odd-os', 'node': 'pve1', 'template': 1, 'tags': ''},
    ]
    configs = {
        100: {'ostype': 'win11'},
        101: {'ostype': 'win11'},
        102: {'ostype': 'l26'},
        103: {'ostype': 'win11'},
        104: {'ostype': 'solaris'},
    }
    return _FakeProxmox(resources, configs)


# --- catalog ---------------------------------------------------------------

def test_catalog_endpoints_require_auth(client, api):
    for path in ('/api/templates', '/api/domain_profiles', '/api/admin_secrets'):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={'Authorization': 'Bearer nope'}).status_code == 401


def test_list_templates_reports_family(client, api, monkeypatch):
    monkeypatch.setattr('app.catalog_api.get_proxmox_api', _fake_pve)
    body = client.get('/api/templates', headers=AUTH).get_json()
    by_id = {t['vmid']: t for t in body['templates']}
    assert set(by_id) == {100, 101, 102}
    assert by_id[100]['os_family'] == 'windows'
    assert by_id[100]['windows_family'] == 'win11'
    assert by_id[100]['bulk_allowed'] is True
    assert by_id[101]['windows_family'] == 'server'
    assert by_id[101]['windows_family_source'] == 'tag'
    assert by_id[101]['manage_disks_allowed'] is True
    assert by_id[101]['bulk_allowed'] is False
    assert by_id[102]['os_family'] == 'linux'
    assert by_id[102]['workflow'] == 'cloudinit'


def test_list_templates_filters_and_validates(client, api, monkeypatch):
    monkeypatch.setattr('app.catalog_api.get_proxmox_api', _fake_pve)
    linux = client.get('/api/templates?os_family=linux', headers=AUTH).get_json()
    assert [t['vmid'] for t in linux['templates']] == [102]
    bad = client.get('/api/templates?os_family=bsd', headers=AUTH)
    assert bad.status_code == 400


def test_list_templates_unknown_remote(client, api):
    api.config['PVE_REMOTES'] = {}
    resp = client.get('/api/templates?remote_id=missing', headers=AUTH)
    assert resp.status_code == 400
    assert 'remote_id' in resp.get_json()['errors']


def test_list_templates_proxmox_down(client, api, monkeypatch):
    monkeypatch.setattr('app.catalog_api.get_proxmox_api', lambda: None)
    resp = client.get('/api/templates', headers=AUTH)
    assert resp.status_code == 502


def test_domain_profiles_never_include_credentials(client, api):
    resp = client.get('/api/domain_profiles', headers=AUTH)
    text = resp.get_data(as_text=True)
    assert 'Join-Pw-1!' not in text
    assert 'joiner' not in text
    prof = resp.get_json()['domain_profiles'][0]
    assert prof == {
        'name': 'lab',
        'domain_name': 'lab.test',
        'dns_servers': '10.0.0.10',
        'vlan': 20,
        'domain_ou': 'OU=Servers,DC=lab,DC=test',
        'has_join_credentials': True,
    }


def test_admin_secrets_lists_names_only(client, api):
    resp = client.get('/api/admin_secrets', headers=AUTH)
    assert resp.get_json() == {'admin_secrets': ['lab-default'], 'count': 1}
    assert 'Server-Held-Pw1!' not in resp.get_data(as_text=True)


# --- admin_secret on starts -----------------------------------------------------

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
        'hostname': 'AGENT01',
        'cores': 2,
        'ram': 4096,
        'network_mode': 'dhcp',
        'timezone': 'UTC',
        'join_domain': False,
    }
    body.update(extra)
    return body


def test_sysprep_admin_secret_resolved_server_side(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    resp = client.post('/start_sysprep_workflow', json=_win_body(admin_secret='lab-default'), headers=AUTH)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = captured[0]['data']
    # Password left the broker payload (stashed) and the name was consumed.
    assert 'administrator_password' not in data
    assert 'admin_secret' not in data
    from app.task_secrets import load_task_secrets
    restored = {}
    with api.app_context():
        load_task_secrets(captured[0]['task_id'], restored)
    assert restored['administrator_password'] == 'Server-Held-Pw1!'


def test_sysprep_unknown_admin_secret_rejected(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    resp = client.post('/start_sysprep_workflow', json=_win_body(admin_secret='nope'), headers=AUTH)
    assert resp.status_code == 400
    body = resp.get_json()
    assert 'administrator_password' in body['errors']
    assert 'lab-default' in body['error']
    assert 'Server-Held-Pw1!' not in resp.get_data(as_text=True)
    assert captured == []


def test_sysprep_without_any_admin_password_rejected(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    resp = client.post('/start_sysprep_workflow', json=_win_body(), headers=AUTH)
    assert resp.status_code == 400
    assert 'admin_secret' in resp.get_json()['error']
    assert captured == []


def test_sysprep_explicit_password_still_wins(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    resp = client.post(
        '/start_sysprep_workflow',
        json=_win_body(administrator_password='Typed-In-UI1!', admin_secret='lab-default'),
        headers=AUTH,
    )
    assert resp.status_code == 200
    from app.task_secrets import load_task_secrets
    restored = {}
    with api.app_context():
        load_task_secrets(captured[0]['task_id'], restored)
    assert restored['administrator_password'] == 'Typed-In-UI1!'


def test_spec_can_carry_admin_secret_name(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    created = client.post(
        '/api/specs',
        json={'name': 'agent-win11', 'payload': {
            'admin_secret': 'lab-default', 'cores': 2, 'ram': 4096,
            'network_mode': 'dhcp', 'timezone': 'UTC',
        }},
        headers=AUTH,
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    assert created.get_json()['payload']['admin_secret'] == 'lab-default'
    resp = client.post(
        '/start_sysprep_workflow',
        json={'template_vmid': 100, 'hostname': 'SPEC01', 'spec_name': 'agent-win11'},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert len(captured) == 1


def test_bulk_requires_admin_password_or_secret(client, api, monkeypatch):
    resp = client.post(
        '/start_sysprep_bulk_workflow',
        json={
            'shared': {'template_vmid': 100, 'cores': 2, 'ram': 4096, 'network_mode': 'dhcp'},
            'items': [{'hostname': 'BULK01'}],
        },
        headers=AUTH,
    )
    assert resp.status_code == 400
    assert 'administrator_password' in resp.get_json()['errors']


# --- request_id idempotency -------------------------------------------------------

def test_sysprep_request_id_replays(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    body = _win_body(admin_secret='lab-default', request_id='agent-req-1')
    first = client.post('/start_sysprep_workflow', json=body, headers=AUTH)
    second = client.post('/start_sysprep_workflow', json=body, headers=AUTH)
    assert first.status_code == 200 and second.status_code == 200
    one, two = first.get_json(), second.get_json()
    assert one['idempotent_replay'] is False
    assert one['request_id'] == 'agent-req-1'
    assert two['idempotent_replay'] is True
    assert two['task_id'] == one['task_id']
    assert len(captured) == 1
    assert 'request_id' not in captured[0]['data']
    task = client.get(f"/api/tasks/{one['task_id']}", headers=AUTH).get_json()
    assert task['request_id'] == 'agent-req-1'


def test_idempotency_key_header_wins(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    body = _win_body(admin_secret='lab-default', request_id='body-id')
    hdrs = dict(AUTH, **{'Idempotency-Key': 'header-id'})
    first = client.post('/start_sysprep_workflow', json=body, headers=hdrs)
    assert first.get_json()['request_id'] == 'header-id'
    again = client.post('/start_sysprep_workflow', json=_win_body(admin_secret='lab-default'), headers=hdrs)
    assert again.get_json()['idempotent_replay'] is True
    assert len(captured) == 1


def test_request_id_too_long(client, api, monkeypatch):
    _capture_sysprep(monkeypatch)
    resp = client.post(
        '/start_sysprep_workflow',
        json=_win_body(admin_secret='lab-default', request_id='x' * 65),
        headers=AUTH,
    )
    assert resp.status_code == 400
    assert 'request_id' in resp.get_json()['errors']


def test_request_id_without_key_starts_every_time(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    client.post('/start_sysprep_workflow', json=_win_body(admin_secret='lab-default'), headers=AUTH)
    client.post('/start_sysprep_workflow', json=_win_body(admin_secret='lab-default'), headers=AUTH)
    assert len(captured) == 2


def _patch_linux(monkeypatch):
    captured = []

    class _Task:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            captured.append(args[0])

    monkeypatch.setattr('app.routes.linux_cloudinit_workflow_task', _Task)
    monkeypatch.setattr('app.routes.require_linux_template', lambda vmid: 'l26')
    monkeypatch.setattr('app.routes.check_storage_for_template', lambda *a, **k: ('ok', {'level': 'ok'}))
    monkeypatch.setattr('app.routes.check_daily_quota', lambda **k: None)
    monkeypatch.setattr('app.routes.use_pve_override', contextlib.nullcontext)
    monkeypatch.setattr('app.remotes.attach_pve_override', lambda data: None)
    return captured


def _linux_body(**extra):
    body = {
        'template_vmid': 102, 'hostname': 'agent-linux', 'cores': 2, 'ram': 2048,
        'network_mode': 'dhcp', 'ciuser': 'ops', 'sshkeys': 'ssh-ed25519 AAAA test',
    }
    body.update(extra)
    return body


def test_linux_request_id_replays(client, api, monkeypatch):
    captured = _patch_linux(monkeypatch)
    body = _linux_body(request_id='linux-req-1')
    first = client.post('/start_linux_cloudinit_workflow', json=body, headers=AUTH)
    assert first.status_code == 200, first.get_data(as_text=True)
    second = client.post('/start_linux_cloudinit_workflow', json=body, headers=AUTH)
    assert second.get_json()['idempotent_replay'] is True
    assert second.get_json()['task_id'] == first.get_json()['task_id']
    assert len(captured) == 1


def test_request_id_reused_across_workflows_conflicts(client, api, monkeypatch):
    _capture_sysprep(monkeypatch)
    _patch_linux(monkeypatch)
    client.post(
        '/start_sysprep_workflow',
        json=_win_body(admin_secret='lab-default', request_id='shared-id'),
        headers=AUTH,
    )
    resp = client.post(
        '/start_linux_cloudinit_workflow', json=_linux_body(request_id='shared-id'), headers=AUTH,
    )
    assert resp.status_code == 409
