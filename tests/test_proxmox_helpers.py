import types

import pytest

import app.proxmox as pm


def test_get_proxmox_api_uses_token_when_configured(app, monkeypatch):
    seen = {}

    def fake(host, **kwargs):
        seen['host'] = host
        seen.update(kwargs)
        return object()

    monkeypatch.setitem(app.config, 'PROXMOX_HOST', 'pve.lab')
    monkeypatch.setitem(app.config, 'PROXMOX_USER', 'guestos@pve')
    monkeypatch.setitem(app.config, 'PROXMOX_PASSWORD', 'unused')
    monkeypatch.setitem(app.config, 'PROXMOX_TOKEN_ID', 'guestos@pve!api')
    monkeypatch.setitem(app.config, 'PROXMOX_TOKEN_SECRET', 'token-secret')
    monkeypatch.setattr(pm, 'ProxmoxAPI', fake)
    assert pm.get_proxmox_api() is not None
    assert seen['user'] == 'guestos@pve'
    assert seen['token_name'] == 'api'
    assert seen['token_value'] == 'token-secret'
    assert 'password' not in seen


@pytest.mark.parametrize('auth, uses', [('password', 'password'), ('token', 'token_value'), ('', 'token_value')])
def test_proxmox_auth_decides_when_both_logins_are_there(app, monkeypatch, auth, uses):
    seen = {}
    for key, value in {'PROXMOX_HOST': 'pve.lab', 'PROXMOX_USER': 'guestos@pve', 'PROXMOX_PASSWORD': 'pw',
                       'PROXMOX_TOKEN_ID': 'api', 'PROXMOX_TOKEN_SECRET': 'old', 'PROXMOX_AUTH': auth}.items():
        monkeypatch.setitem(app.config, key, value)
    monkeypatch.setattr(pm, 'ProxmoxAPI', lambda _host, **kwargs: seen.update(kwargs) or object())
    assert pm.get_proxmox_api() is not None
    assert {'password', 'token_value'} & set(seen) == {uses}


def test_token_auth_without_a_token_does_not_use_the_password(app, monkeypatch):
    for key, value in {'PROXMOX_PASSWORD': 'pw', 'PROXMOX_TOKEN_ID': '', 'PROXMOX_TOKEN_SECRET': '',
                       'PROXMOX_AUTH': 'token'}.items():
        monkeypatch.setitem(app.config, key, value)
    monkeypatch.setattr(pm, 'ProxmoxAPI', lambda *_a, **_k: pytest.fail('connected'))
    assert pm.get_proxmox_api() is None


@pytest.mark.parametrize('text', ['starting', 'done', 'okay', 'copying', 'failed disk full'])
def test_guest_file_text_is_not_decoded_twice(monkeypatch, text):
    class Api:
        def __getattr__(self, _name):
            return self

        def __call__(self, *_a, **_k):
            return self

        def get(self, **_kwargs):
            return {'content': text}

    monkeypatch.setattr(pm, 'get_proxmox_api', Api)
    monkeypatch.setattr(pm, '_get_vm_node', lambda _vmid: 'n1')
    assert pm.read_guest_file(155, r'C:\x.state') == text


# --- _update_vm_tags ---

class _FakeConfigEndpoint:
    def __init__(self, store):
        self._store = store

    def get(self):
        return {'tags': self._store['tags']}

    def set(self, tags=None):
        self._store['tags'] = tags


class _FakeQemuTags:
    def __init__(self, store):
        self.config = _FakeConfigEndpoint(store)


class _FakeNodesTags:
    def __init__(self, store):
        self._store = store

    def __call__(self, _node):
        return self

    def qemu(self, _vmid):
        return _FakeQemuTags(self._store)


class _FakeProxmoxTags:
    def __init__(self, store):
        self.nodes = _FakeNodesTags(store)


