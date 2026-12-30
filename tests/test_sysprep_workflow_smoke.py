"""Mocked end-to-end smoke for sysprep_workflow_task (CI-safe).

Walks the full Celery task with Proxmox/guest-agent side effects stubbed out.
No live PVE or Windows guests required.
"""
from __future__ import annotations

import uuid

import pytest

from app import db
from app.celery_app import sysprep_workflow_task
from app.models import Task

pytestmark = pytest.mark.api


def _workflow_data(**overrides):
    data = {
        'template_vmid': 120,
        'hostname': 'SMOKE01',
        'cores': 2,
        'ram': 4096,
        'bridge': 'vmbr0',
        'network_mode': 'dhcp',
        'administrator_password': 'ChangeMe123!',
        'timezone': 'UTC',
        'join_domain': False,
        'manage_disks': False,
    }
    data.update(overrides)
    return data


def _patch_workflow_side_effects(monkeypatch, *, clone_vmid=9055, fail_clone=False):
    """Stub every external dependency used by sysprep_workflow_task."""
    import app.celery_app as ca

    calls = {
        'clone': 0,
        'power_on': [],
        'write_files': 0,
        'sysprep_cmd': 0,
        'sleeps': 0,
        'ready': [],
        'ready_pending': False,
        'restarts': [],
        'post_stable': [],
        'appx': [],
        'order': [],
        'remediate': [],
        'remediate_result': ([], [], []),
        'power_cycle_failures': [],
    }

    def _require_windows(vmid, **kwargs):
        return 'win11'

    def _clone(*args, **kwargs):
        calls['clone'] += 1
        if fail_clone:
            raise Exception('clone failed (simulated)')
        return {'vmid': clone_vmid, 'uuid': str(uuid.uuid4())}

    def _mac(vmid):
        return 'BC:24:11:00:11:22'

    def _power_on(vmid):
        calls['power_on'].append(vmid)

    def _sleep(_seconds):
        calls['sleeps'] += 1

    def _wait_agent(vmid, timeout=1200, stable_for=60, on_progress=None, **kwargs):
        if on_progress:
            on_progress('guest agent mock ok')
        return True

    def _ready(vmid, **kwargs):
        calls['ready'].append(kwargs)
        if kwargs.get('on_progress'):
            kwargs['on_progress']('Windows ready (mock).')
        return {'uptime': 200, 'guest_uptime': 200,
                'pending': calls['ready_pending'], 'tiworker': False}

    def _write_files(vmid, unattended_xml, setup_ps1, setup_complete, **kwargs):
        calls['write_files'] += 1
        calls['order'].append('write_files')
        assert unattended_xml
        assert setup_ps1
        assert setup_complete

    def _run_shutdown(vmid, command):
        calls['sysprep_cmd'] += 1
        assert 'sysprep.exe' in command.lower()

    def _power_cycle(task_id, vmid, progress_base=92, agent_stable_for=60, before_power_on=None):
        before_power_on()
        calls['post_stable'].append(agent_stable_for)
        if calls['power_cycle_failures']:
            from app.sysprep_power import SysprepGuestFailed
            raise SysprepGuestFailed(calls['power_cycle_failures'].pop(0))
        return True

    def _verify(
        vmid,
        expected_hostname,
        expected_ip=None,
        expected_domain=None,
        expected_ipv6=None,
        on_progress=None,
        **kwargs,
    ):
        calls['expect_setup_reboot'] = kwargs.get('expect_setup_reboot')
        if on_progress:
            on_progress('verify mock ok')
        observed = kwargs.get('observed')
        if observed is not None:
            observed['ip'] = '192.0.2.55'
        return ('hostname=SMOKE01 ip=dhcp domain=-', True)

    def _noop_tag(*args, **kwargs):
        return True, 'ok'

    def _macs(vmid):
        return ['BC:24:11:00:11:22']

    monkeypatch.setattr(ca, 'require_windows_guest', _require_windows)
    monkeypatch.setattr('app.proxmox.classify_windows_guest_family', lambda vmid: 'server')
    monkeypatch.setattr(ca, 'is_windows_server_template', lambda vmid: True)
    monkeypatch.setattr(ca, 'clone_vm', _clone)
    monkeypatch.setattr(ca, 'get_primary_mac_address', _mac)
    monkeypatch.setattr(ca, 'get_vm_nic_macs', _macs)
    monkeypatch.setattr(ca, 'set_lifecycle_tag', _noop_tag)
    monkeypatch.setattr(ca, 'mark_vm_customization_failed', _noop_tag)
    monkeypatch.setattr(ca, 'power_off_vm', lambda *a, **k: None)
    monkeypatch.setattr(ca, 'power_on_vm', _power_on)
    monkeypatch.setattr(ca.time, 'sleep', _sleep)
    monkeypatch.setattr(ca, 'wait_for_guest_agent', _wait_agent)
    monkeypatch.setattr(ca, 'wait_for_windows_ready', _ready)

    def _restart(vmid, state, on_progress=None, **kwargs):
        calls['restarts'].append((vmid, state, kwargs))
        return {'uptime': 80, 'guest_uptime': 80, 'pending': False, 'tiworker': False}

    monkeypatch.setattr(ca, 'restart_windows_for_pending_reboot', _restart)

    def _block(vmid, on_progress=None):
        calls['appx'].append(vmid)
        calls['order'].append('appx')
        if on_progress:
            on_progress('Blocking Store app updates before Sysprep...')
        return {'ran': True, 'skipped': None, 'policy': 'set', 'prev': 'absent', 'error': None}

    def _remediate(vmid, failure_text='', on_progress=None):
        calls['remediate'].append(failure_text)
        return calls['remediate_result']

    monkeypatch.setattr(ca, 'block_store_updates', _block)
    monkeypatch.setattr(ca, 'remediate_unprovisioned_apps', _remediate)
    monkeypatch.setattr(ca, '_ensure_server_product_key', lambda data, vmid: None)
    monkeypatch.setattr(ca, '_write_sysprep_files', _write_files)
    monkeypatch.setattr(ca, '_delete_old_markers', lambda vmid: calls['order'].append('old_markers'))
    monkeypatch.setattr(ca, 'run_shutdown_command_in_guest', _run_shutdown)
    monkeypatch.setattr(ca, '_complete_sysprep_power_cycle', _power_cycle)
    monkeypatch.setattr(ca, '_verify_sysprep_result', _verify)
    monkeypatch.setattr(
        ca.sysprep_verify_task,
        'apply_async',
        lambda args=None, queue=None, **kwargs: ca.sysprep_verify_task.run(*args),
    )
    monkeypatch.setattr(
        ca,
        'reconcile_vm_disks',
        lambda vmid, plan: (_ for _ in ()).throw(AssertionError('reconcile should not run')),
    )
    return calls


