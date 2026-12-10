#!/usr/bin/env python3
"""GuestOS smoke runner: read-only checks first, real deploys only on request.

Stdlib only (Python 3.9+). Run it from the repo folder on a machine that can
reach both the Proxmox host and the running GuestOS app.

Phases
  1. config   Read ../../.env (repo root), show a masked summary.
  2. pve      Log in to Proxmox with the .env user (GET requests only):
              version, node RAM, storages, bridges, the user's privileges, and
              every template's disks / ISOs / guest agent / tags.
  3. app      Talk to GuestOS: /api/version, /api/health, API-token check,
              /api/provision_limits and the template disk inventory.
  4. deploy   ONLY with --linux and/or --windows: start a real job, poll it,
              watch the VM on Proxmox, and on failure dump everything useful.
              --cleanup deletes the test VM afterwards (only a VM this run
              created, and only if its name matches the hostname we sent).

Every run writes a folder tmp/smoke-logs/<timestamp>/ with run.log plus JSON
files (task details, VM config, PVE task logs). Passwords, tokens and tickets
are masked in the console, in run.log and in every JSON file.

Examples
  # Phases 1-3 only (nothing is created):
  python3 scripts/smoke/guestos_smoke.py --base-url http://127.0.0.1:5001

  # Linux deploy from template 137, delete the VM afterwards:
  python3 scripts/smoke/guestos_smoke.py --linux 137 --cleanup

  # Windows Clone + Sysprep from template 130 (asks for the admin password):
  python3 scripts/smoke/guestos_smoke.py --windows 130 --cleanup

  # Windows with AD join (asks for the join password):
  python3 scripts/smoke/guestos_smoke.py --windows 121 --domain-name corp.example.com \\
      --domain-username join@corp.example.com --dns-servers 10.0.0.1

Exit codes: 0 all good, 1 a check failed, 2 a deploy failed, 3 cleanup failed.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import getpass
import json
import os
import re
import ssl
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SECRET_KEY_RE = re.compile(r'(pass(word)?|secret|token|ticket|csrf|sshkeys?|cipassword|odj|blob|secret_key)', re.I)
DISK_KEY_RE = re.compile(r'^(scsi|sata|ide|virtio|efidisk|tpmstate)\d+$')
NET_KEY_RE = re.compile(r'^net\d+$')
TERMINAL = ('SUCCESS', 'FAILURE', 'CANCELLED', 'REVOKED')
# Built-in QEMU CPU types; anything else in "cpu:" is treated as a custom model mapping.
KNOWN_CPU_TYPES = {
    'host', 'max', 'kvm32', 'kvm64', 'qemu32', 'qemu64', '486', 'pentium', 'pentium2', 'pentium3',
    'athlon', 'phenom', 'coreduo', 'core2duo', 'Conroe', 'Penryn', 'Nehalem', 'Nehalem-IBRS',
    'Westmere', 'Westmere-IBRS', 'SandyBridge', 'SandyBridge-IBRS', 'IvyBridge', 'IvyBridge-IBRS',
    'Haswell', 'Haswell-IBRS', 'Haswell-noTSX', 'Haswell-noTSX-IBRS', 'Broadwell', 'Broadwell-IBRS',
    'Broadwell-noTSX', 'Broadwell-noTSX-IBRS', 'Skylake-Client', 'Skylake-Client-IBRS',
    'Skylake-Client-noTSX-IBRS', 'Skylake-Client-v4', 'Skylake-Server', 'Skylake-Server-IBRS',
    'Skylake-Server-noTSX-IBRS', 'Skylake-Server-v4', 'Skylake-Server-v5', 'Cascadelake-Server',
    'Cascadelake-Server-noTSX', 'Cascadelake-Server-v2', 'Cascadelake-Server-v4',
    'Cascadelake-Server-v5', 'Cooperlake', 'Cooperlake-v2', 'Icelake-Client', 'Icelake-Client-noTSX',
    'Icelake-Server', 'Icelake-Server-noTSX', 'Icelake-Server-v3', 'Icelake-Server-v4',
    'Icelake-Server-v5', 'Icelake-Server-v6', 'SapphireRapids', 'SapphireRapids-v2', 'GraniteRapids',
    'KnightsMill', 'Opteron_G1', 'Opteron_G2', 'Opteron_G3', 'Opteron_G4', 'Opteron_G5', 'EPYC',
    'EPYC-IBPB', 'EPYC-v3', 'EPYC-v4', 'EPYC-Rome', 'EPYC-Rome-v2', 'EPYC-Rome-v3', 'EPYC-Rome-v4',
    'EPYC-Milan', 'EPYC-Milan-v2', 'EPYC-Genoa', 'Denverton', 'Snowridge', 'Dhyana',
}

# What a failing error_code usually means, and what to check first.
ERROR_HINTS = {
    'validation': 'The request was rejected before cloning. Read the message: it names the field.',
    'remote': 'remote_id / PVE_REMOTES_JSON problem. Leave --remote-id empty for the default PVE.',
    'domain_cred_probe': 'The clone could not verify the AD credentials: check DNS servers, '
                         'domain name, join user/password, and that the DC is reachable on the bridge.',
    'sysprep_guest_failed': 'Sysprep itself failed inside Windows. Open the VM console; check '
                            'C:\\Windows\\System32\\Sysprep\\Panther\\setupact.log / setuperr.log '
                            '(Win11: per-user Store apps are a common cause).',
    'sysprep_timeout': 'The VM did not shut down after Sysprep. Open the console: OOBE may be '
                       'waiting for input, or Sysprep is still running.',
    'secrets_stash': 'GuestOS could not store the job secrets (Redis/SQLite). Check the worker and Redis.',
    'verify': 'Customization ran but verification failed: hostname/IP/domain did not match. '
              'See event_log and the guest network interfaces below.',
}
PERMISSION_HINT = ('Proxmox refused an action (HTTP 403). Run tmp/pve_permission_check.py and '
                   'compare with the privilege named in the message.')


# --------------------------------------------------------------------------- logging

class Log:
    """Console + run.log writer that masks every known secret value."""

    def __init__(self, folder: Path, verbose: bool):
        self.folder = folder
        self.verbose = verbose
        self.secrets: set[str] = set()
        self.fh = open(folder / 'run.log', 'w', encoding='utf-8')
        self.t0 = time.time()
        self.results: list[tuple[str, str, str]] = []  # (phase, status, text)

    def add_secret(self, value):
        if value and len(str(value)) >= 4:
            self.secrets.add(str(value))

    def mask(self, text: str) -> str:
        """Replace every known secret in text with ***.

        Secrets are only used to find positions; the result is built from
        slices of text and the literal '***', so no secret value is copied
        into what gets printed or written.
        """
        spans = []
        for s in self.secrets:
            n = len(s)
            i = text.find(s)
            while i >= 0:
                spans.append((i, i + n))
                i = text.find(s, i + 1)
        if not spans:
            return text
        spans.sort()
        out, pos = [], 0
        for start, end in spans:
            if end <= pos:
                continue
            if start > pos:
                out.append(text[pos:start])
                out.append('***')
            elif not out or out[-1] != '***':
                out.append('***')
            pos = end
        out.append(text[pos:])
        return ''.join(out)

    def _emit(self, level: str, msg: str, console: bool = True):
        stamp = _dt.datetime.now().strftime('%H:%M:%S')
        line = self.mask(f'{stamp} {level:<5} {msg}')
        self.fh.write(line + '\n')
        self.fh.flush()
        if console:
            print(line, flush=True)

    def info(self, msg):
        self._emit('INFO', msg)

    def debug(self, msg):
        self._emit('DEBUG', msg, console=self.verbose)

    def ok(self, phase, msg):
        self.results.append((phase, 'OK', msg))
        self._emit('OK', msg)

    def warn(self, phase, msg):
        self.results.append((phase, 'WARN', msg))
        self._emit('WARN', msg)

    def fail(self, phase, msg):
        self.results.append((phase, 'FAIL', msg))
        self._emit('FAIL', msg)

    def section(self, title):
        self._emit('', '')
        self._emit('====', title)

    def save_json(self, name: str, data):
        path = self.folder / name
        text = json.dumps(redact(data), indent=2, sort_keys=True, default=str)
        path.write_text(self.mask(text), encoding='utf-8')
        self.debug(f'saved {path.relative_to(REPO) if REPO in path.parents else path}')
        return path


def redact(obj):
    """Mask values whose key looks secret, recursively."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if SECRET_KEY_RE.search(str(k)) and v not in (None, '', [], {}):
                out[k] = '***'
            else:
                out[k] = redact(v)
        return out
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