def test_update_vm_tags_replaces_lifecycle_and_keeps_others(monkeypatch):
    store = {'tags': 'uuid:abc,lifecycle-cloning'}
    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _FakeProxmoxTags(store))
    ok, _msg = pm._update_vm_tags(1, 'node1', tags_to_add=['lifecycle-ready'])
    assert ok is True
    tags = set(store['tags'].split(','))
    assert 'lifecycle-ready' in tags
    assert 'lifecycle-cloning' not in tags  # previous lifecycle tag replaced
    assert 'uuid:abc' in tags  # non-lifecycle tags preserved


def test_update_vm_tags_parses_semicolon_delimiter(monkeypatch):
    store = {'tags': 'uuid:abc;lifecycle-cloning;failed-customization'}
    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _FakeProxmoxTags(store))
    ok, _msg = pm._update_vm_tags(1, 'node1', tags_to_add=['lifecycle-ready'])
    assert ok is True
    assert ';' in store['tags']
    tags = set(pm._split_proxmox_tag_list(store['tags']))
    assert 'lifecycle-ready' in tags
    assert 'lifecycle-cloning' not in tags
    assert 'uuid:abc' in tags
    assert 'failed-customization' in tags  # only cleared via set_lifecycle_tag ready


def test_set_lifecycle_ready_clears_failed_customization(monkeypatch):
    store = {'tags': 'uuid:abc;lifecycle-failed;failed-customization'}
    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _FakeProxmoxTags(store))
    monkeypatch.setattr(pm, '_get_vm_node', lambda vmid: 'node1')
    ok, _msg = pm.set_lifecycle_tag(1, 'lifecycle-ready')
    assert ok is True
    tags = set(pm._split_proxmox_tag_list(store['tags']))
    assert 'lifecycle-ready' in tags
    assert 'lifecycle-failed' not in tags
    assert 'failed-customization' not in tags
    assert 'uuid:abc' in tags


def test_get_vm_node_retries_connection_abort_then_finds_vm(monkeypatch):
    calls = {'n': 0}

    class _Resources:
        def get(self, type='vm'):
            calls['n'] += 1
            if calls['n'] < 3:
                raise ConnectionError(
                    "('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"
                )
            return [{'vmid': 131, 'node': 'pve'}]

    class _Cluster:
        resources = _Resources()

    class _Api:
        cluster = _Cluster()

    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _Api())
    monkeypatch.setattr(pm.time, 'sleep', lambda _s: None)
    assert pm._get_vm_node(131) == 'pve'
    assert calls['n'] == 3


def test_get_vm_node_raises_when_proxmox_stays_unreachable(monkeypatch):
    class _Resources:
        def get(self, type='vm'):
            raise ConnectionError("('Connection aborted.', RemoteDisconnected('gone'))")

    class _Cluster:
        resources = _Resources()

    class _Api:
        cluster = _Cluster()

    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _Api())
    monkeypatch.setattr(pm.time, 'sleep', lambda _s: None)
    try:
        pm._get_vm_node(131)
    except pm.ProxmoxUnavailableError as e:
        assert 'VM 131' in str(e)
    else:
        raise AssertionError('expected ProxmoxUnavailableError')


def test_get_vm_node_missing_vm_is_none(monkeypatch):
    class _Resources:
        def get(self, type='vm'):
            return [{'vmid': 1, 'node': 'pve'}]

    class _Cluster:
        resources = _Resources()

    class _Api:
        cluster = _Cluster()

    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _Api())
    assert pm._get_vm_node(131) is None


def test_set_lifecycle_tag_survives_connection_abort(monkeypatch):
    monkeypatch.setattr(
        pm, '_get_vm_node',
        lambda _vmid: (_ for _ in ()).throw(pm.ProxmoxUnavailableError('Could not read VM 131')),
    )
    ok, msg = pm.set_lifecycle_tag(131, 'lifecycle-customizing')
    assert ok is False
    assert 'VM 131' in msg


def test_is_windows_ostype():
    assert pm.is_windows_ostype('win11') is True
    assert pm.is_windows_ostype('WIN10') is True
    assert pm.is_windows_ostype('l26') is False
    assert pm.is_windows_ostype(None) is False
    assert pm.is_windows_ostype('') is False


