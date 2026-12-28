"""Hand the Windows setup files to a clone on a small CD (WINDOWS_FILE_DELIVERY=cd).

The guest agent only starts a script that is on the CD. The script copies the
files, checks them and starts Sysprep on its own, so lost agent replies do no
harm. The CD holds the Administrator password: it exists only while the build
needs it, on a storage that only GuestOS should read (docs/INSTALL.md).
With WINDOWS_CD_ENCRYPT the files on the CD are ciphertext and the one-time
key sits in SMBIOS sku for those same minutes.
"""
from __future__ import annotations

import io
import logging
import re
import secrets
import time

import pycdlib
from flask import current_app, render_template
from proxmoxer import ResourceException

from app.proxmox import (
    _get_vm_node,
    _ps_encoded,
    _require_proxmox_api,
    _run_command_in_guest_once,
    ProxmoxUnavailableError,
    read_guest_file,
)
from app.setup_cd_crypto import encrypt, new_key, smbios1_with_sku, smbios1_without_sku

TASK_NAME = 'GuestOS-SetupCD'
SYSPREP_EXE = r'C:\Windows\System32\Sysprep\sysprep.exe'
SYSPREP_ARGS = r'/generalize /oobe /shutdown /unattend:C:\Windows\System32\Sysprep\unattended.xml'

_ISO_NAME_RE = re.compile(r'iso/guestos-\d+-[0-9A-F]{8}\.iso$')
_LEFTOVER_AFTER = 24 * 3600
_CD_SLOTS = ('ide2', 'ide0', 'ide1', 'ide3')

# How long the guest may take to see the CD, to copy the files, and to answer at all.
_SEE_CD_SECONDS = 90
_COPY_SECONDS = 300
_ANSWER_SECONDS = 900
_POLL_SECONDS = 5
# How long to wait for a template watcher to start Sysprep before asking QGA.
_WATCH_SECONDS = 120


class SetupCdUnusable(Exception):
    """The CD did not work and Sysprep cannot have started: the agent may take over."""


def _reason(exc):
    """Short text for the job log. Connection errors name the host, so only their type."""
    if isinstance(exc, (ResourceException, ProxmoxUnavailableError, SetupCdUnusable)):
        return ' '.join(str(exc).split())[:300]
    return type(exc).__name__


def build_iso(label, files):
    """ISO 9660 image as bytes. ``files`` maps 8.3 upper-case names to bytes."""
    iso = pycdlib.PyCdlib()
    iso.new(vol_ident=label)
    for name, raw in files.items():
        iso.add_fp(io.BytesIO(raw), len(raw), f'/{name};1')
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    return out.getvalue()


class _Upload(io.BytesIO):
    """Named like an open file, which is how proxmoxer finds the file name."""

    def __init__(self, raw, name):
        super().__init__(raw)
        self.name = name


