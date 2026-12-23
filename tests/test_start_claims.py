"""Overlapping starts with one idempotency key create one job (app/start_claims.py)."""
from __future__ import annotations

import contextlib
import threading

import pytest

from app import db, start_claims
from app.models import BatchRequest, StartClaim, Task

pytestmark = pytest.mark.api

AUTH = {'Authorization': 'Bearer claim-token'}
WINDOWS = '/start_sysprep_workflow'
LINUX = '/start_linux_cloudinit_workflow'
BULK = '/start_sysprep_bulk_workflow'


class Harness:
    """Fake Proxmox checks; ``during_check`` runs while a start is being checked."""

    def __init__(self, app):
        self.app = app
        self.enqueued = []
        self.checks = 0
        self.during_check = None

    def check(self, *args, **kwargs):
        self.checks += 1
        hook, self.during_check = self.during_check, None
        if hook:
            hook()
        return 'win11'

    def apply_async(self, args=None, queue=None, **kwargs):
        self.enqueued.append(args[0])

    def post(self, path, key='key-1', query='', **extra):
        """Send a start from a thread of its own, like another gunicorn worker."""
        body = {'template_vmid': 100, 'cores': 2, 'ram': 4096, 'network_mode': 'dhcp'}
        if path == LINUX:
            body.update(hostname='web-01', ciuser='ops', sshkeys='ssh-ed25519 AAAA test')
        else:
            body.update(timezone='UTC', join_domain=False, admin_secret='lab-default')
            if path == WINDOWS:
                body['hostname'] = 'WEB01'
        if path == BULK:
            body = {'shared': body, 'items': [{'hostname': 'VDI-001'}, {'hostname': 'VDI-002'}]}
        body.update(extra)
        headers = dict(AUTH, **({'Idempotency-Key': key} if key else {}))
        out = []

        def run():
            out.append(self.app.test_client().post(path + query, json=body, headers=headers))

        thread = threading.Thread(target=run)
        thread.start()
        thread.join(30)
        assert out, 'the request raised or did not finish'
        return out[0]

    def count(self, model):
        with self.app.app_context():
            return db.session.query(model).count()

    def expire_claims(self):
        with self.app.app_context():
            assert db.session.query(StartClaim).update({'expires_at': 1}) == 1
            db.session.commit()


@pytest.fixture()
def starts(app, monkeypatch):
    for key, value in {
        'API_TOKENS': frozenset({'claim-token'}),
        'LOCAL_ADMIN_SECRETS': {'lab-default': 'Server-Held-Pw1!'},
        'PROVISION_MAX_PER_DAY': 500,
        'BULK_MAX_CONCURRENT_GLOBAL': 500,
        'BULK_MAX_INFLIGHT_BATCHES': 100,
    }.items():
        monkeypatch.setitem(app.config, key, value)
    h = Harness(app)
    for name in ('require_sysprep_template', 'require_linux_template'):
        monkeypatch.setattr(f'app.routes.{name}', h.check)
    for name in ('sysprep_workflow_task', 'linux_cloudinit_workflow_task'):
        monkeypatch.setattr(f'app.routes.{name}', h)
    monkeypatch.setattr('app.routes.classify_windows_guest_family', lambda vmid: 'win11')
    monkeypatch.setattr('app.routes.check_storage_for_template', lambda *a, **k: ('ok', {'level': 'ok'}))
    monkeypatch.setattr('app.routes.use_pve_override', contextlib.nullcontext)
    monkeypatch.setattr('app.remotes.attach_pve_override', lambda data: None)
    return h


@pytest.mark.parametrize('path, jobs', [(WINDOWS, 1), (LINUX, 1), (BULK, 2)])
def test_overlapping_start_is_told_to_wait_then_replays(starts, path, jobs):
    overlapping = []
    starts.during_check = lambda: overlapping.append(starts.post(path))
    first = starts.post(path)
    assert first.status_code == 200, first.get_data(as_text=True)
    assert first.get_json()['idempotent_replay'] is False

    loser = overlapping[0]
    assert loser.status_code == 409
    assert loser.get_json()['in_progress'] is True
    assert 'request_id' in loser.get_json()['errors']
    assert int(loser.headers['Retry-After']) > 0

    retry = starts.post(path)
    assert retry.status_code == 200
    assert retry.get_json()['idempotent_replay'] is True
    id_field = 'batch_id' if path == BULK else 'task_id'
    assert retry.get_json()[id_field] == first.get_json()[id_field]
    assert starts.count(Task) == len(starts.enqueued) == jobs
    assert starts.count(BatchRequest) == (1 if path == BULK else 0)
    assert starts.count(StartClaim) == 0


