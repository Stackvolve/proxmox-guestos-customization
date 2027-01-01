"""A prepared offline domain join keeps the join password out of the VM."""
from __future__ import annotations

import base64
import re
import runpy
import uuid

import pytest

from app import db
from app.celery_app import sysprep_workflow_task
from app.extensions import OfflineJoinUnavailable, registry
from app.models import Task
from tests.test_sysprep_workflow_smoke import _patch_workflow_side_effects, _workflow_data

pytestmark = [pytest.mark.api, pytest.mark.usefixtures('domain_profiles_on')]

PASSWORD = 'J0in-Secret!äß'
BLOB = 'QUJDREVGRw=='


class Provider:
    name = 'test'

    def __init__(self, result=BLOB, on=True):
        self.result, self.on, self.calls = result, on, []

    def enabled(self):
        return self.on

    def provision(self, data, hostname):
        self.calls.append(hostname)
        assert data.get('domain_join_b64'), 'the provider needs the credentials'
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def holds_password(raw, depth=3):
    """True when ``raw`` contains the password, also inside nested Base64."""
    raw = raw if isinstance(raw, bytes) else str(raw).encode('utf-8')
    if any(PASSWORD.encode(enc) in raw for enc in ('utf-8', 'utf-16-le')):
        return True
    if b'J0in-Secret!' in raw:  # JSON writes the other letters as \\u00e4
        return True
    if not depth:
        return False
    for run in re.findall(rb'[A-Za-z0-9+/]{16,}={0,2}', raw):
        try:
            if holds_password(base64.b64decode(run + b'=' * (-len(run) % 4)), depth - 1):
                return True
        except ValueError:
            continue
    return False


@pytest.fixture
def build(app, monkeypatch):
    """Run one domain-join build; ``sent`` is everything that reached the VM."""
    import app.celery_app as ca
    import app.domain_guest_probe as probe
    import app.sysprep_render as render

    write_files, start_from_cd = ca._write_sysprep_files, ca._start_sysprep_from_cd
    calls = _patch_workflow_side_effects(monkeypatch)
    calls.update(sent=[], probes=0, network=0, after_network=None)

    def run_in_guest(_vmid, command, *_a, **_k):
        calls['sent'].append(command)
        return ''

    def write_to_guest(_vmid, raw, path, *_a, **_k):
        calls['sent'] += [raw, path]

    def network(_vmid, _data):
        calls['network'] += 1
        if calls['after_network']:
            calls['after_network']()
        return ''

    def ask_with_password(*_a, **_k):
        calls['probes'] += 1

    for module in (render, probe):
        monkeypatch.setattr(module, 'run_command_in_guest', run_in_guest)
        monkeypatch.setattr(module, 'write_file_to_guest', write_to_guest)
    monkeypatch.setattr(render, '_unlock_guest_path', lambda *_a, **_k: None)
    monkeypatch.setattr(ca, '_write_sysprep_files', write_files)
    monkeypatch.setattr(ca, '_start_sysprep_from_cd', start_from_cd)
    monkeypatch.setattr(probe, 'check_domain_network_in_guest', network)
    monkeypatch.setattr(probe, 'probe_domain_credentials_in_guest', ask_with_password)
    monkeypatch.setattr('app.domain_preflight.check_domain_join_preflight', lambda data: None)

    def run(provider=None, required=False, **overrides):
        monkeypatch.setattr(registry, '_offline_join', provider)
        monkeypatch.setitem(app.config, 'DOMAIN_JOIN_REQUIRE_OFFLINE', required)
        calls['task_id'] = task_id = str(uuid.uuid4())
        data = _workflow_data(**{
            'join_domain': True, 'domain_name': 'lab.test', 'domain_username': 'join@lab.test',
            'domain_password': PASSWORD, 'dns_servers': '192.0.2.1', **overrides})
        with app.app_context():
            db.session.add(Task(id=task_id, name='Sysprep Workflow', description='join',
                                hostname=data['hostname']))
            db.session.commit()
            sysprep_workflow_task.run(task_id, data)
            task = db.session.get(Task, task_id)
            return task.status, task.error_code, task.event_log or '', task.options()

    run.calls = calls
    return run


LEFTOVER = 'the computer account SMOKE01 was created for this build'


@pytest.mark.parametrize('required', [False, True])
def test_prepared_join_sends_no_password_to_the_vm(build, required):
    provider = Provider()
    status, _code, log, options = build(provider, required)
    assert status == 'SUCCESS'
    assert provider.calls == ['SMOKE01']
    assert build.calls['probes'] == 0 and build.calls['network'] == 1
    assert any(BLOB in str(sent) for sent in build.calls['sent'])
    assert any('SetupPs1B64' in str(sent) for sent in build.calls['sent'])
    assert not any(holds_password(sent) for sent in build.calls['sent'])
    assert options['domain_join_method'] == 'odj'
    assert PASSWORD not in log and LEFTOVER not in log


