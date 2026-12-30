"""Optional Proxmox resource pool: the VM is cloned straight into it."""
from __future__ import annotations

import json
import uuid

import pytest
import requests

import app.proxmox as pm
from app import db
from app.models import BatchRequest, StartClaim, Task
from app.validators import ValidationError, validate_pool

pytestmark = pytest.mark.api

AUTH = {'Authorization': 'Bearer pool-token'}
WINDOWS = '/start_sysprep_workflow'
LINUX = '/start_linux_cloudinit_workflow'
APPLIANCE = '/start_appliance_workflow'
BULK = '/start_sysprep_bulk_workflow'
SINGLE = [WINDOWS, LINUX, APPLIANCE]
WIN_TPL, LINUX_TPL = 100, 137
NEW_VMID = 901
HOST = 'pve.internal.example'


class FakePVE:
    """Stands in for ``ProxmoxAPI``: two templates, visible pools, recorded clone calls."""

    def __init__(self):
        self.visible_pools = ['tests', 'prod', 'lab/tests']
        self.pool_error = None
        self.pool_reads = 0
        self.connections = []
        self.clones = []
        self.config_writes = []
        self.enqueued = []

    def __call__(self, host, user=None, **kwargs):
        self.connections.append(user)
        return self

    @property
    def cluster(self):
        fake = self

        class _Resources:
            @staticmethod
            def get(type=None):
                return [
                    {'vmid': WIN_TPL, 'name': 'win11-tpl', 'tags': 'windows11', 'template': 1, 'node': 'n1'},
                    {'vmid': LINUX_TPL, 'name': 'debian-tpl', 'template': 1, 'node': 'n1'},
                ]

        class _NextId:
            @staticmethod
            def get(reserve=None):
                return NEW_VMID

        return type('Cluster', (), {'resources': _Resources, 'nextid': _NextId, 'fake': fake})

    @property
    def pools(self):
        fake = self

        class _Pools:
            @staticmethod
            def get():
                fake.pool_reads += 1
                if fake.pool_error:
                    raise fake.pool_error
                return [{'poolid': name} for name in fake.visible_pools]

        return _Pools

    def nodes(self, node):
        return self

    def tasks(self, upid):
        class _Status:
            @staticmethod
            def get():
                return {'status': 'stopped', 'exitstatus': 'OK'}

        return type('PveTask', (), {'status': _Status})

    def qemu(self, vmid):
        fake = self

        class _Config:
            @staticmethod
            def get():
                return {'ostype': 'l26' if int(vmid) == LINUX_TPL else 'win11'}

            @staticmethod
            def set(**kwargs):
                fake.config_writes.append(kwargs)

            post = set

        class _Clone:
            @staticmethod
            def post(**params):
                fake.clones.append(params)
                return 'UPID:n1:0:0:0:qmclone:901:svc@pve:'

        return type('Qemu', (), {'config': _Config, 'clone': _Clone})


@pytest.fixture()
def pve(app, monkeypatch):
    for key, value in {
        'API_TOKENS': frozenset({'pool-token'}),
        'LOCAL_ADMIN_SECRETS': {'lab-default': 'Server-Held-Pw1!'},
        'PROXMOX_HOST': HOST, 'PROXMOX_USER': 'svc@pve', 'PROXMOX_PASSWORD': 'Pve-Secret-1',
        'PROXMOX_POOL': '',
        'PVE_REMOTES': {'lab': {'host': 'lab.example', 'user': 'tests@pve', 'password': 'x'}},
        'PROVISION_MAX_PER_DAY': 500,
        'BULK_MAX_CONCURRENT_GLOBAL': 500,
        'BULK_MAX_INFLIGHT_BATCHES': 100,
    }.items():
        monkeypatch.setitem(app.config, key, value)
    fake = FakePVE()
    monkeypatch.setattr(pm, 'ProxmoxAPI', fake)
    monkeypatch.setattr(pm.time, 'sleep', lambda *_a: None)
    monkeypatch.setattr('app.routes.check_storage_for_template', lambda *a, **k: ('ok', {'level': 'ok'}))
    monkeypatch.setattr('app.provision_limits.check_storage_for_template', lambda *a, **k: ('ok', {}))

    class _Queue:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            fake.enqueued.append(args[1])

    for name in ('sysprep_workflow_task', 'linux_cloudinit_workflow_task', 'appliance_workflow_task'):
        monkeypatch.setattr(f'app.routes.{name}', _Queue)
    return fake


