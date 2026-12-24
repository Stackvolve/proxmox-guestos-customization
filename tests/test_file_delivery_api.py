"""``file_delivery`` on Windows starts and in the form."""
import runpy

import pytest

from tests.test_pool import AUTH, WINDOWS, _bulk, _ok, _post, pve  # noqa: F401

pytestmark = pytest.mark.api


@pytest.fixture()
def with_storage(app, monkeypatch):
    monkeypatch.setitem(app.config, 'WINDOWS_FILES_STORAGE', 'guestos-cd')


@pytest.mark.parametrize('env, delivery, pin', [
    ({}, 'agent', False),
    ({'WINDOWS_FILES_STORAGE': 'guestos-cd'}, 'cd', False),
    ({'WINDOWS_FILES_STORAGE': 'guestos-cd', 'WINDOWS_FILE_DELIVERY': 'agent'}, 'agent', False),
    ({'WINDOWS_FILES_STORAGE': 'guestos-cd', 'WINDOWS_FILE_DELIVERY': 'usb'}, 'cd', False),
    ({'WINDOWS_FILE_DELIVERY': 'cd', 'WINDOWS_AGENT_PIN': 'true'}, 'cd', True),
])
def test_server_defaults(monkeypatch, env, delivery, pin):
    monkeypatch.setattr('dotenv.load_dotenv', lambda *a, **k: None)
    for name in ('WINDOWS_FILES_STORAGE', 'WINDOWS_FILE_DELIVERY', 'WINDOWS_AGENT_PIN'):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    config = runpy.run_path('config.py')
    assert config['WINDOWS_FILE_DELIVERY'] == delivery
    assert config['WINDOWS_AGENT_PIN'] is pin


def test_without_a_storage_the_agent_is_used(client, pve):  # noqa: F811
    assert 'file_delivery' not in _ok(_post(client, WINDOWS, dry_run=True))['options']
    _ok(_post(client, WINDOWS))
    assert pve.enqueued[0]['file_delivery'] == 'agent'


def test_choice_per_build(client, pve, with_storage):  # noqa: F811
    assert _ok(_post(client, WINDOWS, dry_run=True, file_delivery='cd'))['options']['file_delivery'] == 'cd'
    _ok(_post(client, WINDOWS, file_delivery='cd'))
    _ok(_post(client, WINDOWS, file_delivery=''))
    assert [d['file_delivery'] for d in pve.enqueued] == ['cd', 'agent']


def test_request_wins_over_the_server_default(client, app, pve, with_storage, monkeypatch):  # noqa: F811
    monkeypatch.setitem(app.config, 'WINDOWS_FILE_DELIVERY', 'cd')
    _ok(_post(client, WINDOWS))
    _ok(_post(client, WINDOWS, file_delivery='agent'))
    assert [d['file_delivery'] for d in pve.enqueued] == ['cd', 'agent']


@pytest.mark.parametrize('value', ['cd', 'usb', 'CD', 7, True, ['cd']])
def test_refused(client, pve, value):  # noqa: F811
    resp = _post(client, WINDOWS, file_delivery=value)
    assert resp.status_code == 400 and 'file_delivery' in resp.get_json()['errors']
    assert pve.enqueued == []


def test_batch_item_wins_over_shared(client, pve, with_storage):  # noqa: F811
    _ok(_bulk(client, [{'hostname': 'A1'}, {'hostname': 'A2', 'file_delivery': 'agent'}], file_delivery='cd'))
    assert [d['file_delivery'] for d in pve.enqueued] == ['cd', 'agent']


@pytest.mark.parametrize('storage, default, selected', [('', 'agent', None), ('x', 'agent', 'agent'), ('x', 'cd', 'cd')])
def test_form_offers_the_choice_only_with_a_storage(app, storage, default, selected):
    flags = {'file_delivery': default, 'cd_available': bool(storage)}
    with app.test_request_context('/sysprep_form'):
        from flask import render_template
        html = render_template('sysprep_form.html', workflow_flags=flags, bridges=[], domain_profiles={},
                               specs=[], timezones=[], locales=[], template_vmid=1)
    assert ('name="file_delivery"' in html) is bool(storage)
    if selected:
        assert f'<option value="{selected}" selected>' in html
