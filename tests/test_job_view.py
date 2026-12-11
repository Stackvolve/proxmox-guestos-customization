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


def test_sysprep_review_lists_next_steps_with_flags(client, app, monkeypatch):
    monkeypatch.setattr('app.routes.get_network_bridges', lambda: [{'iface': 'vmbr0'}])
    monkeypatch.setattr('app.routes.require_sysprep_template', lambda vmid, **kw: 'win11')
    app.config.update(DOMAIN_JOIN_ODJ=True, SYSPREP_APPX_GUARD=False, SYSPREP_READINESS='fixed')
    try:
        _login(client)
        token = _csrf_token(client.get('/').data)
        html = client.post('/sysprep_form', data={'template_vmid': '100', 'csrf_token': token}).data
    finally:
        app.config.update(DOMAIN_JOIN_ODJ=False, SYSPREP_APPX_GUARD=True, SYSPREP_READINESS='probe')
    assert b'id="review-steps"' in html
    assert b'data-odj="true"' in html
    assert b'data-appx-guard="false"' in html
    assert b'data-readiness="fixed"' in html
    assert b'What happens next' in html