def test_sysprep_workflow_manage_disks_reconciles(app, monkeypatch):
    calls = _patch_workflow_side_effects(monkeypatch, clone_vmid=9060)
    import app.celery_app as ca

    reconciled = {}

    def _reconcile(vmid, plan):
        reconciled['vmid'] = vmid
        reconciled['plan'] = plan
        return [
            {
                'role': 'os',
                'serial': 'guestos-os',
                'drive_letter': 'C',
                'min_size_gb': 40,
                'ensure_pagefile': False,
                'reformat': False,
                'extend': False,
                'pve_key': 'scsi0',
            },
            {
                'role': 'pagefile',
                'serial': 'guestos-pagefile',
                'drive_letter': 'P',
                'min_size_gb': 16,
                'ensure_pagefile': True,
                'reformat': False,
                'extend': True,
                'pve_key': 'scsi1',
            },
        ]

    monkeypatch.setattr(ca, 'reconcile_vm_disks', _reconcile)
    monkeypatch.setattr(ca, '_verify_disks', lambda *a, **k: ('disks: pagefile=P: 16G in use', True))

    task_id = str(uuid.uuid4())
    with app.app_context():
        db.session.add(Task(id=task_id, name='Sysprep Workflow', description='disks'))
        db.session.commit()
        sysprep_workflow_task.run(
            task_id,
            _workflow_data(
                manage_disks=True,
                disks=[
                    {'role': 'os'},
                    {'role': 'pagefile', 'size_gb': 16, 'drive_letter': 'P', 'ensure_pagefile': True},
                ],
            ),
        )
        task = db.session.get(Task, task_id)
        assert task.status == 'SUCCESS'
        assert reconciled.get('vmid') == 9060
        assert any(d['role'] == 'pagefile' for d in reconciled.get('plan') or [])
        assert 'disks:' in (task.message or '')


