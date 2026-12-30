"""Keep the job ledger from accumulating forever-running tasks/batches.

Three failure modes this heals:

1. **Finished batches stuck RUNNING** — child tasks already SUCCESS/FAILURE but
   the batch row was never finalized (blocks ``BULK_MAX_INFLIGHT_BATCHES``).
2. **Lost tasks** — the worker process that ran the job is gone (restart,
   upgrade, reboot). app/job_locks.py proves it, so these close at once.
3. **Orphan inflight tasks** — worker died or hung; ``updated_at`` stops moving
   while status stays PENDING/STARTED/PROGRESS (blocks concurrent limits).
"""
from __future__ import annotations

import time
from datetime import timedelta

from celery import signals
from flask import current_app

from app import app, celery, db, job_locks
from app.models import BatchRequest, Task, _utcnow
from app.task_progress import append_task_log, log_clone_left_alone, log_prepared_account

_INFLIGHT = frozenset({'PENDING', 'STARTED', 'PROGRESS'})
_TERMINAL = frozenset({'SUCCESS', 'FAILURE', 'CANCELLED', 'REJECTED'})
_ACTIVE_BATCH = frozenset({'ACCEPTED', 'RUNNING'})

# A step takes its lock within milliseconds of leaving the broker. Waiting this
# long between the two looks leaves no moment in which a step shows in neither.
LOCK_SETTLE_SECONDS = 2

_LOST_MESSAGE = (
    'The GuestOS worker stopped while it was running this job (restart, upgrade or crash), '
    'so the job cannot finish. Nothing was deleted: check Proxmox for a clone, then start again.'
)


def finalize_batch_if_done(batch_id):
    """Move a batch out of ACCEPTED/RUNNING once every child task is terminal."""
    if not batch_id:
        return None
    batch = BatchRequest.query.get(batch_id)
    if not batch or batch.status not in _ACTIVE_BATCH:
        return None
    tasks = Task.query.filter_by(batch_id=batch_id).all()
    if not tasks:
        return None
    statuses = {t.status for t in tasks}
    if any(s not in _TERMINAL for s in statuses):
        return None
    if statuses <= {'SUCCESS'}:
        batch.status = 'SUCCESS'
    elif statuses <= {'CANCELLED', 'REJECTED'}:
        batch.status = 'CANCELLED'
    else:
        batch.status = 'FAILED'
    batch.updated_at = _utcnow()
    db.session.commit()
    return batch.status


def finalize_finished_batches(limit=200):
    """Finalize every active batch whose tasks are already terminal."""
    batches = (
        BatchRequest.query.filter(BatchRequest.status.in_(tuple(_ACTIVE_BATCH)))
        .order_by(BatchRequest.updated_at.asc())
        .limit(max(1, int(limit)))
        .all()
    )
    closed = []
    for batch in batches:
        new_status = finalize_batch_if_done(batch.id)
        if new_status:
            closed.append({'batch_id': batch.id, 'status': new_status})
    return closed


def _stale_after_seconds():
    try:
        return max(3600, int(current_app.config.get('TASK_STALE_AFTER_SECONDS') or 21600))
    except (TypeError, ValueError):
        return 21600


def reap_stale_inflight_tasks(stale_after_seconds=None, limit=100):
    """Fail inflight tasks with no ``updated_at`` activity for too long.

    Returns a list of ``{task_id, hostname, result_vmid}`` that were reaped.
    """
    seconds = (
        max(3600, int(stale_after_seconds))
        if stale_after_seconds is not None
        else _stale_after_seconds()
    )
    cutoff = _utcnow() - timedelta(seconds=seconds)
    stale = (
        Task.query.filter(
            Task.status.in_(tuple(_INFLIGHT)),
            Task.updated_at < cutoff,
        )
        .order_by(Task.updated_at.asc())
        .limit(max(1, int(limit)))
        .all()
    )
    if not stale:
        return []

    msg = (
        f'Task marked FAILURE: no progress for {seconds // 3600}h+ '
        f'(stale/orphan worker). Check worker logs and Proxmox clone if present.'
    )
    reaped = _close_as_stale(stale, msg)
    app.logger.warning(
        'Reaped %s stale inflight task(s) (cutoff=%ss): %s',
        len(reaped),
        seconds,
        [r['task_id'][:8] for r in reaped],
    )
    return reaped


