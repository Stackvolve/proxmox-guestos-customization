"""Windows setup files on a CD: the image, the drive, the start and every way back."""
from __future__ import annotations

import base64
import io
import uuid
from types import SimpleNamespace

import pycdlib
import pytest
from proxmoxer import ResourceException

import app.setup_cd as sc
from app import db
from app.models import Task
from app.setup_cd import SetupCd, SetupCdUnusable
from tests.test_sysprep_workflow_smoke import _patch_workflow_side_effects, _workflow_data

VMID = 155
PASSWORD = 'Sup3r-Secret-Pw!'


class FakePVE:
    """A VM config, one ISO storage, and what the guest answers."""

    def __init__(self):
        self.config = {'ide0': 'none,media=cdrom', 'scsi0': 'local:vm-155-disk-0,size=60G'}
        self.isos = {}
        self.vm_status = 'running'
        self.writes = []
        self.fail = {}
        self.node = self

    def _check(self, what):
        if self.fail.get(what):
            raise self.fail[what]

    # nodes(n).qemu(v) / .storage(s) / .tasks(u) all come back here.
    def nodes(self, _node):
        return self

    def qemu(self, _vmid):
        fake = self

        class Config:
            @staticmethod
            def get():
                return dict(fake.config)

            @staticmethod
            def set(delete=None, **values):
                fake._check('config')
                fake.writes.append(delete or values)
                fake.config.pop(delete, None)
                fake.config.update(values)

        class Current:
            @staticmethod
            def get():
                return {'status': fake.vm_status}

        return type('Qemu', (), {'config': Config, 'status': type('S', (), {'current': Current})})

    def storage(self, name):
        fake = self

        class Upload:
            @staticmethod
            def post(content, filename):
                fake._check('upload')
                assert content == 'iso'
                fake.isos[f'{name}:iso/{filename.name}'] = {'raw': filename.read(), 'ctime': 2e9}
                return 'UPID:n1:upload'

        class Content:
            @staticmethod
            def get(content):
                return [{'volid': v, 'ctime': i['ctime']} for v, i in fake.isos.items()]

            def __call__(self, volid):
                class Volume:
                    @staticmethod
                    def delete():
                        fake._check('delete')
                        assert volid not in str(fake.config), 'deleted while the VM still names it'
                        del fake.isos[volid]
                return Volume

        return type('Storage', (), {'upload': Upload, 'content': Content()})

    def tasks(self, _upid):
        result = {'status': 'stopped', 'exitstatus': self.fail.get('task') or 'OK'}
        return type('T', (), {'status': type('S', (), {'get': staticmethod(lambda: result)})})


@pytest.fixture()
def pve(monkeypatch):
    fake = FakePVE()
    clock = [2e9]
    monkeypatch.setattr(sc, '_require_proxmox_api', lambda _vmid: fake)
    monkeypatch.setattr(sc, '_get_vm_node', lambda _vmid: 'n1')
    monkeypatch.setattr(sc, 'read_guest_file', lambda *_a, **_k: None)
    # Its own clock: the workflow helper replaces time.sleep for every module.
    monkeypatch.setattr(sc, 'time', SimpleNamespace(
        time=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s)))
    fake.clock = clock
    return fake


@pytest.fixture()
def cd(pve):
    lines = []
    cd = SetupCd('guestos-cd', lines.append)
    cd.lines = lines
    cd.prepare(VMID)
    return cd


def _guest(monkeypatch, answers):
    """Answer guest commands in turn (the last one repeats). Returns the scripts sent."""
    sent = []

    def run(_vmid, command):
        script = base64.b64decode(command.rsplit(' ', 1)[1]).decode('utf-16-le')
        sent.append(script)
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return f'GUESTOS_CD {answer}\r\n'

    monkeypatch.setattr(sc, '_run_command_in_guest_once', run)
    return sent


def _read(raw):
    iso = pycdlib.PyCdlib()
    iso.open_fp(io.BytesIO(raw))
    out = {}
    for child in iso.list_children(iso_path='/'):
        if child.is_file():
            data = io.BytesIO()
            iso.get_file_from_iso_fp(data, iso_path='/' + child.file_identifier().decode())
            out[child.file_identifier().decode().split(';')[0]] = data.getvalue()
    return iso.pvd.volume_identifier.decode().strip(), out


