"""Progress page helpers: stages, elapsed time, result summary, template family."""

import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.job_view import (
    build_stages,
    elapsed_seconds,
    format_duration,
    job_view,
    result_summary,
    workflow_kind,
)
from app.proxmox import describe_windows_family

WIN11_OK = (
    'Sysprep workflow for SMKW12102159 completed. Verify: setup.done=ok; '
    'hostname=SMKW12102159 (ok); DHCP IP=192.168.124.39; domain[lab.test]: joined '
    '(lab.test, add-computer, host DC reachable, ou=(empty), secure channel ok via '
    '\\\\WIN-OP4EHT86289.lab.test)'
)
WIN11_SOFT_FAIL = (
    'Sysprep workflow for W25CN201831 completed. Verify: setup.done=ok; '
    'hostname=W25CN201831 (ok); DHCP IP=192.168.123.163; WARNING: domain join failed '
    '(guest setup marked domain-join-failed:not_an_ou); domain[lab.test]: not joined '
    '(workgroup/domain=WORKGROUP, add-computer, ou=CN=Computers,DC=lab,DC=test, class=not_an_ou)'
)
LINUX_OK = (
    'Linux cloud-init workflow for smk-lnx-1 completed. Verify: hostname smk-lnx-1; '
    'DHCP 192.168.124.40'
)


@pytest.mark.parametrize('name,kind', [
    ('Sysprep Workflow', 'windows'),
    ('Linux Cloud-Init Workflow', 'linux'),
    ('Appliance Workflow', 'appliance'),
    ('Something else', None),
    (None, None),
])
def test_workflow_kind(name, kind):
    assert workflow_kind(name) == kind


def _states(stages):
    return [s['state'] for s in stages]


def test_windows_stages_follow_progress():
    assert _states(build_stages('windows', 10, 'PROGRESS')) == [
        'active', 'pending', 'pending', 'pending', 'pending']
    # 60% is the readiness wait (pending reboot / TiWorker).
    stages = build_stages('windows', 60, 'PROGRESS')
    assert _states(stages) == ['done', 'active', 'pending', 'pending', 'pending']
    assert 'pending reboot' in stages[1]['hint']
    # 74/75% is the Store-app guard, 80/85% file writes.
    assert _states(build_stages('windows', 75, 'PROGRESS'))[2] == 'active'
    assert _states(build_stages('windows', 90, 'PROGRESS'))[3] == 'active'
    assert _states(build_stages('windows', 98, 'PROGRESS')) == [
        'done', 'done', 'done', 'done', 'active']


def test_finished_states():
    assert set(_states(build_stages('windows', 98, 'SUCCESS'))) == {'done'}
    assert _states(build_stages('windows', 80, 'FAILURE')) == [
        'done', 'done', 'failed', 'pending', 'pending']
    assert _states(build_stages('linux', 75, 'CANCELLED')) == [
        'done', 'done', 'failed', 'pending']


def test_unknown_kind_and_bad_progress():
    assert build_stages(None, 50, 'PROGRESS') == []
    assert _states(build_stages('linux', 'x', 'PENDING'))[0] == 'active'
    assert _states(build_stages('appliance', None, 'PENDING'))[0] == 'active'


def test_elapsed_running_and_finished():
    start = datetime(2026, 12, 10, 21, 0, 0)  # naive, as SQLite returns it
    now = datetime(2026, 12, 10, 21, 5, 30, tzinfo=timezone.utc)
    assert elapsed_seconds(start, start, 'PROGRESS', now=now) == 330
    done = start + timedelta(minutes=16, seconds=28)
    assert elapsed_seconds(start, done, 'SUCCESS', now=now + timedelta(hours=1)) == 988
    assert elapsed_seconds(None, None, 'PROGRESS') is None
    # Clock skew never yields a negative value.
    assert elapsed_seconds(start, start, 'PROGRESS', now=start - timedelta(seconds=5)) == 0


@pytest.mark.parametrize('secs,text', [
    (None, '—'), (0, '0:00'), (65, '1:05'), (988, '16:28'), (3725, '1:02:05')])
def test_format_duration(secs, text):
    assert format_duration(secs) == text


def test_summary_win11_join():
    s = result_summary(WIN11_OK, 'SUCCESS')
    assert s['outcome'] == 'success'
    assert s['headline'] == 'Sysprep workflow for SMKW12102159 completed.'
    assert [c['ok'] for c in s['checks']] == [True, True, True, True]
    assert s['checks'][2]['text'] == 'DHCP IP=192.168.124.39'
    assert s['domain'] == {
        'name': 'lab.test', 'joined': True,
        'dc': 'WIN-OP4EHT86289.lab.test', 'method': 'add-computer',
    }


