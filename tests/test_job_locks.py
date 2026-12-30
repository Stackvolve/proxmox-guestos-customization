"""Jobs whose worker process is gone: app/job_locks.py and close_lost_tasks."""
from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
import textwrap
import types

import pytest
from celery.backends.base import DisabledBackend
from kombu.transport import redis as redis_transport

from app import celery, celery_app, db, job_locks, task_janitor
from app.models import BatchRequest, Task

TOKEN = {'X-Api-Token': 'tok'}


@pytest.fixture()
def ledger(app, tmp_path, monkeypatch):
    """Own lock directory, empty broker, no wait, and a record of tagged clones."""
    monkeypatch.setattr(app, 'instance_path', str(tmp_path))
    monkeypatch.setattr(task_janitor, 'LOCK_SETTLE_SECONDS', 0)
    monkeypatch.setattr(job_locks, 'waiting_job_ids', lambda: set())
    marked = []
    monkeypatch.setattr('app.proxmox.mark_vm_customization_failed',
                        lambda vmid, hostname=None: marked.append(vmid) or (True, ''))
    monkeypatch.setattr('app.proxmox.is_same_vm', lambda vmid, vm_uuid: vm_uuid == 'mine')
    with app.app_context():
        yield types.SimpleNamespace(marked=marked, dir=tmp_path / 'job-locks')
        for step in list(job_locks._held.values()):
            step.release()
        job_locks._held.clear()


def _job(job_id, status='PROGRESS', **fields):
    db.session.add(Task(id=job_id, name='Sysprep Workflow', description='x', status=status, **fields))
    db.session.commit()


def _status(job_id):
    db.session.expire_all()
    return db.session.get(Task, job_id).status


def _abandon(job_id, handed_over=False):
    """A step whose process ended: the file is there, the lock is free."""
    job_locks.start('gone', job_id)
    if handed_over:
        job_locks.handed_over('gone')
    job_locks._held.popitem()[1].release()


def _files(ledger):
    return list(ledger.dir.iterdir()) if ledger.dir.exists() else []


# --- lost jobs are closed --------------------------------------------------------------

def test_lost_job_is_closed_as_stale_and_its_clone_tagged(ledger):
    db.session.add(BatchRequest(id='b', request_id='rq', status='RUNNING', total_items=1))
    _job('lost', progress=98, result_vmid=901, vm_uuid='mine', batch_id='b')
    _abandon('lost')

    assert [r['task_id'] for r in task_janitor.close_lost_tasks()] == ['lost']

    assert _status('lost') == 'FAILURE'
    task = db.session.get(Task, 'lost')
    assert task.error_code == 'stale'
    assert 'worker stopped' in task.message and 'Nothing was deleted' in task.message
    assert task.message in task.event_log
    assert db.session.get(BatchRequest, 'b').status == 'FAILED'
    assert ledger.marked == [901]
    assert _files(ledger) == []
    assert task_janitor.close_lost_tasks() == []


def test_lost_job_does_not_touch_another_vm_that_got_the_number(ledger):
    _job('lost', result_vmid=901, vm_uuid='deleted clone')
    _abandon('lost')
    task_janitor.close_lost_tasks()
    assert _status('lost') == 'FAILURE' and ledger.marked == []
    assert 'VM 901 was not renamed' in db.session.get(Task, 'lost').event_log


def test_killed_process_frees_its_lock_and_a_living_one_keeps_it(ledger):
    """The real thing: another process holds the lock and is killed with SIGKILL."""
    _job('killed')
    code = textwrap.dedent(f'''
        import sys, time
        import dotenv; dotenv.load_dotenv = lambda *a, **k: False
        from app import app, job_locks
        app.instance_path = {str(ledger.dir.parent)!r}
        job_locks.start('c1', 'killed')
        print('locked', flush=True)
        time.sleep(60)
    ''')
    proc = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True,
                            env={**os.environ, 'PYTHONPATH': os.getcwd()})
    try:
        assert proc.stdout.readline().strip() == 'locked'
        assert task_janitor.close_lost_tasks() == []
        assert _status('killed') == 'PROGRESS'
        proc.send_signal(signal.SIGKILL)
        proc.wait(10)
        assert len(task_janitor.close_lost_tasks()) == 1
        assert _status('killed') == 'FAILURE'
    finally:
        proc.kill()
        proc.wait(10)