def test_prepared_join_puts_no_password_on_the_setup_cd(build, app, monkeypatch):
    import app.celery_app as ca

    on_cd = []

    def start(_cd, *files, data=None, **_k):
        from app.sysprep_render import _guest_files
        on_cd.extend(files)
        on_cd.extend(raw for _path, raw in _guest_files(files[0], files[2], data))
        on_cd.append(repr(data))

    monkeypatch.setattr(ca, 'wants_cd', lambda _data: True)
    monkeypatch.setattr(ca.SetupCd, 'prepare', lambda *_a: None)
    monkeypatch.setattr(ca.SetupCd, 'arm_key', lambda *_a: None)
    monkeypatch.setattr(ca, '_start_sysprep_from_cd', start)
    assert build(Provider())[0] == 'SUCCESS'
    assert on_cd and not any(holds_password(item) for item in on_cd)


@pytest.mark.parametrize('result, reason', [
    (None, 'the worker log has the details'),
    (RuntimeError(f'boom {PASSWORD}'), 'the worker log has the details'),
    (OfflineJoinUnavailable('no domain controller answered.'), 'no domain controller answered.'),
])
def test_without_a_prepared_join_the_password_is_used_or_the_build_stops(build, result, reason):
    status, _code, log, options = build(Provider(result))
    assert status == 'SUCCESS'
    assert build.calls['probes'] == 1
    assert options['domain_join_method'] == 'add-computer'
    assert f'could not be prepared: {reason.rstrip(".")}. The VM joins with the password' in log
    # Also proves that the search above would find a password.
    assert any(holds_password(sent) for sent in build.calls['sent'])

    build.calls['sent'].clear()
    status, code, log, options = build(Provider(result), required=True)
    assert (status, code) == ('FAILURE', 'offline_join_required')
    assert build.calls['probes'] == 1  # still the one from before
    assert build.calls['sent'] == []
    assert reason in log and 'DOMAIN_JOIN_REQUIRE_OFFLINE' in log
    assert PASSWORD not in log and LEFTOVER not in log


@pytest.mark.parametrize('provider', [None, Provider(on=False, result=None)])
def test_community_builds_do_not_change(build, provider):
    status, _code, log, options = build(provider)
    assert status == 'SUCCESS'
    assert build.calls['probes'] == 1 and build.calls['network'] == 0
    assert options['domain_join_method'] == 'add-computer'
    assert 'late Add-Computer after OOBE' in log
    assert 'offline domain join' not in log.lower()


@pytest.mark.parametrize('provider', [None, Provider(on=False)])
def test_queued_build_is_refused_before_cloning(build, provider):
    """The provider can go away (for example at a restart) while the job waits."""
    status, code, _log, _options = build(provider, required=True)
    assert (status, code) == ('FAILURE', 'offline_join_required')
    assert build.calls['clone'] == 0
    assert build(provider, required=True, join_domain=False)[0] == 'SUCCESS'


def test_cancel_before_the_account_is_created(build, app):
    def cancel():
        db.session.get(Task, build.calls['task_id']).status = 'CANCELLED'
        db.session.commit()

    build.calls['after_network'] = cancel
    provider = Provider()
    status, _code, log, _options = build(provider)
    assert status == 'CANCELLED'
    assert provider.calls == [] and build.calls['sent'] == []
    assert LEFTOVER not in log


def test_cancel_after_the_account_is_created_names_it(build):
    provider = Provider()
    create = provider.provision

    def create_then_cancel(data, hostname):
        blob = create(data, hostname)
        db.session.get(Task, build.calls['task_id']).status = 'CANCELLED'
        db.session.commit()
        return blob

    provider.provision = create_then_cancel
    status, _code, log, _options = build(provider)
    assert status == 'CANCELLED'
    assert log.count(LEFTOVER) == 1


@pytest.mark.parametrize('provider, named', [(Provider(), 1), (None, 0)])
def test_failed_build_names_the_account_it_leaves_in_ad(build, provider, named):
    build.calls['power_cycle_failures'] = ['Sysprep failed in guest (setuperr.log): x']
    build.calls['remediate_result'] = ([], [], [])
    status, code, log, _options = build(provider)
    assert (status, code) == ('FAILURE', 'sysprep_guest_failed')
    assert log.count(LEFTOVER) == named


def test_lost_job_names_the_account_it_leaves_in_ad(app):
    from app.task_janitor import _close_as_stale

    with app.app_context():
        tasks = [Task(id=str(uuid.uuid4()), name='Sysprep Workflow', description='x', status='PROGRESS',
                      hostname='SMOKE01', options_json=f'{{"domain_join_method":"{method}"}}')
                 for method in ('odj', 'add-computer')]
        db.session.add_all(tasks)
        db.session.commit()
        _close_as_stale(tasks, 'worker gone')
        assert [LEFTOVER in task.event_log for task in tasks] == [True, False]


