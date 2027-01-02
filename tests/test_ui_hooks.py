"""Add-on UI hooks: template folders, blueprints and menu items."""
import re

import pytest
from flask import Blueprint
from flask_login import login_required

from app import app as flask_app
from app.auth import requires
from app.extensions import EXTENSION_API, Registry, load_extensions, registry

# Fake add-ons in this module declare this API version (see check_api).
GUESTOS_EXTENSION_API = EXTENSION_API

# One blueprint for the whole module: Flask keeps a registered blueprint for good.
acme = Blueprint('acme_ui_test', __name__, url_prefix='/acme-ui-test')


@acme.route('/users')
@login_required
@requires('task.start')
def users():
    return 'acme users page'


class _EP:
    def __init__(self, name, register):
        self.name = name
        self._register = register
        self.dist = None

    def load(self):
        return self._register


def _csrf(html):
    m = (re.search(rb'name="csrf_token" value="([^"]+)"', html)
         or re.search(rb'name="csrf-token" content="([^"]+)"', html))
    return m.group(1).decode()


def _login(client):
    token = _csrf(client.get('/login').data)
    client.post('/login', data={'password': 'changeme', 'csrf_token': token})


@pytest.fixture()
def addon(monkeypatch):
    """Load fake add-ons into the real app; restore the plain core afterwards."""
    monkeypatch.setitem(flask_app.config, 'GUESTOS_EXTENSIONS', 'all')
    # Earlier tests already served requests; Flask then refuses new blueprints.
    monkeypatch.setattr(flask_app, '_got_first_request', False)

    def load(*registers):
        eps = [_EP(f'addon{i}', r) for i, r in enumerate(registers)]
        return load_extensions(flask_app, registry, entry_points=eps)

    yield load
    load_extensions(flask_app, registry, entry_points=[])


def test_template_folder_overrides_core_template(addon, client, tmp_path):
    (tmp_path / 'login.html').write_text('ACME SIGN-IN {{ app_version }}')
    addon(lambda reg, app: reg.add_template_folder(tmp_path))
    assert b'ACME SIGN-IN' in client.get('/login').data


def test_core_templates_return_after_reload(addon, client, tmp_path):
    (tmp_path / 'login.html').write_text('ACME SIGN-IN')
    addon(lambda reg, app: reg.add_template_folder(tmp_path))
    addon()
    assert b'ACME SIGN-IN' not in client.get('/login').data


def test_missing_template_folder_fails_the_addon(addon, tmp_path):
    reg = addon(lambda reg, app: reg.add_template_folder(tmp_path / 'nope'))
    assert reg.loaded == [] and reg.failed and reg.template_folders == []


def test_an_addon_can_put_a_line_at_the_foot_of_every_page(addon, client):
    foot = Blueprint('foot_ui_test', __name__)
    foot.app_context_processor(lambda: {'page_footer': 'Acme & <b>Sons</b>'})
    before = list(flask_app.template_context_processors[None])
    try:
        addon(lambda reg, app: reg.add_blueprint(foot))
        assert b'<footer class="app-footer">Acme &amp; &lt;b&gt;Sons&lt;/b&gt;</footer>' in client.get('/login').data
    finally:
        flask_app.template_context_processors[None][:] = before
    assert b'app-footer' not in client.get('/login').data  # Community has none


def test_blueprint_and_menu_item(addon, client, monkeypatch):
    def register(reg, app):
        reg.add_blueprint(acme)
        reg.add_nav_item('Users', 'acme_ui_test.users', permission='task.start', order=5)

    addon(register)
    _login(client)
    assert client.get('/acme-ui-test/users').data == b'acme users page'
    html = client.get('/jobs').data
    assert b'href="/acme-ui-test/users">Users</a>' in html

    # Without the permission, the link disappears and the page is refused.
    granted = {'task.view'}
    monkeypatch.setattr(registry, '_authorizer', lambda p, perm: perm in granted)
    html = client.get('/jobs').data
    assert b'>Users</a>' not in html
    assert client.get('/acme-ui-test/users').status_code == 403


def test_menu_hidden_when_signed_out(addon, client):
    addon(lambda reg, app: reg.add_nav_item('Jobs again', 'jobs_page'))
    assert b'Jobs again' not in client.get('/login').data


def test_menu_item_with_unknown_endpoint_is_dropped(addon):
    reg = addon(lambda reg, app: reg.add_nav_item('Ghost', 'acme.nothing_here'))
    assert reg.loaded and reg.nav_items == []


def test_menu_item_with_unknown_permission_fails_the_addon(addon):
    reg = addon(lambda reg, app: reg.add_nav_item('X', 'jobs_page', permission='root'))
    assert reg.loaded == [] and reg.failed