# --- everything else is left alone -------------------------------------------------------

def test_running_job_is_left_alone(ledger):
    _job('running')
    job_locks.start('c1', 'running')
    assert task_janitor.close_lost_tasks() == []
    assert _status('running') == 'PROGRESS' and len(_files(ledger)) == 1


@pytest.mark.parametrize('status', ['PENDING', 'STARTED', 'PROGRESS'])
def test_job_without_a_lock_is_left_alone(ledger, status):
    """Waiting in the queue, or started by a version without locks."""
    _job('queued', status=status)
    assert task_janitor.close_lost_tasks() == []
    assert _status('queued') == status


def test_job_waiting_for_the_verify_worker_is_left_alone(ledger):
    """The build step queued the verify step and died after that."""
    _job('verify-queued', progress=95)
    _abandon('verify-queued', handed_over=True)
    assert task_janitor.close_lost_tasks() == []
    assert _status('verify-queued') == 'PROGRESS' and _files(ledger) == []


def test_job_with_a_second_living_step_is_left_alone(ledger):
    """Celery delivered the message twice; one of the two processes is alive."""
    _job('twice')
    _abandon('twice')
    job_locks.start('c2', 'twice')
    assert task_janitor.close_lost_tasks() == []
    assert _status('twice') == 'PROGRESS' and len(_files(ledger)) == 2


@pytest.mark.parametrize('answers', [
    [{'unsure'}, set()], [set(), {'unsure'}],       # still in the broker
    [None], [set(), None],                          # broker not readable
])
def test_job_is_left_alone_while_the_broker_may_still_hold_it(ledger, monkeypatch, answers):
    _job('unsure')
    _abandon('unsure')
    replies = iter(answers)
    monkeypatch.setattr(job_locks, 'waiting_job_ids', lambda: next(replies))
    assert task_janitor.close_lost_tasks() == []
    assert _status('unsure') == 'PROGRESS'
    monkeypatch.setattr(job_locks, 'waiting_job_ids', lambda: set())
    assert len(task_janitor.close_lost_tasks()) == 1        # looked at again later


def test_living_lock_that_cannot_be_read_stops_the_check(ledger):
    _job('lost')
    _abandon('lost')
    job_locks.start('c1', 'other')
    os.ftruncate(next(iter(job_locks._held.values())).fd, 0)
    assert task_janitor.close_lost_tasks() == []
    assert _status('lost') == 'PROGRESS'


@pytest.mark.parametrize('status', ['SUCCESS', 'FAILURE', 'CANCELLED'])
def test_finished_job_keeps_its_result(ledger, status):
    _job('done', status=status)
    _abandon('done')
    assert task_janitor.close_lost_tasks() == []
    assert _status('done') == status and _files(ledger) == []


# --- locks around the Celery steps -------------------------------------------------------

def _run_verify_step():
    """Through Celery's own tracer, which sends the signals that a worker sends."""
    celery_app.linux_verify_task.apply(args=('job-1', 900, {}))


@pytest.fixture()
def no_results(monkeypatch):
    monkeypatch.setattr(celery_app.linux_verify_task, '_backend', DisabledBackend(celery))


def test_a_step_holds_its_lock_only_while_it_runs(ledger, no_results, monkeypatch):
    seen = []
    monkeypatch.setattr(celery_app, '_task_cancelled',
                        lambda job_id: seen.append(job_locks.scan()) or True)
    monkeypatch.setattr(celery_app, '_abandon_cancelled_clone', lambda *a, **k: None)
    _run_verify_step()
    assert seen == [([], {'job-1'})]
    assert _files(ledger) == []