def test_build_net_config_preserves_mtu_and_extras():
    existing = (
        'virtio=AA:BB:CC:DD:EE:FF,bridge=vmbr1,firewall=1,mtu=1500,queues=2'
    )
    got = pm._build_net_config('vmbr0', 100, existing)
    assert got.startswith('virtio=AA:BB:CC:DD:EE:FF,bridge=vmbr0,tag=100')
    assert 'mtu=1500' in got
    assert 'firewall=1' in got
    assert 'queues=2' in got
    assert 'bridge=vmbr1' not in got


def test_build_net_config_plain_template_has_no_mtu():
    got = pm._build_net_config(
        'vmbr0', None, 'virtio=AA:BB:CC:DD:EE:FF,bridge=vmbr0'
    )
    assert got == 'virtio=AA:BB:CC:DD:EE:FF,bridge=vmbr0'
    assert 'mtu=' not in got


class _FakeConfigGet:
    def __init__(self, cfg):
        self._cfg = cfg

    def get(self):
        return self._cfg


class _FakeQemuConfig:
    def __init__(self, configs):
        self._configs = configs
        self.config = None

    def __call__(self, vmid):
        self.config = _FakeConfigGet(self._configs[int(vmid)])
        return self


class _FakeNodeConfig:
    def __init__(self, configs):
        self._qemu = _FakeQemuConfig(configs)

    def qemu(self, vmid):
        return self._qemu(vmid)


class _FakeNodesConfig:
    def __init__(self, configs):
        self._node = _FakeNodeConfig(configs)

    def __call__(self, _node):
        return self._node


class _FakeClusterResources:
    def __init__(self, vms):
        self._vms = vms

    def get(self, type=None):
        return self._vms


class _FakeProxmoxTemplates:
    def __init__(self, vms, configs):
        self.cluster = type('C', (), {'resources': _FakeClusterResources(vms)})()
        self.nodes = _FakeNodesConfig(configs)


def test_get_template_vms_windows_only(monkeypatch):
    vms = [
        {'vmid': 100, 'name': 'win-tpl', 'template': 1, 'node': 'pve'},
        {'vmid': 101, 'name': 'linux-tpl', 'template': 1, 'node': 'pve'},
        {'vmid': 102, 'name': 'not-tpl', 'template': 0, 'node': 'pve'},
    ]
    configs = {
        100: {'ostype': 'win11'},
        101: {'ostype': 'l26'},
        102: {'ostype': 'win10'},
    }
    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _FakeProxmoxTemplates(vms, configs))
    out = pm.get_template_vms()
    assert [t['vmid'] for t in out] == [100]


def test_require_windows_guest_rejects_linux(monkeypatch):
    configs = {50: {'ostype': 'l26'}}
    vms = [{'vmid': 50, 'name': 'web', 'node': 'pve'}]
    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _FakeProxmoxTemplates(vms, configs))
    try:
        pm.require_windows_guest(50)
        assert False, 'expected ValueError'
    except ValueError as e:
        assert 'not a Windows guest' in str(e)


def test_require_sysprep_existing_always_rejects(monkeypatch):
    try:
        pm.require_sysprep_existing_target(121)
        assert False, 'expected ValueError'
    except ValueError as e:
        assert 'disabled' in str(e).lower()


def test_require_sysprep_template_rejects_non_template(monkeypatch):
    vms = [{'vmid': 121, 'name': 'prod', 'template': 0, 'node': 'pve'}]
    configs = {121: {'ostype': 'win10'}}
    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _FakeProxmoxTemplates(vms, configs))
    try:
        pm.require_sysprep_template(121)
        assert False, 'expected ValueError'
    except ValueError as e:
        assert 'not a proxmox template' in str(e).lower()


def test_require_sysprep_template_accepts_windows_template(monkeypatch):
    vms = [{'vmid': 120, 'name': 'tpl', 'template': 1, 'node': 'pve'}]
    configs = {120: {'ostype': 'win10'}}
    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _FakeProxmoxTemplates(vms, configs))
    assert pm.require_sysprep_template(120) == 'win10'