# --------------------------------------------------------------------------- HTTP

class HttpError(Exception):
    def __init__(self, code, body, url):
        super().__init__(f'HTTP {code} {url}: {body}')
        self.code, self.body, self.url = code, body, url


def http(log: Log, method, url, *, headers=None, json_body=None, form=None, ctx=None, timeout=30):
    data = None
    hdrs = {'Accept': 'application/json', **(headers or {})}
    if json_body is not None:
        data = json.dumps(json_body).encode()
        hdrs['Content-Type'] = 'application/json'
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        hdrs['Content-Type'] = 'application/x-www-form-urlencoded'
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    t = time.time()
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as r:
            raw = r.read().decode('utf-8', errors='replace')
            code = r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode('utf-8', errors='replace')
        code = e.code
    ms = int((time.time() - t) * 1000)
    try:
        body = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        body = {'_raw': raw[:2000]}
    shown = json.dumps(redact(body), default=str)
    log.debug(f'{method} {url} -> {code} ({ms} ms) {shown[:600]}')
    if code >= 400:
        raise HttpError(code, redact(body), url)
    return body


class Pve:
    def __init__(self, log: Log, host, user, password, verify):
        self.log = log
        self.base = f'https://{host}:8006/api2/json'
        self.ctx = ssl.create_default_context() if verify else ssl._create_unverified_context()
        self.user, self.password = user, password
        self.cookie = self.csrf = None

    def login(self):
        d = http(self.log, 'POST', self.base + '/access/ticket', ctx=self.ctx,
                 form={'username': self.user, 'password': self.password})['data']
        self.cookie, self.csrf = d['ticket'], d.get('CSRFPreventionToken')
        self.log.add_secret(self.cookie)
        self.log.add_secret(self.csrf)

    def _h(self, write=False):
        h = {'Cookie': f'PVEAuthCookie={self.cookie}'}
        if write and self.csrf:
            h['CSRFPreventionToken'] = self.csrf
        return h

    def get(self, path, **params):
        q = ('?' + urllib.parse.urlencode(params)) if params else ''
        return http(self.log, 'GET', self.base + path + q, headers=self._h(), ctx=self.ctx).get('data')

    def post(self, path, **form):
        return http(self.log, 'POST', self.base + path, headers=self._h(True), ctx=self.ctx,
                    form=form or {}).get('data')

    def delete(self, path, **params):
        q = ('?' + urllib.parse.urlencode(params)) if params else ''
        return http(self.log, 'DELETE', self.base + path + q, headers=self._h(True), ctx=self.ctx).get('data')

    def wait_task(self, node, upid, timeout=300):
        end = time.time() + timeout
        while time.time() < end:
            st = self.get(f'/nodes/{node}/tasks/{urllib.parse.quote(upid, safe="")}/status')
            if st.get('status') == 'stopped':
                return st.get('exitstatus')
            time.sleep(2)
        return 'timeout'