def test_a_step_that_raises_deletes_its_lock(ledger, no_results, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError('boom')
    monkeypatch.setattr(celery_app, '_task_cancelled', boom)
    _run_verify_step()
    assert _files(ledger) == [] and job_locks._held == {}


def test_a_step_runs_when_the_lock_cannot_be_made(ledger, no_results, monkeypatch):
    ran = []
    monkeypatch.setattr(job_locks.os, 'makedirs', lambda *a, **k: (_ for _ in ()).throw(OSError(28, 'full')))
    monkeypatch.setattr(celery_app, '_task_cancelled', lambda job_id: ran.append(job_id) or True)
    monkeypatch.setattr(celery_app, '_abandon_cancelled_clone', lambda *a, **k: None)
    _run_verify_step()
    assert ran == ['job-1']


def test_failed_hand_over_drops_the_lock(ledger, monkeypatch):
    job_locks.start('c1', 'job-1')
    monkeypatch.setattr(job_locks.os, 'pwrite', lambda *a: (_ for _ in ()).throw(OSError(28, 'full')))
    job_locks.handed_over('c1')
    assert _files(ledger) == [] and job_locks._held == {}


def test_step_names_and_queues_are_real():
    assert job_locks.STEP_TASKS <= set(celery.tasks)
    assert task_janitor.close_lost_tasks_task.name in celery.tasks


def test_worker_start_queues_the_check(monkeypatch):
    sent = []
    monkeypatch.setattr(task_janitor.close_lost_tasks_task, 'apply_async', lambda **kw: sent.append(kw))
    task_janitor._on_worker_ready()
    assert sent[0]['queue'] == 'verify_queue'


# --- reading the broker ------------------------------------------------------------------

def _message(task, *args):
    body = base64.b64encode(json.dumps([args, {}, {}]).encode()).decode()
    return {'body': body, 'headers': {'task': task, 'id': 'x'}, 'properties': {}}


def _fake_broker(monkeypatch, lists, unacked):
    class Pipe(list):
        def lrange(self, key, *_):
            self.append(lists.get(key, []))

        def hvals(self, key):
            assert key == 'unacked'
            self.append(unacked)

        def execute(self):
            return self

    class Channel(redis_transport.Channel):
        def __init__(self):
            self.__dict__['client'] = types.SimpleNamespace(pipeline=lambda transaction: Pipe())

        def __del__(self):
            pass

    class Connection:
        default_channel = Channel()
        __enter__ = lambda self: self
        __exit__ = lambda self, *a: None

    monkeypatch.setattr(celery, 'connection_for_read', Connection)


def test_waiting_job_ids_reads_queues_and_fetched_messages(monkeypatch):
    build, verify = 'app.celery_app.sysprep_workflow_task', 'app.celery_app.linux_verify_task'
    _fake_broker(
        monkeypatch,
        {'clone_queue': [json.dumps(_message(build, 'a', {}))],
         'verify_queue': [json.dumps(_message(verify, 'b', 900, {})),
                          json.dumps(_message('app.callbacks.deliver_job_callback', 'callback', 'd'))]},
        [json.dumps([_message(build, 'c', {}), '', 'clone_queue'])],
    )
    assert job_locks.waiting_job_ids() == {'a', 'b', 'c'}


def test_waiting_job_ids_is_unknown_for_a_broken_message(monkeypatch):
    bad = _message('app.celery_app.linux_verify_task')
    _fake_broker(monkeypatch, {'verify_queue': [json.dumps(bad)]}, [])
    assert job_locks.waiting_job_ids() is None


def test_waiting_job_ids_is_unknown_for_other_brokers():
    assert job_locks.waiting_job_ids() is None      # memory:// in the tests


# --- where the check runs ----------------------------------------------------------------

def test_listing_running_jobs_leaves_out_lost_ones(ledger, app, client):
    app.config['API_TOKENS'] = frozenset({'tok'})
    _job('lost')
    _job('running')
    _abandon('lost')
    job_locks.start('c1', 'running')
    body = client.get('/api/tasks?running=1&kind=all', headers=TOKEN).get_json()
    assert [t['id'] for t in body['tasks']] == ['running']


def test_a_failing_check_does_not_break_the_sweep(ledger, monkeypatch):
    monkeypatch.setattr(job_locks, 'scan', lambda **_k: (_ for _ in ()).throw(OSError('no access')))
    assert task_janitor.sweep_job_ledger() == {'batches_finalized': [], 'tasks_reaped': []}
