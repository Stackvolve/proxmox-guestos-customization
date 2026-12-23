"""A failed Proxmox read is a 503 to retry, never a refusal of the template."""
from __future__ import annotations

import logging
import uuid

import pytest
import requests
from proxmoxer import ResourceException

import app.proxmox as pm
from app import db
from app.models import BatchRequest, StartClaim, Task

pytestmark = pytest.mark.api

AUTH = {'Authorization': 'Bearer pve-token'}
WINDOWS = '/start_sysprep_workflow'
LINUX = '/start_linux_cloudinit_workflow'
APPLIANCE = '/start_appliance_workflow'
BULK = '/start_sysprep_bulk_workflow'
WIN_TPL, LINUX_TPL, SERVER_TPL, PLAIN_VM, NO_OSTYPE, OFFLINE, MISSING = 100, 137, 120, 50, 60, 70, 999
HOST = 'pve.internal.example'
USER = 'svc-guestos@pve'

NET_ERROR = requests.exceptions.ConnectionError(f"HTTPSConnectionPool(host='{HOST}', port=8006): refused")
FAILURES = {
    'connect-refused': ('connect', NET_ERROR),
    'connect-timeout': ('connect', requests.exceptions.ConnectTimeout(f'{HOST} timed out')),
    'list-refused': ('list', NET_ERROR),
    'list-500': ('list', ResourceException(500, 'Internal Server Error', f'{HOST} got no reply')),
    'config-refused': ('config', NET_ERROR),
    'config-timeout': ('config', requests.exceptions.ReadTimeout(f'{HOST} timed out')),
    'config-595': ('config', ResourceException(595, 'proxy handshake', f'no route to {HOST}')),
}


class FakePVE:
    """Stands in for ``ProxmoxAPI``; ``fail(step, exc, nth)`` breaks calls of one step."""

    def __init__(self):
        self.vms = [
            {'vmid': WIN_TPL, 'name': 'win11-tpl', 'tags': 'windows11', 'template': 1, 'node': 'n1'},
            {'vmid': LINUX_TPL, 'name': 'debian-tpl', 'template': 1, 'node': 'n1'},
            {'vmid': SERVER_TPL, 'name': 'golden', 'template': 1, 'node': 'n1'},
            {'vmid': PLAIN_VM, 'name': 'prod', 'template': 0, 'node': 'n1'},
            {'vmid': NO_OSTYPE, 'name': 'odd-tpl', 'template': 1, 'node': 'n1'},
            {'vmid': OFFLINE, 'status': 'unknown', 'node': 'n2'},
        ]
        self.configs = {
            WIN_TPL: {'ostype': 'win11'}, LINUX_TPL: {'ostype': 'l26'}, PLAIN_VM: {'ostype': 'win11'},
            # Older Proxmox versions list no tags, so they come from the config.
            SERVER_TPL: {'ostype': 'win11', 'tags': 'windowsserver2022'},
            NO_OSTYPE: {},
        }
        self.failures = {}
        self.calls = {}

    def fail(self, step, exc, nth=None):
        self.failures[step] = (exc, nth)

    def _step(self, step):
        self.calls[step] = self.calls.get(step, 0) + 1
        exc, nth = self.failures.get(step, (None, None))
        if exc is not None and nth in (None, self.calls[step]):
            raise exc

    def __call__(self, *args, **kwargs):
        self._step('connect')
        return self

    @property
    def cluster(self):
        return self

    @property
    def resources(self):
        return self

    def get(self, type=None):
        self._step('list')
        return [dict(vm) for vm in self.vms]

    def nodes(self, node):
        return self

    def qemu(self, vmid):
        fake = self

        class _Config:
            @staticmethod
            def get():
                fake._step('config')
                return dict(fake.configs[int(vmid)])

        return type('Qemu', (), {'config': _Config})


@pytest.fixture()
def pve(app, monkeypatch):
    for key, value in {
        'API_TOKENS': frozenset({'pve-token'}),
        'LOCAL_ADMIN_SECRETS': {'lab-default': 'Server-Held-Pw1!'},
        'PROXMOX_HOST': HOST, 'PROXMOX_USER': USER, 'PROXMOX_PASSWORD': 'Pve-Secret-1',
        'PROVISION_MAX_PER_DAY': 500,
        'BULK_MAX_CONCURRENT_GLOBAL': 500,
        'BULK_MAX_INFLIGHT_BATCHES': 100,
    }.items():
        monkeypatch.setitem(app.config, key, value)
    fake = FakePVE()
    monkeypatch.setattr(pm, 'ProxmoxAPI', fake)
    monkeypatch.setattr('app.routes.check_storage_for_template', lambda *a, **k: ('ok', {'level': 'ok'}))
    monkeypatch.setattr('app.provision_limits.check_storage_for_template', lambda *a, **k: ('ok', {}))
    fake.enqueued = []

    class _Queue:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            fake.enqueued.append(args[0])

    for name in ('sysprep_workflow_task', 'linux_cloudinit_workflow_task', 'appliance_workflow_task'):
        monkeypatch.setattr(f'app.routes.{name}', _Queue)
    return fake