class App:
    def __init__(self, log: Log, base_url, token, insecure):
        self.log = log
        self.base = base_url.rstrip('/')
        self.token = token
        self.ctx = ssl._create_unverified_context() if insecure else None

    def call(self, method, path, body=None, auth=True, timeout=60):
        h = {'Authorization': f'Bearer {self.token}'} if (auth and self.token) else {}
        return http(self.log, method, self.base + path, headers=h, json_body=body, ctx=self.ctx, timeout=timeout)


# --------------------------------------------------------------------------- helpers

def load_env(path: Path) -> dict:
    env = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def as_bool(v, default=False):
    if v is None or v == '':
        return default
    return str(v).lower() in ('1', 'true', 't', 'yes', 'on')


def parse_drive(value: str) -> dict:
    parts = str(value).split(',')
    vol = parts[0]
    opts = dict(p.split('=', 1) for p in parts[1:] if '=' in p)
    storage = vol.split(':', 1)[0] if ':' in vol else ''
    return {'volume': vol, 'storage': storage, 'media': opts.get('media', 'disk'),
            'size': opts.get('size', ''), 'cloudinit': 'cloudinit' in vol}


def has_priv(perms: dict, path: str, priv: str) -> bool:
    parts = [x for x in path.strip('/').split('/') if x]
    for i in range(len(parts), -1, -1):
        if priv in (perms.get('/' + '/'.join(parts[:i])) or {}):
            return True
    return False


def template_mappings(cfg: dict) -> list:
    """Resource-mapping paths a VM config references (cloning needs Mapping.Use on each)."""
    paths = []
    cpu = str(cfg.get('cpu', '')).split(',')[0]
    if cpu.startswith('custom-'):
        paths.append(f'/mapping/cpu/{cpu[len("custom-"):]}')
    elif cpu and cpu not in KNOWN_CPU_TYPES and not cpu.startswith('x86-64-v'):
        paths.append(f'/mapping/cpu/{cpu}')
    for k, v in cfg.items():
        m = re.search(r'(?:^|,)mapping=([^,]+)', str(v))
        if m and k.startswith('hostpci'):
            paths.append(f'/mapping/pci/{m.group(1)}')
        elif m and k.startswith('usb'):
            paths.append(f'/mapping/usb/{m.group(1)}')
    return paths


def fmt_mb(b):
    return f'{int(b) // (1024 * 1024)} MiB' if b is not None else '?'


def hint_for(task: dict) -> str:
    code = (task.get('error_code') or '').strip()
    text = f"{task.get('message') or ''} {task.get('error_details') or ''}"
    if '403' in text or 'Permission check failed' in text or 'permission' in text.lower():
        return PERMISSION_HINT
    if code in ERROR_HINTS:
        return ERROR_HINTS[code]
    if 'guest agent' in text.lower() or 'QEMU' in text:
        return ('The guest agent did not answer. Check the template has the QEMU Guest Agent '
                'installed, enabled in Options, and that the VM actually booted (console).')
    if 'timeout' in text.lower() or 'timed out' in text.lower():
        return 'A wait timed out. Open the VM console to see where Windows/Linux is stuck.'
    return 'See event_log above and the PVE task logs saved in the log folder.'


# --------------------------------------------------------------------------- phases

def phase_config(log: Log, env: dict, args) -> bool:
    log.section('1/4 Local configuration (.env)')
    ok = True
    for k, v in env.items():
        if SECRET_KEY_RE.search(k) or k.endswith('_JSON'):
            log.add_secret(v)
            for m in re.finditer(r'"(?:domain_password|password)"\s*:\s*"([^"]+)"', v):
                log.add_secret(m.group(1))
    shown = {k: ('<set>' if SECRET_KEY_RE.search(k) and v else v) for k, v in env.items()
             if not k.endswith('_JSON')}
    log.debug('env (masked): ' + json.dumps(shown, sort_keys=True))
    for k in ('PROXMOX_HOST', 'PROXMOX_USER', 'PROXMOX_PASSWORD', 'SECRET_KEY'):
        if env.get(k):
            log.ok('config', f'{k} is set' + (f' ({env[k]})' if k in ('PROXMOX_HOST', 'PROXMOX_USER') else ''))
        else:
            log.fail('config', f'{k} is missing in .env')
            ok = False
    if args.token:
        log.ok('config', 'GuestOS API token available')
    else:
        log.warn('config', 'No GUESTOS_API_TOKEN (in .env or --token): app checks and deploys will be skipped')
    log.info(f"PROXMOX_VERIFY_SSL={env.get('PROXMOX_VERIFY_SSL', '(unset -> false)')}  "
             f"PRIMARY_BRIDGE={env.get('PRIMARY_BRIDGE', '(unset -> vmbr0)')}")
    stale = [k for k in env if k.startswith('WINRM_') or k == 'TEMP_BRIDGE']
    if stale:
        log.info(f'Not used by the current code (safe to remove): {", ".join(stale)}')
    return ok