def test_the_request_cannot_choose_the_join_method(build):
    _status, _code, log, options = build(domain_join_method='odj')
    assert options['domain_join_method'] == 'add-computer'
    assert LEFTOVER not in log


def _render(app, offline):
    from app.sysprep_render import (
        _prepare_domain_join, _render_sysprep_files, _validate_sysprep_network, use_offline_join)

    data = _workflow_data(join_domain=True, domain_name='lab.test', domain_username='join@lab.test',
                          domain_password=PASSWORD, domain_ou='OU=PCs,DC=lab,DC=test')
    with app.app_context():
        _validate_sysprep_network(data)
        _prepare_domain_join(data)
        if offline:
            use_offline_join(data, BLOB)
        return [raw.decode('utf-8-sig') for raw in _render_sysprep_files(data)]


def test_offline_script_only_checks_the_membership(app):
    xml, ps1, cmd = _render(app, offline=True)
    assert f'<AccountData>{BLOB}</AccountData>' in xml
    assert not any(holds_password(text) for text in (xml, ps1, cmd))
    assert 'join@lab.test' not in ps1
    assert 'Add-Computer -DomainName' not in ps1 and 'PSCredential' not in ps1
    assert "'offline_join: Windows did not join the domain during Sysprep.'" in ps1
    # A failed join must not end in the page file restart, which would report "ok".
    assert 'elseif ($false -and $pagefileLetter)' in ps1
    assert '-Detail ("domain-join-failed:" + $joinClass)' in ps1

    _xml, late, _cmd = _render(app, offline=False)
    assert 'Add-Computer -DomainName' in late and 'offline_join' not in late
    assert '} elseif ($pagefileLetter) {' in late and holds_password(late)


@pytest.mark.parametrize('answer, expected', [
    ('GUESTOS_DCNET ok', ''),
    ('GUESTOS_DCNET noip', 'no address yet'),
    ('GUESTOS_DCNET unreachable 192.0.2.9', 'WARNING: AD: the VM cannot reach'),
    ('', ''),
    (RuntimeError('agent gone'), ''),
])
def test_network_check_warns_and_never_fails(app, monkeypatch, answer, expected):
    import app.domain_guest_probe as probe

    sent = []

    def run(_vmid, command, **_k):
        sent.append(command)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(probe, 'run_command_in_guest', run)
    data = {'domain_name': 'lab.test', 'dns_servers': '192.0.2.1', 'domain_password': PASSWORD}
    with app.app_context():
        warning = probe.check_domain_network_in_guest(9055, data)
        assert (expected in warning) if expected else warning == ''
        script = base64.b64decode(sent[0].split()[-1]).decode('utf-16-le')
        assert "'192.0.2.1,lab.test'" in script and PASSWORD not in script
        monkeypatch.setitem(app.config, 'DOMAIN_JOIN_CRED_PROBE', False)
        assert probe.check_domain_network_in_guest(9055, data) == ''
    assert len(sent) == 1


@pytest.mark.parametrize('bulk', [False, True])
def test_start_is_refused_when_only_the_password_could_join(client, app, monkeypatch, bulk):
    app.config['API_TOKENS'] = frozenset({'join-token'})
    monkeypatch.setitem(app.config, 'DOMAIN_JOIN_REQUIRE_OFFLINE', True)
    monkeypatch.setattr(registry, '_offline_join', None)
    for name in ('require_sysprep_template', 'classify_windows_guest_family', 'require_windows_guest'):
        monkeypatch.setattr(f'app.routes.{name}', lambda vmid, **kw: 'win11')
    started = []

    class _Workflow:
        apply_async = staticmethod(lambda *a, **k: started.append(a))

    monkeypatch.setattr('app.routes.sysprep_workflow_task', _Workflow)
    shared = _workflow_data(join_domain=True, domain_name='lab.test', domain_username='join@lab.test',
                            domain_password=PASSWORD, use_domain_profile_credentials=False,
                            dns_servers='192.0.2.1')
    url = '/start_sysprep_workflow'
    if bulk:
        shared.pop('hostname')
        shared, url = {'shared': shared, 'items': [{'hostname': 'A1'}, {'hostname': 'A2'}]}, '/start_sysprep_bulk_workflow'
    for dry_run in (True, False):
        resp = client.post(url, json={**shared, 'dry_run': dry_run},
                           headers={'Authorization': 'Bearer join-token'})
        assert resp.status_code == 400, resp.get_json()
        assert 'DOMAIN_JOIN_REQUIRE_OFFLINE' in resp.get_json()['error']
        assert 'join_domain' in resp.get_json()['errors']
    assert started == []