def _body(path, **extra):
    body = {'cores': 2, 'ram': 4096, 'network_mode': 'dhcp', 'bridge': 'vmbr0'}
    if path == LINUX:
        body.update(template_vmid=LINUX_TPL, hostname='web-01', ciuser='ops', sshkeys='ssh-ed25519 AAAA test')
    elif path == APPLIANCE:
        body.update(template_vmid=LINUX_TPL, hostname='fw-01', nics=[
            {'role': 'wan', 'bridge': 'vmbr0', 'ip_address': '192.0.2.2', 'netmask': 24, 'gateway': '192.0.2.1'},
            {'role': 'lan', 'bridge': 'vmbr1', 'ip_address': '10.0.0.1', 'netmask': 24},
        ])
    else:
        body.update(template_vmid=WIN_TPL, timezone='UTC', join_domain=False, admin_secret='lab-default',
                    hostname='WEB01')
    body.update(extra)
    return body


def _post(client, path, dry_run=False, key=None, **extra):
    headers = dict(AUTH, **({'Idempotency-Key': key} if key else {}))
    return client.post(path + ('?dry_run=true' if dry_run else ''), json=_body(path, **extra), headers=headers)


def _bulk(client, items, dry_run=False, **shared):
    body = _body(WINDOWS, **shared)
    del body['hostname']
    return client.post(BULK + ('?dry_run=true' if dry_run else ''),
                       json={'shared': body, 'items': items}, headers=AUTH)


def _counts(app):
    with app.app_context():
        return tuple(db.session.query(m).count() for m in (Task, BatchRequest, StartClaim))


def _ok(resp):
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()


# --- the name --------------------------------------------------------------------

@pytest.mark.parametrize('name', ['tests', 'a', 'Prod_1.x-y', 'lab/tests', 'a/b/c', ' tests '])
def test_valid_pool_names(name):
    assert validate_pool(name) == name.strip()


@pytest.mark.parametrize('name', [None, '', '  '])
def test_blank_pool_is_none(name):
    assert validate_pool(name) is None


@pytest.mark.parametrize('name', [
    'a b', 'a/b/c/d', '/a', 'a/', 'a//b', 'pool;rm', 'pööl', 'a\nb', 'a,b', 7, True, False, ['tests'], {},
])
def test_invalid_pool_names(name):
    with pytest.raises(ValidationError, match='Invalid Proxmox pool name'):
        validate_pool(name)


# --- clone_vm --------------------------------------------------------------------

@pytest.mark.parametrize('os_family, template', [
    ('windows', WIN_TPL), ('linux', LINUX_TPL), ('appliance', LINUX_TPL),
])
def test_clone_puts_the_vm_in_the_pool(pve, os_family, template):
    pm.clone_vm(template, 'x', 2, 2048, 'vmbr0', None, os_family=os_family, pool='tests')
    assert pve.clones == [{'newid': NEW_VMID, 'name': 'x', 'full': 1, 'pool': 'tests'}]
    # Never as a later step: an account with rights only on the pool could not do it.
    assert all('pool' not in write for write in pve.config_writes)


@pytest.mark.parametrize('pool', [None, ''])
def test_clone_without_a_pool_is_unchanged(pve, pool):
    pm.clone_vm(WIN_TPL, 'x', 2, 2048, 'vmbr0', None, pool=pool)
    pm.clone_vm(WIN_TPL, 'x', 2, 2048, 'vmbr0', None)
    assert pve.clones == [{'newid': NEW_VMID, 'name': 'x', 'full': 1}] * 2
    assert pve.pool_reads == 0


# --- single starts ---------------------------------------------------------------

@pytest.mark.parametrize('path', SINGLE)
def test_start_passes_the_pool_on(client, app, pve, path):
    dry = _ok(_post(client, path, dry_run=True, pool='tests'))
    assert dry['would_start'] is True
    assert dry['options']['pool'] == 'tests'
    assert pve.enqueued == [] and _counts(app) == (0, 0, 0)

    task_id = _ok(_post(client, path, pool='tests'))['task_id']
    assert [data['pool'] for data in pve.enqueued] == ['tests']
    task = client.get(f'/api/tasks/{task_id}', headers=AUTH).get_json()
    assert task['options']['pool'] == 'tests'


@pytest.mark.parametrize('path', SINGLE)
def test_without_a_pool_nothing_changes(client, app, pve, path):
    assert 'pool' not in _ok(_post(client, path, dry_run=True))['options']
    task_id = _ok(_post(client, path))['task_id']
    assert 'pool' not in pve.enqueued[0]
    assert pve.pool_reads == 0
    with app.app_context():
        assert 'pool' not in json.loads(db.session.get(Task, task_id).options_json)


@pytest.mark.parametrize('path', SINGLE)
def test_default_pool(client, app, pve, monkeypatch, path):
    monkeypatch.setitem(app.config, 'PROXMOX_POOL', 'prod')
    for extra in ({}, {'pool': ''}, {'pool': None}, {'pool': 'tests'}):
        _ok(_post(client, path, **extra))
    assert [data['pool'] for data in pve.enqueued] == ['prod', 'prod', 'prod', 'tests']