def _body(path, template=None, **extra):
    body = {'cores': 2, 'ram': 4096, 'network_mode': 'dhcp'}
    if path == LINUX:
        body.update(template_vmid=LINUX_TPL, hostname='web-01', ciuser='ops', sshkeys='ssh-ed25519 AAAA test')
    else:
        body.update(template_vmid=WIN_TPL, timezone='UTC', join_domain=False, admin_secret='lab-default')
        if path != BULK:
            body['hostname'] = 'WEB01'
    if template:
        body['template_vmid'] = template
    body.update(extra)
    if path == BULK:
        body = {'shared': body, 'items': [{'hostname': 'VDI-001'}, {'hostname': 'VDI-002'}]}
    return body


def _post(client, path, template=None, dry_run=False, key='key-1', **extra):
    return client.post(path + ('?dry_run=true' if dry_run else ''), json=_body(path, template, **extra),
                       headers=dict(AUTH, **{'Idempotency-Key': key}))


def _counts(app):
    with app.app_context():
        return tuple(db.session.query(m).count() for m in (Task, BatchRequest, StartClaim))


def _assert_unavailable(resp, vmid):
    assert resp.status_code == 503, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body['code'] == 'proxmox_unavailable'
    assert f'Could not read VM {vmid} from Proxmox' in body['error']
    assert 'Try again' in body['error']
    assert 'ostype' not in body['error']
    assert int(resp.headers['Retry-After']) > 0


@pytest.mark.parametrize('dry_run', [True, False], ids=['dry-run', 'start'])
@pytest.mark.parametrize('failure', FAILURES)
@pytest.mark.parametrize('path, vmid', [(WINDOWS, WIN_TPL), (LINUX, LINUX_TPL), (BULK, WIN_TPL)])
def test_failed_read_is_503_and_the_same_key_can_start(client, app, pve, caplog, path, vmid, failure, dry_run):
    step, exc = FAILURES[failure]
    pve.fail(step, exc)
    with caplog.at_level(logging.DEBUG):
        resp = _post(client, path, dry_run=dry_run)
    _assert_unavailable(resp, vmid)
    assert _counts(app) == (0, 0, 0)
    assert pve.enqueued == []
    for text in (resp.get_data(as_text=True), caplog.text):
        assert HOST not in text and USER not in text and 'Pve-Secret-1' not in text

    pve.failures.clear()
    retry = _post(client, path)
    assert retry.status_code == 200, retry.get_data(as_text=True)
    assert retry.get_json()['idempotent_replay'] is False
    assert len(pve.enqueued) == (2 if path == BULK else 1)


@pytest.mark.parametrize('dry_run', [True, False], ids=['dry-run', 'start'])
@pytest.mark.parametrize('path, template, message', [
    (LINUX, WIN_TPL, "VM 100 is not a Linux guest (ostype='win11')"),
    (LINUX, NO_OSTYPE, 'VM 60 is not a Linux guest (ostype=None)'),
    (LINUX, PLAIN_VM, 'VMID 50 is not a Proxmox template'),
    (LINUX, MISSING, 'VMID 999 is not a Proxmox template'),
    (WINDOWS, LINUX_TPL, "VM 137 is not a Windows guest (ostype='l26')"),
    (WINDOWS, NO_OSTYPE, 'VM 60 is not a Windows guest (ostype=None)'),
    (WINDOWS, PLAIN_VM, 'VMID 50 is not a Proxmox template'),
    (WINDOWS, MISSING, 'VMID 999 is not a Proxmox template'),
])
def test_wrong_template_stays_a_400(client, app, pve, path, template, message, dry_run):
    resp = _post(client, path, template, dry_run)
    assert resp.status_code == 400
    assert message in resp.get_json()['error']
    assert _counts(app) == (0, 0, 0)


@pytest.mark.parametrize('path', [WINDOWS, LINUX])
def test_template_on_an_offline_node_is_503(client, pve, path):
    # Proxmox then lists the VM without its template flag.
    _assert_unavailable(_post(client, path, OFFLINE), OFFLINE)


