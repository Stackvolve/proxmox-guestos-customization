"""``local_admin_user``: a person's own local administrator on a Windows clone."""
from __future__ import annotations

import json
import shutil
import subprocess
from xml.etree import ElementTree

import pytest

from app import app as flask_app, db
from app.models import Task
from app.sysprep_render import _render_sysprep_files, _validate_sysprep_network
from app.task_secrets import scrub_workflow_secrets
from app.validators import ValidationError, validate_local_admin
from tests.test_pool import BULK, LINUX, WINDOWS, _bulk, _post, pve  # noqa: F401 (fixture)
from tests.test_sysprep import _base_data

PASSWORD = 'Aa1!<Ritas & "own">'
ASKED = {'local_admin_user': 'rita.meyer', 'local_admin_password': PASSWORD}


@pytest.mark.parametrize('name', ['rita', 'rita.meyer', 'R', 'a_b-c.1', 'a' * 20, 'com', 'guest1'])
def test_usable_names(name):
    data = {'local_admin_user': name, 'local_admin_password': PASSWORD}
    validate_local_admin(data)
    assert data['local_admin_user'] == name


@pytest.mark.parametrize('name', [
    'a' * 21, '1rita', 'rita.', 'rita meyer', "x'; rm", 'rita\n', 'ünal', '-x', 'Administrator', 'ADMINISTRATORS', 'guest',
    'DefaultAccount', 'GuestOSOobe', 'defaultuser0', 'com1', 'web-01', 'WEB-01', 7, ['rita'], True,
])
def test_names_that_are_refused(name):
    with pytest.raises(ValidationError, match='local_admin_user'):
        validate_local_admin({'hostname': 'web-01.corp.example', 'local_admin_user': name, 'local_admin_password': PASSWORD})


@pytest.mark.parametrize('data', [{'local_admin_user': 'rita'}, {'local_admin_user': 'rita', 'local_admin_password': ''},
                                  {'local_admin_password': 'x'}])
def test_one_without_the_other(data):
    with pytest.raises(ValidationError):
        validate_local_admin(data)


def test_blank_is_none():
    data = {'local_admin_user': ' ', 'local_admin_password': None}
    validate_local_admin(data)
    assert data == {}


def _rendered(**extra):
    data = {**_base_data(), **extra}
    with flask_app.app_context():
        _validate_sysprep_network(data)
        xml, ps1, _cmd = _render_sysprep_files(data)
    return xml.decode(), ps1.decode('utf-8-sig')


def test_the_answer_file_makes_the_account_and_setup_keeps_it():
    xml, ps1 = _rendered(**ASKED)
    unattend = '{urn:schemas-microsoft-com:unattend}'
    accounts = {
        item.findtext(f'{unattend}Name'): (item.findtext(f'{unattend}Group'), item.findtext(f'{unattend}Password/{unattend}Value'))
        for item in ElementTree.fromstring(xml).iter(f'{unattend}LocalAccount')
    }
    assert accounts == {'GuestOSOobe': ('Administrators', 'Sup3r$ecret'), 'rita.meyer': ('Administrators', PASSWORD)}
    kept = ps1.split('$keepLocalUsers = @(')[1].split('\n)')[0]
    assert "'rita.meyer'" in kept and kept.count(',') == 4
    assert "throw \"The local account 'rita.meyer' was not created.\"" in ps1 and 'S-1-5-32-544' in ps1
    assert PASSWORD not in ps1
    # A failed build must not leave the answer file, which holds the passwords.
    assert ps1.index(r"Panther\unattend.xml' -Force") < ps1.index('was not created')


def test_without_it_the_files_are_as_before():
    xml, ps1 = _rendered()
    assert xml.count('<LocalAccount ') == 1 and 'S-1-5-32-544' not in ps1
    assert ps1.split('$keepLocalUsers = @(')[1].split(')')[0].count(',') == 3


def test_a_bad_name_never_reaches_the_script():
    with pytest.raises(ValidationError):
        _rendered(local_admin_user="x'; Remove-Item C:\\ #", local_admin_password='x')


@pytest.mark.skipif(not shutil.which('pwsh'), reason='pwsh is not installed')
def test_the_script_parses(tmp_path):
    path = tmp_path / 'setup.ps1'
    path.write_text(_rendered(**ASKED)[1], encoding='utf-8-sig')
    check = ("$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile("
             f"'{path}',[ref]$null,[ref]$e); $e | % {{ $_.Message }}; exit $e.Count")
    done = subprocess.run(['pwsh', '-NoProfile', '-Command', check], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout


def _started(client, pve, app, **asked):  # noqa: F811
    resp = _post(client, WINDOWS, **asked)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    with app.app_context():
        return db.session.get(Task, resp.get_json()['task_id']).options_json


@pytest.mark.api
def test_a_start_shows_the_name_and_hides_the_password(client, pve, app):  # noqa: F811
    dry = _post(client, WINDOWS, dry_run=True, **ASKED)
    assert dry.get_json()['options']['local_admin_user'] == 'rita.meyer' and 'Ritas' not in dry.get_data(as_text=True)
    stored = _started(client, pve, app, **ASKED)
    assert json.loads(stored)['local_admin_user'] == 'rita.meyer' and 'Ritas' not in stored
    queued = pve.enqueued[0]
    assert queued['local_admin_user'] == 'rita.meyer' and 'local_admin_password' not in queued
    data = dict(ASKED)
    scrub_workflow_secrets(data)
    assert data == {'local_admin_user': 'rita.meyer'}


@pytest.mark.api
def test_what_a_start_refuses(client, pve, app):  # noqa: F811
    bad = _post(client, WINDOWS, local_admin_user='Administrator', local_admin_password='x')
    assert bad.status_code == 400 and 'local_admin_user' in bad.get_json()['errors']
    for shared, item in ((ASKED, {}), ({}, ASKED)):
        bulk = _bulk(client, [{'hostname': 'D1', **item}], **shared)
        assert bulk.status_code == 400 and 'single starts' in bulk.get_json()['error']
    assert pve.enqueued == []


@pytest.mark.api
def test_the_feature_is_listed(client):
    assert 'local_admin_user' in client.get('/api/version').get_json()['change_contract']['features']
