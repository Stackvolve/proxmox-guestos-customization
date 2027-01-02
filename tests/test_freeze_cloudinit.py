"""Removing the Cloud-Init drive: the guest shuts down first, and always comes back."""
import itertools

import pytest

import app.proxmox as px


class _Vm:
    def __init__(self, obeys=True, refuses=False):
        self.state, self.obeys, self.refuses, self.calls = 'running', obeys, refuses, []
        self.status = self.current = self.shutdown = self
        self.stop = type('Stop', (), {'post': lambda _self: self._set('stop', 'stopped')})()

    def nodes(self, _node):
        return self

    def qemu(self, _vmid):
        return self

    def get(self):
        return {'status': self.state}

    def _set(self, call, state):
        self.calls.append(call)
        self.state = state

    def post(self, timeout):
        if self.refuses:
            raise RuntimeError('no agent')
        self._set('shutdown', 'stopped' if self.obeys else 'running')


@pytest.fixture
def vm(monkeypatch):
    def use(**kwargs):
        made = _Vm(**kwargs)
        ticks = itertools.count(0, 5)
        monkeypatch.setattr(px, 'get_proxmox_api', lambda: made)
        monkeypatch.setattr(px, '_get_vm_node', lambda _vmid: 'pve')
        monkeypatch.setattr(px, 'power_on_vm', lambda _vmid: made._set('start', 'running'))
        monkeypatch.setattr(px.time, 'sleep', lambda _s: None)
        monkeypatch.setattr(px.time, 'time', lambda: next(ticks))
        monkeypatch.setattr(px, 'detach_cloudinit_drive', lambda _vmid, clear_ci_fields: made.calls.append('detach') or {})
        return made
    return use


@pytest.mark.parametrize('kind,calls', [
    ({}, ['shutdown', 'detach', 'start']),
    ({'obeys': False}, ['shutdown', 'stop', 'detach', 'start']),
    ({'refuses': True}, ['stop', 'detach', 'start']),
])
def test_the_power_is_cut_only_when_the_guest_does_not_shut_down(vm, kind, calls):
    made = vm(**kind)
    px.freeze_linux_cloudinit(100)
    assert made.calls == calls


def test_the_vm_starts_again_when_the_drive_cannot_be_removed(vm, monkeypatch):
    made = vm()

    def fail(*_args, **_kwargs):
        raise RuntimeError('locked')

    monkeypatch.setattr(px, 'detach_cloudinit_drive', fail)
    with pytest.raises(RuntimeError, match='locked'):
        px.freeze_linux_cloudinit(100)
    assert made.calls == ['shutdown', 'start']