def test_sysprep_workflow_mocked_success(app, monkeypatch):
    calls = _patch_workflow_side_effects(monkeypatch, clone_vmid=9055)
    task_id = str(uuid.uuid4())
    with app.app_context():
        db.session.add(Task(id=task_id, name='Sysprep Workflow', description='smoke'))
        db.session.commit()

        sysprep_workflow_task.run(task_id, _workflow_data())

        task = db.session.get(Task, task_id)
        assert task is not None
        assert task.status == 'SUCCESS'
        assert task.progress == 100
        assert task.result_vmid == 9055
        assert task.result_ip_address == '192.0.2.55'
        assert task.to_dict()['result_ip_address'] == '192.0.2.55'
        assert 'SMOKE01' in (task.message or '')
        assert calls['clone'] == 1
        assert calls['write_files'] == 1
        assert calls['sysprep_cmd'] == 1
        assert 9055 in calls['power_on']
        # Default probe mode: readiness check instead of the fixed boot-settle sleep.
        assert len(calls['ready']) == 1
        assert calls['sleeps'] == 0


@pytest.mark.parametrize('pin', [True, False])
def test_sysprep_workflow_waits_for_the_agent_pin_restart(app, monkeypatch, pin):
    monkeypatch.setitem(app.config, 'WINDOWS_AGENT_PIN', pin)
    calls = _patch_workflow_side_effects(monkeypatch)
    task_id = str(uuid.uuid4())
    with app.app_context():
        db.session.add(Task(id=task_id, name='Sysprep Workflow', description='smoke'))
        db.session.commit()
        sysprep_workflow_task.run(task_id, _workflow_data())
    assert calls['expect_setup_reboot'] is pin


@pytest.mark.parametrize('setting', [True, False])
def test_sysprep_workflow_skips_the_windows_first_start(app, monkeypatch, setting):
    import app.celery_app as ca

    monkeypatch.setitem(app.config, 'WINDOWS_SKIP_OOBE', setting)
    monkeypatch.setattr('app.sysprep_render._read_guest_windows_edition',
                        lambda _vmid: ('Enterprise', 'Microsoft Windows 11 Enterprise', 26200))
    _patch_workflow_side_effects(monkeypatch)
    answer_files = []
    monkeypatch.setattr(ca, '_write_sysprep_files', lambda _vmid, xml, *_a, **_k: answer_files.append(xml))
    task_id = str(uuid.uuid4())
    with app.app_context():
        db.session.add(Task(id=task_id, name='Sysprep Workflow', description='smoke'))
        db.session.commit()
        sysprep_workflow_task.run(task_id, _workflow_data())
        log = db.session.get(Task, task_id).event_log or ''
    assert [b'<SkipMachineOOBE>true' in xml for xml in answer_files] == [setting]
    assert ('first start (OOBE) will be skipped' in log) is setting