def phase_pve(log: Log, pve: Pve, args, want_templates: list[int]) -> dict:
    log.section('2/4 Proxmox (read-only)')
    ctx = {'node': None, 'templates': {}, 'storages': set(), 'bridges': set(), 'free_mb': None}
    try:
        pve.login()
        log.ok('pve', f'Logged in to {pve.base.split("/api2")[0]} as {pve.user}')
    except HttpError as e:
        log.fail('pve', f'Login failed: HTTP {e.code} {e.body}')
        return ctx
    except Exception as e:  # network / TLS
        log.fail('pve', f'Cannot reach Proxmox: {type(e).__name__}: {e}')
        return ctx

    ver = pve.get('/version')
    log.ok('pve', f"PVE version {ver.get('version')} (release {ver.get('release')})")
    nodes = pve.get('/nodes') or []
    if not nodes:
        log.fail('pve', 'No nodes visible: the user needs Sys.Audit on /nodes')
        return ctx
    for n in nodes:
        node = n['node']
        ctx['node'] = ctx['node'] or node
        try:
            st = pve.get(f'/nodes/{node}/status')
            mem = st.get('memory', {})
            free = (mem.get('total', 0) - mem.get('used', 0)) // (1024 * 1024)
            ctx['free_mb'] = (ctx['free_mb'] or 0) + free
            log.ok('pve', f"Node {node}: {n.get('status')}, CPU {round(st.get('cpu', 0) * 100)}%, "
                          f"RAM free {free} MiB of {fmt_mb(mem.get('total'))}")
        except HttpError as e:
            log.warn('pve', f'Node {node} status not readable (HTTP {e.code})')
        try:
            nets = pve.get(f'/nodes/{node}/network') or []
            br = sorted(i['iface'] for i in nets if i.get('type') in ('bridge', 'OVSBridge'))
            ctx['bridges'].update(br)
            log.ok('pve', f'Node {node} bridges: {", ".join(br) or "(none)"}')
        except HttpError as e:
            log.warn('pve', f'Bridges on {node} not readable (HTTP {e.code})')

    perms = pve.get('/access/permissions') or {}
    log.save_json('pve-permissions.json', perms)
    vms_privs = set()
    for path in ('/', '/vms'):
        vms_privs |= set((perms.get(path) or {}).keys())
    bridge = args.bridge
    sdn_path = f'/sdn/zones/localnetwork/{bridge}' + (f'/{args.vlan}' if args.vlan is not None else '')
    sdn_ok = has_priv(perms, sdn_path, 'SDN.Use')
    agent = ['VM.GuestAgent.Audit', 'VM.GuestAgent.FileWrite', 'VM.GuestAgent.Unrestricted'] \
        if int(str(ver.get('version', '0')).split('.')[0] or 0) >= 9 else ['VM.Monitor']
    need = ['VM.Audit', 'VM.Clone', 'VM.Allocate', 'VM.PowerMgmt', 'VM.Config.CPU', 'VM.Config.Memory',
            'VM.Config.Network', 'VM.Config.Disk', 'VM.Config.Options', 'VM.Config.Cloudinit'] + agent
    missing = [p for p in need if p not in vms_privs]
    if missing:
        log.fail('pve', f'Missing on /vms: {", ".join(missing)}')
    else:
        log.ok('pve', 'All VM privileges GuestOS uses are present on /vms')
    (log.ok if sdn_ok else log.fail)('pve', f'SDN.Use on {sdn_path}: {"yes" if sdn_ok else "NO"}')
    if bridge not in ctx['bridges'] and ctx['bridges']:
        log.warn('pve', f'Bridge {bridge} not found on any node ({", ".join(sorted(ctx["bridges"]))})')

    res = pve.get('/cluster/resources') or []
    for r in res:
        if r.get('type') == 'storage':
            ctx['storages'].add(r['storage'])
    for s in sorted(ctx['storages']):
        try:
            st = pve.get(f"/nodes/{ctx['node']}/storage/{s}/status")
            log.ok('pve', f"Storage {s}: {fmt_mb(st.get('avail'))} free of {fmt_mb(st.get('total'))}")
        except HttpError as e:
            log.warn('pve', f'Storage {s} status not readable (HTTP {e.code})')

    tmpls = [r for r in res if r.get('type') == 'qemu' and r.get('template')]
    log.info(f'{len(tmpls)} template(s) visible')
    for r in sorted(tmpls, key=lambda x: x['vmid']):
        vmid, node = r['vmid'], r['node']
        try:
            cfg = pve.get(f'/nodes/{node}/qemu/{vmid}/config') or {}
        except HttpError as e:
            log.warn('pve', f'Template {vmid}: config not readable (HTTP {e.code})')
            continue
        drives = {k: parse_drive(v) for k, v in cfg.items() if DISK_KEY_RE.match(k)}
        disk_st = sorted({d['storage'] for d in drives.values()
                          if (d['media'] != 'cdrom' or d['cloudinit']) and d['storage']})
        isos = [f"{k}={d['volume']}" for k, d in drives.items()
                if d['media'] == 'cdrom' and d['volume'] not in ('none', 'cdrom') and not d['cloudinit']]
        ci = [k for k, d in drives.items() if d['cloudinit']]
        agent_on = str(cfg.get('agent', '0')).split(',')[0] in ('1', 'enabled=1')
        tags = cfg.get('tags', '')
        info = {'vmid': vmid, 'node': node, 'name': cfg.get('name'), 'ostype': cfg.get('ostype'),
                'tags': tags, 'disk_storages': disk_st, 'isos': isos, 'cloudinit': ci, 'agent': agent_on,
                'nets': {k: v for k, v in cfg.items() if NET_KEY_RE.match(k)}}
        ctx['templates'][vmid] = info
        problems = []
        no_access = [s for s in disk_st if s not in ctx['storages']]
        if no_access:
            problems.append(f'disks on storage without access: {", ".join(no_access)}')
        iso_no_access = [i for i in isos if i.split('=', 1)[1].split(':', 1)[0] not in ctx['storages']]
        if iso_no_access:
            problems.append(f'ISO on storage without access (clone may fail): {", ".join(iso_no_access)}')
        if not agent_on:
            problems.append('QEMU guest agent NOT enabled in Options')
        if not tags:
            problems.append('no tags (GuestOS will guess the family from the name)')
        maps = template_mappings(cfg)
        info['mappings'] = maps
        for mp in maps:
            if not has_priv(perms, mp, 'Mapping.Use'):
                problems.append(f'uses {mp} but {pve.user} lacks Mapping.Use there (clone will fail with 403)')
        line = (f"Template {vmid} {cfg.get('name')}: ostype={cfg.get('ostype')} tags={tags or '-'} "
                f"disks on {', '.join(disk_st) or '?'} agent={'on' if agent_on else 'OFF'}"
                + (f" cloud-init={','.join(ci)}" if ci else '') + (f" ISO={','.join(isos)}" if isos else '')
                + (f" mappings={','.join(maps)}" if maps else ''))
        important = vmid in want_templates
        if problems and important:
            log.fail('pve', line + ' -> ' + '; '.join(problems))
        elif problems:
            log.warn('pve', line + ' -> ' + '; '.join(problems))
        else:
            log.ok('pve', line)
    log.save_json('pve-templates.json', ctx['templates'])
    for t in want_templates:
        if t not in ctx['templates']:
            log.fail('pve', f'Template {t} is not visible to {pve.user} (wrong VMID, not a template, or NoAccess)')
    return ctx