def test_windows_server_name_matcher():
    assert pm._looks_like_windows_server_name('WIN-SERVER2019-TPL') is True
    assert pm._looks_like_windows_server_name('Windows 2019 Core') is True
    assert pm._looks_like_windows_server_name('ws2019-base') is True
    assert pm._looks_like_windows_server_name('tpl-win-server2022') is True
    assert pm._looks_like_windows_server_name('WS2025-DC') is True
    assert pm._looks_like_windows_server_name('w2k22-base') is True
    assert pm._looks_like_windows_server_name('Windows11-template') is False


def test_is_windows_server_template_uses_vm_name(monkeypatch):
    vms = [{'vmid': 120, 'name': 'tpl-win-server2019', 'template': 1, 'node': 'pve'}]
    configs = {120: {'ostype': 'win10', 'name': 'ignored'}}
    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _FakeProxmoxTemplates(vms, configs))
    assert pm.is_windows_server_template(120) is True
    # Deprecated alias still works.
    assert pm.is_windows_server_2019_template(120) is True


def test_is_windows_server_template_2022_and_2025_names(monkeypatch):
    for vmid, name in ((121, 'tpl-server2022'), (122, 'win-server-2025-dc')):
        vms = [{'vmid': vmid, 'name': name, 'template': 1, 'node': 'pve'}]
        configs = {vmid: {'ostype': 'win11', 'name': 'ignored'}}
        monkeypatch.setattr(pm, 'get_proxmox_api', lambda v=vms, c=configs: _FakeProxmoxTemplates(v, c))
        assert pm.is_windows_server_template(vmid) is True
        assert pm.classify_windows_guest_family(vmid) == 'server'


def test_delete_vm_stops_then_deletes(monkeypatch):
    calls = {'stop': 0, 'delete': 0}

    class _Postable:
        def __init__(self, key):
            self._key = key

        def post(self, **_kwargs):
            calls[self._key] += 1

    class _StatusCurrent:
        def get(self):
            if calls['stop'] == 0:
                return {'status': 'running'}
            return {'status': 'stopped'}

    class _Status:
        def __init__(self):
            self.current = _StatusCurrent()
            self.stop = _Postable('stop')
            self.shutdown = _Postable('stop')

    class _Qemu:
        def __init__(self):
            self.status = _Status()

        def delete(self, **params):
            calls['delete'] += 1
            assert params.get('purge') == 1
            return {'ok': 1}

    class _Node:
        def qemu(self, vmid):
            assert vmid == 9055
            return _Qemu()

    class _Nodes:
        def __call__(self, node):
            assert node == 'pve'
            return _Node()

    class _Px:
        def __init__(self):
            self.nodes = _Nodes()

    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _Px())
    monkeypatch.setattr(pm, '_get_vm_node', lambda vmid: 'pve')
    monkeypatch.setattr(pm.time, 'sleep', lambda *_a, **_k: None)
    pm.delete_vm(9055)
    assert calls['stop'] == 1
    assert calls['delete'] == 1


def test_is_vmid_collision_error():
    assert pm._is_vmid_collision_error(
        '500 Internal Server Error: unable to create VM 124: config file already exists'
    )
    assert pm._is_vmid_collision_error('already exists on node pve')
    assert not pm._is_vmid_collision_error('clone storage full')


