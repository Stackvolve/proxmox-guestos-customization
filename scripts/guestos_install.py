#!/usr/bin/env python3
"""CLI installer for GuestOS: fill .env, then verify the values.

Stdlib only. Run from the repo root:

  python3 scripts/guestos_install.py
  python3 scripts/guestos_install.py verify
  python3 scripts/guestos_install.py --yes --proxmox-host pve.example \\
      --proxmox-user guestos@pve --tls-host guestos.example --ghcr --start

The installer writes .env (mode 600), can generate lab TLS files, and can
start Compose. It never prints passwords, tokens, or SECRET_KEY.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLACEHOLDERS = {
    '',
    'pve.example.com',
    'your_proxmox_password',
    'change_this_to_a_random_string',
    'change-me-to-a-long-random-string',
    'guestos.example.com',
    'your_domain_join_password',
    'your_lab_password',
    'your_local_admin_password',
    'your_proxmox_token_secret',
}
REQUIRED = ('SECRET_KEY', 'PROXMOX_HOST', 'PROXMOX_USER')
CORE_PRIVS = (
    'VM.Audit',
    'VM.Clone',
    'VM.Allocate',
    'VM.Config.Network',
    'VM.PowerMgmt',
    'VM.GuestAgent.FileWrite',
    'Datastore.Audit',
)
HOST_RE = re.compile(r'^[A-Za-z0-9._:-]+$')


class InstallError(Exception):
    """A check or prompt failed."""


def repo_path(*parts):
    return REPO_ROOT.joinpath(*parts)


def load_env(path: Path) -> dict:
    env = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        env[key.strip()] = _unquote(value.strip())
    return env


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def quote_env(value: str) -> str:
    text = '' if value is None else str(value)
    if text == '':
        return ''
    if text[:1] in '{[' or re.search(r'[\s#"\'\\$]', text):
        return "'" + text.replace("'", "'\"'\"'") + "'"
    return text


def is_placeholder(value) -> bool:
    text = '' if value is None else str(value).strip()
    if text in PLACEHOLDERS:
        return True
    return 'example.com' in text and text.endswith('.example.com')


def as_bool(value, default=False) -> bool:
    if value is None or value == '':
        return default
    return str(value).strip().lower() in ('1', 'true', 't', 'yes', 'y', 'on')


def normalize_host(value: str) -> str:
    text = (value or '').strip()
    text = re.sub(r'^https?://', '', text, flags=re.I)
    text = text.split('/', 1)[0]
    if text.endswith(':8006'):
        text = text[:-5]
    return text


def generate_secret(nbytes=32) -> str:
    return secrets.token_hex(nbytes)


def parse_profiles(raw: str):
    text = (raw or '').strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InstallError(f'DOMAIN_PROFILES_JSON is not valid JSON: {exc}') from exc
    if not isinstance(data, dict):
        raise InstallError('DOMAIN_PROFILES_JSON must be a JSON object of named profiles')
    return data


def profile_problems(profiles: dict) -> list:
    problems = []
    for name, profile in profiles.items():
        if not isinstance(profile, dict):
            problems.append(f'profile {name!r} must be an object')
            continue
        user = str(profile.get('domain_username') or '')
        password = str(profile.get('domain_password') or '')
        domain = str(profile.get('domain_name') or '')
        if not domain:
            problems.append(f'profile {name!r} is missing domain_name')
        if not user:
            problems.append(f'profile {name!r} is missing domain_username')
        elif '@' not in user and '\\' not in user:
            problems.append(f'profile {name!r} username must be UPN or DOMAIN\\user')
        if not password or is_placeholder(password):
            problems.append(f'profile {name!r} has an empty or placeholder domain_password')
        ou = str(profile.get('domain_ou') or '').strip()
        if ou and not ou.upper().startswith('OU='):
            problems.append(f'profile {name!r} domain_ou must be a real OU=… DN')
    return problems


def config_problems(env: dict) -> list:
    problems = []
    required = list(REQUIRED)
    if auth_mode(env) == 'token':
        required.extend(('PROXMOX_TOKEN_ID', 'PROXMOX_TOKEN_SECRET'))
    else:
        required.append('PROXMOX_PASSWORD')
    for key in required:
        if is_placeholder(env.get(key)):
            problems.append(f'{key} is missing or still a placeholder')
    host = normalize_host(env.get('PROXMOX_HOST') or '')
    if host and not HOST_RE.match(host):
        problems.append('PROXMOX_HOST is not a hostname or IP')
    user = env.get('PROXMOX_USER') or ''
    if user and '@' not in user:
        problems.append('PROXMOX_USER should look like guestos@pve')
    if as_bool(env.get('WINDOWS_CD_ENCRYPT')) and not (env.get('WINDOWS_FILES_STORAGE') or '').strip():
        problems.append('WINDOWS_CD_ENCRYPT needs WINDOWS_FILES_STORAGE')
    tls = (env.get('GUESTOS_TLS_HOST') or '').strip()
    if tls and not HOST_RE.match(tls):
        problems.append('GUESTOS_TLS_HOST is not a hostname or IP')
    raw_profiles = env.get('DOMAIN_PROFILES_JSON') or ''
    if raw_profiles.strip() and not example_profiles(raw_profiles):
        try:
            problems.extend(profile_problems(parse_profiles(raw_profiles)))
        except InstallError as exc:
            problems.append(str(exc))
    return problems


def example_profiles(raw: str) -> bool:
    try:
        profiles = parse_profiles(raw)
    except InstallError:
        return False
    if not profiles:
        return False
    dicts = [profile for profile in profiles.values() if isinstance(profile, dict)]
    return bool(dicts) and all(
        is_placeholder(profile.get('domain_password'))
        or 'example.com' in str(profile.get('domain_name') or '')
        for profile in dicts
    )


def render_env(example_text: str, values: dict) -> str:
    """Keep comments from .env.example and replace or append keys."""
    seen = set()
    lines = []
    for raw in example_text.splitlines():
        stripped = raw.strip()
        candidate = stripped[1:].strip() if stripped.startswith('#') else stripped
        key = candidate.split('=', 1)[0].strip() if '=' in candidate else ''
        if key in values:
            lines.append(f'{key}={quote_env(values[key])}')
            seen.add(key)
        else:
            lines.append(raw)
    extra = [key for key in values if key not in seen]
    if extra:
        lines.append('')
        lines.append('# Added by scripts/guestos_install.py')
        for key in extra:
            lines.append(f'{key}={quote_env(values[key])}')
    return '\n'.join(lines) + '\n'


def write_env(path: Path, text: str) -> None:
    path.write_text(text, encoding='utf-8')
    os.chmod(path, 0o600)


def which_compose():
    for cmd in (['docker', 'compose'], ['podman', 'compose'], ['podman-compose']):
        if shutil.which(cmd[0]):
            try:
                out = subprocess.run(
                    cmd + ['version'], capture_output=True, text=True, timeout=15, check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            text = (out.stdout or '') + (out.stderr or '')
            if out.returncode == 0 and '1.29' not in text:
                return cmd
    return None


def http_json(method, url, *, form=None, headers=None, ctx=None, timeout=20):
    data = None
    hdrs = {'Accept': 'application/json', **(headers or {})}
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        hdrs['Content-Type'] = 'application/x-www-form-urlencoded'
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
            code = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode('utf-8', errors='replace')
        code = exc.code
    except urllib.error.URLError as exc:
        raise InstallError(f'Cannot reach {url}: {exc.reason}') from exc
    try:
        body = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        body = {'_raw': raw[:300]}
    if code >= 400:
        raise InstallError(f'HTTP {code} from {url}')
    return body


def auth_mode(env: dict) -> str:
    mode = (env.get('PROXMOX_AUTH') or '').strip().lower()
    if mode in ('token', 'password'):
        return mode
    if (env.get('PROXMOX_TOKEN_SECRET') or '').strip() and not is_placeholder(env.get('PROXMOX_TOKEN_SECRET')):
        return 'token'
    return 'password'


def split_token_id(user: str, token_id: str) -> tuple[str, str]:
    raw = (token_id or '').strip()
    if '!' in raw:
        token_user, token_name = raw.split('!', 1)
        return token_user.strip() or user, token_name.strip()
    return user, raw


class Pve:
    def __init__(self, host, user, password='', verify=False, token_id='', token_secret=''):
        self.base = f'https://{normalize_host(host)}:8006/api2/json'
        self.ctx = ssl.create_default_context() if verify else ssl._create_unverified_context()
        self.user = user
        self.password = password
        self.token_id = token_id
        self.token_secret = token_secret
        self.headers = {}

    def login(self):
        if self.token_id and self.token_secret:
            user, token_name = split_token_id(self.user, self.token_id)
            if not user or not token_name:
                raise InstallError('API token ID must look like guestos@pve!guestos or guestos')
            self.headers = {'Authorization': f'PVEAPIToken={user}!{token_name}={self.token_secret}'}
            http_json('GET', self.base + '/version', headers=self.headers, ctx=self.ctx)
            return
        data = http_json(
            'POST', self.base + '/access/ticket',
            form={'username': self.user, 'password': self.password},
            ctx=self.ctx,
        ).get('data') or {}
        ticket = data.get('ticket')
        if not ticket:
            raise InstallError('Proxmox login did not return a ticket')
        self.headers = {'Cookie': f'PVEAuthCookie={ticket}'}

    def get(self, path, **params):
        query = ('?' + urllib.parse.urlencode(params)) if params else ''
        return http_json('GET', self.base + path + query, headers=self.headers, ctx=self.ctx).get('data')


def pve_from_env(env: dict) -> Pve:
    return Pve(
        env['PROXMOX_HOST'],
        env['PROXMOX_USER'],
        env.get('PROXMOX_PASSWORD') or '',
        as_bool(env.get('PROXMOX_VERIFY_SSL')),
        token_id=env.get('PROXMOX_TOKEN_ID') or '',
        token_secret=env.get('PROXMOX_TOKEN_SECRET') or '',
    )


def pve_inventory(pve: Pve) -> dict:
    version = pve.get('/version') or {}
    nodes = pve.get('/nodes') or []
    bridges = {}
    storages = {}
    for node in nodes:
        name = node.get('node')
        if not name:
            continue
        bridges[name] = [
            item.get('iface') for item in (pve.get(f'/nodes/{name}/network') or [])
            if item.get('type') in ('bridge', 'OVSBridge') or str(item.get('iface') or '').startswith('vmbr')
        ]
        storages[name] = pve.get(f'/nodes/{name}/storage') or []
    pools = [item.get('poolid') for item in (pve.get('/pools') or []) if item.get('poolid')]
    perms = pve.get('/access/permissions') or {}
    return {
        'version': version,
        'nodes': [n.get('node') for n in nodes if n.get('node')],
        'bridges': bridges,
        'storages': storages,
        'pools': pools,
        'permissions': perms,
    }


def flatten_privs(perms: dict) -> set:
    found = set()
    if not isinstance(perms, dict):
        return found
    for privs in perms.values():
        if isinstance(privs, dict):
            found.update(name for name, allowed in privs.items() if allowed)
        elif isinstance(privs, list):
            found.update(privs)
    return found


def live_problems(env: dict, inventory: dict) -> tuple[list, list]:
    fails, warns = [], []
    bridge = (env.get('PRIMARY_BRIDGE') or 'vmbr0').strip()
    all_bridges = {iface for items in inventory.get('bridges', {}).values() for iface in items}
    if all_bridges and bridge not in all_bridges:
        fails.append(f'PRIMARY_BRIDGE {bridge!r} was not found on any node')
    pool = (env.get('PROXMOX_POOL') or '').strip()
    if pool and pool not in (inventory.get('pools') or []):
        fails.append(f'PROXMOX_POOL {pool!r} does not exist')
    storage = (env.get('WINDOWS_FILES_STORAGE') or '').strip()
    if storage:
        found = False
        iso_ok = False
        for items in inventory.get('storages', {}).values():
            for item in items:
                if item.get('storage') == storage:
                    found = True
                    content = str(item.get('content') or '')
                    iso_ok = iso_ok or 'iso' in content.split(',')
        if not found:
            fails.append(f'WINDOWS_FILES_STORAGE {storage!r} was not found')
        elif not iso_ok:
            fails.append(f'WINDOWS_FILES_STORAGE {storage!r} does not list iso content')
    privs = flatten_privs(inventory.get('permissions') or {})
    missing = [priv for priv in CORE_PRIVS if priv not in privs]
    if missing:
        warns.append('API user may lack: ' + ', '.join(missing))
    if as_bool(env.get('WINDOWS_CD_ENCRYPT')) and 'VM.Config.HWType' not in privs:
        warns.append('WINDOWS_CD_ENCRYPT needs VM.Config.HWType to set SMBIOS sku')
    return fails, warns


def check_health(base_url: str, insecure=False) -> dict:
    ctx = ssl._create_unverified_context() if insecure else None
    version = http_json('GET', base_url.rstrip('/') + '/api/version', ctx=ctx)
    health = http_json('GET', base_url.rstrip('/') + '/api/health', ctx=ctx)
    return {'version': version, 'health': health}


def prompt(label, default='', secret=False):
    suffix = f' [{default}]' if default and not secret else ''
    reader = getpass.getpass if secret else input
    value = reader(f'{label}{suffix}: ').strip()
    return value or default


def prompt_secret(label, existing=''):
    keep = existing if existing and not is_placeholder(existing) else ''
    suffix = ' [Enter keeps current]' if keep else ''
    typed = getpass.getpass(f'{label}{suffix}: ').strip()
    if typed:
        return typed
    if keep:
        return keep
    raise InstallError(f'{label} is required')


def prompt_choice(label, choices, default):
    say('INFO', label)
    for index, (_key, text) in enumerate(choices, 1):
        print(f'  {index}) {text}')
    default_index = next(i for i, (key, _text) in enumerate(choices, 1) if key == default)
    raw = input(f'Choice [{default_index}]: ').strip().lower()
    if not raw:
        return default
    keys = [key for key, _text in choices]
    if raw in keys:
        return raw
    if raw.isdigit() and 1 <= int(raw) <= len(choices):
        return choices[int(raw) - 1][0]
    raise InstallError('Choose 1 for username/password or 2 for API token')


def prompt_bool(label, default=False):
    hint = 'Y/n' if default else 'y/N'
    value = input(f'{label} [{hint}]: ').strip().lower()
    if not value:
        return default
    return value in ('y', 'yes', '1', 'true')


def say(kind, message):
    print(f'{kind:<5} {message}')


def collect_pve_credentials(existing: dict) -> tuple[dict, dict]:
    values = {}
    mode_default = auth_mode(existing)
    while True:
        values['PROXMOX_AUTH'] = prompt_choice(
            'How should GuestOS authenticate to Proxmox?',
            (('password', 'Username and password'), ('token', 'API token')),
            mode_default,
        )
        values['PROXMOX_HOST'] = normalize_host(prompt(
            'Proxmox host (name or IP, no https://)',
            existing.get('PROXMOX_HOST') if not is_placeholder(existing.get('PROXMOX_HOST')) else '',
        ))
        values['PROXMOX_USER'] = prompt(
            'Proxmox API user',
            existing.get('PROXMOX_USER') if not is_placeholder(existing.get('PROXMOX_USER')) else 'guestos@pve',
        )
        if values['PROXMOX_AUTH'] == 'token':
            values['PROXMOX_TOKEN_ID'] = prompt(
                'API token ID (guestos or guestos@pve!guestos)',
                existing.get('PROXMOX_TOKEN_ID') or 'guestos',
            )
            values['PROXMOX_TOKEN_SECRET'] = prompt_secret(
                'API token secret',
                existing.get('PROXMOX_TOKEN_SECRET') or '',
            )
            values['PROXMOX_PASSWORD'] = existing.get('PROXMOX_PASSWORD') or ''
        else:
            values['PROXMOX_PASSWORD'] = prompt_secret(
                'Proxmox API password',
                existing.get('PROXMOX_PASSWORD') or '',
            )
            values['PROXMOX_TOKEN_ID'] = existing.get('PROXMOX_TOKEN_ID') or ''
            values['PROXMOX_TOKEN_SECRET'] = existing.get('PROXMOX_TOKEN_SECRET') or ''
        values['PROXMOX_VERIFY_SSL'] = 'True' if prompt_bool(
            'Verify the Proxmox TLS certificate',
            as_bool(existing.get('PROXMOX_VERIFY_SSL'), False),
        ) else 'False'
        try:
            pve = pve_from_env(values)
            pve.login()
            inventory = pve_inventory(pve)
            say('OK', f"Proxmox credentials verified, version {inventory['version'].get('version', '?')}")
            bridges = sorted({iface for items in inventory['bridges'].values() for iface in items})
            if bridges:
                say('INFO', 'Bridges: ' + ', '.join(bridges))
            if inventory['pools']:
                say('INFO', 'Pools: ' + ', '.join(inventory['pools']))
            iso = sorted({
                item.get('storage')
                for items in inventory['storages'].values()
                for item in items
                if 'iso' in str(item.get('content') or '').split(',')
            })
            if iso:
                say('INFO', 'ISO storages: ' + ', '.join(iso))
            return values, inventory
        except InstallError as exc:
            say('FAIL', f'Proxmox rejected those credentials: {exc}')
            if not prompt_bool('Try Proxmox credentials again', True):
                raise


def collect_interactive(existing: dict) -> dict:
    say('INFO', 'GuestOS installer. Press Enter to keep a default.')
    values = dict(existing)
    creds, inventory = collect_pve_credentials(existing)
    values.update(creds)

    default_bridge = existing.get('PRIMARY_BRIDGE') or 'vmbr0'
    values['PRIMARY_BRIDGE'] = prompt('Primary bridge or SDN VNet', default_bridge)
    values['PROXMOX_POOL'] = prompt('Optional resource pool (empty for none)', existing.get('PROXMOX_POOL') or '')
    values['WINDOWS_FILES_STORAGE'] = prompt(
        'Optional ISO storage for Windows setup CDs (empty = guest agent)',
        existing.get('WINDOWS_FILES_STORAGE') or '',
    )
    if values['WINDOWS_FILES_STORAGE']:
        values['WINDOWS_FILE_DELIVERY'] = 'cd'
        values['WINDOWS_CD_ENCRYPT'] = 'true' if prompt_bool(
            'Encrypt the setup CD (WINDOWS_CD_ENCRYPT)',
            as_bool(existing.get('WINDOWS_CD_ENCRYPT'), False),
        ) else 'false'
    else:
        values['WINDOWS_FILE_DELIVERY'] = existing.get('WINDOWS_FILE_DELIVERY') or 'agent'
        values['WINDOWS_CD_ENCRYPT'] = 'false'

    values['GUESTOS_TLS_HOST'] = prompt(
        'Public hostname or IP operators will open',
        existing.get('GUESTOS_TLS_HOST') if not is_placeholder(existing.get('GUESTOS_TLS_HOST')) else '',
    )
    lab_tls = prompt_bool('Generate a lab self-signed TLS certificate', True)
    values['_LAB_TLS'] = lab_tls
    values['BEHIND_REVERSE_PROXY'] = 'True' if prompt_bool(
        'GuestOS is behind Caddy or another TLS proxy',
        as_bool(existing.get('BEHIND_REVERSE_PROXY'), True),
    ) else 'False'

    if prompt_bool('Add a domain-join profile now', bool(existing.get('DOMAIN_PROFILES_JSON'))):
        name = prompt('Profile name', 'Lab')
        profile = {
            'dns_servers': prompt('Domain DNS servers (comma-separated)'),
            'domain_name': prompt('Domain name'),
            'domain_username': prompt('Join username (user@domain or DOMAIN\\user)'),
            'domain_password': prompt('Join password', secret=True),
        }
        ou = prompt('Optional target OU (OU=… DN)')
        vlan = prompt('Optional VLAN')
        if ou:
            profile['domain_ou'] = ou
        if vlan:
            profile['vlan'] = int(vlan)
        values['DOMAIN_PROFILES_JSON'] = json.dumps({name: profile}, separators=(',', ':'))
    elif existing.get('DOMAIN_PROFILES_JSON') and not example_profiles(existing.get('DOMAIN_PROFILES_JSON')):
        values['DOMAIN_PROFILES_JSON'] = existing['DOMAIN_PROFILES_JSON']
    else:
        values['DOMAIN_PROFILES_JSON'] = ''

    values['SECRET_KEY'] = existing.get('SECRET_KEY') if not is_placeholder(existing.get('SECRET_KEY')) else generate_secret()
    values['GUESTOS_API_TOKEN'] = (
        existing.get('GUESTOS_API_TOKEN')
        if not is_placeholder(existing.get('GUESTOS_API_TOKEN'))
        else generate_secret()
    )
    if prompt_bool('Generate a PDM launch secret', bool(existing.get('GUESTOS_LAUNCH_SECRET'))):
        values['GUESTOS_LAUNCH_SECRET'] = existing.get('GUESTOS_LAUNCH_SECRET') or generate_secret()
    if prompt_bool('Set a Redis password (recommended outside the lab)', bool(existing.get('REDIS_PASSWORD'))):
        values['REDIS_PASSWORD'] = existing.get('REDIS_PASSWORD') or generate_secret(16)
    values['_START'] = prompt_bool('Start GuestOS with Compose after writing .env', True)
    values['_INVENTORY'] = inventory
    return values


def collect_noninteractive(args, existing: dict) -> dict:
    values = dict(existing)
    mapping = {
        'PROXMOX_HOST': args.proxmox_host,
        'PROXMOX_USER': args.proxmox_user,
        'PROXMOX_PASSWORD': args.proxmox_password or os.environ.get('GUESTOS_INSTALL_PROXMOX_PASSWORD'),
        'PROXMOX_AUTH': args.proxmox_auth,
        'PROXMOX_TOKEN_ID': args.proxmox_token_id,
        'PROXMOX_TOKEN_SECRET': args.proxmox_token_secret or os.environ.get('GUESTOS_INSTALL_PROXMOX_TOKEN_SECRET'),
        'PRIMARY_BRIDGE': args.bridge,
        'PROXMOX_POOL': args.pool,
        'WINDOWS_FILES_STORAGE': args.windows_storage,
        'GUESTOS_TLS_HOST': args.tls_host,
        'DOMAIN_PROFILES_JSON': args.domain_profiles,
    }
    for key, value in mapping.items():
        if value not in (None, ''):
            values[key] = value
    if args.verify_ssl is not None:
        values['PROXMOX_VERIFY_SSL'] = 'True' if args.verify_ssl else 'False'
    if not values.get('PROXMOX_AUTH'):
        values['PROXMOX_AUTH'] = auth_mode(values)
    if values.get('WINDOWS_FILES_STORAGE'):
        values['WINDOWS_FILE_DELIVERY'] = 'cd'
    if args.cd_encrypt:
        values['WINDOWS_CD_ENCRYPT'] = 'true'
    if is_placeholder(values.get('SECRET_KEY')):
        values['SECRET_KEY'] = generate_secret()
    if is_placeholder(values.get('GUESTOS_API_TOKEN')):
        values['GUESTOS_API_TOKEN'] = generate_secret()
    if args.tls_host:
        values['BEHIND_REVERSE_PROXY'] = 'True'
    if example_profiles(values.get('DOMAIN_PROFILES_JSON') or ''):
        values['DOMAIN_PROFILES_JSON'] = ''
    values['_LAB_TLS'] = bool(args.lab_tls)
    values['_START'] = bool(args.start)
    values['_INVENTORY'] = None
    if values.get('PROXMOX_HOST'):
        values['PROXMOX_HOST'] = normalize_host(values['PROXMOX_HOST'])
    return values


def verify_env(env: dict, *, live=True, app_url='', insecure=False) -> int:
    fails = config_problems(env)
    for item in fails:
        say('FAIL', item)
    if fails:
        return 1
    say('OK', 'Required .env fields are present')
    if not live:
        return 0
    try:
        pve = pve_from_env(env)
        pve.login()
        inventory = pve_inventory(pve)
        say('OK', f"Proxmox login ok, version {inventory['version'].get('version', '?')}")
        live_fails, warns = live_problems(env, inventory)
        for item in live_fails:
            say('FAIL', item)
        for item in warns:
            say('WARN', item)
        if live_fails:
            return 1
    except InstallError as exc:
        say('FAIL', str(exc))
        return 1
    if app_url:
        try:
            result = check_health(app_url, insecure=insecure)
            version = (result['version'] or {}).get('version', '?')
            status = (result['health'] or {}).get('status', '?')
            say('OK', f'GuestOS {version} health={status}')
        except InstallError as exc:
            say('FAIL', str(exc))
            return 1
    return 0


def checkout_version() -> str:
    path = repo_path('VERSION')
    if path.is_file():
        return path.read_text(encoding='utf-8').strip()
    return ''


def image_version() -> str:
    """Image tag for GHCR pulls. A stale .env pin must not override the checkout."""
    return (os.environ.get('GUESTOS_VERSION') or checkout_version() or 'latest').strip()


def compose_env():
    env = os.environ.copy()
    env['GUESTOS_VERSION'] = image_version()
    return env


def compose_file_args(ghcr=False):
    if not ghcr:
        return []
    return [
        '-f', str(repo_path('docker-compose.yml')),
        '-f', str(repo_path('docker-compose.ghcr.yml')),
    ]


def pull_compose(ghcr=True):
    cmd = which_compose()
    if not cmd:
        raise InstallError('Docker Compose v2 or Podman Compose was not found')
    args = cmd + compose_file_args(ghcr) + ['pull']
    version = image_version()
    say('INFO', f'Pulling Compose images (GUESTOS_VERSION={version}): ' + ' '.join(args))
    subprocess.run(args, cwd=REPO_ROOT, check=True, env=compose_env())


def start_compose(build=False, ghcr=False):
    cmd = which_compose()
    if not cmd:
        raise InstallError('Docker Compose v2 or Podman Compose was not found')
    files = compose_file_args(ghcr)
    env = compose_env()
    if ghcr:
        pull_compose(ghcr=True)
        args = cmd + files + ['up', '-d', '--no-build']
    else:
        args = cmd + files + ['up', '-d']
        if build:
            args.append('--build')
    say('INFO', 'Starting Compose: ' + ' '.join(args))
    subprocess.run(args, cwd=REPO_ROOT, check=True, env=env)


def maybe_lab_tls(host: str):
    script = repo_path('deploy', 'caddy', 'gen-selfsigned.sh')
    if not host:
        raise InstallError('GUESTOS_TLS_HOST is required to generate a lab certificate')
    if not script.is_file():
        raise InstallError(f'Missing {script}')
    subprocess.run(['bash', str(script), host], cwd=REPO_ROOT, check=True)


def build_parser():
    parser = argparse.ArgumentParser(description='Install and verify GuestOS configuration')
    parser.add_argument('command', nargs='?', default='install', choices=('install', 'verify'))
    parser.add_argument('--env-file', default=str(repo_path('.env')))
    parser.add_argument('--yes', action='store_true', help='Non-interactive; require flags or existing .env')
    parser.add_argument('--proxmox-host')
    parser.add_argument('--proxmox-user')
    parser.add_argument('--proxmox-password', help='Prefer GUESTOS_INSTALL_PROXMOX_PASSWORD')
    parser.add_argument('--proxmox-auth', choices=('password', 'token'))
    parser.add_argument('--proxmox-token-id')
    parser.add_argument('--proxmox-token-secret', help='Prefer GUESTOS_INSTALL_PROXMOX_TOKEN_SECRET')
    parser.add_argument('--verify-ssl', dest='verify_ssl', action='store_true', default=None)
    parser.add_argument('--no-verify-ssl', dest='verify_ssl', action='store_false')
    parser.add_argument('--bridge')
    parser.add_argument('--pool')
    parser.add_argument('--windows-storage')
    parser.add_argument('--cd-encrypt', action='store_true')
    parser.add_argument('--tls-host')
    parser.add_argument('--domain-profiles', help='DOMAIN_PROFILES_JSON value')
    parser.add_argument('--lab-tls', action='store_true', help='Generate a lab self-signed certificate')
    parser.add_argument('--start', action='store_true', help='Start Compose after writing .env')
    parser.add_argument('--build', action='store_true', help='Pass --build to docker compose up')
    parser.add_argument('--ghcr', action='store_true', help='Pull GHCR images and start with --no-build')
    parser.add_argument('--skip-live', action='store_true', help='Check .env fields only')
    parser.add_argument('--app-url', default='', help='GuestOS URL for /api/health after start')
    parser.add_argument('--insecure', action='store_true', help='Skip TLS verify for GuestOS health checks')
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    env_path = Path(args.env_file)
    example = repo_path('.env.example')
    existing = load_env(env_path) if env_path.is_file() else load_env(example)

    if args.command == 'verify':
        env = load_env(env_path)
        if not env:
            say('FAIL', f'No configuration in {env_path}')
            return 1
        app_url = args.app_url
        if not app_url and env.get('GUESTOS_TLS_HOST') and not is_placeholder(env.get('GUESTOS_TLS_HOST')):
            app_url = 'https://' + env['GUESTOS_TLS_HOST']
        return verify_env(env, live=not args.skip_live, app_url=app_url, insecure=args.insecure)

    try:
        values = collect_noninteractive(args, existing) if args.yes else collect_interactive(existing)
        public = {k: v for k, v in values.items() if not k.startswith('_')}
        problems = config_problems(public)
        if problems:
            for item in problems:
                say('FAIL', item)
            return 1
        if args.ghcr:
            public['GUESTOS_VERSION'] = image_version()
            public['COMPOSE_FILE'] = 'docker-compose.yml:docker-compose.ghcr.yml'
        example_text = example.read_text(encoding='utf-8') if example.is_file() else ''
        write_env(env_path, render_env(example_text, public))
        say('OK', f'Wrote {env_path} (mode 600)')
        if values.get('_LAB_TLS'):
            maybe_lab_tls(public.get('GUESTOS_TLS_HOST') or '')
            say('OK', 'Wrote lab TLS certificate')
        rc = verify_env(public, live=not args.skip_live)
        if rc:
            return rc
        if values.get('_START'):
            use_token = auth_mode(public) == 'token'
            if use_token and args.ghcr:
                say('INFO', 'Published images still use password auth; building locally for API token support')
            start_compose(build=args.build or use_token, ghcr=args.ghcr and not use_token)
            app_url = args.app_url or (
                'https://' + public['GUESTOS_TLS_HOST'] if public.get('GUESTOS_TLS_HOST') else 'http://127.0.0.1:5001'
            )
            return verify_env(public, live=not args.skip_live, app_url=app_url, insecure=True)
        say('INFO', 'Next: python3 scripts/guestos_install.py verify')
        return 0
    except (InstallError, subprocess.CalledProcessError, KeyboardInterrupt) as exc:
        say('FAIL', str(exc) or 'cancelled')
        return 1


if __name__ == '__main__':
    sys.exit(main())