def phase_app(log: Log, app: App, args, want_templates: list[int]) -> bool:
    log.section('3/4 GuestOS app')
    try:
        ver = app.call('GET', '/api/version', auth=False)
        log.ok('app', f"GuestOS {ver.get('version')} build {ver.get('build_time') or '-'} at {app.base}")
    except HttpError as e:
        log.fail('app', f'/api/version returned HTTP {e.code}: {e.body}')
        return False
    except Exception as e:
        log.fail('app', f'Cannot reach GuestOS at {app.base}: {type(e).__name__}: {e} '
                        '(is it running? use --base-url, add --insecure for a self-signed cert)')
        return False

    healthy = True
    try:
        h = app.call('GET', '/api/health', auth=False)
    except HttpError as e:
        h = e.body if isinstance(e.body, dict) else {}
        h.setdefault('status', f'HTTP {e.code}')
    log.save_json('app-health.json', h)
    checks = h.get('checks', {})
    log.info('health checks: ' + ', '.join(f'{k}={v}' for k, v in checks.items() if k != 'celery_detail'))
    if h.get('status') == 'ok':
        log.ok('app', 'Health: ok')
    else:
        log.warn('app', f"Health: {h.get('status')} {checks.get('celery_detail') or ''}".strip())
    for w in ('clone_worker', 'verify_worker'):
        if checks.get(w) == 'error':
            log.fail('app', f'{w} is not running: jobs will sit at 10% / 95%. Start the Celery workers.')
            healthy = False
    if checks.get('redis') == 'error':
        log.fail('app', 'Redis is down: jobs cannot be queued')
        healthy = False
    if checks.get('default_password') == 'true':
        log.warn('app', 'UI still uses the default password "changeme"')

    if not args.token:
        log.warn('app', 'Skipping authenticated checks (no API token)')
        return False
    try:
        app.call('GET', '/api/tasks?limit=1')
        log.ok('app', 'API token accepted')
    except HttpError as e:
        log.fail('app', f'API token rejected: HTTP {e.code} {e.body} '
                        '(GUESTOS_API_TOKEN must match the one the app was started with)')
        return False
    try:
        lim = app.call('GET', '/api/provision_limits')
        log.save_json('app-provision-limits.json', lim)
        log.ok('app', 'Provision limits readable')
    except HttpError as e:
        log.warn('app', f'/api/provision_limits HTTP {e.code}: {e.body}')
    for t in want_templates:
        try:
            d = app.call('GET', f'/api/templates/{t}/disks')
            log.save_json(f'app-template-{t}-disks.json', d)
            log.ok('app', f'App can read template {t} disks through Proxmox')
        except HttpError as e:
            log.fail('app', f'App cannot read template {t} disks: HTTP {e.code} {e.body}')
            healthy = False
    return healthy


def vm_snapshot(log: Log, pve: Pve, node, vmid, tag: str):
    """Collect what Proxmox knows about a VM; never raises."""
    snap = {'vmid': vmid}
    for key, path in (('status', f'/nodes/{node}/qemu/{vmid}/status/current'),
                      ('config', f'/nodes/{node}/qemu/{vmid}/config'),
                      ('agent_interfaces', f'/nodes/{node}/qemu/{vmid}/agent/network-get-interfaces')):
        try:
            snap[key] = pve.get(path)
        except Exception as e:
            snap[key] = {'error': str(e)[:300]}
    try:
        tasks = pve.get(f'/nodes/{node}/tasks', vmid=vmid, limit=15) or []
        snap['pve_tasks'] = tasks
        logs = {}
        for t in tasks[:6]:
            upid = t.get('upid')
            try:
                lines = pve.get(f'/nodes/{node}/tasks/{urllib.parse.quote(upid, safe="")}/log', limit=60) or []
                logs[f"{t.get('type')} {t.get('status', '')} {upid}"] = [l.get('t') for l in lines]
            except Exception as e:
                logs[upid] = [f'error: {e}']
        snap['pve_task_logs'] = logs
    except Exception as e:
        snap['pve_tasks'] = {'error': str(e)[:300]}
    log.save_json(f'vm-{vmid}-{tag}.json', snap)
    return snap


def summarize_vm(log: Log, snap: dict):
    st = snap.get('status') or {}
    cfg = snap.get('config') or {}
    log.info(f"  VM {snap['vmid']}: name={cfg.get('name')} status={st.get('status')} "
             f"qmpstatus={st.get('qmpstatus')} uptime={st.get('uptime')}s tags={cfg.get('tags')}")
    ifs = snap.get('agent_interfaces')
    if isinstance(ifs, dict) and 'result' in ifs:
        ifs = ifs['result']
    if isinstance(ifs, list):
        for i in ifs:
            ips = [a.get('ip-address') for a in i.get('ip-addresses') or []]
            log.info(f"  guest nic {i.get('name')} {i.get('hardware-address')} {', '.join(ips)}")
    else:
        log.info(f'  guest agent: {str(ifs)[:200]}')
    for name, lines in (snap.get('pve_task_logs') or {}).items():
        bad = [l for l in lines if l and ('error' in l.lower() or 'fail' in l.lower() or 'denied' in l.lower())]
        if bad:
            log.info(f'  PVE task {name.split(" UPID")[0]}: ' + ' | '.join(bad[:3]))