# --- the drive and the image -----------------------------------------------------

def test_uses_the_empty_drive_of_the_clone(pve, cd):
    assert cd.slot == 'ide0' and pve.writes == [] and not cd.added_drive


def test_adds_a_drive_and_removes_it_once_the_vm_is_off(pve):
    pve.config = {'scsi0': 'x', 'ide2': 'local:iso/virtio.iso,media=cdrom'}
    with SetupCd('guestos-cd', print) as cd:
        cd.prepare(VMID)
        assert pve.writes == [{'ide0': 'none,media=cdrom'}]
        pve.vm_status = 'stopped'
    assert pve.config == {'scsi0': 'x', 'ide2': 'local:iso/virtio.iso,media=cdrom'}


@pytest.mark.parametrize('config, storage, why', [
    ({f'ide{i}': 'local:x.iso,media=cdrom' for i in range(4)}, 'guestos-cd', 'no free CD drive'),
    ({}, '', 'WINDOWS_FILES_STORAGE is not set'),
])
def test_prepare_refuses(pve, config, storage, why):
    pve.config = config
    with pytest.raises(SetupCdUnusable, match=why):
        SetupCd(storage, print).prepare(VMID)
    assert pve.writes == []


def test_cd_holds_the_files_and_a_script_that_checks_them(app, pve, cd):
    answer_file, setup = f'<xml>{PASSWORD}</xml>'.encode(), b'setup' * 9000
    with app.app_context():
        cd.insert([(r'C:\Windows\System32\Sysprep\unattended.xml', answer_file)], setup)
    volid = f'guestos-cd:iso/guestos-{VMID}-{cd.token}.iso'
    assert pve.config['ide0'] == f'{volid},media=cdrom'
    label, files = _read(pve.isos[volid]['raw'])
    assert label == f'GUESTOS_{cd.token}'
    assert files['FILE1.BIN'] == answer_file and files['SETUP.BIN'] == setup
    script = files['RUN.PS1'].decode('utf-8-sig')
    assert f"$raw = Read-Checked 'FILE1.BIN' {len(answer_file)}" in script
    assert r"Write-Checked $raw 'C:\Windows\System32\Sysprep\unattended.xml'" in script
    assert f"$setupBytes = Read-Checked 'SETUP.BIN' {len(setup)}" in script
    assert 'Unprotect-CdBytes' not in script
    assert PASSWORD not in script and '{{' not in script
    # A read-only file of the template must not stop the build.
    assert script.index("SetAttributes($path, 'Normal')") < script.index('WriteAllBytes($path')
    assert "Remove-ItemProperty -Path 'HKLM:\\SOFTWARE\\GuestOS' -Name $name" in script
    assert 'SetupStatus' in script
    # Sysprep may start only after this build was claimed.
    assert script.index("'CreateNew'") < script.index('Start-Process')


@pytest.mark.parametrize('what, error, why', [
    ('upload', ResourceException(403, 'Permission check failed', '(/storage/guestos-cd)'), '403'),
    ('upload', ConnectionError('host pve.internal.example'), '^ConnectionError$'),
    ('task', 'no space left on device', 'no space left'),
    ('config', ResourceException(500, 'busy', ''), 'busy'),
])
def test_insert_failures_leave_nothing_behind(app, pve, cd, what, error, why):
    pve.fail[what] = error
    with app.app_context(), pytest.raises(SetupCdUnusable, match=why):
        cd.insert([('C:\\a', b'a')], b'b')
    pve.fail.clear()
    cd.remove()
    assert pve.isos == {} and pve.config['ide0'] == 'none,media=cdrom' and cd.lines == []


def test_old_leftovers_are_deleted_but_nothing_else(app, pve, cd):
    keep = ['guestos-cd:iso/virtio-win.iso', 'guestos-cd:iso/guestos-notes.iso']
    fresh = 'guestos-cd:iso/guestos-7-AAAAAAAA.iso'
    pve.isos = {v: {'ctime': 1} for v in [*keep, 'guestos-cd:iso/guestos-9-0A1B2C3D.iso']}
    pve.isos[fresh] = {'ctime': 2e9 - 3600}
    with app.app_context():
        cd.insert([('C:\\a', b'a')], b'b')
    assert set(pve.isos) == {*keep, fresh, cd.volume}


