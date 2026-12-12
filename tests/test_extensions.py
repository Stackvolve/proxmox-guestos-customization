"""Extension registry: add-on loading, edition and the offline domain join hook."""
import pytest

from app import app as flask_app
from app.extensions import (
    COMMUNITY,
    ENTERPRISE,
    EXTENSION_API,
    Registry,
    load_extensions,
    registry,
)

# The fake add-ons below are defined in this module, so this is the API version
# they declare (see app.extensions.check_api).
GUESTOS_EXTENSION_API = EXTENSION_API


class _Dist:
    def __init__(self, version):
        self.version = version


class _EP:
    """Stand-in for importlib.metadata.EntryPoint."""

    def __init__(self, name, register, version='1.0.0'):
        self.name = name
        self._register = register
        self.dist = _Dist(version)

    def load(self):
        if isinstance(self._register, Exception):
            raise self._register
        return self._register


class _Provider:
    name = 'fake'

    def __init__(self, blob='BLOB', enabled=True, raises=None):
        self.blob = blob
        self._enabled = enabled
        self.raises = raises
        self.calls = []

    def enabled(self):
        if self.raises:
            raise self.raises
        return self._enabled

    def provision(self, data, hostname):
        self.calls.append((data, hostname))
        if self.raises:
            raise self.raises
        return self.blob


@pytest.fixture()
def cfg(monkeypatch):
    """Isolated GUESTOS_EXTENSIONS setting for one test."""
    monkeypatch.setitem(flask_app.config, 'GUESTOS_EXTENSIONS', 'all')
    return flask_app.config


def _load(eps):
    reg = Registry()
    return load_extensions(flask_app, reg, entry_points=eps)


def test_community_by_default_with_builtin_odj_provider(cfg):
    reg = _load([])
    assert reg.edition == COMMUNITY
    assert reg.loaded == [] and reg.failed == []
    assert reg.offline_join_provider.name == 'builtin-samba'


def test_global_registry_is_loaded_at_startup():
    assert registry.offline_join_provider is not None
    assert registry.edition in (COMMUNITY, ENTERPRISE)


def test_extension_registers_edition_and_provider(cfg):
    provider = _Provider()
    seen = {}

    def register(reg, app):
        seen['app'] = app
        reg.set_edition(ENTERPRISE)
        reg.set_offline_join_provider(provider)

    reg = _load([_EP('acme', register, '3.1.0')])
    assert seen['app'] is flask_app
    assert reg.edition == ENTERPRISE
    assert reg.offline_join_provider is provider
    assert [(e.name, e.version) for e in reg.loaded] == [('acme', '3.1.0')]


def test_failing_extension_is_skipped_and_its_changes_undone(cfg):
    def register(reg, app):
        reg.set_edition(ENTERPRISE)
        reg.set_offline_join_provider(_Provider())
        raise RuntimeError('license missing')

    reg = _load([_EP('broken', register), _EP('import-error', ImportError('no module'))])
    assert reg.edition == COMMUNITY
    assert reg.offline_join_provider.name == 'builtin-samba'
    assert reg.loaded == []
    assert {f.name for f in reg.failed} == {'broken', 'import-error'}
    assert 'license missing' in next(f.error for f in reg.failed if f.name == 'broken')


@pytest.mark.parametrize('setting, expected', [
    ('all', ['a', 'b']),
    ('', ['a', 'b']),
    ('none', []),
    ('b', ['b']),
    (' A , c ', ['a']),
])
def test_guestos_extensions_setting_selects_addons(cfg, setting, expected):
    cfg['GUESTOS_EXTENSIONS'] = setting
    reg = _load([_EP('b', lambda r, a: None), _EP('a', lambda r, a: None)])
    assert [e.name for e in reg.loaded] == expected


def test_unknown_edition_is_rejected():
    with pytest.raises(ValueError):
        Registry().set_edition('platinum')


def test_reload_resets_previous_state(cfg):
    reg = Registry()
    load_extensions(flask_app, reg, entry_points=[
        _EP('acme', lambda r, a: r.set_edition(ENTERPRISE)),
    ])
    assert reg.edition == ENTERPRISE
    load_extensions(flask_app, reg, entry_points=[])
    assert reg.edition == COMMUNITY and reg.loaded == []


# --- offline domain join hook ------------------------------------------------

def test_provision_uses_installed_provider():
    reg = Registry()
    provider = _Provider(blob='AAAA')
    reg.set_offline_join_provider(provider)
    assert reg.offline_join_enabled() is True
    assert reg.provision_offline_join({'join_domain': True}, 'WIN-01') == 'AAAA'
    assert provider.calls == [({'join_domain': True}, 'WIN-01')]


def test_no_provider_means_add_computer():
    reg = Registry()
    assert reg.offline_join_enabled() is False
    assert reg.provision_offline_join({'join_domain': True}, 'WIN-01') is None


def test_provider_errors_fall_back_to_add_computer():
    reg = Registry()
    reg.set_offline_join_provider(_Provider(raises=RuntimeError('boom')))
    assert reg.offline_join_enabled() is False
    assert reg.provision_offline_join({'join_domain': True}, 'WIN-01') is None


def test_empty_blob_is_treated_as_none():
    reg = Registry()
    reg.set_offline_join_provider(_Provider(blob=''))
    assert reg.provision_offline_join({}, 'WIN-01') is None


def test_builtin_provider_follows_domain_join_odj_setting(monkeypatch):
    reg = _load([])
    monkeypatch.setattr('app.domain_odj.provision_odj_blob', lambda data, host: f'blob-for-{host}')
    with flask_app.app_context():
        monkeypatch.setitem(flask_app.config, 'DOMAIN_JOIN_ODJ', True)
        assert reg.offline_join_enabled() is True
        monkeypatch.setitem(flask_app.config, 'DOMAIN_JOIN_ODJ', False)
        assert reg.offline_join_enabled() is False
    assert reg.provision_offline_join({}, 'WIN-02') == 'blob-for-WIN-02'


# --- edition surfaced to clients ------------------------------------------------

def test_api_version_reports_edition(client):
    assert client.get('/api/version').get_json()['edition'] == registry.edition


def test_footer_marks_enterprise_edition(client, monkeypatch):
    monkeypatch.setattr(registry, '_edition', ENTERPRISE)
    html = client.get('/login').data
    assert b'Enterprise' in html
    monkeypatch.setattr(registry, '_edition', COMMUNITY)
    assert b'Enterprise' not in client.get('/login').data
