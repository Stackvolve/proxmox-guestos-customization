"""Auth backend, permission checks and the extension API version check."""
import re
import sys
import types

import pytest

from app import app as flask_app
from app.auth import SinglePasswordBackend, requires, token_fingerprint
from app.extensions import (
    EXTENSION_API,
    PERMISSIONS,
    IncompatibleExtension,
    Registry,
    check_api,
    load_extensions,
    registry,
)

# Endpoints that are reachable without a permission on purpose.
PUBLIC_OR_SELF = {
    'static', 'login', 'logout', 'launch_from_pdm', 'change_password',
    'api_health', 'api_version',
}


def _csrf(html):
    match = (re.search(rb'name="csrf_token" value="([^"]+)"', html)
             or re.search(rb'name="csrf-token" content="([^"]+)"', html))
    return match.group(1).decode()


def _login(client, password='changeme'):
    token = _csrf(client.get('/login').data)
    return client.post('/login', data={'password': password, 'csrf_token': token})


@pytest.fixture()
def deny(monkeypatch):
    """Install an authorizer that grants only the permissions in the returned set."""
    granted = set()
    seen = []

    def authorizer(principal, permission):
        seen.append((principal, permission))
        return permission in granted

    monkeypatch.setattr(registry, '_authorizer', authorizer)
    authorizer.granted = granted
    authorizer.seen = seen
    return authorizer


# --- every route declares a permission ------------------------------------------

def test_every_protected_route_declares_a_known_permission():
    missing = []
    for rule in flask_app.url_map.iter_rules():
        if rule.endpoint in PUBLIC_OR_SELF:
            continue
        view = flask_app.view_functions[rule.endpoint]
        declared = getattr(view, 'required_permission', None)
        if not declared:
            missing.append(rule.rule)
            continue
        assert all(registry.is_permission(p) for p in declared.values()), rule.rule
    assert missing == [], f'routes without @requires: {missing}'


def test_unknown_permission_is_a_startup_error():
    with pytest.raises(ValueError):
        requires('task.launch_missiles')


# --- community behaviour -----------------------------------------------------------

def test_community_allows_signed_in_user(client):
    _login(client)
    assert client.get('/jobs').status_code == 200
    assert client.get('/api/tasks').status_code == 200


def test_anonymous_is_still_sent_to_login(client):
    resp = client.get('/jobs')
    assert resp.status_code == 302 and '/login' in resp.headers['Location']
    assert client.get('/api/tasks').status_code == 401


# --- an authorizer that denies --------------------------------------------------------

def test_denied_page_is_403(client, deny):
    _login(client)
    assert client.get('/jobs').status_code == 403
    deny.granted.add('task.view')
    assert client.get('/jobs').status_code == 200
    principal = next(p for p, perm in deny.seen if perm == 'task.view')
    assert principal.kind == 'user' and principal.user.get_id() == '1'


def test_denied_api_call_is_json_403(client, deny):
    _login(client)
    resp = client.get('/api/tasks')
    assert resp.status_code == 403
    assert resp.get_json() == {
        'error': 'You do not have permission to do this.',
        'code': 'forbidden',
        'permission': 'task.view',
    }


def test_method_specific_permissions(client, deny):
    _login(client)
    deny.granted.add('spec.view')
    token = _csrf(client.get('/specs').data)
    assert client.get('/api/specs', headers={'X-CSRFToken': token}).status_code == 200
    resp = client.post('/api/specs', json={'name': 'x'}, headers={'X-CSRFToken': token})
    assert resp.status_code == 403
    assert resp.get_json()['permission'] == 'spec.edit'


def test_cors_preflight_is_not_checked(client, deny):
    assert client.options('/api/tasks').status_code == 204


def test_api_token_principal_carries_fingerprint_not_token(client, deny, monkeypatch):
    monkeypatch.setitem(flask_app.config, 'API_TOKENS', ('s3cret-token',))
    resp = client.get('/api/tasks', headers={'Authorization': 'Bearer s3cret-token'})
    assert resp.status_code == 403
    principal, _ = deny.seen[-1]
    assert principal.kind == 'api_token' and principal.user is None
    assert principal.token_fingerprint == token_fingerprint('s3cret-token')
    assert len(principal.token_fingerprint) == 16
    assert token_fingerprint('other-token') != principal.token_fingerprint


def test_denial_log_has_no_request_controlled_values(client, deny, caplog):
    _login(client)
    with caplog.at_level('WARNING', logger='app.auth'):
        client.get('/api/tasks?x=%0Afake-entry')
    line = next(r.getMessage() for r in caplog.records if 'authz: denied' in r.getMessage())
    assert line == 'authz: denied endpoint=api_list_tasks needs=task.view'


def test_authorizer_error_denies(client, monkeypatch):
    def broken(principal, permission):
        raise RuntimeError('role store down')

    monkeypatch.setattr(registry, '_authorizer', broken)
    _login(client)
    assert client.get('/api/tasks').status_code == 403