def run_deploy(log: Log, app: App, pve: Pve, pve_ctx: dict, args, kind: str, template: int, secrets: dict) -> str:
    phase = f'deploy-{kind}'
    log.section(f'4/4 Deploy {kind} from template {template}')
    stamp = time.strftime('%m%d%H%M')
    # Passwords never go into `payload` (which is logged and saved); they are
    # kept in `secret_fields` and merged only into the body sent to the app.
    secret_fields: dict = {}
    masked_names: list = []
    if kind == 'linux':
        hostname = args.hostname or f'smk-lnx-{stamp}'
        endpoint = '/start_linux_cloudinit_workflow'
        payload = {'template_vmid': template, 'hostname': hostname, 'cores': args.cores,
                   'ram': args.ram, 'bridge': args.bridge, 'network_mode': args.network_mode,
                   'ciuser': args.ciuser}
        if secrets.get('cipassword'):
            secret_fields['cipassword'] = secrets['cipassword']
            masked_names.append('cipassword')
        if args.network_mode == 'static':
            payload.update(ip_address=args.ip_address, netmask=int(args.netmask_cidr), gateway=args.gateway)
    else:
        hostname = (args.hostname or f'SMKW{stamp}')[:15]
        endpoint = '/start_sysprep_workflow'
        payload = {'template_vmid': template, 'hostname': hostname, 'cores': args.cores,
                   'ram': args.ram, 'bridge': args.bridge, 'network_mode': args.network_mode,
                   'manage_disks': False}
        secret_fields['administrator_password'] = secrets['admin_password']
        masked_names.append('administrator_password')
        if args.network_mode == 'static':
            payload.update(ip_address=args.ip_address, netmask_cidr=str(args.netmask_cidr),
                           gateway=args.gateway)
        if args.domain_name:
            payload.update(join_domain=True, use_domain_profile_credentials=False,
                           domain_name=args.domain_name, domain_username=args.domain_username)
            secret_fields['domain_password'] = secrets.get('domain_password', '')
            masked_names.append('domain_password')
            if args.domain_ou:
                payload['domain_ou'] = args.domain_ou
        else:
            payload['join_domain'] = False
    if args.vlan is not None:
        payload['vlan'] = args.vlan
    if args.dns_servers:
        payload['dns_servers'] = args.dns_servers
    if args.remote_id:
        payload['remote_id'] = args.remote_id
    shown = dict(payload)
    for name in masked_names:
        shown[name] = '***'
    log.info('request: POST ' + endpoint + ' ' + json.dumps(shown, sort_keys=True))
    log.save_json(f'{kind}-request.json', shown)

    if pve_ctx.get('free_mb') is not None:
        need = args.ram + args.ram_reserve_mb
        if pve_ctx['free_mb'] < need:
            msg = (f"Proxmox has {pve_ctx['free_mb']} MiB free; this VM needs {args.ram} + "
                   f"{args.ram_reserve_mb} MiB reserve")
            if args.skip_ram_check:
                log.warn(phase, msg + ' (continuing: --skip-ram-check)')
            else:
                log.fail(phase, msg + ' -> not starting (use --skip-ram-check to force)')
                return 'FAIL'

    t_start = time.time()
    try:
        started = app.call('POST', endpoint, body={**payload, **secret_fields}, timeout=120)
    except HttpError as e:
        log.fail(phase, f'Start rejected: HTTP {e.code} {e.body}')
        log.info('hint: ' + (PERMISSION_HINT if e.code == 403 else
                             'The message names the field the app did not accept.'))
        return 'FAIL'
    task_id = started.get('task_id')
    if not task_id:
        log.fail(phase, f'Start returned no task_id: {started}')
        return 'FAIL'
    for w in started.get('warnings') or []:
        log.warn(phase, f'start warning: {w}')
    log.ok(phase, f'Job started: task_id={task_id} hostname={hostname}')

    last = (None, None, None)
    final = None
    node = pve_ctx.get('node')
    vmid = None
    next_vm_check = time.time() + 60
    deadline = time.time() + args.timeout_minutes * 60
    stuck_since, stuck_warned = time.time(), False
    while time.time() < deadline:
        try:
            st = app.call('GET', f'/task_status/{task_id}')
        except HttpError as e:
            log.warn(phase, f'poll HTTP {e.code}; retrying')
            time.sleep(args.poll_seconds)
            continue
        except Exception as e:
            log.warn(phase, f'poll error {type(e).__name__}: {e}; retrying')
            time.sleep(args.poll_seconds)
            continue
        vmid = st.get('result_vmid') or vmid
        cur = (st.get('status'), st.get('progress'), st.get('message'))
        el = int(time.time() - t_start)
        if cur != last:
            log.info(f"[{el // 60:02d}:{el % 60:02d}] {cur[1]}% {cur[0]} vmid={vmid or '-'} | {cur[2]}")
            last, stuck_since, stuck_warned = cur, time.time(), False
        elif not stuck_warned and time.time() - stuck_since > args.stuck_minutes * 60:
            log.warn(phase, f'No progress change for {args.stuck_minutes} min at {cur[1]}%: '
                            + ('clone worker not picking up the job?' if (cur[1] or 0) <= 10 else
                               'verify worker not running?' if cur[1] == 95 else
                               'check the VM console'))
            stuck_warned = True
        if vmid and node and time.time() >= next_vm_check:
            try:
                s = pve.get(f'/nodes/{node}/qemu/{vmid}/status/current')
                cfg_tags = (pve.get(f'/nodes/{node}/qemu/{vmid}/config') or {}).get('tags', '')
                log.debug(f"  pve: vm {vmid} {s.get('status')}/{s.get('qmpstatus')} "
                          f"uptime={s.get('uptime')}s tags={cfg_tags}")
            except Exception as e:
                log.debug(f'  pve: vm {vmid} not readable yet ({e})')
            next_vm_check = time.time() + 60
        if cur[0] in TERMINAL:
            final = st
            break
        time.sleep(args.poll_seconds)

    el = int(time.time() - t_start)
    try:
        full = app.call('GET', f'/api/tasks/{task_id}')
    except Exception as e:
        full = final or {'error': str(e)}
    log.save_json(f'{kind}-task-{task_id}.json', full)

    if final is None:
        log.fail(phase, f'Timed out after {args.timeout_minutes} min (task still {last[0]} at {last[1]}%)')
        outcome = 'FAIL'
    elif final.get('status') == 'SUCCESS':
        log.ok(phase, f"SUCCESS in {el // 60}m{el % 60:02d}s: vmid={vmid} ip={final.get('result_ip_address') or '-'}")
        for line in full.get('join_summary') or []:
            log.info(f'  join: {line}')
        outcome = 'OK'
    else:
        log.fail(phase, f"{final.get('status')} after {el // 60}m{el % 60:02d}s at {final.get('progress')}%: "
                        f"{final.get('message')}")
        log.info(f"  error_code={full.get('error_code') or '-'}")
        if full.get('error_details'):
            log.info(f"  error_details={str(full.get('error_details'))[:800]}")
        log.info('  hint: ' + hint_for(full))
        outcome = 'FAIL'

    if outcome == 'FAIL' or args.verbose:
        ev = (full.get('event_log') or '').strip().splitlines()
        if ev:
            log.info(f'  event_log (last {min(len(ev), 40)} of {len(ev)} lines):')
            for line in ev[-40:]:
                log.info('    ' + line)
    if vmid and node:
        snap = vm_snapshot(log, pve, node, vmid, 'after')
        if outcome == 'FAIL' or args.verbose:
            summarize_vm(log, snap)

    want_cleanup = vmid and ((outcome == 'OK' and args.cleanup) or (outcome == 'FAIL' and args.cleanup_on_failure))
    if want_cleanup:
        if not cleanup_vm(log, pve, node, int(vmid), hostname, phase):
            return 'CLEANUP_FAIL'
    elif vmid:
        log.info(f'Test VM {vmid} ({hostname}) was left on Proxmox'
                 + ('' if args.cleanup else ' (add --cleanup to delete it next time)'))
    return outcome