# --- removal ---------------------------------------------------------------------

def test_a_cd_that_cannot_be_taken_out_is_not_deleted_and_is_reported(app, pve, cd):
    with app.app_context():
        cd.insert([('C:\\a', b'a')], b'b')
    pve.fail['config'] = ResourceException(500, 'locked', '')
    cd.remove()
    assert list(pve.isos) == [cd.volume]
    assert len(cd.lines) == 1 and 'Delete it by hand' in cd.lines[0]
    pve.fail.clear()
    cd.remove()
    cd.remove()
    assert pve.isos == {} and pve.config['ide0'] == 'none,media=cdrom'


def test_removing_an_unused_cd_does_nothing(pve):
    with SetupCd('', print):
        pass
    assert pve.writes == []


# --- starting --------------------------------------------------------------------

def _run(cd):
    cd.run(lambda _msg: None)


def test_state_file_is_polled_after_the_script_starts(pve, cd, monkeypatch):
    sent = _guest(monkeypatch, ['state starting'])
    states = ['copying', 'sysprep']
    monkeypatch.setattr(sc, 'read_guest_file', lambda *_a, **_k: states.pop(0))
    _run(cd)
    assert len(sent) == 1
    assert states == []


def test_lost_replies_do_no_harm(pve, cd, monkeypatch):
    lost = Exception('guest agent timeout')
    sent = _guest(monkeypatch, [lost, 'state starting', lost, 'state copying', 'state sysprep'])
    _run(cd)
    assert len(sent) == 5 and len(set(sent)) == 1
    assert cd.token in sent[0] and 'CreateNew' not in sent[0]


def test_a_vm_that_shut_down_has_run_sysprep(pve, cd, monkeypatch):
    sent = _guest(monkeypatch, ['missing'])
    pve.vm_status = 'stopped'
    _run(cd)
    assert sent == []


def test_a_failure_before_sysprep_lets_the_agent_take_over(cd, monkeypatch):
    _guest(monkeypatch, ['state copying', 'state failed FILE1.BIN on the CD has 3 bytes instead of 9'])
    with pytest.raises(SetupCdUnusable, match='3 bytes instead of 9'):
        _run(cd)


@pytest.mark.parametrize('answer, why, seconds', [
    ('missing', 'does not see the CD', sc._SEE_CD_SECONDS),
    ('state copying', 'took too long', sc._COPY_SECONDS),
])
def test_gives_up_only_after_the_guest_confirmed(pve, cd, monkeypatch, answer, why, seconds):
    def run(_vmid, command):
        script = base64.b64decode(command.rsplit(' ', 1)[1]).decode('utf-16-le')
        if 'CreateNew' not in script:
            return f'GUESTOS_CD {answer}'
        assert pve.clock[0] - 2e9 > seconds
        cancels.append(script)
        if len(cancels) == 1:
            raise Exception('guest agent timeout')
        return 'GUESTOS_CD claim agent'

    cancels = []
    monkeypatch.setattr(sc, '_run_command_in_guest_once', run)
    with pytest.raises(SetupCdUnusable, match=why):
        _run(cd)
    assert len(cancels) == 2


def test_sysprep_that_won_the_claim_is_not_started_twice(cd, monkeypatch):
    monkeypatch.setattr(sc, '_run_command_in_guest_once', lambda _v, c: (
        'GUESTOS_CD claim sysprep'
        if 'CreateNew' in base64.b64decode(c.rsplit(' ', 1)[1]).decode('utf-16-le')
        else 'GUESTOS_CD missing'))
    _run(cd)


def test_silence_fails_the_build_instead_of_switching(cd, monkeypatch):
    _guest(monkeypatch, [Exception('guest agent timeout')])
    with pytest.raises(Exception, match='Not started a second time') as failed:
        _run(cd)
    assert not isinstance(failed.value, SetupCdUnusable)


# --- the whole build -------------------------------------------------------------