def test_registry_fails_closed():
    reg = Registry()
    assert reg.authorize(None, 'task.view') is False           # nobody signed in
    reg.set_authorizer(lambda p, perm: True)
    assert reg.authorize(object(), 'not.a.permission') is False
    assert reg.authorize(object(), 'task.view') is True
    reg.set_authorizer(lambda p, perm: 'yes')                    # truthy is not True
    assert reg.authorize(object(), 'task.view') is False


# --- auth backend ---------------------------------------------------------------------

class _User:
    is_authenticated = True
    is_active = True
    is_anonymous = False

    def __init__(self, uid):
        self.uid = uid

    def get_id(self):
        return self.uid


class _Backend:
    name = 'fake'
    login_template = 'login.html'
    login_error = 'Invalid username or password'

    def __init__(self):
        self.users = {'alice': _User('u-alice')}

    def load_user(self, user_id):
        return next((u for u in self.users.values() if u.get_id() == user_id), None)

    def authenticate(self, form):
        if form.get('password') == 'pw':
            return self.users.get(form.get('username') or 'alice')
        return None

    def launch_user(self):
        return None

    def must_change_password(self, user):
        return False

    def default_credentials_in_use(self):
        return False

    def change_password(self, user, current, new, confirm):
        return 'Passwords are managed by your identity provider.'


def test_custom_backend_handles_sign_in(client, monkeypatch):
    backend = _Backend()
    monkeypatch.setattr(registry, '_auth_backend', backend)
    resp = _login(client, password='wrong')
    assert b'Invalid username or password' in resp.data
    assert _login(client, password='pw').status_code == 302
    assert client.get('/jobs').status_code == 200      # session restored via load_user

    token = _csrf(client.get('/change_password').data)
    resp = client.post('/change_password', data={
        'current_password': 'x', 'new_password': 'y' * 10, 'confirm_password': 'y' * 10,
        'csrf_token': token,
    })
    assert b'managed by your identity provider' in resp.data


def test_single_password_backend_rules(app):
    backend = SinglePasswordBackend()
    with app.app_context():
        user = backend.load_user('1')
        assert backend.load_user('nope') is None
        assert backend.must_change_password(user) is True
        assert backend.default_credentials_in_use() is True
        assert backend.authenticate({'password': 'wrong'}) is None
        assert backend.authenticate({'password': 'changeme'}) is user
        assert backend.change_password(user, 'wrong', 'new-password', 'new-password')
        assert 'at least 8' in backend.change_password(user, 'changeme', 'short', 'short')
        assert 'default' in backend.change_password(user, 'changeme', 'changeme', 'changeme')
        assert 'do not match' in backend.change_password(user, 'changeme', 'new-password', 'other-pass')
        assert backend.change_password(user, 'changeme', 'new-password', 'new-password') is None
        assert backend.must_change_password(user) is False


# --- extension API version ----------------------------------------------------------------

def _addon(name, api, register):
    """A fake add-on module declaring ``api`` (None: not declared)."""
    mod = types.ModuleType(name)
    if api is not None:
        mod.GUESTOS_EXTENSION_API = api
    register.__module__ = name
    mod.register = register
    sys.modules[name] = mod
    return mod


class _EP:
    def __init__(self, name, register):
        self.name = name
        self._register = register
        self.dist = None

    def load(self):
        return self._register


@pytest.mark.parametrize('api, ok', [
    (EXTENSION_API, True),
    ({EXTENSION_API - 1, EXTENSION_API}, True),
    (EXTENSION_API + 1, False),
    ([EXTENSION_API - 1], False),
    (None, False),
    ('two', False),
])
def test_extension_api_version_is_checked(api, ok, monkeypatch):
    monkeypatch.setitem(flask_app.config, 'GUESTOS_EXTENSIONS', 'all')
    name = f'fake_addon_{abs(hash(str(api)))}'

    def register(reg, app):
        reg.set_edition('enterprise')

    _addon(name, api, register)
    try:
        reg = load_extensions(flask_app, Registry(), entry_points=[_EP('acme', register)])
    finally:
        sys.modules.pop(name, None)
    if ok:
        assert reg.edition == 'enterprise' and [e.name for e in reg.loaded] == ['acme']
    else:
        assert reg.edition == 'community' and reg.loaded == []
        assert reg.failed[0].error.startswith('IncompatibleExtension')


def test_check_api_message_names_both_versions():
    def register(reg, app):
        pass

    _addon('fake_addon_old', 1, register)
    try:
        with pytest.raises(IncompatibleExtension, match=rf'\[1\].*provides {EXTENSION_API}'):
            check_api(register)
    finally:
        sys.modules.pop('fake_addon_old', None)


def test_failed_addon_cannot_leave_auth_hooks_behind(monkeypatch):
    monkeypatch.setitem(flask_app.config, 'GUESTOS_EXTENSIONS', 'all')

    def register(reg, app):
        reg.set_auth_backend(_Backend())
        reg.set_authorizer(lambda p, perm: False)
        raise RuntimeError('license expired')

    _addon('fake_addon_broken', EXTENSION_API, register)
    try:
        reg = load_extensions(flask_app, Registry(), entry_points=[_EP('broken', register)])
    finally:
        sys.modules.pop('fake_addon_broken', None)
    assert reg.auth_backend.name == 'single-password'
    assert reg.authorize(object(), 'task.view') is True