@pytest.mark.parametrize('dry_run', [True, False], ids=['dry-run', 'start'])
@pytest.mark.parametrize('path', SINGLE)
@pytest.mark.parametrize('pool, message', [
    ('hidden', "Proxmox pool 'hidden' does not exist, or the GuestOS account cannot see it"),
    ('Tests', "Proxmox pool 'Tests' does not exist"),
    ('bad name', "Invalid Proxmox pool name 'bad name'"),
    (['tests'], 'Invalid Proxmox pool name'),
])
def test_unusable_pool_is_a_400(client, app, pve, path, pool, message, dry_run):
    resp = _post(client, path, dry_run=dry_run, pool=pool)
    assert resp.status_code == 400
    body = resp.get_json()
    assert message in body['error']
    assert body['errors'] == {'pool': body['error']}
    assert 'PROXMOX_POOL' not in body['error']
    assert pve.enqueued == [] and _counts(app) == (0, 0, 0)


@pytest.mark.parametrize('dry_run', [True, False], ids=['dry-run', 'start'])
@pytest.mark.parametrize('default', ['hidden', 'bad name'])
def test_unusable_default_pool_names_the_setting(client, app, pve, monkeypatch, default, dry_run):
    monkeypatch.setitem(app.config, 'PROXMOX_POOL', default)
    resp = _post(client, LINUX, dry_run=dry_run)
    assert resp.status_code == 400
    assert 'server default from PROXMOX_POOL' in resp.get_json()['errors']['pool']
    assert pve.enqueued == []


@pytest.mark.parametrize('dry_run', [True, False], ids=['dry-run', 'start'])
@pytest.mark.parametrize('path', SINGLE + [BULK])
def test_unreadable_pool_list_is_503(client, app, pve, path, dry_run):
    pve.pool_error = requests.exceptions.ConnectionError(f'{HOST} refused')
    if path == BULK:
        resp = _bulk(client, [{'hostname': 'VDI-001'}], dry_run=dry_run, pool='tests')
    else:
        resp = _post(client, path, dry_run=dry_run, key='k-503', pool='tests')
    assert resp.status_code == 503
    body = resp.get_json()
    assert body['code'] == 'proxmox_unavailable'
    assert body['error'].startswith('Could not read the resource pool from Proxmox (ConnectionError)')
    assert HOST not in body['error']
    assert pve.enqueued == [] and _counts(app) == (0, 0, 0)


def test_pool_check_uses_the_remote_account(client, pve):
    _ok(_post(client, LINUX, remote_id='lab', pool='tests'))
    assert set(pve.connections) == {'tests@pve'}


# --- idempotency -----------------------------------------------------------------

@pytest.mark.parametrize('path', [WINDOWS, LINUX])
def test_replay_does_not_look_at_the_pool_again(client, app, pve, path):
    first = _ok(_post(client, path, key='k-1', pool='tests'))
    assert first['idempotent_replay'] is False
    # Pool deleted, another pool, no pool: the key still returns the first job.
    pve.visible_pools = []
    for extra in ({'pool': 'tests'}, {'pool': 'prod'}, {}):
        again = _ok(_post(client, path, key='k-1', **extra))
        assert again['idempotent_replay'] is True
        assert again['task_id'] == first['task_id']
    assert len(pve.enqueued) == 1


def test_a_refused_pool_gives_the_key_back(client, app, pve):
    assert _post(client, LINUX, key='k-2', pool='hidden').status_code == 400
    assert _counts(app) == (0, 0, 0)
    assert _ok(_post(client, LINUX, key='k-2', pool='tests'))['idempotent_replay'] is False


# --- batches ---------------------------------------------------------------------

def test_batch_uses_the_shared_pool_unless_an_item_has_its_own(client, pve):
    items = [{'hostname': 'VDI-001'}, {'hostname': 'VDI-002', 'pool': 'prod'}, {'hostname': 'VDI-003', 'pool': ' '}]
    dry = _ok(_bulk(client, items, dry_run=True, pool='tests'))
    assert [row['options']['pool'] for row in dry['items']] == ['tests', 'prod', 'tests']
    _ok(_bulk(client, items, pool='tests'))
    assert [data['pool'] for data in pve.enqueued] == ['tests', 'prod', 'tests']


def test_batch_uses_the_default_pool(client, app, pve, monkeypatch):
    monkeypatch.setitem(app.config, 'PROXMOX_POOL', 'prod')
    _ok(_bulk(client, [{'hostname': 'VDI-001'}, {'hostname': 'VDI-002', 'pool': 'tests'}]))
    assert [data['pool'] for data in pve.enqueued] == ['prod', 'tests']


