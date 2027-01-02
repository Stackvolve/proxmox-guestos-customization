"""GuestOS MCP tools: definitions, argument checks and handlers.

Safety rules built into the tools, not left to the prompt:

* No tool accepts a password. Windows local admin passwords are named
  server-side secrets (``admin_secret``); domain join always uses the join
  account stored in a domain profile. Any argument whose name contains
  ``password`` is refused.
* Start tools are two-step. Without ``confirmed=true`` they only return a
  preview (payload, template, limits, a fresh ``request_id``) and create
  nothing. The confirmed call must carry the ``request_id`` from the preview,
  so a retried call replays the same job instead of cloning twice.
* The ``request_id`` ends in a fingerprint of the previewed plan. A confirmed
  call with other settings is refused, so nothing starts that was not shown.
* A preview is refused while size or network settings are missing, and runs
  the server's own dry run when the server offers one.
* When a confirmed start gets no answer, the tool looks for its job by
  ``request_id`` before it reports anything, because GuestOS may have started it.
* Windows starts are refused when the server cannot resolve ``admin_secret``
  (older GuestOS), because such a server would clone with a blank password.
* Nothing here deletes or cancels anything.
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from guestos_mcp.client import GuestOSClient, GuestOSError
from guestos_mcp.results import FINISHED, compact_task_row, public_options, summarize_task


class ToolError(Exception):
    """Bad arguments or a refused action; reported to the agent as isError."""

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.details = details or {}


@dataclass
class ToolContext:
    client: GuestOSClient
    progress: Callable[[float, Optional[float], Optional[str]], None] = lambda p, t, m: None
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    is_cancelled: Callable[[], bool] = lambda: False
    new_request_id: Callable[[], str] = lambda: 'mcp-' + uuid.uuid4().hex[:28]
    cache: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Tool:
    name: str
    title: str
    description: str
    input_schema: Dict[str, Any]
    handler: Callable[[ToolContext, Dict[str, Any]], Any]
    read_only: bool = True
    idempotent: bool = True

    def definition(self) -> Dict[str, Any]:
        return {
            'name': self.name,
            'title': self.title,
            'description': self.description,
            'inputSchema': self.input_schema,
            'annotations': {
                'title': self.title,
                'readOnlyHint': self.read_only,
                'destructiveHint': False,
                'idempotentHint': self.idempotent,
                'openWorldHint': True,
            },
        }


# --- argument checking -----------------------------------------------------------

_TYPES = {
    'string': str,
    'integer': int,
    'boolean': bool,
    'object': dict,
    'array': list,
}


def _forbidden(key: str) -> bool:
    low = key.lower()
    return 'password' in low or low in ('domain_username', 'cipassword', 'passwd')


def check_args(schema: Dict[str, Any], value: Any, path: str = 'arguments') -> None:
    """Validate the subset of JSON Schema the tool schemas use."""
    expected = schema.get('type')
    if expected:
        py = _TYPES[expected]
        ok = isinstance(value, py)
        if expected == 'integer' and isinstance(value, bool):
            ok = False
        if not ok:
            raise ToolError(f'{path} must be {expected}.')
    if 'enum' in schema and value not in schema['enum']:
        raise ToolError(f'{path} must be one of {schema["enum"]}.')
    if isinstance(value, int) and not isinstance(value, bool):
        if 'minimum' in schema and value < schema['minimum']:
            raise ToolError(f'{path} must be >= {schema["minimum"]}.')
        if 'maximum' in schema and value > schema['maximum']:
            raise ToolError(f'{path} must be <= {schema["maximum"]}.')
    if isinstance(value, str):
        if 'minLength' in schema and len(value) < schema['minLength']:
            raise ToolError(f'{path} must not be empty.')
        if 'maxLength' in schema and len(value) > schema['maxLength']:
            raise ToolError(f'{path} is longer than {schema["maxLength"]} characters.')
    if isinstance(value, dict):
        props = schema.get('properties', {})
        for key in value:
            if _forbidden(key):
                raise ToolError(
                    f'{path}.{key}: the GuestOS MCP server never accepts passwords or join '
                    'accounts. Use admin_secret (a server-held local admin password, by name) '
                    'and domain_profile (join credentials stay on the server).'
                )
            if key not in props and schema.get('additionalProperties') is False:
                raise ToolError(f'{path}.{key} is not a known argument.')
        for key in schema.get('required', []):
            if value.get(key) in (None, ''):
                raise ToolError(f'{path}.{key} is required.')
        for key, sub in props.items():
            if key in value and value[key] is not None:
                check_args(sub, value[key], f'{path}.{key}')
    if isinstance(value, list):
        if 'minItems' in schema and len(value) < schema['minItems']:
            raise ToolError(f'{path} needs at least {schema["minItems"]} item(s).')
        if 'maxItems' in schema and len(value) > schema['maxItems']:
            raise ToolError(f'{path} allows at most {schema["maxItems"]} items.')
        if 'items' in schema:
            for i, item in enumerate(value):
                check_args(schema['items'], item, f'{path}[{i}]')


def _obj(props: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    schema: Dict[str, Any] = {'type': 'object', 'properties': props, 'additionalProperties': False}
    if required:
        schema['required'] = required
    return schema


def _s(desc: str, **kw) -> Dict[str, Any]:
    return {'type': 'string', 'description': desc, **kw}


def _i(desc: str, **kw) -> Dict[str, Any]:
    return {'type': 'integer', 'description': desc, **kw}


def _b(desc: str) -> Dict[str, Any]:
    return {'type': 'boolean', 'description': desc}


REMOTE_ID = _s('Proxmox remote key from the server PVE_REMOTES_JSON. Omit for the default cluster.')
REQUEST_ID = _s(
    'Idempotency key. Use the request_id returned by the preview call; it only fits the exact '
    'settings of that preview. Retrying with the same request_id returns the existing job '
    'instead of cloning again; a new VM or a changed setting needs a new preview.',
    minLength=1, maxLength=64,
)
CONFIRMED = _b(
    'false/omitted: return a preview only, nothing is created. true: create the VM(s). Set true '
    'only after the user has seen the preview and said yes.'
)

_NETWORK = {
    'network_mode': _s('dhcp or static. Windows needs it from here or from a preset; ask the user '
                       'when it is not known. static also needs ip_address and a prefix length.',
                       enum=['dhcp', 'static']),
    'ip_address': _s('IPv4 address for static mode.'),
    'gateway': _s('IPv4 default gateway (static mode).'),
    'dns_servers': _s('Comma-separated DNS servers. A domain profile fills this when blank.'),
    'bridge': _s('Proxmox bridge; defaults to the server PRIMARY_BRIDGE.'),
    'vlan': _i('VLAN tag. A domain profile fills this when blank.', minimum=1, maximum=4094),
}

_PRESET = {
    'spec_id': _i('Id of a VM preset for this operating system (from guestos_list_presets). Its '
                  'values fill blanks; explicit arguments win.', minimum=1),
    'spec_name': _s('Name of the VM preset, instead of spec_id.'),
}

_WINDOWS_PROPS: Dict[str, Any] = {
    'template_vmid': _i('Windows template VMID from guestos_list_templates.', minimum=1),
    'hostname': _s('Computer name (NetBIOS: max 15 characters).', minLength=1, maxLength=63),
    **_PRESET,
    'cores': _i('vCPU cores (family caps apply). Required here or in the preset; ask the user, '
                'do not guess.', minimum=1),
    'ram': _i('Memory in MiB (family caps apply). Required here or in the preset; ask the user, '
              'do not guess.', minimum=512),
    **_NETWORK,
    'netmask_cidr': _i('Prefix length for static mode, e.g. 24.', minimum=1, maximum=32),
    'timezone': _s('Windows Time Zone ID, e.g. "W. Europe Standard Time".'),
    'locale': _s('Windows culture, e.g. en-US.'),
    'workgroup': _s('Workgroup when not joining a domain.'),
    'domain_profile': _s('Domain profile name (from guestos_list_presets; GuestOS Enterprise). Fills DNS/VLAN/OU; '
                         'with join_domain its stored join account is used.'),
    'join_domain': _b('Join the domain of domain_profile using its server-held join account.'),
    'domain_ou': _s('Target OU distinguished name (OU=...). Blank uses the profile OU. '
                    'CN=Computers is refused.'),
    'admin_secret': _s('Name of the server-held local Administrator password (from '
                       'guestos_list_presets). Not needed when the preset already names one.'),
    'remote_id': REMOTE_ID,
}

_LINUX_PROPS: Dict[str, Any] = {
    'template_vmid': _i('Linux (cloud-init) template VMID from guestos_list_templates.', minimum=1),
    'hostname': _s('Hostname (RFC 1123).', minLength=1, maxLength=63),
    **_PRESET,
    'cores': _i('vCPU cores. Required here or in the preset.', minimum=1),
    'ram': _i('Memory in MiB. Required here or in the preset.', minimum=512),
    **_NETWORK,
    'netmask': _i('Prefix length for static mode, e.g. 24.', minimum=1, maximum=32),
    'searchdomain': _s('DNS search domain.'),
    'ciuser': _s('cloud-init default user name.'),
    'sshkeys': _s('Public SSH key(s), one per line. Public keys only.'),
    'os_disk_gb': _i('Grow the OS disk to this size (GB).', minimum=1),
    'detach_cloudinit_after_ready': _b('Remove the cloud-init drive after verify.'),
    'remote_id': REMOTE_ID,
}


# --- helpers --------------------------------------------------------------------

def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except GuestOSError as e:
        raise ToolError(str(e), e.as_dict()) from None


def _maybe(ctx: ToolContext, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
    """GET that returns ``{'unavailable': reason}`` instead of failing."""
    try:
        return ctx.client.get(path, params=params)
    except GuestOSError as e:
        return {'unavailable': str(e)}


def _payload(args: Dict[str, Any], keys) -> Dict[str, Any]:
    return {k: args[k] for k in keys if k in args and args[k] is not None}


def _require_writes(ctx: ToolContext) -> None:
    if ctx.client.settings.read_only:
        raise ToolError('This GuestOS MCP server runs read-only (GUESTOS_MCP_READ_ONLY=true).')


def _admin_secret_support(ctx: ToolContext) -> Optional[List[str]]:
    """Configured admin secret names, or None when the server predates them."""
    if 'admin_secrets' not in ctx.cache:
        try:
            body = ctx.client.get('/api/admin_secrets')
            ctx.cache['admin_secrets'] = list((body or {}).get('admin_secrets') or [])
        except GuestOSError as e:
            if e.status == 404:
                ctx.cache['admin_secrets'] = None
            else:
                raise ToolError(str(e), e.as_dict()) from None
    return ctx.cache['admin_secrets']


def _find_spec(ctx: ToolContext, spec_id=None, spec_name=None, family='windows') -> Optional[Dict[str, Any]]:
    if spec_id is None and not spec_name:
        return None
    body = _call(ctx.client.get, '/api/specs') or {}
    for spec in body.get('specs') or []:
        if (spec.get('id') == spec_id) if spec_id is not None else (spec.get('name') == spec_name):
            made_for = spec.get('os_family') or 'windows'
            if made_for != family:
                raise ToolError(f"The preset {spec.get('name')!r} is for {made_for}, not for {family}.")
            return spec
    raise ToolError(f'VM preset {spec_id if spec_id is not None else spec_name!r} not found.')


def _admin_password_source(ctx: ToolContext, shared: Dict[str, Any], spec) -> str:
    names = _admin_secret_support(ctx)
    if names is None:
        raise ToolError(
            'This GuestOS server does not support admin_secret (named server-held admin '
            'passwords), so a Windows start without a password would get a blank local '
            'Administrator password. Upgrade GuestOS, configure LOCAL_ADMIN_SECRETS_JSON, '
            'or start this job from the GuestOS UI.'
        )
    name = shared.get('admin_secret') or ((spec or {}).get('payload') or {}).get('admin_secret')
    if not name:
        raise ToolError(
            'No admin_secret: pass admin_secret (one of: '
            f'{", ".join(names) or "none configured"}) or use a preset that names one. '
            'Never ask the user for the password; an operator configures it in '
            'LOCAL_ADMIN_SECRETS_JSON on the GuestOS server.'
        )
    if name not in names:
        raise ToolError(f'admin_secret {name!r} is not configured on the server '
                        f'(configured: {", ".join(names) or "none"}).')
    origin = 'argument' if shared.get('admin_secret') else f"spec {(spec or {}).get('name')!r}"
    return f'server-held secret {name!r} (from {origin})'


def _template_info(ctx: ToolContext, vmid: int, family: str, remote_id=None) -> Dict[str, Any]:
    body = _maybe(ctx, '/api/templates', {'os_family': family, 'remote_id': remote_id})
    if 'unavailable' in (body or {}):
        return {'note': 'Template list unavailable: ' + body['unavailable']}
    for tpl in body.get('templates') or []:
        if tpl.get('vmid') == vmid:
            return tpl
    raise ToolError(f'VMID {vmid} is not a {family} template on this cluster. '
                    'Use guestos_list_templates to pick one.')


def _limits(ctx: ToolContext, vmid: int, remote_id=None) -> Dict[str, Any]:
    return _maybe(ctx, '/api/provision_limits', {'template_vmid': vmid, 'remote_id': remote_id}) or {}


def _limit_warnings(limits: Dict[str, Any], count: int, cores=None, ram=None,
                    check_caps=True) -> List[str]:
    out = []
    if not isinstance(limits, dict) or 'unavailable' in limits:
        return out
    remaining = limits.get('daily_remaining')
    if isinstance(remaining, int) and remaining < count:
        out.append(f'Daily provisioning quota left: {remaining}, this request needs {count}.')
    inflight, cap = limits.get('inflight_global'), limits.get('inflight_global_max')
    if isinstance(inflight, int) and isinstance(cap, int) and inflight >= cap:
        out.append(f'{inflight} jobs are already running (limit {cap}); admission may refuse.')
    storage = limits.get('storage') or {}
    if storage.get('level') in ('warn', 'block'):
        out.append(f"Storage {storage.get('level')}: {storage.get('message')}")
    if check_caps:
        if isinstance(cores, int) and isinstance(limits.get('max_cores'), int) \
                and cores > limits['max_cores']:
            out.append(f"cores {cores} exceeds the {limits.get('family')} cap {limits['max_cores']}.")
        if isinstance(ram, int) and isinstance(limits.get('max_ram_mb'), int) \
                and ram > limits['max_ram_mb']:
            out.append(f"ram {ram} MiB exceeds the {limits.get('family')} cap {limits['max_ram_mb']}.")
    return out


def _preview(kind: str, endpoint: str, body: Dict[str, Any], request_id: str,
             extra: Dict[str, Any]) -> Dict[str, Any]:
    out = {
        'preview': True,
        'created': False,
        'action': kind,
        'endpoint': endpoint,
        'request_id': request_id,
        'request_body': body,
        'next_step': (
            'Nothing has been created. Show this plan to the user. If they approve, call the '
            f'same tool again with the same arguments plus confirmed=true and '
            f'request_id="{request_id}".'
        ),
    }
    out.update(extra)
    return out


def _blank(value: Any) -> bool:
    return value is None or value == ''


def _effective(body: Dict[str, Any], spec) -> Dict[str, Any]:
    """Settings after the spec filled the blanks (explicit arguments win)."""
    out = {k: v for k, v in ((spec or {}).get('payload') or {}).items() if not _blank(v)}
    out.update({k: v for k, v in body.items() if not _blank(v)})
    return out


def _require_settings(body: Dict[str, Any], spec, prefix_key: str, default_mode=None,
                      items: Optional[List[Dict[str, Any]]] = None) -> None:
    """Refuse a plan the server would reject; make the network mode explicit in ``body``."""
    eff = _effective(body, spec)
    missing = [key for key in ('cores', 'ram') if key not in eff]
    if not eff.get('nics'):
        mode = eff.get('network_mode')
        if not mode:
            has_ip = 'ip_address' in eff or any(not _blank(i.get('ip_address')) for i in items or [])
            mode = 'static' if has_ip else default_mode
            if mode:
                body['network_mode'] = mode
        if not mode:
            missing.append(f'network_mode (dhcp, or static with ip_address and {prefix_key})')
        elif mode == 'static':
            if items is None:
                if 'ip_address' not in eff:
                    missing.append('ip_address (static mode)')
            else:
                missing += [f"ip_address for {i['hostname']} (static mode)"
                            for i in items if _blank(i.get('ip_address'))]
            if prefix_key not in eff:
                missing.append(f'{prefix_key} (static mode)')
    if missing:
        raise ToolError(
            f'Missing settings: {", ".join(missing)}. Nothing was started. Ask the user for them, '
            'or use a preset that sets them. Do not choose values yourself.',
            {'missing': missing},
        )


def _plan_tag(tool: str, body: Dict[str, Any], spec) -> str:
    plan = json.dumps([tool, body, (spec or {}).get('payload')], sort_keys=True, default=str)
    return hashlib.sha256(plan.encode('utf-8')).hexdigest()[:12]


def _preview_request_id(ctx: ToolContext, args: Dict[str, Any], tag: str) -> str:
    """Keep a given id that already belongs to this plan, otherwise issue a new one."""
    given = (args.get('request_id') or '').strip()
    if given.endswith('-' + tag):
        return given
    return f'{ctx.new_request_id()[:51]}-{tag}'


def _confirmed_request_id(args: Dict[str, Any], tag: str) -> str:
    request_id = (args.get('request_id') or '').strip()
    if not request_id:
        raise ToolError('confirmed=true needs the request_id from the preview call. Call the '
                        'tool without confirmed first and show the preview to the user.')
    if not request_id.endswith('-' + tag):
        raise ToolError(
            'These settings are not the ones previewed under this request_id, so the user has '
            'not approved them. This call started nothing. Call the tool without confirmed, show '
            'the new preview to the user and ask again. If an earlier confirmed call timed out, '
            'look for its job with guestos_list_jobs first.'
        )
    return request_id


_LOOKUP_TRIES = 3
_LOOKUP_PAUSE = 5


def _start(ctx: ToolContext, path: str, body: Dict[str, Any], request_id: str) -> Dict[str, Any]:
    """Send a confirmed start; when no answer comes back, look for the job it may have made.

    GuestOS registers a job only after its checks, and servers up to 2.11.1 do not
    deduplicate two copies of one request that overlap. So nothing is re-sent here.
    """
    try:
        return ctx.client.post(path, body, {'Idempotency-Key': request_id},
                               timeout=ctx.client.settings.start_timeout) or {}
    except GuestOSError as e:
        if not e.uncertain:
            raise ToolError(str(e), e.as_dict()) from None
        failure = e
    for attempt in range(_LOOKUP_TRIES):
        if attempt:
            ctx.sleep(_LOOKUP_PAUSE)
        try:
            listed = ctx.client.get('/api/tasks', {'kind': 'all', 'limit': 100}) or {}
        except GuestOSError:
            continue
        rows = [t for t in listed.get('tasks') or [] if t.get('request_id') == request_id]
        if rows:
            return {
                'task_id': rows[0].get('id'),
                'batch_id': rows[0].get('batch_id'),
                'task_ids': [t.get('id') for t in rows],
                'request_id': request_id,
                'warnings': [f'{failure} The job was found by its request_id, so it did start. '
                             'Do not start it again.'],
            }
    details = dict(failure.as_dict(), started='unknown', request_id=request_id)
    details.pop('error', None)
    raise ToolError(
        f'{failure} It is not known whether the job started; no job with this request_id is '
        'visible yet. Do not repeat the call now: GuestOS may still be working on it, and a '
        'second copy could create a second VM. Wait 2 minutes, then look for the request_id with '
        'guestos_list_jobs. If the job is there, wait for it. Only if it is not, repeat this call '
        'with the same arguments and the same request_id.',
        details,
    )


def _features(ctx: ToolContext) -> List[str]:
    """What the server lists in its change contract; empty for an old server."""
    version = _maybe(ctx, '/api/version')
    contract = version.get('change_contract') if isinstance(version, dict) else None
    features = contract.get('features') if isinstance(contract, dict) else None
    return list(features or [])


def _server_check(ctx: ToolContext, path: str, body: Dict[str, Any],
                  request_id: str) -> Dict[str, Any]:
    """Run the server's dry run: every check of a real start, nothing created.

    Only sent when the server lists the feature. An older server would ignore
    the flag and start the job.
    """
    if 'dry_run' not in _features(ctx):
        return {'result': 'not available', 'warnings': [],
                'note': 'This GuestOS server has no dry run; some problems only show at start.'}
    try:
        resp = ctx.client.request('POST', path, params={'dry_run': True},
                                  body=dict(body, dry_run=True, request_id=request_id),
                                  headers={'Idempotency-Key': request_id},
                                  timeout=ctx.client.settings.start_timeout) or {}
    except GuestOSError as e:
        if e.status is not None and 400 <= e.status < 500:
            details = {k: v for k, v in e.as_dict().items() if k != 'error'}
            raise ToolError(f'GuestOS would refuse this start: {e} Nothing was started.',
                            details) from None
        return {'result': 'failed',
                'warnings': [f'The server-side check did not complete: {e} Nothing was started.']}
    if resp.get('dry_run') is not True:
        raise ToolError('GuestOS did not treat the check as a dry run and may have started a job. '
                        'Look at guestos_list_jobs before doing anything else.', resp)
    warnings = list(resp.get('warnings') or [])
    if resp.get('idempotent_replay'):
        known = resp.get('task_id') or resp.get('batch_id')
        warnings.append(f'This request already started job {known}; confirming returns that job '
                        'and creates nothing new.')
        return {'result': 'already started', 'job': known, 'warnings': warnings}
    rejected = [f"{i.get('hostname')}: {i.get('error')}" for i in resp.get('items') or []
                if not i.get('would_start')]
    if not resp.get('would_start'):
        raise ToolError('GuestOS would refuse this start: '
                        f'{"; ".join(rejected) or "no reason given"}. Nothing was started.', resp)
    warnings += [f'GuestOS would reject {line}' for line in rejected]
    out = {'result': 'passed', 'warnings': warnings}
    if resp.get('options'):
        out['options'] = public_options(resp['options'])
    return out


# --- read tools -------------------------------------------------------------------

def server_info(ctx: ToolContext, args: Dict[str, Any]) -> Any:
    version = _call(ctx.client.get, '/api/version')
    try:
        health = ctx.client.request('GET', '/api/health', ok_statuses=(503,))
    except GuestOSError as e:
        health = {'unavailable': str(e)}
    metrics = _maybe(ctx, '/api/metrics')
    return {
        'guestos_url': ctx.client.settings.base_url,
        'version': version,
        'health': health,
        'tasks': (metrics or {}).get('tasks') if isinstance(metrics, dict) else None,
        'read_only': ctx.client.settings.read_only,
    }


def list_templates(ctx: ToolContext, args: Dict[str, Any]) -> Any:
    body = _call(ctx.client.get, '/api/templates', {
        'os_family': args.get('os_family') or 'all',
        'remote_id': args.get('remote_id'),
    })
    return body


def list_presets(ctx: ToolContext, args: Dict[str, Any]) -> Any:
    specs = _maybe(ctx, '/api/specs')
    profiles = _maybe(ctx, '/api/domain_profiles')
    secrets = _maybe(ctx, '/api/admin_secrets')
    note = ''
    if isinstance(profiles, dict) and profiles.get('enabled') is False:
        note = (' This GuestOS has no domain profiles (they need GuestOS Enterprise), so these tools '
                'cannot join a domain here; a person can do that in the GuestOS web page.')
    return {
        'specs': specs.get('specs', specs) if isinstance(specs, dict) else specs,
        'domain_profiles': (profiles.get('domain_profiles', profiles)
                            if isinstance(profiles, dict) else profiles),
        'admin_secrets': (secrets.get('admin_secrets', secrets)
                          if isinstance(secrets, dict) else secrets),
        'note': 'VM presets (specs), domain profiles and admin secrets never include passwords. Each '
                'preset is for the os_family it names. Prefer a preset, then a domain profile, over typing individual fields.' + note,
    }


def provision_limits(ctx: ToolContext, args: Dict[str, Any]) -> Any:
    return _call(ctx.client.get, '/api/provision_limits', {
        'template_vmid': args.get('template_vmid'),
        'remote_id': args.get('remote_id'),
    })


def list_jobs(ctx: ToolContext, args: Dict[str, Any]) -> Any:
    params = {
        'kind': 'all',
        'status': args.get('status'),
        'running': True if args.get('running_only') else None,
        'batch_id': args.get('batch_id'),
        'remote_id': args.get('remote_id'),
        'limit': args.get('limit') or 20,
    }
    body = _call(ctx.client.get, '/api/tasks', params) or {}
    rows = [compact_task_row(t) for t in body.get('tasks') or []]
    host = (args.get('hostname') or '').strip().lower()
    if host:
        rows = [r for r in rows if (r.get('hostname') or '').lower() == host]
    return {'jobs': rows, 'count': len(rows), 'total': body.get('total')}


def _fetch_task(ctx: ToolContext, task_id: str) -> Dict[str, Any]:
    try:
        return ctx.client.get(f'/task_status/{task_id}')
    except GuestOSError as e:
        if e.status == 404:
            raise ToolError(f'No GuestOS job {task_id}.') from None
        raise ToolError(str(e), e.as_dict()) from None


def get_job(ctx: ToolContext, args: Dict[str, Any]) -> Any:
    task = _fetch_task(ctx, args['task_id'])
    return summarize_task(task, include_log=bool(args.get('include_log')),
                          log_tail_lines=args.get('log_tail_lines') or 40)


def wait_for_job(ctx: ToolContext, args: Dict[str, Any]) -> Any:
    task_id = args['task_id']
    timeout = args.get('timeout_seconds') or 600
    poll = args.get('poll_seconds') or 15
    deadline = ctx.monotonic() + timeout
    last_key = None
    while True:
        task = _fetch_task(ctx, task_id)
        status = task.get('status')
        progress = task.get('progress') or 0
        key = (status, progress, task.get('message'))
        if key != last_key:
            ctx.progress(float(progress), 100.0, f"{status} {progress}%: {task.get('message') or ''}"[:300])
            last_key = key
        if status in FINISHED:
            out = summarize_task(task, include_log=status != 'SUCCESS', log_tail_lines=30)
            out['timed_out'] = False
            return out
        if ctx.is_cancelled():
            out = summarize_task(task)
            out.update({'timed_out': False, 'wait_cancelled': True})
            return out
        remaining = deadline - ctx.monotonic()
        if remaining <= 0:
            out = summarize_task(task)
            out['timed_out'] = True
            out['next_step'] = ('The job is still running; this only stopped waiting. Call '
                                'guestos_wait_for_job again with the same task_id.')
            return out
        ctx.sleep(min(poll, max(1.0, remaining)))


def get_batch(ctx: ToolContext, args: Dict[str, Any]) -> Any:
    body = _call(ctx.client.get, f"/api/batches/{args['batch_id']}") or {}
    tasks = body.get('tasks')
    if isinstance(tasks, list):
        body['tasks'] = [compact_task_row(t) for t in tasks]
    return body


# --- start tools -------------------------------------------------------------------

def _windows_body(args: Dict[str, Any]) -> Dict[str, Any]:
    body = _payload(args, _WINDOWS_PROPS.keys())
    if body.get('join_domain'):
        # Credentials always come from the profile on the server.
        body['use_domain_profile_credentials'] = True
    return body


def _check_join(body: Dict[str, Any], spec) -> None:
    spec_payload = (spec or {}).get('payload') or {}
    joins = body.get('join_domain', spec_payload.get('join_domain'))
    profile = body.get('domain_profile') or spec_payload.get('domain_profile')
    if joins and not profile:
        raise ToolError('join_domain needs a domain_profile: join credentials live in the '
                        'profile on the server. See guestos_list_presets.')
    if joins:
        body['use_domain_profile_credentials'] = True


def start_windows(ctx: ToolContext, args: Dict[str, Any]) -> Any:
    _require_writes(ctx)
    body = _windows_body(args)
    spec = _find_spec(ctx, body.get('spec_id'), body.get('spec_name'))
    _check_join(body, spec)
    admin_source = _admin_password_source(ctx, body, spec)
    _require_settings(body, spec, 'netmask_cidr')
    tag = _plan_tag('guestos_start_windows', body, spec)
    if not args.get('confirmed'):
        vmid = body['template_vmid']
        template = _template_info(ctx, vmid, 'windows', body.get('remote_id'))
        limits = _limits(ctx, vmid, body.get('remote_id'))
        settings = _effective(body, spec)
        warnings = _limit_warnings(limits, 1, settings['cores'], settings['ram'])
        request_id = _preview_request_id(ctx, args, tag)
        check = _server_check(ctx, '/start_sysprep_workflow', body, request_id)
        warnings += check.pop('warnings')
        return _preview('Clone and Sysprep 1 Windows VM', 'POST /start_sysprep_workflow', body,
                        request_id, {
                            'template': template,
                            'spec': spec,
                            'settings': settings,
                            'server_check': check,
                            'admin_password': admin_source,
                            'limits': limits,
                            'warnings': warnings,
                        })
    request_id = _confirmed_request_id(args, tag)
    body['request_id'] = request_id
    resp = _start(ctx, '/start_sysprep_workflow', body, request_id)
    return _started(resp, request_id)


def start_linux(ctx: ToolContext, args: Dict[str, Any]) -> Any:
    _require_writes(ctx)
    body = _payload(args, _LINUX_PROPS.keys())
    spec = None
    if body.get('spec_id') is not None or body.get('spec_name'):
        # An older server ignores the preset and would build something else.
        if 'preset' not in _features(ctx):
            raise ToolError('This GuestOS server has no presets for Linux VMs. Pass the settings '
                            'one by one, or upgrade GuestOS.')
        spec = _find_spec(ctx, body.get('spec_id'), body.get('spec_name'), 'linux')
    _require_settings(body, spec, 'netmask', default_mode='dhcp')
    settings = _effective(body, spec)
    tag = _plan_tag('guestos_start_linux', body, spec)
    if not args.get('confirmed'):
        vmid = body['template_vmid']
        template = _template_info(ctx, vmid, 'linux', body.get('remote_id'))
        limits = _limits(ctx, vmid, body.get('remote_id'))
        warnings = _limit_warnings(limits, 1, check_caps=False)
        if not settings.get('sshkeys'):
            warnings.append('No sshkeys: login relies on what the template already has '
                            '(the MCP server does not pass cloud-init passwords).')
        request_id = _preview_request_id(ctx, args, tag)
        check = _server_check(ctx, '/start_linux_cloudinit_workflow', body, request_id)
        warnings += check.pop('warnings')
        return _preview('Clone and cloud-init 1 Linux VM', 'POST /start_linux_cloudinit_workflow',
                        body, request_id, {
                            'template': template,
                            'spec': spec,
                            'settings': settings,
                            'server_check': check,
                            'limits': limits,
                            'warnings': warnings,
                        })
    request_id = _confirmed_request_id(args, tag)
    body['request_id'] = request_id
    resp = _start(ctx, '/start_linux_cloudinit_workflow', body, request_id)
    return _started(resp, request_id)


def _started(resp: Dict[str, Any], request_id: str) -> Dict[str, Any]:
    out = {
        'created': not resp.get('idempotent_replay', False),
        'task_id': resp.get('task_id'),
        'request_id': resp.get('request_id') or request_id,
        'idempotent_replay': bool(resp.get('idempotent_replay')),
        'warnings': resp.get('warnings') or [],
        'next_step': 'Call guestos_wait_for_job with this task_id and report the result.',
    }
    if resp.get('idempotent_replay'):
        out['note'] = ('This request_id already started a job; no new VM was created. Use a new '
                       'request_id (from a fresh preview) to create another VM.')
        out['status'] = resp.get('status')
    return out


_BATCH_SHARED = {k: v for k, v in _WINDOWS_PROPS.items() if k != 'hostname'}
_BATCH_ITEM = _obj({
    'hostname': _s('Computer name for this VM.', minLength=1, maxLength=63),
    'ip_address': _s('Static IPv4 for this VM (static mode).'),
    'vlan': _i('VLAN override for this VM.', minimum=1, maximum=4094),
    'domain_profile': _s('Domain profile override for this VM.'),
}, ['hostname'])


def start_windows_batch(ctx: ToolContext, args: Dict[str, Any]) -> Any:
    _require_writes(ctx)
    shared = _payload(args['shared'], _BATCH_SHARED.keys())
    if shared.get('join_domain'):
        shared['use_domain_profile_credentials'] = True
    items = args['items']
    spec = _find_spec(ctx, shared.get('spec_id'), shared.get('spec_name'))
    _check_join(shared, spec)
    admin_source = _admin_password_source(ctx, shared, spec)
    hostnames = [i['hostname'] for i in items]
    dupes = sorted({h for h in hostnames if hostnames.count(h) > 1})
    if dupes:
        raise ToolError(f'Duplicate hostnames in items: {", ".join(dupes)}.')
    _require_settings(shared, spec, 'netmask_cidr', items=items)
    plan = {'shared': shared, 'items': items}
    tag = _plan_tag('guestos_start_windows_batch', plan, spec)
    if not args.get('confirmed'):
        vmid = shared['template_vmid']
        template = _template_info(ctx, vmid, 'windows', shared.get('remote_id'))
        limits = _limits(ctx, vmid, shared.get('remote_id'))
        settings = _effective(shared, spec)
        warnings = _limit_warnings(limits, len(items), settings['cores'], settings['ram'])
        if template.get('windows_family') == 'server' or limits.get('bulk_allowed') is False:
            warnings.append('Batches are Windows 11 only; Server templates must be started one '
                            'at a time with guestos_start_windows.')
        max_items = limits.get('bulk_max_items')
        if isinstance(max_items, int) and len(items) > max_items:
            warnings.append(f'{len(items)} items exceeds the server batch limit of {max_items}.')
        request_id = _preview_request_id(ctx, args, tag)
        check = _server_check(ctx, '/start_sysprep_bulk_workflow', plan, request_id)
        warnings += check.pop('warnings')
        return _preview(f'Clone and Sysprep {len(items)} Windows VMs (one batch)',
                        'POST /start_sysprep_bulk_workflow',
                        plan, request_id, {
                            'template': template,
                            'spec': spec,
                            'settings': settings,
                            'server_check': check,
                            'admin_password': admin_source,
                            'limits': limits,
                            'warnings': warnings,
                        })
    request_id = _confirmed_request_id(args, tag)
    resp = _start(ctx, '/start_sysprep_bulk_workflow', dict(plan, request_id=request_id),
                  request_id)
    out = {
        'created': not resp.get('idempotent_replay', False),
        'batch_id': resp.get('batch_id'),
        'request_id': resp.get('request_id') or request_id,
        'idempotent_replay': bool(resp.get('idempotent_replay')),
        'accepted_count': resp.get('accepted_count'),
        'rejected_count': resp.get('rejected_count'),
        'task_ids': resp.get('task_ids') or [],
        'warnings': resp.get('warnings') or [],
        'next_step': 'Call guestos_get_batch, then guestos_wait_for_job for each task_id.',
    }
    if resp.get('summary'):
        out['summary'] = resp['summary']
    return out


# --- registry ---------------------------------------------------------------------

TASK_ID = _s('GuestOS task id (UUID) returned by a start tool or guestos_list_jobs.', minLength=1,
             maxLength=64)

TOOLS: List[Tool] = [
    Tool(
        'guestos_server_info', 'GuestOS server info',
        'GuestOS version, health (database, Redis, clone and verify workers) and running job '
        'counts. Call first to check the connection.',
        _obj({}), server_info,
    ),
    Tool(
        'guestos_list_templates', 'List templates',
        'Proxmox templates GuestOS can customize. Windows templates carry windows_family '
        '(win11 or server), bulk_allowed and manage_disks_allowed; Linux templates use cloud-init.',
        _obj({
            'os_family': _s('all, windows or linux.', enum=['all', 'windows', 'linux']),
            'remote_id': REMOTE_ID,
        }), list_templates,
    ),
    Tool(
        'guestos_list_presets', 'List VM presets, domain profiles and admin secrets',
        'VM presets for Windows and Linux (specs), domain profiles (no credentials) and the names of '
        'server-held local admin passwords. Use these instead of asking the user for settings '
        'or passwords.',
        _obj({}), list_presets,
    ),
    Tool(
        'guestos_provision_limits', 'Provisioning limits',
        'Family caps (cores, RAM, disk), daily quota left, running jobs, batch size limit and '
        'storage state, optionally for one template.',
        _obj({'template_vmid': _i('Template VMID.', minimum=1), 'remote_id': REMOTE_ID}),
        provision_limits,
    ),
    Tool(
        'guestos_list_jobs', 'List jobs',
        'Recent GuestOS jobs (Windows, Linux), newest first.',
        _obj({
            'status': _s('Filter by status.', enum=['PENDING', 'STARTED', 'PROGRESS', 'SUCCESS',
                                                    'FAILURE', 'CANCELLED', 'REJECTED']),
            'running_only': _b('Only PENDING/STARTED/PROGRESS jobs.'),
            'batch_id': _s('Only jobs of this batch.'),
            'hostname': _s('Only jobs for this hostname (exact, case-insensitive).'),
            'remote_id': REMOTE_ID,
            'limit': _i('Max rows (default 20).', minimum=1, maximum=200),
        }), list_jobs,
    ),
    Tool(
        'guestos_get_job', 'Get job',
        'One job with its result: status, VMID, IP, hostname, domain join and secure channel, '
        'verify checks and, on failure, the error code with a hint.',
        _obj({
            'task_id': TASK_ID,
            'include_log': _b('Include the tail of the job event log.'),
            'log_tail_lines': _i('Log lines to include (default 40).', minimum=1, maximum=400),
        }, ['task_id']), get_job,
    ),
    Tool(
        'guestos_wait_for_job', 'Wait for job',
        'Poll a job until it finishes or timeout_seconds passes, sending progress '
        'notifications. A Windows job takes 15-40 minutes; on timed_out=true call again.',
        _obj({
            'task_id': TASK_ID,
            'timeout_seconds': _i('Stop waiting after this many seconds (default 600).',
                                  minimum=10, maximum=3600),
            'poll_seconds': _i('Seconds between polls (default 15).', minimum=5, maximum=120),
        }, ['task_id']), wait_for_job,
    ),
    Tool(
        'guestos_get_batch', 'Get batch',
        'A bulk batch with its counts and tasks.',
        _obj({'batch_id': _s('Batch id from guestos_start_windows_batch.', minLength=1)},
             ['batch_id']), get_batch,
    ),
    Tool(
        'guestos_start_windows', 'Start Windows customization',
        'Clone a Windows template and run Sysprep (optionally join AD). Two steps: without '
        'confirmed=true it returns a preview and creates nothing; show it to the user, then '
        'call again with confirmed=true and the preview request_id. Never pass passwords: the '
        'local admin password is admin_secret (by name) and join credentials come from '
        'domain_profile.',
        _obj({**_WINDOWS_PROPS, 'request_id': REQUEST_ID, 'confirmed': CONFIRMED},
             ['template_vmid', 'hostname']),
        start_windows, read_only=False,
    ),
    Tool(
        'guestos_start_linux', 'Start Linux customization',
        'Clone a Linux template and apply cloud-init (hostname, network, user, SSH keys). '
        'Two steps like guestos_start_windows: preview first, then confirmed=true with the '
        'preview request_id.',
        _obj({**_LINUX_PROPS, 'request_id': REQUEST_ID, 'confirmed': CONFIRMED},
             ['template_vmid', 'hostname']),
        start_linux, read_only=False,
    ),
    Tool(
        'guestos_start_windows_batch', 'Start Windows 11 batch',
        'Clone several Windows 11 desktops from one template in one batch (server batch limit, '
        'default 10). shared holds the common settings, items the per-VM hostname/IP/VLAN. '
        'Preview first, then confirmed=true with the preview request_id.',
        _obj({
            'shared': _obj(_BATCH_SHARED, ['template_vmid']),
            'items': {'type': 'array', 'items': _BATCH_ITEM, 'minItems': 1, 'maxItems': 50,
                      'description': 'One entry per VM.'},
            'request_id': REQUEST_ID,
            'confirmed': CONFIRMED,
        }, ['shared', 'items']),
        start_windows_batch, read_only=False,
    ),
]


def tools_for(read_only: bool) -> List[Tool]:
    return [t for t in TOOLS if t.read_only or not read_only]


def run_tool(ctx: ToolContext, name: str, args: Optional[Dict[str, Any]]) -> Any:
    tool = next((t for t in tools_for(ctx.client.settings.read_only) if t.name == name), None)
    if tool is None:
        raise ToolError(f'Unknown tool {name!r}.')
    args = {} if args is None else args
    check_args(tool.input_schema, args)
    return tool.handler(ctx, args)