def _close_as_stale(tasks, msg):
    """Set jobs to FAILURE/stale, close their batches and tag their clones."""
    reaped = []
    batch_ids = set()
    clones = []
    for task in tasks:
        task.status = 'FAILURE'
        task.progress = min(int(task.progress or 0), 99)
        task.error_code = 'stale'
        task.error_details = msg
        task.message = msg if len(msg) <= 512 else (msg[:509] + '...')
        append_task_log(task, msg)
        log_prepared_account(task)
        task.updated_at = _utcnow()
        reaped.append({
            'task_id': task.id,
            'hostname': task.hostname,
            'result_vmid': task.result_vmid,
            'remote_id': task.remote_id,
        })
        if task.batch_id:
            batch_ids.add(task.batch_id)
        if task.result_vmid:
            clones.append(task)
    db.session.commit()

    for batch_id in batch_ids:
        finalize_batch_if_done(batch_id)

    if clones:
        try:
            from app.proxmox import is_same_vm, mark_vm_customization_failed, use_pve_override
            from app.remotes import attach_pve_override
        except Exception:  # noqa: BLE001
            app.logger.warning('Stale reaper: could not import Proxmox helpers')
        else:
            for task in clones:
                vmid = task.result_vmid
                try:
                    override = attach_pve_override({'remote_id': task.remote_id or ''})
                    with use_pve_override(override):
                        if not is_same_vm(vmid, task.vm_uuid):
                            log_clone_left_alone(task, vmid)
                            continue
                        mark_vm_customization_failed(vmid, hostname=task.hostname)
                except Exception as e:  # noqa: BLE001
                    app.logger.warning(
                        'Stale reaper: mark failed for VM %s: %s', vmid, e
                    )

    return reaped


def _inflight_tasks(job_ids):
    """The given jobs that are still open, as the database has them now."""
    return Task.query.filter(
        Task.id.in_(tuple(job_ids)), Task.status.in_(tuple(_INFLIGHT))
    ).populate_existing().all()


def close_lost_tasks():
    """Fail jobs whose worker process is gone. Returns the same list as the reaper.

    Whenever that is not proven (see app/job_locks.py), the job stays as it is:
    the next check looks again, and the time limit above still applies.
    """
    steps, _alive = job_locks.scan()
    if not steps:
        return []
    try:
        # Left over from a step that queued the next one, or whose job has ended.
        open_ids = {t.id for t in _inflight_tasks({s.job_id for s in steps})}
        for step in steps:
            if step.handed_over or step.job_id not in open_ids:
                step.discard()
        steps = [s for s in steps if s.fd is not None]
        if not steps:
            return []

        waiting = job_locks.waiting_job_ids()
        if waiting is None:
            return []
        time.sleep(LOCK_SETTLE_SECONDS)
        waiting_now = job_locks.waiting_job_ids()
        if waiting_now is None:
            return []
        others, alive = job_locks.scan(skip={s.path for s in steps})
        for other in others:
            other.release()
        if None in alive:       # a living step that does not say whose it is
            return []
        lost = [s for s in steps if s.job_id not in (waiting | waiting_now | alive)]
        closed = _close_as_stale(_inflight_tasks({s.job_id for s in lost}), _LOST_MESSAGE)
        for step in lost:
            step.discard()
    finally:
        for step in steps:
            step.release()
    if closed:
        app.logger.warning(
            'Closed %s job(s) whose worker is gone: %s',
            len(closed), [r['task_id'][:8] for r in closed],
        )
    return closed


def sweep_job_ledger():
    """Heal finished batches + reap lost and orphan tasks. Safe to call often."""
    try:
        lost = close_lost_tasks()
    except Exception:  # noqa: BLE001 - a start or a page must not fail because of this
        db.session.rollback()
        app.logger.warning('Could not check for lost jobs', exc_info=True)
        lost = []
    closed = finalize_finished_batches()
    reaped = reap_stale_inflight_tasks()
    return {'batches_finalized': closed, 'tasks_reaped': lost + reaped}


@celery.task(ignore_result=True)
def close_lost_tasks_task():
    return len(close_lost_tasks())


@signals.worker_ready.connect
def _on_worker_ready(**_kwargs):
    # As a task, because the worker's main process must not open database
    # connections that pool processes started later would inherit.
    close_lost_tasks_task.apply_async(queue='verify_queue', expires=600)