def test_sysprep_workflow_rejects_manage_disks_on_non_server(app, monkeypatch):
    _patch_workflow_side_effects(monkeypatch, clone_vmid=9057)
    import app.celery_app as ca

    monkeypatch.setattr(ca, 'is_windows_server_template', lambda vmid: False)

    task_id = str(uuid.uuid4())
    with app.app_context():
        db.session.add(Task(id=task_id, name='Sysprep Workflow', description='non-server'))
        db.session.commit()
        sysprep_workflow_task.run(
            task_id,
            _workflow_data(
                manage_disks=True,
                disks=[
                    {'role': 'os'},
                    {'role': 'pagefile', 'size_gb': 16, 'drive_letter': 'P', 'ensure_pagefile': True},
                ],
            ),
        )
        task = db.session.get(Task, task_id)
        assert task.status == 'FAILURE'
        assert 'manage_disks requires a Windows Server' in (task.message or '')


def test_sysprep_workflow_mocked_clone_failure(app, monkeypatch):
    _patch_workflow_side_effects(monkeypatch, fail_clone=True)
    task_id = str(uuid.uuid4())
    with app.app_context():
        db.session.add(Task(id=task_id, name='Sysprep Workflow', description='smoke-fail'))
        db.session.commit()

        sysprep_workflow_task.run(task_id, _workflow_data())

        task = db.session.get(Task, task_id)
        assert task.status == 'FAILURE'
        assert 'clone failed' in (task.message or '').lower()


def test_sysprep_workflow_api_enqueues_then_mocked_task_succeeds(client, app, monkeypatch):
    """HTTP start + run the real task body with mocks (closest to PDM machine API)."""
    app.config['API_TOKENS'] = frozenset({'smoke-token'})
    monkeypatch.setattr('app.routes.require_sysprep_template', lambda vmid, **kw: 'win11')
    monkeypatch.setattr('app.routes.classify_windows_guest_family', lambda vmid: 'win11')
    monkeypatch.setattr('app.routes.require_windows_guest', lambda vmid, **kw: 'win11')

    captured = {}

    class _Task:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            task_id, data = args
            captured['task_id'] = task_id
            captured['data'] = data

    monkeypatch.setattr('app.routes.sysprep_workflow_task', _Task)

    resp = client.post(
        '/start_sysprep_workflow',
        json=_workflow_data(template_vmid=120),
        headers={'Authorization': 'Bearer smoke-token'},
    )
    assert resp.status_code == 200
    task_id = resp.get_json()['task_id']
    assert captured['task_id'] == task_id

    # Now execute the real Celery task against the same Task row.
    _patch_workflow_side_effects(monkeypatch, clone_vmid=9060)
    with app.app_context():
        sysprep_workflow_task.run(task_id, captured['data'])
        task = db.session.get(Task, task_id)
        assert task.status == 'SUCCESS'
        assert task.result_vmid == 9060


def test_sysprep_workflow_probe_mode_skips_fixed_sleep(app, monkeypatch):
    calls = _patch_workflow_side_effects(monkeypatch, clone_vmid=9071)
    app.config['SYSPREP_READINESS'] = 'probe'
    app.config['SYSPREP_BOOT_SETTLE_SECONDS'] = 180
    app.config['SYSPREP_AGENT_STABLE_SECONDS'] = 60
    app.config['SYSPREP_MIN_UPTIME_SECONDS'] = 60
    app.config['SYSPREP_POST_AGENT_STABLE_SECONDS'] = 20
    task_id = str(uuid.uuid4())
    with app.app_context():
        db.session.add(Task(id=task_id, name='Sysprep Workflow', description='probe'))
        db.session.commit()
        sysprep_workflow_task.run(task_id, _workflow_data())
        task = db.session.get(Task, task_id)
        assert task.status == 'SUCCESS'
    assert len(calls['ready']) == 1
    kw = calls['ready'][0]
    assert kw['min_uptime'] == 60
    assert kw['pending_grace'] == 180  # never slower than the old fixed sleep
    assert kw['agent_stable'] == 15
    assert calls['post_stable'] == [20]
    assert calls['sleeps'] == 0  # no fixed 180s sleep