def test_batch_without_a_pool_is_unchanged(client, pve):
    _ok(_bulk(client, [{'hostname': 'VDI-001'}]))
    assert 'pool' not in pve.enqueued[0]
    assert pve.pool_reads == 0


@pytest.mark.parametrize('dry_run', [True, False], ids=['dry-run', 'start'])
def test_batch_with_an_unusable_shared_pool_is_refused(client, app, pve, dry_run):
    resp = _bulk(client, [{'hostname': 'VDI-001'}, {'hostname': 'VDI-002', 'pool': 'prod'}],
                 dry_run=dry_run, pool='hidden')
    assert resp.status_code == 400
    assert "Proxmox pool 'hidden'" in resp.get_json()['errors']['pool']
    assert pve.enqueued == [] and _counts(app) == (0, 0, 0)


def test_batch_rejects_only_the_item_with_an_unusable_pool(client, pve):
    items = [{'hostname': 'VDI-001'}, {'hostname': 'VDI-002', 'pool': 'hidden'}]
    dry = _ok(_bulk(client, items, dry_run=True, pool='tests'))
    assert [row['would_start'] for row in dry['items']] == [True, False]
    assert "Proxmox pool 'hidden'" in dry['items'][1]['error']
    real = _ok(_bulk(client, items, pool='tests'))
    assert (real['accepted_count'], real['rejected_count']) == (1, 1)
    assert [data['hostname'] for data in pve.enqueued] == ['VDI-001']


# --- workers ---------------------------------------------------------------------

@pytest.mark.parametrize('pool', ['tests', None])
@pytest.mark.parametrize('path, task_name', [
    (WINDOWS, 'sysprep_workflow_task'),
    (LINUX, 'linux_cloudinit_workflow_task'),
    (APPLIANCE, 'appliance_workflow_task'),
])
def test_worker_clones_into_the_pool(app, pve, monkeypatch, path, task_name, pool):
    import app.celery_app as ca

    class _Cloned(Exception):
        pass

    seen = {}

    def _clone(*args, **kwargs):
        seen.update(kwargs)
        raise _Cloned('stop after the clone call')

    monkeypatch.setattr(ca, 'load_task_secrets', lambda *a, **k: None)
    monkeypatch.setattr(ca, 'clone_vm', _clone)
    task_id = str(uuid.uuid4())
    with app.app_context():
        db.session.add(Task(id=task_id, name='job', description='test'))
        db.session.commit()
    data = _body(path, administrator_password='Test-Pw-123!')
    if pool:
        data['pool'] = pool
    getattr(ca, task_name).run(task_id, data)
    assert seen['pool'] == pool


@pytest.mark.parametrize('same', [True, False])
@pytest.mark.parametrize('path, task_name', [
    (WINDOWS, 'sysprep_workflow_task'),
    (LINUX, 'linux_cloudinit_workflow_task'),
    (APPLIANCE, 'appliance_workflow_task'),
])
@pytest.mark.parametrize('cancelled', [True, False])
def test_worker_only_touches_the_vm_it_cloned(app, pve, monkeypatch, path, task_name, same, cancelled):
    """The number of a deleted clone may belong to another VM when the job ends."""
    import app.celery_app as ca

    task_id = str(uuid.uuid4())
    touched, checked = [], []

    def _next_step(*_args, **_kwargs):
        if cancelled:
            db.session.get(Task, task_id).status = 'CANCELLED'
            db.session.commit()
        raise RuntimeError('the clone is gone')

    monkeypatch.setattr(ca, 'load_task_secrets', lambda *a, **k: None)
    monkeypatch.setattr(ca, 'clone_vm', lambda *a, **k: {'vmid': NEW_VMID, 'uuid': 'aaaa-1'})
    monkeypatch.setattr(ca, 'set_lifecycle_tag', _next_step)
    monkeypatch.setattr(ca, 'is_same_vm', lambda *a: checked.append(a) or same)
    monkeypatch.setattr(ca, 'mark_vm_customization_failed',
                        lambda vmid, hostname=None: touched.append('mark') or (True, ''))
    monkeypatch.setattr(ca, 'power_off_vm', lambda vmid: touched.append('stop'))
    with app.app_context():
        db.session.add(Task(id=task_id, name='job', description='test', vm_uuid='from the request'))
        db.session.commit()
    getattr(ca, task_name).run(task_id, _body(path, administrator_password='Test-Pw-123!'))

    assert set(checked) == {(NEW_VMID, 'aaaa-1')}
    assert touched == ((['mark', 'stop'] if cancelled else ['mark']) if same else [])
    with app.app_context():
        task = db.session.get(Task, task_id)
        assert task.status == ('CANCELLED' if cancelled else 'FAILURE')
        assert ('was not renamed' in task.event_log) is not same


def test_version_advertises_pool(client, app):
    assert 'pool' in client.get('/api/version').get_json()['change_contract']['features']
