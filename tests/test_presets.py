"""VM presets: pages, API and both start routes (app/specs.py)."""
from __future__ import annotations

import re

import pytest

from app import db
from app.extensions import registry
from app.models import CustomizationSpec
from app.specs import PresetError, check_preset_payload
from tests.test_dry_run import AUTH, _capture_sysprep, _patch_linux, _win_body, api  # noqa: F401
from tests.test_specs import _csrf_token, _login

pytestmark = pytest.mark.api

KEY = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexample ops'


def _make(client, name='Office', payload=None, family=None, ok=True):
    body = {'name': name, 'payload': payload or {}}
    if family:
        body['os_family'] = family
    resp = client.post('/api/specs', json=body, headers=AUTH)
    if ok:
        assert resp.status_code == 201, resp.get_data(as_text=True)
        return resp.get_json()
    return resp


def _stored(app, spec_id):
    with app.app_context():
        return db.session.get(CustomizationSpec, spec_id).payload()


def _post(client, url, **fields):
    token = _csrf_token(client.get('/specs').data)
    return client.post(url, data={'csrf_token': token, **fields})


# --- pages -----------------------------------------------------------------------------

def test_saving_in_the_page_keeps_what_only_the_api_sets(client, api):
    made = _make(client, payload={
        'cores': 2, 'admin_secret': 'lab-default', 'manage_disks': True,
        'disks': [{'role': 'os', 'grow_to_gb': 80}], 'nics': [{'bridge': 'vmbr0'}, {'bridge': 'vmbr1'}],
        'domain_name': 'corp.example.com', 'join_domain': True,
    })
    _login(client)
    page = client.get(f"/specs/{made['id']}/edit").get_data(as_text=True)
    assert 'lab-default' in page and '2 network cards' in page
    resp = _post(client, f"/specs/{made['id']}/edit", name='Office', cores='4', ram_gb='7.5',
                 domain_name='corp.example.com', join_domain='on')
    assert resp.status_code == 302
    values = _stored(api, made['id'])
    assert (values['cores'], values['ram']) == (4, 7680)
    assert values['admin_secret'] == 'lab-default' and values['manage_disks'] is True
    assert values['disks'] == [{'role': 'os', 'grow_to_gb': 80}] and len(values['nics']) == 2
    assert values['domain_name'] == 'corp.example.com' and values['join_domain'] is True


def test_a_name_cannot_run_script_on_the_list(client, api):
    _make(client, name="x'); alert(1); ('")
    _make(client, name='Bob\'s "PC" <b>')
    _login(client)
    page = client.get('/specs').get_data(as_text=True)
    assert 'onsubmit' not in page and '<b>' not in page
    assert 'data-confirm="Delete the preset x&#39;); alert(1); (&#39;?' in page


def test_a_preset_does_not_break_out_of_the_form(client, api, monkeypatch):
    monkeypatch.setattr('app.routes.get_network_bridges', lambda: [{'iface': 'vmbr0'}])
    monkeypatch.setattr('app.routes.require_linux_template', lambda vmid: 'l26')
    monkeypatch.setattr('app.routes._reject_non_linux_template', lambda vmid: None)
    _make(client, name='Linux one', family='linux', payload={'sshkeys': KEY + ' "\'><script>alert(1)</script>'})
    _make(client, name='Windows one')
    _login(client)
    page = client.get('/linux_form?template_vmid=102').get_data(as_text=True)
    assert 'Linux one' in page and 'Windows one' not in page
    assert '<script>alert(1)' not in page


def test_a_mistake_keeps_what_was_typed(client, api):
    _login(client)
    resp = _post(client, '/specs/new?type=linux', name='Web', vlan='99999', ciuser='ops', sshkeys=KEY)
    page = resp.get_data(as_text=True)
    assert resp.status_code == 400 and 'VLAN' in page
    assert 'value="ops"' in page and KEY in page and 'value="99999"' in page
    assert _post(client, '/specs/new?type=linux', name='Web', vlan='5', ciuser='ops').status_code == 302
    with api.app_context():
        spec = CustomizationSpec.query.one()
        assert spec.os_family == 'linux' and spec.payload() == {'os_family': 'linux', 'vlan': 5, 'ciuser': 'ops'}