def test_clone_vm_retries_on_vmid_collision(monkeypatch):
    calls = {'nextid': 0, 'clone': 0}

    class _TaskStatus:
        def get(self):
            return {'status': 'stopped', 'exitstatus': 'OK'}

    class _Tasks:
        def __call__(self, _upid):
            return type('T', (), {'status': _TaskStatus()})()

    class _Config:
        def get(self):
            return {'net0': 'virtio=AA:BB:CC:DD:EE:FF,bridge=vmbr0', 'ostype': 'win11',
                    'smbios1': 'uuid=AAAA-1'}

        def post(self, **kwargs):
            return None

        def set(self, **kwargs):
            return None

    class _CloneEndpoint:
        def post(self, **params):
            calls['clone'] += 1
            if calls['clone'] == 1:
                raise Exception('500 unable to create VM 124: config file already exists')
            return 'UPID:pve:000:000:000:qmclone:125:root@pam:'

    class _QemuTemplate:
        def __init__(self):
            self.config = _Config()
            self.clone = _CloneEndpoint()

    class _QemuNew:
        def __init__(self):
            self.config = _Config()

    class _Node:
        def __init__(self):
            self.tasks = _Tasks()

        def qemu(self, vmid):
            if str(vmid) == '127':
                return _QemuTemplate()
            return _QemuNew()

    class _Nodes:
        def __call__(self, _node):
            return _Node()

    class _NextId:
        def get(self, reserve=None):
            calls['nextid'] += 1
            return 124 if calls['nextid'] == 1 else 125

    class _Resources:
        def get(self, type=None):
            return [{'vmid': 127, 'template': 1, 'node': 'pve', 'name': 'Win11'}]

    class _ClusterOk:
        def __init__(self):
            self.nextid = _NextId()
            self.resources = _Resources()

    class _Px:
        def __init__(self):
            self.nodes = _Nodes()
            self.cluster = _ClusterOk()

    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _Px())
    monkeypatch.setattr(pm, 'require_windows_guest', lambda *a, **k: 'win11')
    monkeypatch.setattr(pm, '_update_vm_tags', lambda *a, **k: (True, 'ok'))
    monkeypatch.setattr(pm.time, 'sleep', lambda *_a, **_k: None)

    result = pm.clone_vm(127, 'VDI-001', 2, 4096, 'vmbr0', None)
    assert result == {'vmid': 125, 'uuid': 'aaaa-1'}
    assert calls['clone'] == 2
    assert calls['nextid'] == 2


def test_get_network_bridges_dedupes_iface_across_nodes(monkeypatch):
    class _Network:
        def __init__(self, entries):
            self._entries = entries

        def get(self):
            return list(self._entries)

    class _Node:
        def __init__(self, entries):
            self.network = _Network(entries)

    class _Nodes:
        def get(self):
            return [{'node': 'pve1'}, {'node': 'pve2'}]

        def __call__(self, name):
            if name == 'pve1':
                return _Node([
                    {'type': 'bridge', 'iface': 'vmbr0'},
                    {'type': 'bridge', 'iface': 'vmbr1'},
                    {'type': 'eth', 'iface': 'eth0'},
                ])
            return _Node([
                {'type': 'bridge', 'iface': 'vmbr0'},
                {'type': 'bridge', 'iface': 'vmbr1'},
                {'type': 'bridge', 'iface': 'vnet-lab'},
            ])

    class _Px:
        def __init__(self):
            self.nodes = _Nodes()

    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: _Px())
    bridges = pm.get_network_bridges()
    ifaces = [b['iface'] for b in bridges]
    assert ifaces == ['vmbr0', 'vmbr1', 'vnet-lab']


@pytest.mark.parametrize('config, vm_uuid, same', [
    ({'smbios1': 'uuid=AAAA-1,sku=x'}, 'aaaa-1', True),
    ({'smbios1': 'uuid=bbbb-2'}, 'aaaa-1', False),
    ({}, 'aaaa-1', False),
    ({}, '', False),
    ({'smbios1': 'uuid=aaaa-1'}, None, False),
    (RuntimeError('no answer'), 'aaaa-1', False),
])
def test_is_same_vm_needs_proof(monkeypatch, config, vm_uuid, same):
    def read():
        if isinstance(config, Exception):
            raise config
        return config
    vm = types.SimpleNamespace(config=types.SimpleNamespace(get=read))
    node = types.SimpleNamespace(qemu=lambda vmid: vm)
    monkeypatch.setattr(pm, '_get_vm_node', lambda vmid: 'pve')
    monkeypatch.setattr(pm, 'get_proxmox_api', lambda: types.SimpleNamespace(nodes=lambda n: node))
    assert pm.is_same_vm(901, vm_uuid) is same


def test_is_same_vm_is_false_for_a_deleted_vm(monkeypatch):
    monkeypatch.setattr(pm, '_get_vm_node', lambda vmid: None)
    assert pm.is_same_vm(901, 'aaaa-1') is False