def cleanup_vm(log: Log, pve: Pve, node, vmid: int, hostname: str, phase: str) -> bool:
    try:
        cfg = pve.get(f'/nodes/{node}/qemu/{vmid}/config') or {}
    except Exception as e:
        log.fail(phase, f'Cleanup: cannot read VM {vmid} config ({e}); not deleting')
        return False
    name = str(cfg.get('name') or '')
    if name.lower() != hostname.lower() and not name.lower().startswith(hostname.lower()):
        log.fail(phase, f'Cleanup refused: VM {vmid} is named {name!r}, not {hostname!r}. Not deleting.')
        return False
    if cfg.get('template'):
        log.fail(phase, f'Cleanup refused: VM {vmid} is a template. Not deleting.')
        return False
    try:
        st = pve.get(f'/nodes/{node}/qemu/{vmid}/status/current') or {}
        if st.get('status') == 'running':
            log.info(f'Cleanup: stopping VM {vmid}')
            upid = pve.post(f'/nodes/{node}/qemu/{vmid}/status/stop')
            log.debug(f'  stop -> {pve.wait_task(node, upid, 120)}')
        log.info(f'Cleanup: deleting VM {vmid} ({name})')
        upid = pve.delete(f'/nodes/{node}/qemu/{vmid}', purge=1)
        res = pve.wait_task(node, upid, 300)
        if res == 'OK':
            log.ok(phase, f'Deleted test VM {vmid} ({name})')
            return True
        log.fail(phase, f'Delete task for VM {vmid} ended with: {res}')
    except HttpError as e:
        log.fail(phase, f'Cleanup of VM {vmid} failed: HTTP {e.code} {e.body}')
    except Exception as e:
        log.fail(phase, f'Cleanup of VM {vmid} failed: {type(e).__name__}: {e}')
    return False


# --------------------------------------------------------------------------- main

