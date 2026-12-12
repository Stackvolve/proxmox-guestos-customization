"""GuestOS MCP server (integrations/mcp) with the HTTP layer mocked.

Most tests use a fake transport; the last ones route the MCP client into the
Flask test client so the tools run against the real routes (Celery and
Proxmox still mocked, nothing is cloned).
"""
from __future__ import annotations

import io
import json
import os
import sys
import urllib.parse

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), 'integrations', 'mcp'))

from guestos_mcp import results  # noqa: E402
from guestos_mcp.client import (  # noqa: E402
    ConfigError,
    GuestOSClient,
    GuestOSError,
    Settings,
)
from guestos_mcp.server import Server  # noqa: E402
from guestos_mcp.tools import (  # noqa: E402
    TOOLS,
    ToolContext,
    ToolError,
    check_args,
    run_tool,
    tools_for,
)

TOKEN = 'mcp-test-token-123'


class FakeTransport:
    """Maps (METHOD, path) to (status, json body) or a callable."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        parsed = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        payload = json.loads(body) if body else None
        self.calls.append({'method': method, 'path': parsed.path, 'query': query,
                           'headers': headers, 'body': payload})
        route = self.routes.get((method, parsed.path))
        if route is None:
            return 404, b'<html>not found</html>'
        if callable(route):
            route = route(query, payload)
        status, data = route
        return status, json.dumps(data).encode()

    def posts(self):
        return [c for c in self.calls if c['method'] == 'POST']


def _settings(**kw):
    base = dict(base_url='https://guestos.test', token=TOKEN)
    base.update(kw)
    return Settings(**base)


def _ctx(routes=None, read_only=False, **kw):
    transport = FakeTransport(routes)
    client = GuestOSClient(_settings(read_only=read_only), transport=transport)
    progress = []
    ctx = ToolContext(
        client=client,
        progress=lambda p, t, m: progress.append((p, t, m)),
        sleep=lambda s: None,
        new_request_id=lambda: 'mcp-fixed-id',
        **kw,
    )
    return ctx, transport, progress


WIN_TEMPLATES = {'templates': [
    {'vmid': 100, 'name': 'win11-golden', 'os_family': 'windows', 'windows_family': 'win11',
     'bulk_allowed': True},
    {'vmid': 101, 'name': 'srv2022', 'os_family': 'windows', 'windows_family': 'server',
     'bulk_allowed': False},
]}
LINUX_TEMPLATES = {'templates': [{'vmid': 102, 'name': 'ubuntu', 'os_family': 'linux'}]}
LIMITS = {'family': 'win11', 'max_cores': 8, 'max_ram_mb': 65536, 'daily_remaining': 5,
          'inflight_global': 0, 'inflight_global_max': 10, 'bulk_max_items': 10,
          'bulk_allowed': True, 'storage': {'level': 'ok'}}
SPECS = {'specs': [
    {'id': 7, 'name': 'win11-lab', 'payload': {'admin_secret': 'lab-default', 'cores': 4,
                                               'ram': 8192, 'domain_profile': 'lab',
                                               'join_domain': True}},
    {'id': 8, 'name': 'no-secret', 'payload': {'cores': 2, 'ram': 4096}},
]}


def _templates_route(query, body):
    fam = query.get('os_family')
    return 200, LINUX_TEMPLATES if fam == 'linux' else WIN_TEMPLATES


def _base_routes(extra=None):
    routes = {
        ('GET', '/api/admin_secrets'): (200, {'admin_secrets': ['lab-default'], 'count': 1}),
        ('GET', '/api/templates'): _templates_route,
        ('GET', '/api/provision_limits'): (200, LIMITS),
        ('GET', '/api/specs'): (200, SPECS),
        ('GET', '/api/domain_profiles'): (200, {'domain_profiles': [{'name': 'lab'}]}),
        ('POST', '/start_sysprep_workflow'): lambda q, b: (
            200, {'task_id': 't-1', 'request_id': b['request_id'], 'idempotent_replay': False}),
        ('POST', '/start_linux_cloudinit_workflow'): lambda q, b: (
            200, {'task_id': 't-2', 'request_id': b['request_id'], 'idempotent_replay': False}),
        ('POST', '/start_sysprep_bulk_workflow'): lambda q, b: (
            200, {'batch_id': 'b-1', 'request_id': b['request_id'], 'accepted_count': 2,
                  'rejected_count': 0, 'task_ids': ['t-a', 't-b'], 'idempotent_replay': False}),
    }
    routes.update(extra or {})
    return routes


# --- settings & client ----------------------------------------------------------

def test_settings_from_env_requires_url_and_token(tmp_path):
    with pytest.raises(ConfigError):
        Settings.from_env({})
    with pytest.raises(ConfigError):
        Settings.from_env({'GUESTOS_URL': 'guestos.lab', 'GUESTOS_API_TOKEN': 'x'})
    with pytest.raises(ConfigError):
        Settings.from_env({'GUESTOS_URL': 'https://g.lab'})
    token_file = tmp_path / 'token'
    token_file.write_text(TOKEN + '\n')
    s = Settings.from_env({
        'GUESTOS_URL': 'https://g.lab/',
        'GUESTOS_API_TOKEN_FILE': str(token_file),
        'GUESTOS_VERIFY_TLS': 'false',
        'GUESTOS_TIMEOUT': '12',
        'GUESTOS_MCP_READ_ONLY': 'yes',
    })
    assert s.base_url == 'https://g.lab'
    assert s.token == TOKEN
    assert s.verify_tls is False
    assert s.timeout == 12.0
    assert s.read_only is True
    defaults = Settings.from_env({'GUESTOS_URL': 'http://g', 'GUESTOS_API_TOKEN': 't'})
    assert defaults.verify_tls is True and defaults.read_only is False


def test_settings_missing_token_file():
    with pytest.raises(ConfigError):
        Settings.from_env({'GUESTOS_URL': 'https://g', 'GUESTOS_API_TOKEN_FILE': '/nope/x'})


def test_client_sends_bearer_and_params():
    transport = FakeTransport({('GET', '/api/tasks'): (200, {'tasks': []})})
    client = GuestOSClient(_settings(), transport=transport)
    client.get('/api/tasks', {'running': True, 'status': None, 'limit': 5})
    call = transport.calls[0]
    assert call['headers']['Authorization'] == f'Bearer {TOKEN}'
    assert call['query'] == {'running': 'true', 'limit': '5'}


def test_client_errors_do_not_leak_token():
    transport = FakeTransport({
        ('GET', '/a'): (401, {'error': 'Unauthorized'}),
        ('GET', '/b'): (400, {'error': 'bad hostname', 'errors': {'hostname': 'x'}}),
    })
    client = GuestOSClient(_settings(), transport=transport)
    with pytest.raises(GuestOSError) as e401:
        client.get('/a')
    assert e401.value.status == 401 and TOKEN not in str(e401.value)
    with pytest.raises(GuestOSError) as e400:
        client.get('/b')
    assert str(e400.value) == 'bad hostname'
    assert e400.value.as_dict()['errors'] == {'hostname': 'x'}
    with pytest.raises(GuestOSError) as e404:
        client.get('/missing')
    assert 'older' in str(e404.value)


def test_client_network_error():
    def boom(*a):
        raise OSError('connection refused')
    client = GuestOSClient(_settings(), transport=boom)
    with pytest.raises(GuestOSError) as err:
        client.get('/api/version')
    assert 'Cannot reach GuestOS' in str(err.value)
    assert err.value.status == 0


# --- argument checks -------------------------------------------------------------

@pytest.mark.parametrize('key', ['administrator_password', 'domain_password', 'cipassword',
                                 'domain_username', 'Password'])
def test_password_arguments_are_refused(key):
    ctx, transport, _ = _ctx(_base_routes())
    with pytest.raises(ToolError) as err:
        run_tool(ctx, 'guestos_start_windows', {'template_vmid': 100, 'hostname': 'A', key: 'x'})
    assert 'never accepts passwords' in str(err.value)
    assert transport.calls == []


def test_password_refused_inside_batch_items_and_shared():
    ctx, transport, _ = _ctx(_base_routes())
    with pytest.raises(ToolError):
        run_tool(ctx, 'guestos_start_windows_batch', {
            'shared': {'template_vmid': 100}, 'items': [{'hostname': 'A', 'password': 'x'}]})
    with pytest.raises(ToolError):
        run_tool(ctx, 'guestos_start_windows_batch', {
            'shared': {'template_vmid': 100, 'domain_password': 'x'}, 'items': [{'hostname': 'A'}]})
    assert transport.calls == []


def test_check_args_types_and_unknown_keys():
    schema = next(t for t in TOOLS if t.name == 'guestos_start_windows').input_schema
    with pytest.raises(ToolError, match='not a known argument'):
        check_args(schema, {'template_vmid': 1, 'hostname': 'A', 'colour': 'red'})
    with pytest.raises(ToolError, match='must be integer'):
        check_args(schema, {'template_vmid': True, 'hostname': 'A'})
    with pytest.raises(ToolError, match='must be integer'):
        check_args(schema, {'template_vmid': '100', 'hostname': 'A'})
    with pytest.raises(ToolError, match='required'):
        check_args(schema, {'template_vmid': 100})
    with pytest.raises(ToolError, match='one of'):
        check_args(schema, {'template_vmid': 100, 'hostname': 'A', 'network_mode': 'pppoe'})
    with pytest.raises(ToolError, match='<= 4094'):
        check_args(schema, {'template_vmid': 100, 'hostname': 'A', 'vlan': 5000})


def test_no_tool_schema_has_a_password_field():
    def walk(schema):
        for key, sub in (schema.get('properties') or {}).items():
            assert 'password' not in key.lower()
            walk(sub)
        if 'items' in schema:
            walk(schema['items'])
    for tool in TOOLS:
        walk(tool.input_schema)
        assert tool.definition()['annotations']['destructiveHint'] is False


def test_unknown_tool():
    ctx, _, _ = _ctx()
    with pytest.raises(ToolError, match='Unknown tool'):
        run_tool(ctx, 'guestos_delete_vm', {})


# --- read tools -------------------------------------------------------------------

def test_list_templates_passes_filters():
    ctx, transport, _ = _ctx(_base_routes())
    body = run_tool(ctx, 'guestos_list_templates', {'os_family': 'linux', 'remote_id': 'lab'})
    assert body == LINUX_TEMPLATES
    assert transport.calls[0]['query'] == {'os_family': 'linux', 'remote_id': 'lab'}


def test_list_presets_tolerates_old_server():
    routes = _base_routes()
    del routes[('GET', '/api/domain_profiles')]
    del routes[('GET', '/api/admin_secrets')]
    ctx, _, _ = _ctx(routes)
    out = run_tool(ctx, 'guestos_list_presets', {})
    assert out['specs'] == SPECS['specs']
    assert 'unavailable' in out['domain_profiles']
    assert 'unavailable' in out['admin_secrets']


def test_server_info_reports_degraded_health():
    ctx, _, _ = _ctx({
        ('GET', '/api/version'): (200, {'version': '2.9.0'}),
        ('GET', '/api/health'): (503, {'status': 'degraded', 'checks': {'verify_worker': 'error'}}),
        ('GET', '/api/metrics'): (200, {'tasks': {'inflight': 2}}),
    })
    out = run_tool(ctx, 'guestos_server_info', {})
    assert out['health']['status'] == 'degraded'
    assert out['tasks'] == {'inflight': 2}
    assert out['version']['version'] == '2.9.0'


def test_list_jobs_uses_all_kinds_and_filters_hostname():
    ctx, transport, _ = _ctx({('GET', '/api/tasks'): (200, {'tasks': [
        {'id': '1', 'name': 'Sysprep Workflow', 'hostname': 'WEB01', 'status': 'SUCCESS'},
        {'id': '2', 'name': 'Linux Cloud-Init Workflow', 'hostname': 'db01', 'status': 'PROGRESS'},
    ], 'total': 2})})
    out = run_tool(ctx, 'guestos_list_jobs', {'hostname': 'web01', 'running_only': True})
    assert [j['task_id'] for j in out['jobs']] == ['1']
    assert out['jobs'][0]['workflow'] == 'windows'
    assert transport.calls[0]['query']['kind'] == 'all'
    assert transport.calls[0]['query']['running'] == 'true'


def test_get_job_not_found():
    ctx, _, _ = _ctx({('GET', '/task_status/nope'): (404, {'error': 'Task not found'})})
    with pytest.raises(ToolError, match='No GuestOS job'):
        run_tool(ctx, 'guestos_get_job', {'task_id': 'nope'})


def test_get_batch_compacts_tasks():
    ctx, _, _ = _ctx({('GET', '/api/batches/b-1'): (200, {
        'id': 'b-1', 'status': 'RUNNING',
        'tasks': [{'id': 't', 'name': 'Sysprep Workflow', 'event_log': 'long'}]})})
    out = run_tool(ctx, 'guestos_get_batch', {'batch_id': 'b-1'})
    assert out['tasks'][0]['task_id'] == 't'
    assert 'event_log' not in out['tasks'][0]


# --- Windows start -----------------------------------------------------------------

WIN_ARGS = {'template_vmid': 100, 'hostname': 'WEB01', 'cores': 2, 'ram': 4096,
            'network_mode': 'dhcp', 'admin_secret': 'lab-default'}


def test_windows_preview_creates_nothing():
    ctx, transport, _ = _ctx(_base_routes())
    out = run_tool(ctx, 'guestos_start_windows', dict(WIN_ARGS))
    assert out['preview'] is True and out['created'] is False
    assert out['request_id'] == 'mcp-fixed-id'
    assert out['template']['vmid'] == 100
    assert "lab-default" in out['admin_password']
    assert out['request_body']['hostname'] == 'WEB01'
    assert 'confirmed=true' in out['next_step']
    assert transport.posts() == []


def test_windows_confirmed_requires_request_id():
    ctx, transport, _ = _ctx(_base_routes())
    with pytest.raises(ToolError, match='request_id'):
        run_tool(ctx, 'guestos_start_windows', dict(WIN_ARGS, confirmed=True))
    assert transport.posts() == []


def test_windows_confirmed_posts_with_idempotency_key():
    ctx, transport, _ = _ctx(_base_routes())
    out = run_tool(ctx, 'guestos_start_windows',
                   dict(WIN_ARGS, confirmed=True, request_id='mcp-fixed-id'))
    assert out['created'] is True and out['task_id'] == 't-1'
    post = transport.posts()[0]
    assert post['path'] == '/start_sysprep_workflow'
    assert post['headers']['Idempotency-Key'] == 'mcp-fixed-id'
    assert post['body']['request_id'] == 'mcp-fixed-id'
    assert post['body']['admin_secret'] == 'lab-default'
    assert not any('password' in k for k in post['body'])
    assert 'confirmed' not in post['body']


def test_windows_replay_reports_no_new_vm():
    routes = _base_routes({('POST', '/start_sysprep_workflow'): (200, {
        'task_id': 't-old', 'request_id': 'r1', 'idempotent_replay': True, 'status': 'SUCCESS'})})
    ctx, _, _ = _ctx(routes)
    out = run_tool(ctx, 'guestos_start_windows', dict(WIN_ARGS, confirmed=True, request_id='r1'))
    assert out['created'] is False and out['idempotent_replay'] is True
    assert out['task_id'] == 't-old'
    assert 'no new VM' in out['note']


def test_windows_refused_on_server_without_admin_secret_support():
    routes = _base_routes()
    del routes[('GET', '/api/admin_secrets')]
    ctx, transport, _ = _ctx(routes)
    with pytest.raises(ToolError, match='blank local'):
        run_tool(ctx, 'guestos_start_windows', dict(WIN_ARGS, confirmed=True, request_id='r'))
    assert transport.posts() == []


def test_windows_needs_admin_secret_from_args_or_spec():
    ctx, transport, _ = _ctx(_base_routes())
    args = {k: v for k, v in WIN_ARGS.items() if k != 'admin_secret'}
    with pytest.raises(ToolError, match='No admin_secret'):
        run_tool(ctx, 'guestos_start_windows', args)
    with pytest.raises(ToolError, match='No admin_secret'):
        run_tool(ctx, 'guestos_start_windows', dict(args, spec_name='no-secret'))
    out = run_tool(ctx, 'guestos_start_windows', dict(args, spec_id=7))
    assert "spec 'win11-lab'" in out['admin_password']
    assert out['request_body']['use_domain_profile_credentials'] is True
    with pytest.raises(ToolError, match='not configured'):
        run_tool(ctx, 'guestos_start_windows', dict(args, admin_secret='other'))
    assert transport.posts() == []


def test_windows_join_requires_profile():
    ctx, _, _ = _ctx(_base_routes())
    with pytest.raises(ToolError, match='domain_profile'):
        run_tool(ctx, 'guestos_start_windows', dict(WIN_ARGS, join_domain=True))
    out = run_tool(ctx, 'guestos_start_windows',
                   dict(WIN_ARGS, join_domain=True, domain_profile='lab'))
    assert out['request_body']['use_domain_profile_credentials'] is True


def test_windows_unknown_template_and_spec():
    ctx, _, _ = _ctx(_base_routes())
    with pytest.raises(ToolError, match='not a windows template'):
        run_tool(ctx, 'guestos_start_windows', dict(WIN_ARGS, template_vmid=999))
    with pytest.raises(ToolError, match='not found'):
        run_tool(ctx, 'guestos_start_windows', dict(WIN_ARGS, spec_name='ghost'))


def test_windows_preview_warns_about_limits():
    limits = dict(LIMITS, daily_remaining=0, inflight_global=10,
                  storage={'level': 'block', 'message': 'local-lvm 91% used'})
    ctx, _, _ = _ctx(_base_routes({('GET', '/api/provision_limits'): (200, limits)}))
    out = run_tool(ctx, 'guestos_start_windows', dict(WIN_ARGS, cores=16))
    text = ' '.join(out['warnings'])
    assert 'quota' in text and 'running' in text and '91%' in text and 'cores 16' in text


def test_read_only_mode_hides_and_refuses_start_tools():
    names = {t.name for t in tools_for(read_only=True)}
    assert 'guestos_start_windows' not in names
    assert 'guestos_wait_for_job' in names
    ctx, transport, _ = _ctx(_base_routes(), read_only=True)
    with pytest.raises(ToolError, match='Unknown tool'):
        run_tool(ctx, 'guestos_start_windows', dict(WIN_ARGS))
    assert transport.posts() == []


# --- Linux and batch ---------------------------------------------------------------

LINUX_ARGS = {'template_vmid': 102, 'hostname': 'db01', 'cores': 2, 'ram': 2048}


def test_linux_preview_and_confirm():
    ctx, transport, _ = _ctx(_base_routes())
    preview = run_tool(ctx, 'guestos_start_linux', dict(LINUX_ARGS))
    assert preview['preview'] is True
    assert any('sshkeys' in w for w in preview['warnings'])
    out = run_tool(ctx, 'guestos_start_linux', dict(LINUX_ARGS, sshkeys='ssh-ed25519 AAA',
                                                     confirmed=True, request_id='lin-1'))
    assert out['task_id'] == 't-2'
    assert transport.posts()[0]['body']['sshkeys'] == 'ssh-ed25519 AAA'


def test_linux_rejects_windows_template():
    ctx, _, _ = _ctx(_base_routes())
    with pytest.raises(ToolError, match='not a linux template'):
        run_tool(ctx, 'guestos_start_linux', dict(LINUX_ARGS, template_vmid=100))


def test_batch_preview_and_confirm():
    ctx, transport, _ = _ctx(_base_routes())
    args = {'shared': {'template_vmid': 100, 'spec_id': 7},
            'items': [{'hostname': 'PC01'}, {'hostname': 'PC02', 'ip_address': '10.0.0.2'}]}
    preview = run_tool(ctx, 'guestos_start_windows_batch', args)
    assert preview['request_body']['items'][1]['ip_address'] == '10.0.0.2'
    assert preview['warnings'] == []
    out = run_tool(ctx, 'guestos_start_windows_batch', dict(args, confirmed=True, request_id='b-req'))
    assert out['batch_id'] == 'b-1' and out['task_ids'] == ['t-a', 't-b']
    post = transport.posts()[0]
    assert post['body']['request_id'] == 'b-req'
    assert post['headers']['Idempotency-Key'] == 'b-req'


def test_batch_checks():
    ctx, _, _ = _ctx(_base_routes({('GET', '/api/provision_limits'): (
        200, dict(LIMITS, bulk_max_items=1, bulk_allowed=False))}))
    with pytest.raises(ToolError, match='Duplicate'):
        run_tool(ctx, 'guestos_start_windows_batch', {
            'shared': {'template_vmid': 100, 'admin_secret': 'lab-default'},
            'items': [{'hostname': 'PC01'}, {'hostname': 'PC01'}]})
    out = run_tool(ctx, 'guestos_start_windows_batch', {
        'shared': {'template_vmid': 101, 'admin_secret': 'lab-default'},
        'items': [{'hostname': 'S1'}, {'hostname': 'S2'}]})
    text = ' '.join(out['warnings'])
    assert 'Windows 11 only' in text and 'batch limit of 1' in text


# --- waiting & results ------------------------------------------------------------------

DOMAIN_OK = ("Sysprep workflow for WEB01 completed. Verify: hostname WEB01 ok; "
             "IP 10.0.0.21 present; domain[lab.test]: joined (lab.test, add-computer, "
             "host DC reachable, ou=OU=Servers,DC=lab,DC=test, secure channel ok via \\\\DC01)")


def test_wait_for_job_reports_progress_and_result():
    seq = iter([
        {'id': 't-1', 'name': 'Sysprep Workflow', 'status': 'PROGRESS', 'progress': 50, 'message': 'Booting'},
        {'id': 't-1', 'name': 'Sysprep Workflow', 'status': 'PROGRESS', 'progress': 50, 'message': 'Booting'},
        {'id': 't-1', 'name': 'Sysprep Workflow', 'status': 'PROGRESS', 'progress': 95, 'message': 'Verify'},
        {'id': 't-1', 'name': 'Sysprep Workflow', 'status': 'SUCCESS', 'progress': 100,
         'message': DOMAIN_OK, 'hostname': 'WEB01', 'result_vmid': 9100,
         'result_ip_address': '10.0.0.21'},
    ])
    ctx, _, progress = _ctx({('GET', '/task_status/t-1'): lambda q, b: (200, next(seq))})
    out = run_tool(ctx, 'guestos_wait_for_job', {'task_id': 't-1', 'poll_seconds': 5})
    assert out['outcome'] == 'success' and out['timed_out'] is False
    assert out['vmid'] == 9100 and out['ip_address'] == '10.0.0.21'
    assert out['domain']['joined'] is True
    assert out['domain']['secure_channel'] == 'ok' and out['domain']['dc'] == 'DC01'
    assert out['domain']['method'] == 'add-computer'
    # Duplicate polls do not repeat the progress notification.
    assert [p[0] for p in progress] == [50.0, 95.0, 100.0]
    assert progress[0][1] == 100.0


def test_wait_for_job_times_out_without_failing():
    clock = iter(range(0, 10000, 30))
    ctx, _, _ = _ctx({('GET', '/task_status/t-1'): (200, {
        'id': 't-1', 'name': 'Sysprep Workflow', 'status': 'PROGRESS', 'progress': 90})},
        monotonic=lambda: float(next(clock)))
    out = run_tool(ctx, 'guestos_wait_for_job', {'task_id': 't-1', 'timeout_seconds': 60})
    assert out['timed_out'] is True and out['finished'] is False
    assert 'still running' in out['next_step']
    assert out['stage_hint']


def test_wait_for_job_stops_when_cancelled():
    ctx, _, _ = _ctx({('GET', '/task_status/t-1'): (200, {
        'id': 't-1', 'name': 'Sysprep Workflow', 'status': 'PROGRESS', 'progress': 20})},
        is_cancelled=lambda: True)
    out = run_tool(ctx, 'guestos_wait_for_job', {'task_id': 't-1'})
    assert out['wait_cancelled'] is True


def test_summarize_broken_secure_channel_and_join_failure():
    broken = ("Sysprep workflow for A completed. Verify: hostname A ok; DHCP IP=10.0.0.5; "
              "WARNING: domain[lab.test]: joined but secure channel to the DC is broken "
              "(Test-ComputerSecureChannel returned False, add-computer, ou=(empty))")
    out = results.summarize_task({'status': 'SUCCESS', 'name': 'Sysprep Workflow', 'message': broken})
    assert out['outcome'] == 'success_with_warnings'
    assert out['domain']['secure_channel'] == 'broken'
    failed = ("Sysprep finished but verification failed for B: hostname B ok; "
              "WARNING: domain join failed (guest setup marked domain-join-failed:not_an_ou); "
              "domain[lab.test]: not joined (workgroup/domain=WORKGROUP, add-computer, "
              "ou=(empty), class=not_an_ou)")
    out = results.summarize_task({'status': 'FAILURE', 'name': 'Sysprep Workflow', 'message': failed,
                                  'error_code': 'verify', 'result_vmid': 9001,
                                  'event_log': 'a\nb\nc'}, include_log=True, log_tail_lines=2)
    assert out['outcome'] == 'failure'
    assert out['domain']['joined'] is False
    assert out['domain']['failure_class'] == 'not_an_ou'
    assert out['error']['code'] == 'verify'
    assert 'verification failed' in out['error']['hint']
    assert '9001' in out['error']['clone_left_for_inspection']
    assert out['event_log_tail'] == ['b', 'c']
    assert any(not c['ok'] for c in out['checks'])


def test_summarize_linux_and_server_view_passthrough():
    msg = ("Linux customize for db01 completed. Verify: hostname db01; static 10.0.0.9")
    out = results.summarize_task({'status': 'SUCCESS', 'name': 'Linux Cloud-Init Workflow',
                                  'message': msg, 'view': {'summary': {'outcome': 'success'},
                                                           'elapsed': '7:01'}})
    assert out['workflow'] == 'linux' and out['outcome'] == 'success'
    assert 'domain' not in out
    assert out['server_summary'] == {'outcome': 'success'}
    assert out['elapsed'] == '7:01'
    unknown = results.summarize_task({'status': 'FAILURE', 'error_code': 'brand_new'})
    assert 'FAILURE_RUNBOOK' in unknown['error']['hint']


# --- MCP protocol ------------------------------------------------------------------------

def _server(routes=None, threaded=False, read_only=False):
    out = io.StringIO()
    transport = FakeTransport(routes)

    def factory():
        return GuestOSClient(_settings(read_only=read_only), transport=transport)

    def ctx_factory(**kw):
        return ToolContext(sleep=lambda s: None, new_request_id=lambda: 'mcp-fixed-id', **kw)

    server = Server(out, client_factory=factory, context_factory=ctx_factory, env={},
                    threaded=threaded)
    return server, out, transport


def _messages(out):
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


def _rpc(server, msg_id, method, params=None):
    msg = {'jsonrpc': '2.0', 'id': msg_id, 'method': method}
    if params is not None:
        msg['params'] = params
    server.handle_line(json.dumps(msg))


def test_protocol_initialize_list_and_call():
    server, out, _ = _server(_base_routes())
    _rpc(server, 1, 'initialize', {'protocolVersion': '2025-06-18', 'capabilities': {},
                                   'clientInfo': {'name': 't', 'version': '1'}})
    server.handle_line(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}))
    _rpc(server, 2, 'tools/list')
    _rpc(server, 3, 'tools/call', {'name': 'guestos_list_templates', 'arguments': {}})
    _rpc(server, 4, 'tools/call', {'name': 'guestos_start_windows',
                                   'arguments': {'template_vmid': 100, 'hostname': 'A',
                                                 'administrator_password': 'x'}})
    _rpc(server, 5, 'ping')
    _rpc(server, 6, 'resources/list')
    server.handle_line('{not json')
    msgs = _messages(out)
    by_id = {m.get('id'): m for m in msgs}
    init = by_id[1]['result']
    assert init['protocolVersion'] == '2025-06-18'
    assert init['capabilities'] == {'tools': {'listChanged': False}}
    assert 'Never ask' in init['instructions']
    assert len(by_id[2]['result']['tools']) == len(TOOLS)
    ok = by_id[3]['result']
    assert ok['isError'] is False
    assert ok['structuredContent'] == WIN_TEMPLATES
    assert json.loads(ok['content'][0]['text']) == WIN_TEMPLATES
    bad = by_id[4]['result']
    assert bad['isError'] is True and 'never accepts passwords' in bad['content'][0]['text']
    assert by_id[5]['result'] == {}
    assert by_id[6]['error']['code'] == -32601
    assert by_id[None]['error']['code'] == -32700


def test_protocol_old_version_has_no_structured_content():
    server, out, _ = _server(_base_routes())
    _rpc(server, 1, 'initialize', {'protocolVersion': '2024-11-05'})
    _rpc(server, 2, 'tools/call', {'name': 'guestos_list_templates', 'arguments': {}})
    _rpc(server, 3, 'initialize', {'protocolVersion': '1999-01-01'})
    msgs = {m['id']: m for m in _messages(out)}
    assert msgs[1]['result']['protocolVersion'] == '2024-11-05'
    assert 'structuredContent' not in msgs[2]['result']
    assert msgs[3]['result']['protocolVersion'] == '2025-11-25'


def test_protocol_progress_notifications():
    seq = iter([
        {'id': 't', 'name': 'Sysprep Workflow', 'status': 'PROGRESS', 'progress': 40, 'message': 'x'},
        {'id': 't', 'name': 'Sysprep Workflow', 'status': 'SUCCESS', 'progress': 100, 'message': 'done'},
    ])
    server, out, _ = _server({('GET', '/task_status/t'): lambda q, b: (200, next(seq))})
    _rpc(server, 9, 'tools/call', {'name': 'guestos_wait_for_job', 'arguments': {'task_id': 't'},
                                   '_meta': {'progressToken': 'tok-1'}})
    msgs = _messages(out)
    notes = [m for m in msgs if m.get('method') == 'notifications/progress']
    assert [n['params']['progress'] for n in notes] == [40.0, 100.0]
    assert all(n['params']['progressToken'] == 'tok-1' for n in notes)
    assert msgs[-1]['id'] == 9 and msgs[-1]['result']['isError'] is False


def test_protocol_cancel_stops_wait_without_response():
    import threading
    polled = threading.Event()

    def route(q, b):
        polled.set()
        return 200, {'id': 't', 'name': 'Sysprep Workflow', 'status': 'PROGRESS', 'progress': 10}

    out = io.StringIO()
    transport = FakeTransport({('GET', '/task_status/t'): route})
    release = threading.Event()

    def ctx_factory(**kw):
        return ToolContext(sleep=lambda s: release.wait(2), **kw)

    server = Server(out, client_factory=lambda: GuestOSClient(_settings(), transport=transport),
                    context_factory=ctx_factory, env={}, threaded=True)
    _rpc(server, 11, 'tools/call', {'name': 'guestos_wait_for_job', 'arguments': {'task_id': 't'}})
    assert polled.wait(2)
    server.handle_line(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/cancelled',
                                   'params': {'requestId': 11}}))
    release.set()
    server.join(timeout=5)
    assert not any(m.get('id') == 11 for m in _messages(out))


def test_protocol_unconfigured_server_reports_tool_error():
    out = io.StringIO()
    server = Server(out, env={}, threaded=False)
    _rpc(server, 1, 'tools/call', {'name': 'guestos_server_info', 'arguments': {}})
    result = _messages(out)[0]['result']
    assert result['isError'] is True
    assert 'GUESTOS_URL' in result['content'][0]['text']


def test_protocol_read_only_lists_fewer_tools():
    out = io.StringIO()
    server = Server(out, env={'GUESTOS_MCP_READ_ONLY': 'true'}, threaded=False)
    _rpc(server, 1, 'tools/list')
    names = {t['name'] for t in _messages(out)[0]['result']['tools']}
    assert names == {t.name for t in tools_for(read_only=True)}


# --- against the real Flask routes (no VMs) --------------------------------------------------

def _flask_transport(client):
    def send(method, url, headers, body, timeout):
        parts = urllib.parse.urlsplit(url)
        path = parts.path + (('?' + parts.query) if parts.query else '')
        resp = client.open(path, method=method, headers=headers, data=body)
        return resp.status_code, resp.get_data()
    return send


@pytest.fixture()
def live(app, client, monkeypatch):
    app.config['API_TOKENS'] = frozenset({TOKEN})
    app.config['LOCAL_ADMIN_SECRETS'] = {'lab-default': 'Server-Held-Pw1!'}
    app.config['DOMAIN_PROFILES'] = {'lab': {'domain_name': 'lab.test', 'domain_username': 'joiner',
                                             'domain_password': 'Join-Pw-1!'}}
    captured = []

    class _Task:
        @staticmethod
        def apply_async(args=None, queue=None, **kwargs):
            captured.append(args)

    monkeypatch.setattr('app.routes.sysprep_workflow_task', _Task)
    monkeypatch.setattr('app.routes.require_sysprep_template', lambda vmid, **kw: 'win11')
    monkeypatch.setattr('app.catalog_api.list_templates', lambda fam: [
        {'vmid': 100, 'name': 'win11-golden', 'os_family': 'windows', 'windows_family': 'win11'}])
    gclient = GuestOSClient(_settings(base_url='http://localhost'), transport=_flask_transport(client))
    ctx = ToolContext(client=gclient, sleep=lambda s: None, new_request_id=lambda: 'live-req-1')
    yield ctx, captured
    app.config['LOCAL_ADMIN_SECRETS'] = {}
    app.config['DOMAIN_PROFILES'] = {}


def test_live_presets_never_expose_secrets(live):
    ctx, _ = live
    out = run_tool(ctx, 'guestos_list_presets', {})
    text = json.dumps(out)
    assert 'Server-Held-Pw1!' not in text and 'Join-Pw-1!' not in text and 'joiner' not in text
    assert out['admin_secrets'] == ['lab-default']
    assert out['domain_profiles'][0]['has_join_credentials'] is True


def test_live_windows_preview_confirm_and_retry(live):
    ctx, captured = live
    args = dict(WIN_ARGS)
    preview = run_tool(ctx, 'guestos_start_windows', args)
    assert preview['created'] is False and captured == []
    request_id = preview['request_id']
    first = run_tool(ctx, 'guestos_start_windows', dict(args, confirmed=True, request_id=request_id))
    again = run_tool(ctx, 'guestos_start_windows', dict(args, confirmed=True, request_id=request_id))
    assert first['created'] is True
    assert again['idempotent_replay'] is True and again['task_id'] == first['task_id']
    assert len(captured) == 1
    task_id, data = captured[0]
    assert 'administrator_password' not in data  # stashed, not on the broker
    job = run_tool(ctx, 'guestos_get_job', {'task_id': task_id})
    assert job['status'] == 'PENDING' and job['request_id'] == request_id