def test_failed_addon_leaves_no_ui_behind(addon, tmp_path):
    def register(reg, app):
        reg.add_template_folder(tmp_path)
        reg.add_nav_item('Users', 'jobs_page')
        reg.add_blueprint(Blueprint('never_registered', __name__))
        raise RuntimeError('license expired')

    reg = addon(register)
    assert reg.template_folders == [] and reg.nav_items == [] and reg.blueprints == []
    assert 'never_registered' not in flask_app.blueprints


def test_core_links_follow_permissions(client, monkeypatch):
    _login(client)
    html = client.get('/jobs').data
    assert b'>Jobs</a>' in html and b'>VM presets</a>' in html
    monkeypatch.setattr(registry, '_authorizer', lambda p, perm: perm == 'task.view')
    html = client.get('/jobs').data
    assert b'>Jobs</a>' in html and b'>VM presets</a>' not in html


@pytest.mark.parametrize('provider, mentions_odj', [(True, True), (False, False)])
def test_odj_wording_needs_a_provider(client, monkeypatch, domain_profiles_on, provider, mentions_odj):
    monkeypatch.setattr('app.routes.get_network_bridges', lambda: [{'iface': 'vmbr0'}])
    monkeypatch.setattr('app.routes.require_sysprep_template', lambda vmid, **kw: 'win11')
    if provider:
        class _Odj:
            name = 'test-odj'

            def enabled(self):
                return False

            def provision(self, data, hostname):
                return None

        monkeypatch.setattr(registry, '_offline_join', _Odj())
    else:
        monkeypatch.setattr(registry, '_offline_join', None)
    _login(client)
    token = _csrf(client.get('/specs').data)
    html = client.post('/sysprep_form', data={'template_vmid': '100', 'csrf_token': token}).data
    assert (b'Offline Domain' in html) is mentions_odj


@pytest.mark.parametrize('on', [True, False])
def test_the_domain_step_asks_for_dns_only_for_an_offline_join(client, monkeypatch, on):
    monkeypatch.setattr('app.routes.get_network_bridges', lambda: [{'iface': 'vmbr0'}])
    monkeypatch.setattr('app.routes.require_sysprep_template', lambda vmid, **kw: 'win11')
    monkeypatch.setattr(registry, '_offline_join', type('P', (), {'name': 'test', 'enabled': lambda self: on})())
    _login(client)
    html = client.get('/sysprep_form?template_vmid=100').data
    assert (b'id="join_dns_servers"' in html) is on


def test_registry_ui_defaults():
    reg = Registry()
    assert reg.template_folders == [] and reg.blueprints == [] and reg.nav_items == []
    assert reg.offline_join_available() is False


# --- add-on permissions ------------------------------------------------------------------

def test_addon_permission_gates_menu_item_and_authorizer(addon, client):
    seen = []

    def register(reg, app):
        reg.add_permission('acme.manage', 'Manage Acme things')
        reg.set_authorizer(lambda principal, perm: seen.append(perm) or perm != 'acme.manage')
        reg.add_nav_item('Acme admin', 'jobs_page', permission='acme.manage')

    reg = addon(register)
    assert reg.loaded, reg.failed
    assert reg.is_permission('acme.manage')
    assert reg.all_permissions()['acme.manage'] == 'Manage Acme things'
    _login(client)
    page = client.get('/jobs').data
    assert b'Acme admin' not in page and 'acme.manage' in seen


def test_addon_permission_works_with_requires(addon):
    addon(lambda reg, app: reg.add_permission('acme.view', 'See Acme'))
    view = requires('acme.view')(lambda: 'ok')
    assert view.required_permission == {None: 'acme.view'}


@pytest.mark.parametrize('name', ['task.start', 'nodots', 'Bad.Name', 'acme.', '', None])
def test_add_permission_rejects_bad_or_core_names(name):
    with pytest.raises(ValueError):
        Registry().add_permission(name, 'x')


def test_add_permission_needs_description():
    with pytest.raises(ValueError):
        Registry().add_permission('acme.view', '  ')


def test_failed_addon_permission_is_removed(addon):
    def register(reg, app):
        reg.add_permission('acme.manage', 'Manage Acme')
        raise RuntimeError('license expired')

    reg = addon(register)
    assert reg.failed and not reg.is_permission('acme.manage')
    assert reg.permissions == {}


def test_unknown_permission_is_denied_even_by_allow_all():
    from app.extensions import Principal, allow_all

    reg = Registry()
    reg.set_authorizer(allow_all)
    assert reg.authorize(Principal('user', user=object()), 'acme.manage') is False
    reg.add_permission('acme.manage', 'Manage Acme')
    assert reg.authorize(Principal('user', user=object()), 'acme.manage') is True