def test_simultaneous_starts_create_one_job(starts):
    barrier = threading.Barrier(6)
    results = []

    def run():
        barrier.wait(10)
        results.append(starts.post(LINUX))

    threads = [threading.Thread(target=run) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert len(results) == 6
    assert {r.status_code for r in results} <= {200, 409}
    created = [r for r in results if r.get_json().get('idempotent_replay') is False]
    assert len(created) == 1
    assert starts.count(Task) == len(starts.enqueued) == 1
    assert starts.count(StartClaim) == 0


@pytest.mark.parametrize('path', [WINDOWS, LINUX, BULK])
def test_refused_start_can_be_retried_with_the_same_key(starts, path):
    def refuse():
        raise ValueError('Template is not ready.')

    starts.during_check = refuse
    assert starts.post(path).status_code == 400
    assert starts.count(StartClaim) == 0
    retry = starts.post(path)
    assert retry.status_code == 200
    assert retry.get_json()['idempotent_replay'] is False


def test_start_that_raises_releases_its_key(starts):
    def crash():
        raise RuntimeError('boom')

    starts.app.config['PROPAGATE_EXCEPTIONS'] = False
    try:
        starts.during_check = crash
        assert starts.post(LINUX).status_code == 500
    finally:
        starts.app.config['PROPAGATE_EXCEPTIONS'] = None
    assert starts.count(StartClaim) == 0
    assert starts.post(LINUX).status_code == 200


def test_killed_request_blocks_its_key_only_until_the_claim_expires(starts):
    # A killed worker never releases: leave its claim behind.
    with starts.app.app_context():
        assert start_claims.claim(start_claims.SINGLE, 'key-1') is True
    assert starts.post(LINUX).status_code == 409
    starts.expire_claims()
    assert starts.post(LINUX).status_code == 200
    assert starts.count(StartClaim) == 0


@pytest.mark.parametrize('path, jobs', [(WINDOWS, 1), (LINUX, 1), (BULK, 2)])
def test_start_that_outlives_its_claim_does_not_add_a_second_job(starts, path, jobs):
    retried = []

    def slow():
        starts.expire_claims()
        retried.append(starts.post(path))

    starts.during_check = slow
    slow_start = starts.post(path)
    assert retried[0].get_json()['idempotent_replay'] is False
    assert slow_start.status_code == 200
    assert slow_start.get_json()['idempotent_replay'] is True
    assert starts.count(Task) == len(starts.enqueued) == jobs


def test_slow_start_does_not_release_the_claim_of_its_retry(starts):
    def retry_takes_over():
        starts.expire_claims()
        with starts.app.app_context():
            assert start_claims.claim(start_claims.SINGLE, 'key-1') is True

    starts.during_check = retry_takes_over
    assert starts.post(LINUX).status_code == 409
    assert starts.count(Task) == 0
    assert starts.count(StartClaim) == 1


def test_dry_run_neither_claims_nor_waits(starts):
    seen = []

    def during_real_start():
        seen.append(starts.post(LINUX, query='?dry_run=true'))
        seen.append(starts.count(StartClaim))

    starts.during_check = during_real_start
    assert starts.post(LINUX).status_code == 200
    assert seen[0].get_json()['would_start'] is True
    assert seen[1] == 1  # the real start's own claim

    starts.during_check = lambda: seen.append(starts.count(StartClaim))
    assert starts.post(LINUX, key='key-2', query='?dry_run=true').status_code == 200
    assert seen[2] == 0


@pytest.mark.parametrize('path, tasks', [(LINUX, 2), (BULK, 4)])
def test_starts_without_a_key_do_not_claim(starts, path, tasks):
    seen = []

    def overlap():
        seen.append(starts.count(StartClaim))
        seen.append(starts.post(path, key=None).status_code)

    starts.during_check = overlap
    assert starts.post(path, key=None).status_code == 200
    assert seen == [0, 200]
    assert starts.count(Task) == tasks


def test_single_and_batch_keys_are_separate(starts):
    seen = []
    starts.during_check = lambda: seen.append(starts.post(BULK).status_code)
    assert starts.post(WINDOWS).status_code == 200
    assert seen == [200]


def test_same_key_in_another_workflow_waits_then_conflicts(starts):
    seen = []
    starts.during_check = lambda: seen.append(starts.post(LINUX))
    assert starts.post(WINDOWS).status_code == 200
    assert seen[0].status_code == 409 and seen[0].get_json()['in_progress'] is True
    later = starts.post(LINUX)
    assert later.status_code == 409 and 'in_progress' not in later.get_json()


def test_upgrade_creates_the_claim_table(app):
    from sqlalchemy import inspect

    from app.schema import ensure_task_schema

    with app.app_context():
        StartClaim.__table__.drop(db.engine)
        ensure_task_schema()
        assert 'start_claim' in inspect(db.engine).get_table_names()