def test_sysprep_workflow_fixed_mode_keeps_old_waits(app, monkeypatch):
    calls = _patch_workflow_side_effects(monkeypatch, clone_vmid=9072)
    app.config['SYSPREP_READINESS'] = 'fixed'
    app.config['SYSPREP_BOOT_SETTLE_SECONDS'] = 180
    app.config['SYSPREP_AGENT_STABLE_SECONDS'] = 60
    task_id = str(uuid.uuid4())
    try:
        with app.app_context():
            db.session.add(Task(id=task_id, name='Sysprep Workflow', description='fixed'))
            db.session.commit()
            sysprep_workflow_task.run(task_id, _workflow_data())
            assert db.session.get(Task, task_id).status == 'SUCCESS'
        assert calls['ready'] == []
        assert calls['sleeps'] >= 1
        assert calls['post_stable'] == [60]
    finally:
        app.config['SYSPREP_READINESS'] = 'probe'


def test_sysprep_workflow_restarts_once_when_reboot_pending(app, monkeypatch):
    calls = _patch_workflow_side_effects(monkeypatch, clone_vmid=9073)
    calls['ready_pending'] = True
    app.config['SYSPREP_READINESS'] = 'probe'
    app.config['SYSPREP_RESTART_IF_PENDING'] = True
    task_id = str(uuid.uuid4())
    with app.app_context():
        db.session.add(Task(id=task_id, name='Sysprep Workflow', description='pending'))
        db.session.commit()
        sysprep_workflow_task.run(task_id, _workflow_data())
        assert db.session.get(Task, task_id).status == 'SUCCESS'
    assert len(calls['restarts']) == 1
    vmid, state, kw = calls['restarts'][0]
    assert vmid == 9073 and state['pending'] is True
    assert kw['min_uptime'] == calls['ready'][0]['min_uptime']


def test_sysprep_workflow_no_restart_when_disabled_or_clean(app, monkeypatch):
    calls = _patch_workflow_side_effects(monkeypatch, clone_vmid=9074)
    app.config['SYSPREP_READINESS'] = 'probe'
    try:
        for pending, enabled in ((False, True), (True, False)):
            calls['ready_pending'] = pending
            app.config['SYSPREP_RESTART_IF_PENDING'] = enabled
            task_id = str(uuid.uuid4())
            with app.app_context():
                db.session.add(Task(id=task_id, name='Sysprep Workflow', description='x'))
                db.session.commit()
                sysprep_workflow_task.run(task_id, _workflow_data())
                assert db.session.get(Task, task_id).status == 'SUCCESS'
        assert calls['restarts'] == []
    finally:
        app.config['SYSPREP_RESTART_IF_PENDING'] = True


_NOT_PROV = ('Sysprep failed in guest (setupact.log): SYSPRP Package '
             'Microsoft.Copilot_1.2.3.0_x64__8wekyb3d8bbwe was installed for a user, '
             'but not provisioned for all users.')


def _run_workflow(app, description):
    task_id = str(uuid.uuid4())
    with app.app_context():
        db.session.add(Task(id=task_id, name='Sysprep Workflow', description=description))
        db.session.commit()
        sysprep_workflow_task.run(task_id, _workflow_data())
        task = db.session.get(Task, task_id)
        return task.status, task.error_code, task.event_log or '', task.message or ''


def test_sysprep_workflow_blocks_store_updates_before_sysprep_files(app, monkeypatch):
    calls = _patch_workflow_side_effects(monkeypatch, clone_vmid=9075)
    app.config['SYSPREP_APPX_GUARD'] = True
    status, _code, log, _msg = _run_workflow(app, 'appx')
    assert status == 'SUCCESS'
    assert 'Store auto-update blocked' in log
    assert calls['appx'] == [9075]
    assert calls['order'].index('appx') < calls['order'].index('write_files')
    assert calls['order'].index('old_markers') < calls['order'].index('write_files')
    assert calls['remediate'] == []  # Sysprep passed: nothing removed


