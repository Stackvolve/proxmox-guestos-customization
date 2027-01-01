"""Community has no domain profiles: nothing uses them, and nothing ignores them quietly."""
import json

import pytest

from app import app as flask_app, db, domain_profiles
from app.extensions import Registry, load_extensions, registry
from app.models import CustomizationSpec
from app.routes import resolve_domain_join_from_request
from tests.test_web import _csrf_token, _login

pytestmark = pytest.mark.usefixtures('domain_profiles_off')
AUTH = {'Authorization': 'Bearer t'}
PROFILES = {'Lab': {'domain_name': 'lab.test', 'domain_username': 'join@lab.test', 'domain_password': 'File-Secret',
                    'dns_servers': '10.0.0.2', 'vlan': 5}}
TYPED = {'domain_name': 'lab.test', 'domain_username': 'me@lab.test', 'domain_password': 'Typed-Secret'}


@pytest.fixture(autouse=True)
def saved(monkeypatch):
    monkeypatch.setitem(flask_app.config, 'DOMAIN_PROFILES', PROFILES)
    monkeypatch.setitem(flask_app.config, 'API_TOKENS', frozenset({'t'}))


def refused(answer):
    ok, err = answer
    return not ok and 'GuestOS Enterprise' in json.dumps(err[0].get_json()) and err[1] == 400


@pytest.mark.parametrize('data', [
    {'domain_profile': 'Lab', 'join_domain': True},
    {'domain_profile': 'Lab', 'join_domain': False},  # its DNS and VLAN would be missing
    {'domain_profile': 'Lab', 'join_domain': True, 'use_domain_profile_credentials': False, **TYPED},
    {'join_domain': True, 'use_domain_profile_credentials': True, **TYPED}])
@pytest.mark.parametrize('network', [True, False])
def test_a_build_that_wants_a_profile_is_refused(app, data, network):
    data = dict(data)
    with app.test_request_context():
        assert refused(resolve_domain_join_from_request(data, apply_network=network))
    assert 'File-Secret' not in str(data) and 'vlan' not in data


@pytest.mark.parametrize('said', [{}, {'use_domain_profile_credentials': False}])
def test_typed_credentials_join_without_saying_more(app, said):
    data = {'join_domain': True, **TYPED, **said}
    with app.test_request_context():
        assert resolve_domain_join_from_request(data) == (True, None)
    assert data['domain_password'] == 'Typed-Secret' and data['use_domain_profile_credentials'] is False


def test_a_start_and_a_batch_are_refused_by_name(client, monkeypatch):
    for name in ('require_sysprep_template', 'classify_windows_guest_family', 'require_windows_guest'):
        monkeypatch.setattr(f'app.routes.{name}', lambda vmid, **kw: 'win11')
    monkeypatch.setattr('app.routes._admit_resource_and_quota', lambda *a, **k: (True, [], 'win11', {}))
    with flask_app.app_context():
        db.session.add(CustomizationSpec(name='old', payload_json=json.dumps({'domain_profile': 'Lab'})))
        db.session.commit()
    shared = {'template_vmid': 100, 'administrator_password': 'Local-Pw-1!', 'cores': 2, 'ram': 4096,
              'network_mode': 'dhcp', 'bridge': 'vmbr0'}
    for extra in ({'domain_profile': 'Lab'}, {'spec_name': 'old'}):
        answer = client.post('/start_sysprep_workflow', json={**shared, 'hostname': 'pc-1', 'dry_run': True, **extra}, headers=AUTH)
        assert answer.status_code == 400 and 'GuestOS Enterprise' in answer.get_data(as_text=True), answer.data
    for body in ({'shared': {**shared, 'domain_profile': 'Lab'}, 'items': [{'hostname': 'pc-1'}]},
                 {'shared': {**shared, 'join_domain': True, **TYPED, 'use_domain_profile_credentials': False},
                  'items': [{'hostname': 'pc-1', 'domain_profile': 'Lab'}]}):
        answer = client.post('/start_sysprep_bulk_workflow', json={**body, 'dry_run': True}, headers=AUTH)
        assert 'GuestOS Enterprise' in answer.get_data(as_text=True), answer.data


def test_the_api_lists_none_and_does_not_test_one(client):
    assert client.get('/api/domain_profiles', headers=AUTH).get_json() == {
        'domain_profiles': [], 'count': 0, 'enabled': False}
    answer = client.post('/api/domain/test_credentials', json={'domain_profile': 'Lab'}, headers=AUTH)
    assert answer.status_code == 400 and 'GuestOS Enterprise' in answer.get_json()['result']


@pytest.mark.parametrize('profiles', [PROFILES, {}])
def test_the_build_form_goes_straight_to_typing(client, monkeypatch, profiles):
    monkeypatch.setitem(flask_app.config, 'DOMAIN_PROFILES', profiles)
    monkeypatch.setattr('app.routes.get_network_bridges', lambda: [{'iface': 'vmbr0'}])
    monkeypatch.setattr('app.routes.require_sysprep_template', lambda vmid, **kw: 'win11')
    _login(client)
    html = client.get('/sysprep_form?template_vmid=100').get_data(as_text=True)
    assert 'id="join_domain_checkbox"' in html and 'id="domain_password"' in html
    assert 'id="domain_profile' not in html and 'id="use_domain_profile' not in html and 'lab.test' not in html
    assert ('The saved domain profiles are not used' in html) is bool(profiles)


def test_saving_a_spec_takes_the_profile_out(client):
    with flask_app.app_context():
        spec = CustomizationSpec(name='old', payload_json=json.dumps({'domain_profile': 'Lab', 'join_domain': True}))
        db.session.add(spec)
        db.session.commit()
        url = f'/specs/{spec.id}/edit'
    _login(client)
    page = client.get(url)
    assert 'names the domain profile <strong>Lab</strong>' in page.get_data(as_text=True)
    client.post(url, data={'name': 'old', 'join_domain': 'on', 'csrf_token': _csrf_token(page.data)})
    with flask_app.app_context():
        payload = CustomizationSpec.query.one().payload()
    assert not payload.get('domain_profile') and payload['join_domain'] is True
    assert 'name="domain_profile"' not in client.get('/specs/new').get_data(as_text=True)


def test_saved_profiles_are_mentioned_at_startup_without_their_content(caplog, monkeypatch):
    domain_profiles.warn_if_ignored()
    assert '1 domain profile(s) that are not used' in caplog.text
    assert 'Secret' not in caplog.text and 'lab.test' not in caplog.text
    caplog.clear()
    monkeypatch.setitem(flask_app.config, 'DOMAIN_PROFILES', {})
    domain_profiles.warn_if_ignored()
    monkeypatch.setattr(registry, '_domain_profiles', True)
    monkeypatch.setitem(flask_app.config, 'DOMAIN_PROFILES', PROFILES)
    domain_profiles.warn_if_ignored()
    assert not caplog.text


@pytest.mark.parametrize('works', [True, False])
def test_an_add_on_turns_them_on_unless_it_fails(works, monkeypatch):
    monkeypatch.setitem(flask_app.config, 'GUESTOS_EXTENSIONS', 'all')

    def register(reg, app):
        reg.enable_domain_profiles()
        if not works:
            raise RuntimeError('broken')

    register.__module__ = __name__

    class _EP:
        name, dist = 'acme', None

        def load(self):
            return register

    reg = load_extensions(flask_app, Registry(), entry_points=[_EP()])
    assert reg.domain_profiles_enabled is works


GUESTOS_EXTENSION_API = 2