class SetupCd:
    """One build's CD. Leaving the ``with`` block takes it out and deletes it."""

    def __init__(self, storage, log):
        self.storage = storage
        self.log = log
        self.token = secrets.token_hex(4).upper()
        self.base = rf'C:\Windows\Temp\GuestOS-SetupCD-{self.token}'
        self.vmid = self.node = self.slot = self.name = None
        self.added_drive = False
        try:
            self.encrypt = bool(current_app.config.get('WINDOWS_CD_ENCRYPT'))
        except RuntimeError:
            self.encrypt = False
        self.key = new_key() if self.encrypt else None
        self._sku_before = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.remove()

    @property
    def volume(self):
        return f'{self.storage}:iso/{self.name}'

    def _node(self):
        return _require_proxmox_api(self.vmid).nodes(self.node)

    def _vm(self):
        return self._node().qemu(self.vmid)

    def _content(self):
        return self._node().storage(self.storage).content

    def _wait(self, upid, what):
        if not (isinstance(upid, str) and upid.startswith('UPID:')):
            return
        task = self._node().tasks(upid).status
        deadline = time.time() + 120
        while time.time() < deadline:
            status = task.get()
            if status.get('status') != 'running':
                if status.get('exitstatus') != 'OK':
                    raise SetupCdUnusable(f"{what} failed: {status.get('exitstatus')}")
                return
            time.sleep(1)
        raise SetupCdUnusable(f'{what} did not finish in time')

    def prepare(self, vmid):
        """Before the first boot: make sure the clone has a CD drive (IDE has no hot-plug)."""
        self.vmid = vmid
        try:
            self.node = _get_vm_node(vmid)
            if not self.node:
                raise SetupCdUnusable(f'VM {vmid} not found')
            if not self.storage:
                raise SetupCdUnusable('WINDOWS_FILES_STORAGE is not set')
            config = self._vm().config.get() or {}
            self.slot = next(
                (k for k in _CD_SLOTS if str(config.get(k, '')).startswith('none,')), None
            )
            if not self.slot:
                free = next((k for k in _CD_SLOTS if k not in config), None)
                if not free:
                    raise SetupCdUnusable('the VM has no free CD drive')
                self._vm().config.set(**{free: 'none,media=cdrom'})
                self.slot, self.added_drive = free, True
        except ProxmoxUnavailableError:
            raise
        except Exception as e:  # noqa: BLE001
            raise SetupCdUnusable(_reason(e)) from e

    def _delete_leftovers(self):
        """ISOs of builds whose worker was killed before it could clean up."""
        try:
            for item in self._content().get(content='iso') or []:
                volid = str(item.get('volid') or '')
                age = time.time() - float(item.get('ctime') or time.time())
                if _ISO_NAME_RE.search(volid) and age > _LEFTOVER_AFTER:
                    self._content()(volid).delete()
        except Exception as e:  # noqa: BLE001
            logging.warning('Old setup CDs on %s not removed: %s', self.storage, _reason(e))

    def arm_key(self):
        """Put the one-time key in SMBIOS sku. Call before the clone boots."""
        if not self.encrypt or not self.vmid:
            return
        try:
            config = self._vm().config.get() or {}
            self._sku_before = config.get('smbios1') or ''
            self._vm().config.set(smbios1=smbios1_with_sku(self._sku_before, self.key))
        except ProxmoxUnavailableError:
            raise
        except Exception as e:  # noqa: BLE001
            raise SetupCdUnusable(_reason(e)) from e

    def _clear_key(self):
        if self._sku_before is None or not self.vmid:
            return
        try:
            current = (self._vm().config.get() or {}).get('smbios1') or ''
            restored = self._sku_before or smbios1_without_sku(current)
            if restored:
                self._vm().config.set(smbios1=restored)
            elif current:
                self._vm().config.set(delete='smbios1')
        except Exception as e:  # noqa: BLE001
            logging.warning('VM %s: setup CD key not cleared from SMBIOS: %s',
                            self.vmid, _reason(e))
        else:
            self._sku_before = None

    def _pack(self, raw):
        return encrypt(self.key, raw) if self.encrypt else raw

    def insert(self, files, setup_ps1):
        """Create, upload and insert the CD. ``files`` is ``[(guest path, bytes)]``."""
        try:
            packed = [(path, self._pack(raw)) for path, raw in files]
            setup_on_cd = self._pack(setup_ps1)
            on_cd = {f'FILE{i}.BIN': raw for i, (_path, raw) in enumerate(packed, 1)}
            listing = [
                {'name': name, 'size': len(raw), 'path': path}
                for (path, raw), name in zip(packed, on_cd)
            ]
            on_cd['SETUP.BIN'] = setup_on_cd
            on_cd['RUN.PS1'] = render_template(
                'sysprep/GuestOS-RunFromCd.ps1',
                base=self.base, task=TASK_NAME, files=listing,
                setup={'name': 'SETUP.BIN', 'size': len(setup_on_cd)},
                program=SYSPREP_EXE, arguments=SYSPREP_ARGS,
                decrypt=self.encrypt,
            ).encode('utf-8-sig')
            image = build_iso(f'GUESTOS_{self.token}', on_cd)
            self._delete_leftovers()
            self.name = f'guestos-{self.vmid}-{self.token}.iso'
            self._wait(
                self._node().storage(self.storage).upload.post(
                    content='iso', filename=_Upload(image, self.name)),
                'Uploading the setup CD',
            )
            self._vm().config.set(**{self.slot: f'{self.volume},media=cdrom'})
        except ProxmoxUnavailableError:
            raise
        except Exception as e:  # noqa: BLE001
            raise SetupCdUnusable(_reason(e)) from e

    def remove(self):
        """Take the CD out and delete it. Safe to call again.

        The file is deleted only once the VM no longer names it: a VM whose CD
        file is gone does not start.
        """
        if not self.vmid:
            return
        for attempt in (1, 2, 3):
            try:
                if self.name:
                    if self.volume in str((self._vm().config.get() or {}).get(self.slot, '')):
                        self._vm().config.set(**{self.slot: 'none,media=cdrom'})
                    if any(i.get('volid') == self.volume
                           for i in self._content().get(content='iso') or []):
                        self._wait(self._content()(self.volume).delete(), 'Deleting the setup CD')
                    self.name = None
                if self.added_drive and self._vm().status.current.get().get('status') == 'stopped':
                    self._vm().config.set(delete=self.slot)
                    self.added_drive = False
                self._clear_key()
                return
            except Exception as e:  # noqa: BLE001
                logging.warning('VM %s: setup CD not removed (attempt %s): %s',
                                self.vmid, attempt, _reason(e))
                if attempt < 3:
                    time.sleep(5)
        self._clear_key()
        if self.name:
            held = ('it holds encrypted setup files' if self.encrypt
                    else 'it holds the Administrator password')
            self.log(f'The setup CD {self.volume} is still there. Delete it by hand: '
                     f'{held}.')

    def _ask(self, script):
        """The guest's answer, or None when it gave none."""
        try:
            out = _run_command_in_guest_once(
                self.vmid,
                'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass '
                f'-EncodedCommand {_ps_encoded(script)}',
            ) or ''
        except Exception as e:  # noqa: BLE001
            logging.info('VM %s: no answer about the setup CD: %s', self.vmid, _reason(e))
            return None
        found = re.search(r'GUESTOS_CD (\S[^\r\n]*)', out)
        return found[1].strip() if found else None

    def _read_state(self):
        """The CD script's state file, or None when it cannot be read yet."""
        text = read_guest_file(self.vmid, f'{self.base}.state')
        if text is None:
            return None
        state = ' '.join(text.split())
        return state or None

    def _start_script(self):
        # Safe to send again after a lost reply: only the first one starts the task.
        return (
            "$ErrorActionPreference = 'Stop'; "
            f"$base = '{self.base}'; "
            "function Say($s) { Write-Output ('GUESTOS_CD ' + $s); exit 0 }; "
            'if (Test-Path -LiteralPath "$base.state") { '
            'Say (\'state \' + [string](Get-Content -LiteralPath "$base.state" -Raw)) }; '
            "$cd = Get-CimInstance Win32_LogicalDisk -Filter "
            f"\"DriveType=5 AND VolumeName='GUESTOS_{self.token}'\"; "
            "if (-not $cd) { Say 'missing' }; "
            "try { "
            "$a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "
            "('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File ' "
            "+ $cd.DeviceID + '\\RUN.PS1'); "
            "$p = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest; "
            "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
            "-ExecutionTimeLimit (New-TimeSpan -Hours 2); "
            f"Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $a -Principal $p -Settings $s "
            "-Force | Out-Null; "
            '[IO.File]::WriteAllText("$base.state", \'starting\'); '
            f"Start-ScheduledTask -TaskName '{TASK_NAME}' "
            '} catch { [IO.File]::WriteAllText("$base.state", (\'failed \' + $_.Exception.Message)) }; '
            'Say (\'state \' + [string](Get-Content -LiteralPath "$base.state" -Raw))'
        )

    def _cancel_script(self):
        return (
            f"$base = '{self.base}'; "
            "try { $f = [IO.File]::Open(\"$base.claim\", 'CreateNew'); "
            "$w = [Text.Encoding]::ASCII.GetBytes('agent'); $f.Write($w, 0, $w.Length); $f.Close(); "
            f"}} catch {{ }}; "
            "$who = [string](Get-Content -LiteralPath \"$base.claim\" -Raw -ErrorAction SilentlyContinue); "
            f"if ($who -eq 'agent') {{ Stop-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue; "
            f"Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false -ErrorAction SilentlyContinue }}; "
            "Write-Output ('GUESTOS_CD claim ' + $who)"
        )

    def run(self, on_progress):
        """Start the script on the CD and return once Sysprep has started.

        Raises :class:`SetupCdUnusable` only when the guest confirmed that this
        CD will not start Sysprep any more. Silence is never read as a failure.
        """
        began = time.time()
        first_state = problem = None
        started = False
        if self.encrypt and self._wait_for_watcher():
            return
        while time.time() - began < _ANSWER_SECONDS:
            if self._stopped():
                return
            now = time.time()
            state = self._read_state() if started else None
            answer = None
            if state is None:
                answer = self._ask(self._start_script())
                state = answer[len('state '):] if (answer or '').startswith('state ') else None
            if state is not None:
                started = True
                first_state = first_state or now
                if state.startswith('sysprep'):
                    return
                if state.startswith('failed'):
                    raise SetupCdUnusable(state[len('failed'):].strip() or 'the script on the CD failed')
                on_progress('Windows is copying the setup files from the CD...')
                if now - first_state > _COPY_SECONDS:
                    problem = 'copying the files took too long'
            elif answer == 'missing' and now - began > _SEE_CD_SECONDS:
                problem = 'Windows does not see the CD'
            if problem:
                claim = self._ask(self._cancel_script())
                if claim == 'claim agent':
                    raise SetupCdUnusable(problem)
                if claim == 'claim sysprep':
                    return
            time.sleep(_POLL_SECONDS)
        raise Exception(
            'The guest agent did not say whether the setup CD started Sysprep, and the VM is still '
            f'running. Not started a second time. See {self.base}.log in the guest.'
        )

    def _wait_for_watcher(self):
        """True when a template watcher already started Sysprep.

        Uses only Proxmox VM status and, when the agent answers, the state file.
        A silent agent is not a failure: the VM shutting down is enough.
        """
        deadline = time.time() + _WATCH_SECONDS
        while time.time() < deadline:
            if self._stopped():
                return True
            state = self._read_state()
            if state and state.startswith('sysprep'):
                return True
            if state and state.startswith('failed'):
                raise SetupCdUnusable(state[len('failed'):].strip() or 'the script on the CD failed')
            time.sleep(_POLL_SECONDS)
        return False

    def _stopped(self):
        try:
            return self._vm().status.current.get().get('status') == 'stopped'
        except Exception as e:  # noqa: BLE001
            logging.info('VM %s: status not read: %s', self.vmid, _reason(e))
            return False


def wants_cd(data):
    """True when this build should use the CD (request first, then the server default)."""
    choice = data.get('file_delivery') or current_app.config.get('WINDOWS_FILE_DELIVERY')
    return choice == 'cd'
