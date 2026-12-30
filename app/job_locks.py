"""Know for certain when the worker process that ran a job is gone.

While a worker process runs a step of a job (the build or the verify step), it
holds an exclusive ``flock`` on a small file in ``instance/job-locks``. The
kernel gives the lock back only when that process ends, however it ends:
container restart, reboot, out of memory, time limit. So:

* **Lock held** - the process is alive. The job is left alone, however silent
  it is, and even when its worker does not answer Celery.
* **Lock free, file still there** - the process ended without finishing its
  step. A step that ends normally, also with an error, deletes its file.
* **No file** - nothing is known: the job waits in the queue, or was started
  by a version without these locks. It is left alone.

Celery takes a message off the queue when a step starts and does not repeat it,
so a job in the second state cannot continue. Exceptions, all left alone:

* The build step queued the verify step before it died (``handed_over``).
* The broker still holds a message for the job (``waiting_job_ids``). Celery
  can deliver a message twice, or die before it confirmed the message.

This needs one ``instance`` directory shared by the web app and all workers, as
in docker-compose.yml, on a disk where ``flock`` works between them.
"""
from __future__ import annotations

import base64
import fcntl
import json
import logging
import os
import threading
import uuid

from celery import signals

from app import app, celery

log = logging.getLogger(__name__)

# The steps that work on a job. Their first argument is the job id.
STEP_TASKS = frozenset(
    f'app.celery_app.{name}' for name in (
        'sysprep_workflow_task',
        'sysprep_verify_task',
        'linux_cloudinit_workflow_task',
        'linux_verify_task',
        'appliance_workflow_task',
    )
)
STEP_QUEUES = ('clone_queue', 'verify_queue')
_SUFFIX = '.lock'

_held = {}      # (celery id, thread) -> Step, in the process that runs the step


def _directory():
    return os.path.join(app.instance_path, 'job-locks')


class Step:
    """One lock file, open and locked by this process."""

    def __init__(self, path, fd, job_id, handed_over=False):
        self.path = path
        self.fd = fd
        self.job_id = job_id
        self.handed_over = handed_over

    def write(self):
        body = json.dumps({'job_id': self.job_id, 'handed_over': self.handed_over}).encode()
        os.ftruncate(self.fd, 0)
        os.pwrite(self.fd, body, 0)
        # After a power cut an old "handed_over: false" would close a queued job.
        os.fsync(self.fd)

    def discard(self):
        """Delete the file, then let go of it."""
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        finally:
            self.release()

    def release(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


# --- in the worker process that runs the step ----------------------------------------

def start(celery_id, job_id):
    directory = _directory()
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, uuid.uuid4().hex + _SUFFIX)
    # Locked and complete before it gets the name that others look for.
    draft = path + '.new'
    fd = os.open(draft, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    step = Step(draft, fd, job_id)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        step.write()
        os.rename(draft, path)
        step.path = path
    except BaseException:
        step.discard()
        raise
    _held[(celery_id, threading.get_ident())] = step


def handed_over(celery_id):
    """Call right before queueing the next step: from here on that step owns the job."""
    step = _held.get((celery_id, threading.get_ident()))
    if step is None:
        return
    step.handed_over = True
    try:
        step.write()
    except OSError:
        # Without the mark, the file must not outlive this process.
        log.warning('Could not update the lock of job %s; dropping it.', step.job_id, exc_info=True)
        finish(celery_id)


def finish(celery_id):
    step = _held.pop((celery_id, threading.get_ident()), None)
    if step is not None:
        step.discard()


# Celery logs an error in a signal handler and goes on, so a full or read-only
# disk costs the early detection, never the build.

@signals.task_prerun.connect
def _on_prerun(sender=None, task_id=None, args=None, **_kwargs):
    if getattr(sender, 'name', None) in STEP_TASKS and args:
        start(task_id, str(args[0]))


@signals.task_postrun.connect
def _on_postrun(task_id=None, **_kwargs):
    finish(task_id)


# --- in whoever looks for lost jobs ----------------------------------------------------

def scan(skip=()):
    """Return ``(abandoned steps, ids of jobs with a living step)``.

    The caller holds the lock of each abandoned step until it calls
    ``discard`` or ``release``, so two checks never handle the same one. To
    another check such a step looks alive, which only makes that check wait.
    ``skip`` names files that the caller already holds.
    """
    abandoned, alive = [], set()
    try:
        names = sorted(os.listdir(_directory()))
    except FileNotFoundError:
        return abandoned, alive
    for name in names:
        path = os.path.join(_directory(), name)
        if not name.endswith(_SUFFIX) or path in skip:
            continue
        try:
            fd = os.open(path, os.O_RDWR)
        except FileNotFoundError:
            continue        # its step has just finished
        step = Step(path, fd, None)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            free = True
        except OSError:
            free = False
        try:
            info = json.loads(os.pread(fd, 4096, 0))
            step.job_id, step.handed_over = info['job_id'], bool(info['handed_over'])
        except (ValueError, KeyError, TypeError):
            pass            # job_id stays None: just being rewritten, or damaged
        if not free:
            alive.add(step.job_id)
            step.release()
        elif os.fstat(fd).st_nlink == 0:
            step.release()  # deleted by its step between our open and our lock
        elif step.job_id is None:
            log.warning('Removing the unreadable job lock %s', name)
            step.discard()
        else:
            abandoned.append(step)
    return abandoned, alive


def waiting_job_ids():
    """Ids of jobs with a step in the broker: queued, or fetched but not started.

    None when this cannot be read. Only the Redis transport is supported.
    """
    from kombu.transport import redis as redis_transport

    try:
        with celery.connection_for_read() as connection:
            channel = connection.default_channel
            if not isinstance(channel, redis_transport.Channel):
                return None
            # One transaction: a message is always in a list or in the hash.
            pipe = channel.client.pipeline(transaction=True)
            for queue in STEP_QUEUES:
                for priority in channel.priority_steps:
                    pipe.lrange(channel._q_for_pri(queue, priority), 0, -1)
            pipe.hvals(channel.unacked_key)
            *queued, unacked = pipe.execute()
        messages = [json.loads(raw) for items in queued for raw in items]
        messages += [json.loads(raw)[0] for raw in unacked]
        return {
            str(json.loads(base64.b64decode(message['body']))[0][0])
            for message in messages
            if message['headers'].get('task') in STEP_TASKS
        }
    except Exception as e:  # noqa: BLE001 - not knowing must never close a job
        # Only the type: a message body can hold build options.
        log.warning('Could not read the waiting jobs from the broker: %s', type(e).__name__)
        return None