def _build(app, monkeypatch, storage='guestos-cd', **data):
    calls = _patch_workflow_side_effects(monkeypatch, clone_vmid=VMID)
    monkeypatch.setitem(app.config, 'WINDOWS_FILES_STORAGE', storage)
    task_id = str(uuid.uuid4())
    from app.celery_app import sysprep_workflow_task
    with app.app_context():
        db.session.add(Task(id=task_id, name='Sysprep Workflow', description='cd'))
        db.session.commit()
        sysprep_workflow_task.run(task_id, _workflow_data(administrator_password=PASSWORD, **data))
        task = db.session.get(Task, task_id)
        return calls, task.status, task.event_log


def test_build_by_cd(app, pve, monkeypatch):
    _guest(monkeypatch, ['state copying', 'state sysprep'])
    calls, status, log = _build(app, monkeypatch, file_delivery='cd')
    assert status == 'SUCCESS'
    assert calls['write_files'] == 0 and calls['sysprep_cmd'] == 0
    assert 'delivered on a CD, which started Sysprep' in log and PASSWORD not in log
    assert pve.isos == {} and pve.config['ide0'] == 'none,media=cdrom'


@pytest.mark.parametrize('break_it', ['prepare', 'upload', 'guest'])
def test_build_falls_back_to_the_agent(app, pve, monkeypatch, break_it):
    _guest(monkeypatch, ['state failed disk full'])
    if break_it == 'upload':
        pve.fail['upload'] = ResourceException(403, 'Forbidden', '')
    calls, status, log = _build(
        app, monkeypatch, storage='' if break_it == 'prepare' else 'guestos-cd', file_delivery='cd')
    assert status == 'SUCCESS'
    assert calls['write_files'] == 1 and calls['sysprep_cmd'] == 1
    assert 'Using the guest agent instead' in log and 'written through the guest agent' in log
    assert pve.isos == {}


def test_a_failed_build_deletes_its_cd(app, pve, monkeypatch):
    _guest(monkeypatch, [Exception('guest agent timeout')])
    calls, status, _log = _build(app, monkeypatch, file_delivery='cd')
    assert status == 'FAILURE' and calls['write_files'] == 0
    assert pve.isos == {} and pve.config['ide0'] == 'none,media=cdrom'


def test_the_agent_stays_the_default(app, pve, monkeypatch):
    calls, status, log = _build(app, monkeypatch)
    assert status == 'SUCCESS' and calls['write_files'] == 1
    assert 'written through the guest agent' in log and 'CD' not in log
    assert pve.writes == []


def test_server_default_cd(app, pve, monkeypatch):
    monkeypatch.setitem(app.config, 'WINDOWS_FILE_DELIVERY', 'cd')
    _guest(monkeypatch, ['state sysprep'])
    calls, status, _log = _build(app, monkeypatch)
    assert status == 'SUCCESS' and calls['write_files'] == 0


def test_both_ways_deliver_the_same_files(app, pve, cd, monkeypatch):
    import app.sysprep_render as sr
    written = {}
    monkeypatch.setattr(sr, 'write_file_to_guest',
                        lambda _v, raw, path, held_ok=False: written.__setitem__(path, raw))
    monkeypatch.setattr(sr, 'run_command_in_guest', lambda *_a, **_k: '')
    monkeypatch.setattr(sr, '_unlock_guest_path', lambda *_a: None)
    monkeypatch.setattr(cd, 'run', lambda _progress: None)
    on_cd = {}
    monkeypatch.setattr(cd, 'insert', lambda files, setup: on_cd.update(files, setup=setup))
    with app.app_context():
        sr._write_sysprep_files(VMID, b'xml', b'setup', b'complete', data={})
        sr._start_sysprep_from_cd(cd, b'xml', b'setup', b'complete', data={}, on_progress=None)
    assert written.pop(r'C:\Windows\Temp\GuestOS-setup.staged.ps1') == b'setup'
    assert on_cd.pop('setup') == on_cd.pop(r'C:\GuestOS\setup.ps1') == b'setup'
    assert on_cd == written and len(on_cd) == 7