@pytest.fixture
def start(client, app, monkeypatch):
    """Dry-run a start with a domain join; returns the status and the answer."""
    app.config['API_TOKENS'] = frozenset({'join-token'})
    for name in ('require_sysprep_template', 'classify_windows_guest_family', 'require_windows_guest'):
        monkeypatch.setattr(f'app.routes.{name}', lambda vmid, **kw: 'win11')
    monkeypatch.setattr('app.routes._admit_resource_and_quota', lambda *a, **k: (True, [], 'win11', {}))
    monkeypatch.setattr('app.routes._admit_domain_directory_checks', lambda data: None)
    monkeypatch.setattr('app.domain_preflight._tcp_reachable', lambda *a, **k: True)
    monkeypatch.setitem(app.config, 'DOMAIN_PROFILES', {
        name: {'domain_name': 'lab.test', 'domain_username': 'join@lab.test', 'domain_password': PASSWORD,
               'dns_servers': dns} for name, dns in (('Lab', '192.0.2.1'), ('NoDns', ''))})

    def run(items=None, provider=None, **fields):
        monkeypatch.setattr(registry, '_offline_join', provider or Provider())
        data = _workflow_data(**{
            'join_domain': True, 'domain_name': 'lab.test', 'domain_username': 'join@lab.test',
            'domain_password': PASSWORD, 'use_domain_profile_credentials': False, 'dns_servers': '', **fields})
        url = '/start_sysprep_workflow'
        if items:
            data.pop('hostname')
            data, url = {'shared': data, 'items': items}, '/start_sysprep_bulk_workflow'
        resp = client.post(url, json={**data, 'dry_run': True}, headers={'Authorization': 'Bearer join-token'})
        return resp.status_code, resp.get_json()

    return run


@pytest.fixture
def unresolvable(monkeypatch):
    def fail(*_a, **_k):
        raise OSError('no such name')

    monkeypatch.setattr('app.domain_preflight.socket.getaddrinfo', fail)


@pytest.mark.parametrize('items', [None, [{'hostname': 'A1'}, {'hostname': 'A2', 'dns_servers': '192.0.2.1'}]])
def test_offline_join_needs_dns_servers(start, items):
    # GuestOS may well resolve the name itself; with typed credentials the field is required anyway.
    status, answer = start(items)
    assert status == 400, answer
    assert 'DNS servers are required for the Offline Domain Join' in answer['errors']['dns_servers']
    status, answer = start(items, dns_servers='not-an-ip')
    assert status == 400 and 'required' not in answer['errors']['dns_servers']
    assert start(items, dns_servers='192.0.2.1')[0] == 200


def test_every_bulk_item_may_bring_its_own_dns_servers(start):
    own = {'dns_servers': '192.0.2.1'}
    status, answer = start([{'hostname': 'A1', **own}, {'hostname': 'A2', **own}])
    assert status == 200 and [r['would_start'] for r in answer['items']] == [True, True], answer


def test_dns_servers_stay_optional_without_an_offline_join(start, unresolvable):
    assert start(provider=Provider(on=False))[0] == 200
    assert start(join_domain=False)[0] == 200


@pytest.mark.parametrize('items', [None, [{'hostname': 'A1'}]])
def test_the_dns_servers_of_a_profile_count(start, unresolvable, items):
    profile = {'use_domain_profile_credentials': True}
    assert start(items, domain_profile='Lab', **profile)[0] == 200
    # Typed servers are never used with the password of a profile, so they do not help.
    status, answer = start(items, domain_profile='NoDns', dns_servers='192.0.2.1', **profile)
    assert status == 400 and "'NoDns' has no DNS servers" in answer['errors']['dns_servers'], answer


def test_a_profile_without_dns_servers_is_fine_when_guestos_resolves_the_domain(start, monkeypatch):
    monkeypatch.setattr('app.domain_preflight.socket.getaddrinfo',
                        lambda *a, **k: [(2, 1, 6, '', ('192.0.2.1', 0))])
    assert start(domain_profile='NoDns', use_domain_profile_credentials=True)[0] == 200


@pytest.mark.parametrize('value, on', [
    (None, False), ('', False), ('false', False), ('No', False), ('0', False), ('off', False),
    ('true', True), (' True ', True), ('on', True), ('1', True), ('ture', True),
])
def test_a_typo_in_the_setting_does_not_let_the_password_through(monkeypatch, value, on):
    monkeypatch.setattr('dotenv.load_dotenv', lambda *_a, **_k: False)
    if value is None:
        monkeypatch.delenv('DOMAIN_JOIN_REQUIRE_OFFLINE', raising=False)
    else:
        monkeypatch.setenv('DOMAIN_JOIN_REQUIRE_OFFLINE', value)
    assert runpy.run_path('config.py')['DOMAIN_JOIN_REQUIRE_OFFLINE'] is on