def test_sysprep_workflow_appx_guard_off(app, monkeypatch):
    calls = _patch_workflow_side_effects(monkeypatch, clone_vmid=9076)
    calls['power_cycle_failures'] = [_NOT_PROV]
    app.config['SYSPREP_APPX_GUARD'] = False
    try:
        status, code, _log, _msg = _run_workflow(app, 'off')
    finally:
        app.config['SYSPREP_APPX_GUARD'] = True
    assert calls['appx'] == [] and calls['remediate'] == []
    assert status == 'FAILURE' and code == 'sysprep_guest_failed'
    assert calls['sysprep_cmd'] == 1


def test_sysprep_workflow_removes_named_apps_and_reruns_sysprep_once(app, monkeypatch):
    calls = _patch_workflow_side_effects(monkeypatch, clone_vmid=9077)
    pkg = 'Microsoft.Copilot_1.2.3.0_x64__8wekyb3d8bbwe'
    calls['power_cycle_failures'] = [_NOT_PROV]
    calls['remediate_result'] = ([pkg], [pkg], [])
    status, _code, log, _msg = _run_workflow(app, 'retry')
    assert status == 'SUCCESS'
    assert calls['remediate'] == [_NOT_PROV]
    assert calls['sysprep_cmd'] == 2  # original + one rerun
    assert 'Removed 1 user-only Store app(s): ' + pkg in log
    assert 'Running Sysprep again' in log


def test_sysprep_workflow_fails_when_retry_also_fails(app, monkeypatch):
    calls = _patch_workflow_side_effects(monkeypatch, clone_vmid=9078)
    pkg = 'Microsoft.Copilot_1.2.3.0_x64__8wekyb3d8bbwe'
    calls['power_cycle_failures'] = [_NOT_PROV, _NOT_PROV]
    calls['remediate_result'] = ([pkg], [pkg], [])
    status, code, _log, _msg = _run_workflow(app, 'retry-fail')
    assert status == 'FAILURE' and code == 'sysprep_guest_failed'
    assert len(calls['remediate']) == 1  # one remediation only
    assert calls['sysprep_cmd'] == 2


def test_sysprep_workflow_no_rerun_when_nothing_removed(app, monkeypatch):
    calls = _patch_workflow_side_effects(monkeypatch, clone_vmid=9079)
    calls['power_cycle_failures'] = ['Sysprep failed in guest (setuperr.log): something else']
    calls['remediate_result'] = ([], [], [])
    status, code, _log, _msg = _run_workflow(app, 'other-failure')
    assert status == 'FAILURE' and code == 'sysprep_guest_failed'
    assert calls['sysprep_cmd'] == 1


def test_sysprep_workflow_progress_never_goes_backwards(app, monkeypatch):
    """The progress bar must not step back (it did: Store guard 75 → credential check 72)."""
    import app.celery_app as ca
    import app.domain_guest_probe as probe

    _patch_workflow_side_effects(monkeypatch, clone_vmid=9081)
    app.config['SYSPREP_APPX_GUARD'] = True
    seen = []
    real_update = ca.update_task_progress

    def _record(task_id, progress, message, *a, **kw):
        seen.append(progress)
        return real_update(task_id, progress, message, *a, **kw)

    def _probe(vmid, data, on_progress=None, **kw):
        if on_progress:
            on_progress('Checking domain credentials...')

    monkeypatch.setattr(ca, 'update_task_progress', _record)
    monkeypatch.setattr(probe, 'probe_domain_credentials_in_guest', _probe)
    task_id = str(uuid.uuid4())
    with app.app_context():
        db.session.add(Task(id=task_id, name='Sysprep Workflow', description='monotonic'))
        db.session.commit()
        sysprep_workflow_task.run(task_id, _workflow_data(
            join_domain=True, domain_name='lab.test',
            domain_username='join@lab.test', domain_password='x'))
    assert seen == sorted(seen), seen
    assert 77 in seen, seen  # the credential check ran