def test_encrypted_cd_hides_the_password_and_arms_sku(app, pve, monkeypatch):
    monkeypatch.setitem(app.config, 'WINDOWS_CD_ENCRYPT', True)
    answer_file = f'<xml>{PASSWORD}</xml>'.encode()
    with app.app_context():
        cd = SetupCd('guestos-cd', print)
        cd.prepare(VMID)
        cd.arm_key()
        cd.insert([(r'C:\Windows\System32\Sysprep\unattended.xml', answer_file)], b'setup-secret')
    assert 'sku=' in pve.config['smbios1']
    volid = f'guestos-cd:iso/guestos-{VMID}-{cd.token}.iso'
    _label, files = _read(pve.isos[volid]['raw'])
    assert PASSWORD.encode() not in files['FILE1.BIN']
    assert b'setup-secret' not in files['SETUP.BIN']
    script = files['RUN.PS1'].decode('utf-8-sig')
    assert 'SystemSKU' in script
    assert 'Win32_ComputerSystemProduct' in script
    assert 'Unprotect-CdBytes' in script
    from app.setup_cd_crypto import decrypt
    assert decrypt(cd.key, files['FILE1.BIN']) == answer_file
    assert decrypt(cd.key, files['SETUP.BIN']) == b'setup-secret'
    cd.remove()
    assert 'sku=' not in (pve.config.get('smbios1') or '')


def test_plaintext_cd_does_not_touch_smbios(app, pve, cd):
    with app.app_context():
        cd.arm_key()
        cd.insert([(r'C:\Windows\System32\Sysprep\unattended.xml', b'<xml/>')], b'setup')
    assert 'smbios1' not in pve.config
    volid = f'guestos-cd:iso/guestos-{VMID}-{cd.token}.iso'
    _label, files = _read(pve.isos[volid]['raw'])
    assert files['FILE1.BIN'] == b'<xml/>'


def test_encrypted_cd_is_started_through_the_agent_at_once(app, pve, monkeypatch):
    monkeypatch.setitem(app.config, 'WINDOWS_CD_ENCRYPT', True)
    sent = _guest(monkeypatch, ['state sysprep'])
    began = pve.clock[0]
    with app.app_context():
        cd = SetupCd('guestos-cd', print)
        cd.prepare(VMID)
        cd.run(lambda _msg: None)
    assert len(sent) == 1 and pve.clock[0] == began


@pytest.mark.parametrize('break_it', ['prepare', 'key', 'upload', 'guest'])
def test_an_encrypted_build_stops_when_its_cd_fails(app, pve, monkeypatch, break_it):
    monkeypatch.setitem(app.config, 'WINDOWS_CD_ENCRYPT', True)
    _guest(monkeypatch, ['state failed SMBIOS SKU is empty; the setup CD key is missing'])
    if break_it in ('key', 'upload'):
        pve.fail['config' if break_it == 'key' else 'upload'] = ResourceException(403, 'Forbidden', '')
    calls, status, log = _build(
        app, monkeypatch, storage='' if break_it == 'prepare' else 'guestos-cd', file_delivery='cd')
    assert status == 'FAILURE'
    assert calls['write_files'] == 0 and calls['sysprep_cmd'] == 0
    assert 'encrypted setup CD could not be used' in log and PASSWORD not in log
    assert pve.isos == {} and 'sku=' not in (pve.config.get('smbios1') or '')


def test_an_encrypted_server_still_takes_the_agent_when_asked(app, pve, monkeypatch):
    monkeypatch.setitem(app.config, 'WINDOWS_CD_ENCRYPT', True)
    calls, status, _log = _build(app, monkeypatch, file_delivery='agent')
    assert status == 'SUCCESS' and calls['write_files'] == 1


def test_a_missing_key_is_reported_to_guestos(app, pve, monkeypatch):
    monkeypatch.setitem(app.config, 'WINDOWS_CD_ENCRYPT', True)
    with app.app_context():
        cd = SetupCd('guestos-cd', print)
        cd.prepare(VMID)
        cd.insert([('C:\\a', b'a')], b'b')
    script = _read(pve.isos[cd.volume]['raw'])[1]['RUN.PS1'].decode('utf-8-sig')
    # Inside the try block, whose catch writes the "failed" state.
    assert script.index("Set-State 'copying'") < script.index('$key = Get-CdKey') < script.index("Set-State ('failed '")