def test_the_page_removes_a_fixed_address_and_says_so(client, api):
    made = _make(client, payload={'ip_address': '10.0.0.9', 'network_mode': 'static'})
    _login(client)
    assert 'fixed address 10.0.0.9' in client.get(f"/specs/{made['id']}/edit").get_data(as_text=True)
    _post(client, f"/specs/{made['id']}/edit", name='Office', network_mode='static')
    assert 'ip_address' not in _stored(api, made['id'])


def test_fields_the_page_switched_off_are_dropped(client, api):
    # With DHCP the page does not send the prefix length and the gateway.
    made = _make(client, family='linux', payload={'network_mode': 'static', 'netmask': 24, 'gateway': '10.0.0.1',
                                                  'vlan': 5})
    _login(client)
    _post(client, f"/specs/{made['id']}/edit", name='Office', network_mode='dhcp', vlan='5')
    assert _stored(api, made['id']) == {'os_family': 'linux', 'network_mode': 'dhcp', 'vlan': 5}


def test_without_the_right_to_edit_the_list_has_no_buttons(client, api, monkeypatch):
    _make(client)
    _login(client)
    monkeypatch.setattr(registry, '_authorizer', lambda principal, permission: permission != 'spec.edit')
    page = client.get('/specs').get_data(as_text=True)
    assert 'Office' in page
    assert 'Delete' not in page and 'New Windows preset' not in page and '/edit' not in page


# --- values ------------------------------------------------------------------------------

@pytest.mark.parametrize('field,value', [
    ('cores', 'banana'), ('cores', True), ('ram', -5), ('vlan', 99999), ('network_mode', 'pigeon'),
    ('timezone', 'Mars'), ('locale', 'xx'), ('bridge', 'vmbr0,tag=5'), ('gateway', '10.0.0'),
    ('dns_servers', '10.0.0.1, nope'), ('domain_ou', 'CN=Computers,DC=corp,DC=example'),
    ('domain_name', 'not a domain'), ('workgroup', 'much-too-long-workgroup'), ('disks', 'all of them'),
    ('nics', [1]),
])
def test_a_wrong_value_is_refused_and_named(client, api, field, value):
    resp = _make(client, payload={field: value}, ok=False)
    assert resp.status_code == 400
    assert field in resp.get_json()['errors']
    made = _make(client, name='Good', payload={'cores': 2})
    resp = client.put(f"/api/specs/{made['id']}", json={'payload': {field: value}}, headers=AUTH)
    assert resp.status_code == 400 and _stored(api, made['id'])['cores'] == 2


@pytest.mark.parametrize('field,value', [
    ('sshkeys', '-----BEGIN OPENSSH PRIVATE KEY-----'), ('sshkeys', 'hello'), ('ciuser', 'a b'),
    ('os_disk_gb', 0), ('packages', ['rm -rf']), ('searchdomain', 'a b'), ('ipv6_mode', 'auto'),
])
def test_a_wrong_linux_value_is_refused(field, value):
    with pytest.raises(PresetError) as err:
        check_preset_payload({'os_family': 'linux', field: value})
    assert err.value.field == field


@pytest.mark.parametrize('name', ['', '   ', 'x' * 129, 'two\nlines', 5])
def test_a_bad_name_is_refused(client, api, name):
    assert _make(client, name=name, ok=False).status_code == 400


def test_kinds_keep_apart(client, api):
    linux = _make(client, name='L', family='linux', payload={'netmask_cidr': 24, 'timezone': 'UTC', 'cores': 1})
    assert linux['os_family'] == 'linux'
    assert linux['payload'] == {'os_family': 'linux', 'netmask': 24, 'cores': 1}
    windows = _make(client, name='W', payload={'sshkeys': KEY, 'cores': 1, 'administrator_password': 'x'})
    assert windows['os_family'] == 'windows' and windows['payload'] == {'os_family': 'windows', 'cores': 1}
    resp = client.put(f"/api/specs/{linux['id']}", json={'os_family': 'windows'}, headers=AUTH)
    assert resp.status_code == 400