@pytest.mark.parametrize('nth', [2, 3])
def test_server_template_is_not_taken_for_windows_11_when_a_later_read_fails(client, app, pve, nth):
    # 12 cores are fine for a Server template and over the Windows 11 limit.
    pve.fail('config', NET_ERROR, nth)
    _assert_unavailable(_post(client, WINDOWS, SERVER_TPL, cores=12), SERVER_TPL)
    assert _counts(app) == (0, 0, 0)
    assert _post(client, WINDOWS, SERVER_TPL, cores=12).status_code == 200


def test_family_needs_no_config_when_the_cluster_lists_name_and_tags(pve):
    pve.fail('config', NET_ERROR)
    assert pm.classify_windows_guest_family(WIN_TPL) == 'win11'
    assert pm.is_windows_server_template(WIN_TPL) is False
    with pytest.raises(pm.ProxmoxUnavailableError):
        pm.is_windows_server_template(SERVER_TPL)


@pytest.mark.parametrize('dry_run', [True, False], ids=['dry-run', 'start'])
def test_batch_is_not_started_in_part_when_an_item_cannot_be_checked(client, app, pve, dry_run):
    # Reads 1-3 check the shared template, 4 and 5 the two items.
    pve.fail('config', NET_ERROR, 5)
    _assert_unavailable(_post(client, BULK, dry_run=dry_run), WIN_TPL)
    assert _counts(app) == (0, 0, 0)
    assert pve.enqueued == []


def test_appliance_start_is_503(client, app, pve):
    pve.fail('list', NET_ERROR)
    _assert_unavailable(_post(client, APPLIANCE), WIN_TPL)
    assert _counts(app) == (0, 0, 0)


def test_template_disks_is_503(client, pve):
    pve.fail('connect', NET_ERROR)
    _assert_unavailable(client.get(f'/api/templates/{WIN_TPL}/disks', headers=AUTH), WIN_TPL)


def test_vmid_cannot_split_the_log_or_the_message(pve, caplog):
    pve.fail('list', NET_ERROR)
    with pytest.raises(pm.ProxmoxUnavailableError) as err:
        pm.is_proxmox_template('100\r\nforged line')
    assert '\n' not in str(err.value)
    assert all('\n' not in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize('url', ['/sysprep_form?template_vmid=100', '/linux_form?template_vmid=137',
                                 '/sysprep_existing_vm_form/100'])
def test_browser_pages_show_the_message(client, app, pve, url):
    with client.session_transaction() as session:
        session['_user_id'] = '1'
        session['_fresh'] = True
    pve.fail('connect', NET_ERROR)
    resp = client.get(url, follow_redirects=True)
    assert resp.status_code == 200
    assert b'from Proxmox (no connection)' in resp.data


@pytest.mark.parametrize('failure', ['connect-refused', 'list-500', 'config-refused'])
@pytest.mark.parametrize('task_name, vmid', [
    ('sysprep_workflow_task', WIN_TPL), ('linux_cloudinit_workflow_task', LINUX_TPL),
])
def test_worker_fails_with_the_new_message(app, pve, monkeypatch, caplog, task_name, vmid, failure):
    import app.celery_app as ca

    monkeypatch.setattr(ca, 'load_task_secrets', lambda *a, **k: None)
    pve.fail(*FAILURES[failure])
    task_id = str(uuid.uuid4())
    path = LINUX if vmid == LINUX_TPL else WINDOWS
    with app.app_context():
        db.session.add(Task(id=task_id, name='job', description='test', template_vmid=vmid))
        db.session.commit()
    getattr(ca, task_name).run(task_id, _body(path))
    with app.app_context():
        task = db.session.get(Task, task_id)
        assert task.status == 'FAILURE'
        assert task.error_code == 'proxmox_unavailable'
        assert task.message.startswith(f'Could not read VM {vmid} from Proxmox')
        assert HOST not in (task.error_details or '')
    assert HOST not in caplog.text


@pytest.mark.parametrize('os_family', ['windows', 'linux', 'appliance'])
def test_clone_reports_a_failed_read(pve, os_family):
    vmid = LINUX_TPL if os_family == 'linux' else WIN_TPL
    pve.fail('list', NET_ERROR)
    with pytest.raises(pm.ProxmoxUnavailableError, match=f'Could not read VM {vmid}'):
        pm.clone_vm(vmid, 'x', 2, 2048, 'vmbr0', None, os_family=os_family)
