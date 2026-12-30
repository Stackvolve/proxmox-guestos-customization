"""POST /api/tasks/<id>/cancel and the Cancel button on the job page."""
from __future__ import annotations

import re

import pytest

from app import app as flask_app, db, routes
from app.extensions import registry
from app.models import BatchRequest, Task

TOKEN = {'X-Api-Token': 'tok'}


@pytest.fixture()
def pve(app, monkeypatch):
    """Record what happens to clones; no Proxmox."""
    app.config['API_TOKENS'] = frozenset({'tok'})
    calls = []
    monkeypatch.setattr(routes, 'mark_vm_customization_failed',
                        lambda vmid, hostname=None: calls.append(('mark', vmid, hostname)))
    monkeypatch.setattr(routes, 'power_off_vm', lambda vmid: calls.append(('stop', vmid)))
    monkeypatch.setattr(routes, 'is_same_vm', lambda vmid, vm_uuid: vm_uuid == 'mine')
    monkeypatch.setattr('app.proxmox.delete_vm', lambda *a, **k: calls.append(('delete',)))
    return calls


def _add(*rows):
    with flask_app.app_context():
        db.session.add_all(rows)
        db.session.commit()


def _task(job_id, status='PROGRESS', **fields):
    return Task(id=job_id, name='Sysprep Workflow', description='x', status=status, **fields)


def _get(model, key):
    with flask_app.app_context():
        return db.session.get(model, key)


def _login(client):
    html = client.get('/login').data.decode()
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    client.post('/login', data={'password': 'changeme', 'csrf_token': token})


def _page_csrf(html):
    return re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)


@pytest.mark.parametrize('status', ['PENDING', 'STARTED', 'PROGRESS'])
def test_cancel_marks_tags_and_stops_but_never_deletes(client, pve, status):
    _add(_task('t1', status, result_vmid=901, vm_uuid='mine', hostname='web01'))
    resp = client.post('/api/tasks/t1/cancel', headers=TOKEN)
    assert resp.status_code == 200
    assert resp.get_json() == {'task_id': 't1', 'status': 'CANCELLED', 'result_vmid': 901}
    task = _get(Task, 't1')
    assert (task.status, task.message) == ('CANCELLED', 'Cancelled by operator.')
    assert 'Cancelled by operator.' in task.event_log
    assert pve == [('mark', 901, 'web01'), ('stop', 901)]


def test_cancel_before_the_clone_exists_leaves_proxmox_alone(client, pve):
    _add(_task('t1', 'PENDING'))
    assert client.post('/api/tasks/t1/cancel', headers=TOKEN).status_code == 200
    assert pve == []


def test_cancel_works_when_proxmox_does_not(client, pve, monkeypatch):
    def down(*_a, **_k):
        raise RuntimeError('no connection')
    monkeypatch.setattr(routes, 'mark_vm_customization_failed', down)
    _add(_task('t1', result_vmid=901, vm_uuid='mine'))
    assert client.post('/api/tasks/t1/cancel', headers=TOKEN).status_code == 200
    assert _get(Task, 't1').status == 'CANCELLED'


@pytest.mark.parametrize('path', ['/api/tasks/t1/cancel', '/api/batches/b/cancel'])
def test_another_vm_that_got_the_number_is_not_touched(client, pve, path):
    _add(BatchRequest(id='b', request_id='rq', status='RUNNING', total_items=2),
         _task('t1', batch_id='b', result_vmid=901, vm_uuid='deleted clone'))
    assert client.post(path, headers=TOKEN).status_code == 200
    task = _get(Task, 't1')
    assert task.status == 'CANCELLED' and pve == []
    assert 'VM 901 was not renamed, tagged or stopped' in task.event_log


@pytest.mark.parametrize('status', ['SUCCESS', 'FAILURE', 'CANCELLED', 'REJECTED'])
def test_finished_job_is_refused_and_unchanged(client, pve, status):
    _add(_task('t1', status, result_vmid=901, message='kept'))
    resp = client.post('/api/tasks/t1/cancel', headers=TOKEN)
    assert resp.status_code == 409
    assert resp.get_json()['status'] == status
    assert _get(Task, 't1').message == 'kept' and pve == []


def test_unknown_job_and_anonymous_caller(client, pve):
    assert client.post('/api/tasks/nope/cancel', headers=TOKEN).status_code == 404
    assert client.post('/api/tasks/nope/cancel').status_code == 401


def test_cancel_in_a_batch_leaves_the_others_running(client, pve):
    _add(BatchRequest(id='b', request_id='rq', status='RUNNING', total_items=2),
         _task('t1', batch_id='b'), _task('t2', batch_id='b'))
    client.post('/api/tasks/t1/cancel', headers=TOKEN)
    assert _get(Task, 't2').status == 'PROGRESS'
    batch = _get(BatchRequest, 'b')
    assert (batch.status, batch.cancelled_items) == ('RUNNING', 1)
    client.post('/api/tasks/t2/cancel', headers=TOKEN)
    batch = _get(BatchRequest, 'b')
    assert (batch.status, batch.cancelled_items) == ('CANCELLED', 2)


def test_browser_session_needs_the_csrf_token(client, pve):
    _add(_task('t1'))
    _login(client)
    assert client.post('/api/tasks/t1/cancel', json={}).status_code == 400
    assert _get(Task, 't1').status == 'PROGRESS'
    csrf = _page_csrf(client.get('/workflow/t1').data.decode())
    resp = client.post('/api/tasks/t1/cancel', json={}, headers={'X-CSRFToken': csrf})
    assert resp.status_code == 200


def test_permission_is_checked_and_hides_the_button(client, pve, monkeypatch):
    _add(_task('t1'))
    _login(client)
    assert 'id="cancel-job-btn"' in client.get('/workflow/t1').data.decode()
    monkeypatch.setattr(registry, '_authorizer', lambda principal, perm: perm != 'task.cancel')
    assert 'id="cancel-job-btn"' not in client.get('/workflow/t1').data.decode()
    resp = client.post('/api/tasks/t1/cancel', headers=TOKEN)
    assert resp.status_code == 403 and resp.get_json()['permission'] == 'task.cancel'
    assert _get(Task, 't1').status == 'PROGRESS'


def test_button_only_on_open_jobs_and_says_what_happens_to_the_vm(client, pve):
    _add(_task('open'), _task('done', 'SUCCESS'))
    _login(client)
    page = client.get('/workflow/open').data.decode()
    assert 'data-cancel-url="/api/tasks/open/cancel"' in page
    assert 'The VM is not deleted.' in page and 'failed-customization' in page
    assert 'id="cancel-job-btn"' not in client.get('/workflow/done').data.decode()