def test_a_preset_from_before_there_were_kinds_is_for_windows(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    with api.app_context():
        db.session.add(CustomizationSpec(name='Old', payload_json='{"cores":4,"vlan":""}'))
        db.session.commit()
    body = {k: v for k, v in _win_body(spec_name='Old').items() if k != 'cores'}
    assert client.post('/start_sysprep_workflow', json=body, headers=AUTH).status_code == 200
    assert captured[0]['cores'] == 4
    _login(client)
    assert 'Old' in client.get('/specs').get_data(as_text=True)


# --- starting ------------------------------------------------------------------------------

def test_a_field_emptied_in_the_form_stays_empty(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    made = _make(client, payload={'vlan': 30, 'dns_servers': '10.0.0.1', 'locale': 'de-DE'})
    shown = _win_body(spec_id=made['id'], spec_applied=True, vlan='', dns_servers='')
    assert client.post('/start_sysprep_workflow', json=shown, headers=AUTH).status_code == 200
    assert (captured[0]['vlan'], captured[0]['dns_servers']) == ('', '')
    assert captured[0]['locale'] == 'de-DE'  # not sent at all, so still from the preset
    script = _win_body(hostname='DRY02', spec_id=made['id'], vlan='', dns_servers='')
    assert client.post('/start_sysprep_workflow', json=script, headers=AUTH).status_code == 200
    assert (captured[1]['vlan'], captured[1]['dns_servers']) == (30, '10.0.0.1')


def _linux(**extra):
    return {'template_vmid': 102, 'hostname': 'web01', **extra}


def test_linux_starts_from_a_preset(client, api, monkeypatch):
    captured = _patch_linux(monkeypatch)
    made = _make(client, name='Web', family='linux', payload={
        'cores': 2, 'ram': 2048, 'vlan': 7, 'network_mode': 'dhcp', 'ciuser': 'ops', 'sshkeys': KEY,
        'os_disk_gb': 40, 'packages': ['nginx']})
    resp = client.post('/start_linux_cloudinit_workflow', json=_linux(spec_name='Web', cores=4), headers=AUTH)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    got = captured[0]
    assert (got['cores'], got['ram'], got['ciuser'], got['sshkeys']) == (4, 2048, 'ops', KEY)
    assert got['nics'][0]['vlan'] == 7 and got['os_disk_gb'] == 40 and got['packages'] == ['nginx']
    assert got['os_family'] == 'linux' and got['applied_spec_id'] == made['id']


@pytest.mark.parametrize('chosen', [{'spec_id': 999}, {'spec_name': 'Nowhere'}, {'spec_id': 'abc'}])
def test_linux_refuses_an_unknown_preset(client, api, monkeypatch, chosen):
    captured = _patch_linux(monkeypatch)
    body = _linux(cores=1, ram=1024, **chosen)
    assert client.post('/start_linux_cloudinit_workflow', json=body, headers=AUTH).status_code == 400
    assert captured == []


def test_a_preset_of_the_other_kind_is_refused(client, api, monkeypatch):
    windows, linux = _capture_sysprep(monkeypatch), _patch_linux(monkeypatch)
    _make(client, name='W')
    _make(client, name='L', family='linux')
    resp = client.post('/start_linux_cloudinit_workflow', json=_linux(cores=1, ram=1024, spec_name='W'), headers=AUTH)
    assert resp.status_code == 400 and 'Windows preset' in resp.get_json()['error']
    resp = client.post('/start_sysprep_workflow', json=_win_body(spec_name='L'), headers=AUTH)
    assert resp.status_code == 400 and 'Linux preset' in resp.get_json()['error']
    assert windows == linux == []


def test_the_job_says_which_preset_it_used(client, api, monkeypatch):
    _capture_sysprep(monkeypatch)
    _make(client)
    body = _win_body(spec_name='Office', dry_run=True, applied_spec_name='Something else')
    assert client.post('/start_sysprep_workflow', json=body, headers=AUTH).get_json()['options']['preset'] == 'Office'
    body = _win_body(dry_run=True, applied_spec_name='Something else')
    assert 'preset' not in client.post('/start_sysprep_workflow', json=body, headers=AUTH).get_json()['options']


def test_version_lists_the_feature(client, api):
    assert 'preset' in client.get('/api/version', headers=AUTH).get_json()['change_contract']['features']


# --- the hook for an add-on --------------------------------------------------------------------

class _Policy:
    def __init__(self, ids=(), broken=False):
        self.ids, self.broken, self.asked = set(ids), broken, []

    def allowed(self, principal, family):
        if self.broken:
            raise RuntimeError('no')
        return self.ids

    def refusal(self, principal, family, spec, requested):
        if self.broken:
            raise RuntimeError('no')
        self.asked.append((principal.kind, family, spec and spec.name, requested.get('cores'), requested.get('vlan')))
        return None if spec and spec.id in self.ids else 'Choose an approved preset.'


def test_every_start_asks_the_policy(client, api, monkeypatch):
    windows, linux = _capture_sysprep(monkeypatch), _patch_linux(monkeypatch)
    made = _make(client, payload={'cores': 2})
    policy = _Policy([made['id']])
    monkeypatch.setattr(registry, '_preset_policy', policy)
    for url, body in (('/start_sysprep_workflow', _win_body()),
                      ('/start_linux_cloudinit_workflow', _linux(cores=1, ram=1024)),
                      ('/start_appliance_workflow', {'template_vmid': 5, 'hostname': 'fw'}),
                      ('/start_sysprep_bulk_workflow', {'shared': _win_body(), 'items': [{'hostname': 'A'}]})):
        resp = client.post(url, json=body, headers=AUTH)
        assert resp.status_code == 400 and 'approved preset' in resp.get_json()['error'], url
    assert windows == linux == []
    assert [asked[1] for asked in policy.asked] == ['windows', 'linux', 'appliance', 'windows']
    assert client.post('/start_sysprep_workflow', json=_win_body(spec_name='Office'), headers=AUTH).status_code == 200


def test_the_policy_sees_each_bulk_row(client, api, monkeypatch):
    _capture_sysprep(monkeypatch)
    made = _make(client)
    policy = _Policy([made['id']])
    monkeypatch.setattr(registry, '_preset_policy', policy)
    client.post('/start_sysprep_bulk_workflow', headers=AUTH, json={
        'shared': _win_body(spec_name='Office', vlan=1), 'dry_run': True,
        'items': [{'hostname': 'A', 'vlan': 99}, {'hostname': 'B', 'cores': 8, 'vlan': ''}]})
    assert [(a[3], a[4]) for a in policy.asked] == [(2, 1), (2, 99), (8, 1)]


def test_a_broken_policy_starts_nothing(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    monkeypatch.setattr(registry, '_preset_policy', _Policy(broken=True))
    resp = client.post('/start_sysprep_workflow', json=_win_body(), headers=AUTH)
    assert resp.status_code == 400 and 'could not be checked' in resp.get_json()['error']
    assert captured == [] and registry.presets_allowed(None, 'windows') == set()


def test_the_form_offers_only_what_the_policy_allows(client, api, monkeypatch):
    monkeypatch.setattr('app.routes.get_network_bridges', lambda: [{'iface': 'vmbr0'}])
    monkeypatch.setattr('app.routes._reject_non_sysprep_template', lambda vmid: None)
    good = _make(client, name='Good')
    _make(client, name='Other')
    monkeypatch.setattr(registry, '_preset_policy', _Policy([good['id']]))
    _login(client)
    page = client.get('/sysprep_form?template_vmid=100').get_data(as_text=True)
    picker = re.search(r'<select id="apply_spec".*?</select>', page, re.S).group(0)
    assert 'Good' in picker and 'Other' not in picker and 'data-locks="true"' in picker


def test_an_emptied_field_cannot_get_around_an_enforced_preset(client, api, monkeypatch):
    captured = _capture_sysprep(monkeypatch)
    made = _make(client, payload={'vlan': 30})
    monkeypatch.setattr(registry, '_preset_policy', _Policy([made['id']]))
    body = _win_body(spec_id=made['id'], spec_applied=True, vlan='')
    assert client.post('/start_sysprep_workflow', json=body, headers=AUTH).status_code == 200
    assert captured[0]['vlan'] == 30


def test_an_empty_value_in_a_bulk_row_takes_the_shared_one(client, api, monkeypatch):
    _capture_sysprep(monkeypatch)
    _make(client, payload={'vlan': 30})
    resp = client.post('/start_sysprep_bulk_workflow', headers=AUTH, json={
        'shared': _win_body(spec_name='Office'), 'dry_run': True,
        'items': [{'hostname': 'A', 'vlan': ''}, {'hostname': 'B', 'vlan': 5}]})
    assert [i['options']['vlan'] for i in resp.get_json()['items']] == [30, 5]


def test_the_api_says_which_presets_the_caller_may_use(client, api, monkeypatch):
    good, _other = _make(client, name='Good'), _make(client, name='Other')
    body = client.get('/api/specs', headers=AUTH).get_json()
    assert body['preset_required'] is False and all(s['allowed'] for s in body['specs'])
    monkeypatch.setattr(registry, '_preset_policy', _Policy([good['id']]))
    body = client.get('/api/specs', headers=AUTH).get_json()
    assert body['preset_required'] is True and [s['allowed'] for s in body['specs']] == [True, False]