def test_summary_soft_join_failure_is_a_warning():
    s = result_summary(WIN11_SOFT_FAIL, 'SUCCESS')
    assert s['outcome'] == 'warning'
    assert s['domain']['joined'] is False
    assert s['domain']['dc'] is None
    assert any(not c['ok'] for c in s['checks'])


def test_summary_linux_and_failure():
    s = result_summary(LINUX_OK, 'SUCCESS')
    assert s['outcome'] == 'success'
    assert s['domain'] is None
    assert [c['text'] for c in s['checks']] == ['hostname smk-lnx-1', 'DHCP 192.168.124.40']
    f = result_summary('An error occurred: QEMU guest agent is not running', 'FAILURE')
    assert f['outcome'] == 'failure'
    assert f['checks'] == []
    assert result_summary(None, 'CANCELLED')['outcome'] == 'cancelled'


def test_job_view_running_and_finished():
    start = datetime(2026, 12, 10, 21, 0, 0, tzinfo=timezone.utc)
    running = SimpleNamespace(name='Sysprep Workflow', progress=60, status='PROGRESS',
                              timestamp=start, updated_at=start, message='Windows pending reboot; waiting')
    v = job_view(running, now=start + timedelta(minutes=3))
    assert v['kind'] == 'windows'
    assert v['elapsed'] == '3:00'
    assert v['finished'] is False
    assert v['summary'] is None
    done = SimpleNamespace(name='Sysprep Workflow', progress=98, status='SUCCESS',
                           timestamp=start, updated_at=start + timedelta(seconds=988),
                           message=WIN11_OK)
    v = job_view(done)
    assert v['finished'] is True
    assert v['elapsed'] == '16:28'
    assert v['summary']['domain']['dc'] == 'WIN-OP4EHT86289.lab.test'


@pytest.mark.parametrize('name,tags,ostype,expected', [
    ('Win2022-temp', 'windowsserver2022', 'win10', ('server', 'tag')),
    ('WIn1125H2-1', 'windows11', 'win11', ('win11', 'tag')),
    ('server2025-gold', None, 'win11', ('server', 'name')),
    ('Win11-gold', '', 'win10', ('win11', 'name')),
    ('WIn11-sysprep', None, 'win11', ('win11', 'name')),
    ('golden', None, 'win11', ('win11', 'ostype')),
    ('golden', None, 'win10', ('win11', 'default')),
])
def test_describe_windows_family(name, tags, ostype, expected):
    assert describe_windows_family(name, tags, ostype) == expected


# --- routes / templates -------------------------------------------------------

def _csrf_token(html):
    m = re.search(rb'name="csrf_token" value="([^"]+)"', html) or \
        re.search(rb'name="csrf-token" content="([^"]+)"', html)
    return m.group(1).decode() if m else ''


def _login(client):
    token = _csrf_token(client.get('/login').data)
    client.post('/login', data={'password': 'changeme', 'csrf_token': token})


def test_task_status_includes_view(client, app):
    from app import db
    from app.models import Task

    with app.app_context():
        t = Task(id='11111111-2222-3333-4444-555555555555', name='Sysprep Workflow',
                 status='SUCCESS', progress=98, message=WIN11_OK, hostname='SMKW12102159',
                 result_vmid=135, result_ip_address='192.168.124.39')
        db.session.add(t)
        db.session.commit()
    _login(client)
    data = client.get('/task_status/11111111-2222-3333-4444-555555555555').get_json()
    assert data['status'] == 'SUCCESS'
    view = data['view']
    assert view['kind'] == 'windows'
    assert [s['state'] for s in view['stages']] == ['done'] * 5
    assert view['summary']['outcome'] == 'success'
    page = client.get('/workflow/11111111-2222-3333-4444-555555555555').data
    assert b'job-stages' in page
    assert b'result-card' in page
    assert b'SMKW12102159' in page


def test_index_shows_template_family(client, monkeypatch):
    monkeypatch.setattr('app.routes.get_template_vms', lambda: [
        {'vmid': 130, 'name': 'Win2022-temp', 'guestos_family': 'server', 'guestos_family_source': 'tag'},
        {'vmid': 122, 'name': 'WIn11-sysprep', 'guestos_family': 'win11', 'guestos_family_source': 'default'},
    ])
    monkeypatch.setattr('app.routes.get_linux_template_vms', lambda: [])
    _login(client)
    html = client.get('/').data
    assert b'Win2022-temp (130) \xc2\xb7 Windows Server' in html
    assert b'data-family-source="default"' in html
    assert b'template_family_hint' in html