def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--base-url', default=os.environ.get('GUESTOS_URL', 'http://127.0.0.1:5001'),
                   help='GuestOS URL (default http://127.0.0.1:5001 or $GUESTOS_URL)')
    p.add_argument('--token', default=None, help='API token (default: GUESTOS_API_TOKEN from .env or env)')
    p.add_argument('--insecure', action='store_true', help='Accept a self-signed GuestOS certificate')
    p.add_argument('--env-file', default=str(REPO / '.env'))
    p.add_argument('--linux', type=int, metavar='VMID', help='Deploy a Linux VM from this template')
    p.add_argument('--windows', type=int, metavar='VMID', help='Clone + Sysprep from this Windows template')
    p.add_argument('--cleanup', action='store_true', help='Delete the test VM after SUCCESS')
    p.add_argument('--cleanup-on-failure', action='store_true', help='Also delete it after a failure')
    p.add_argument('--hostname', default='')
    p.add_argument('--bridge', default=None, help='Default: PRIMARY_BRIDGE from .env or vmbr0')
    p.add_argument('--vlan', type=int, default=None, help='VLAN tag for the test VM NIC (e.g. 5)')
    p.add_argument('--network-mode', choices=['dhcp', 'static'], default='dhcp')
    p.add_argument('--ip-address', default='')
    p.add_argument('--netmask-cidr', default='24')
    p.add_argument('--gateway', default='')
    p.add_argument('--dns-servers', default='')
    p.add_argument('--cores', type=int, default=2)
    p.add_argument('--ram', type=int, default=4096, help='MiB (default 4096)')
    p.add_argument('--ciuser', default='ubuntu')
    p.add_argument('--domain-name', default='', help='Windows: join this AD domain (default: workgroup)')
    p.add_argument('--domain-username', default='')
    p.add_argument('--domain-ou', default='')
    p.add_argument('--remote-id', default='')
    p.add_argument('--poll-seconds', type=int, default=10)
    p.add_argument('--timeout-minutes', type=int, default=90)
    p.add_argument('--stuck-minutes', type=int, default=15, help='Warn when progress does not move')
    p.add_argument('--ram-reserve-mb', type=int, default=4096)
    p.add_argument('--skip-ram-check', action='store_true')
    p.add_argument('--skip-app', action='store_true', help='Only run phases 1-2 (no GuestOS needed)')
    p.add_argument('--force', action='store_true', help='Deploy even if an earlier check failed')
    p.add_argument('-v', '--verbose', action='store_true', help='Show every HTTP call on screen too')
    args = p.parse_args(argv)

    folder = REPO / 'tmp' / 'smoke-logs' / time.strftime('%Y%m%d-%H%M%S')
    folder.mkdir(parents=True, exist_ok=True)
    log = Log(folder, args.verbose)
    log.info(f'GuestOS smoke run  logs: {folder}')
    log.info(f'python {sys.version.split()[0]}  repo {REPO}')

    env_path = Path(args.env_file)
    if not env_path.is_file():
        log.fail('config', f'{env_path} not found')
        return finish(log, 1)
    env = load_env(env_path)
    args.token = args.token or os.environ.get('GUESTOS_API_TOKEN') or env.get('GUESTOS_API_TOKEN', '')
    log.add_secret(args.token)
    args.bridge = args.bridge or env.get('PRIMARY_BRIDGE') or 'vmbr0'
    want = [t for t in (args.linux, args.windows) if t]

    if args.network_mode == 'static' and not (args.ip_address and args.gateway):
        log.fail('config', '--network-mode static needs --ip-address and --gateway')
        return finish(log, 1)

    # Ask for secrets up front so a long run never stops for input halfway.
    secrets = {}
    if args.windows:
        secrets['admin_password'] = os.environ.get('SMOKE_ADMIN_PASSWORD') or \
            getpass.getpass('Windows Administrator password for the test VM: ')
        if args.domain_name:
            if not args.domain_username:
                log.fail('config', '--domain-name needs --domain-username')
                return finish(log, 1)
            secrets['domain_password'] = os.environ.get('SMOKE_DOMAIN_PASSWORD') or \
                getpass.getpass(f'Password for {args.domain_username}: ')
    if args.linux:
        secrets['cipassword'] = os.environ.get('SMOKE_CI_PASSWORD', '')
    for v in secrets.values():
        log.add_secret(v)

    rc = 0
    try:
        cfg_ok = phase_config(log, env, args)
        pve = Pve(log, env.get('PROXMOX_HOST'), env.get('PROXMOX_USER'), env.get('PROXMOX_PASSWORD'),
                  as_bool(env.get('PROXMOX_VERIFY_SSL'), False))
        log.add_secret(env.get('PROXMOX_PASSWORD'))
        pve_ctx = phase_pve(log, pve, args, want) if cfg_ok else {}
        app_ok = False
        if args.skip_app:
            log.section('3/4 GuestOS app (skipped: --skip-app)')
        else:
            app = App(log, args.base_url, args.token, args.insecure)
            app_ok = phase_app(log, app, args, want)
        if any(s == 'FAIL' for _, s, _ in log.results):
            rc = 1
        if want:
            blocked = rc == 1 and not args.force
            if args.skip_app or not app_ok or not pve_ctx.get('node') or blocked:
                log.section('4/4 Deploy (skipped)')
                log.fail('deploy', 'Not deploying: fix the FAIL lines above first'
                                   + (' (or add --force)' if blocked else ''))
                rc = rc or 1
            else:
                for kind, t in (('linux', args.linux), ('windows', args.windows)):
                    if not t:
                        continue
                    out = run_deploy(log, app, pve, pve_ctx, args, kind, t, secrets)
                    if out == 'CLEANUP_FAIL':
                        rc = 3
                    elif out != 'OK' and rc in (0, 1):
                        rc = 2
        else:
            log.section('4/4 Deploy (not requested: add --linux VMID and/or --windows VMID)')
    except KeyboardInterrupt:
        log.fail('run', 'Interrupted. A job that already started keeps running in GuestOS.')
        rc = rc or 1
    except Exception as e:
        log.fail('run', f'Unexpected error: {type(e).__name__}: {e}')
        log.debug(traceback.format_exc())
        rc = rc or 1
    return finish(log, rc)


def finish(log: Log, rc: int) -> int:
    log.section('Summary')
    counts = {s: sum(1 for _, x, _ in log.results if x == s) for s in ('OK', 'WARN', 'FAIL')}
    for phase, status, text in log.results:
        if status != 'OK':
            log.info(f'{status:<4} [{phase}] {text}')
    log.info(f"{counts['OK']} OK, {counts['WARN']} warnings, {counts['FAIL']} failures  -> exit {rc}")
    log.info(f'Full log and JSON details: {log.folder}')
    log.info('When asking for help, share run.log (secrets are already masked).')
    log.fh.close()
    return rc


if __name__ == '__main__':
    sys.exit(main())