class _EnabledOdj:
    name = 'test-odj'

    def enabled(self):
        return True

    def provision(self, data, hostname):
        return None


def test_sysprep_review_lists_next_steps_with_flags(client, app, monkeypatch):
    from app.extensions import registry

    monkeypatch.setattr('app.routes.get_network_bridges', lambda: [{'iface': 'vmbr0'}])
    monkeypatch.setattr('app.routes.require_sysprep_template', lambda vmid, **kw: 'win11')
    monkeypatch.setattr(registry, '_offline_join', _EnabledOdj())
    app.config.update(SYSPREP_APPX_GUARD=False, SYSPREP_READINESS='fixed')
    try:
        _login(client)
        token = _csrf_token(client.get('/').data)
        html = client.post('/sysprep_form', data={'template_vmid': '100', 'csrf_token': token}).data
    finally:
        app.config.update(SYSPREP_APPX_GUARD=True, SYSPREP_READINESS='probe')
    assert b'id="review-steps"' in html
    assert b'data-odj="true"' in html
    assert b'data-odj-required="false"' in html
    assert b'data-appx-guard="false"' in html
    assert b'data-readiness="fixed"' in html
    assert b'What happens next' in html


def test_join_summary_view_planned_path_and_notes():
    from app.task_options import join_summary_view

    v = join_summary_view(
        {'join_domain': True, 'domain_name': 'lab.test', 'host_dc_reachable': False},
        planned_method='add-computer',
    )
    assert v['lines'] == ['lab.test · Add-Computer after first boot (planned)']
    assert any('default computer container' in n for n in v['notes'])
    assert any('could not reach the DC' in n for n in v['notes'])

    recorded = join_summary_view(
        {'join_domain': True, 'domain_name': 'lab.test', 'domain_join_method': 'odj',
         'domain_ou': 'OU=Desktops,DC=lab,DC=test'},
        planned_method='add-computer',
    )
    assert recorded['lines'][0] == 'lab.test · Offline Domain Join during Sysprep'
    assert 'Target OU OU=Desktops,DC=lab,DC=test' in recorded['lines']
    assert recorded['notes'] == []

    bad_ou = join_summary_view(
        {'join_domain': True, 'domain_name': 'lab.test',
         'domain_ou': 'CN=Computers,DC=lab,DC=test'},
    )
    assert bad_ou['lines'][0] == 'lab.test'
    assert any(line.startswith('WARNING') for line in bad_ou['lines'])
    assert join_summary_view({'join_domain': False}) == {'lines': [], 'notes': []}


def test_workflow_page_join_row_tucks_notes_away(client, app):
    from app import db
    from app.models import Task
    from app.task_options import options_to_json

    tid = '22222222-3333-4444-5555-666666666666'
    with app.app_context():
        t = Task(id=tid, name='Sysprep Workflow', status='PROGRESS', progress=60,
                 message='Waiting', hostname='SMKW1',
                 options_json=options_to_json({'join_domain': True, 'domain_name': 'lab.test',
                                               'host_dc_reachable': False}))
        db.session.add(t)
        db.session.commit()
    _login(client)
    data = client.get(f'/task_status/{tid}').get_json()
    assert data['view']['join']['lines'] == ['lab.test · Add-Computer after first boot (planned)']
    page = client.get(f'/workflow/{tid}').get_data(as_text=True)
    assert 'lab.test · Add-Computer after first boot (planned)' in page
    assert 'path not recorded yet' not in page
    notes_at = page.index('id="join-summary-notes"')
    assert page.index('could not reach the DC') > notes_at


def test_result_card_domain_check_is_short_when_joined():
    from app.job_view import result_summary

    ok = result_summary(WIN11_OK, 'SUCCESS')
    texts = [c['text'] for c in ok['checks']]
    assert texts[-1] == (
        'Joined lab.test with Add-Computer, secure channel OK (WIN-OP4EHT86289.lab.test)'
    )
    assert all('ou=(empty)' not in t and 'host DC' not in t for t in texts)

    failed = result_summary(WIN11_SOFT_FAIL, 'SUCCESS')
    domain_rows = [c for c in failed['checks'] if c['text'].startswith('domain[')]
    assert domain_rows and not domain_rows[0]['ok']  # raw text kept as the diagnosis
