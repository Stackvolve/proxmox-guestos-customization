"""Read-only catalog endpoints for machine clients (agents, PDM, scripts).

* ``GET /api/templates`` — Windows and Linux Proxmox templates with the family
  GuestOS will apply (``server`` / ``win11`` for Windows).
* ``GET /api/domain_profiles`` — configured domain profiles without credentials.
* ``GET /api/admin_secrets`` — names of server-held local admin passwords.

Nothing here returns a password, a join account name or a PVE credential.
"""
from __future__ import annotations

import logging

from flask import jsonify, request

from app import app, domain_profiles
from app.admin_secrets import admin_secret_names
from app.api_auth import login_or_api_token_required
from app.auth import requires
from app.proxmox import (
    _looks_like_windows11_name,
    _looks_like_windows_server_name,
    _split_proxmox_tag_list,
    _tags_indicate_server,
    _tags_indicate_windows11,
    get_proxmox_api,
    is_linux_ostype,
    is_windows_ostype,
    use_pve_override,
)
from app.remotes import attach_pve_override, resolve_pve_remote

_SAFE_PROFILE_KEYS = ('domain_name', 'dns_servers', 'vlan', 'domain_ou')


def windows_family_of(name, tags, ostype=None):
    """Return ``(family, source)`` using the same rules as resource caps.

    Mirrors :func:`app.proxmox.classify_windows_guest_family` without extra
    Proxmox calls. ``source`` is ``tag``, ``name``, ``ostype`` or ``default``.
    """
    if _tags_indicate_server(tags):
        return 'server', 'tag'
    if _tags_indicate_windows11(tags):
        return 'win11', 'tag'
    if _looks_like_windows_server_name(name):
        return 'server', 'name'
    if _looks_like_windows11_name(name):
        return 'win11', 'name'
    if str(ostype or '').strip().lower() == 'win11':
        return 'win11', 'ostype'
    return 'win11', 'default'


def list_templates(os_family='all'):
    """One pass over cluster templates, reading each config once."""
    proxmox = get_proxmox_api()
    if not proxmox:
        raise RuntimeError('Could not connect to Proxmox.')
    out = []
    for vm in proxmox.cluster.resources.get(type='vm'):
        if vm.get('template') != 1:
            continue
        node = vm.get('node')
        vmid = vm.get('vmid')
        try:
            cfg = proxmox.nodes(node).qemu(vmid).config.get() or {}
        except Exception as e:  # noqa: BLE001
            logging.warning('Skipping template %s: cannot read config (%s)', vmid, type(e).__name__)
            continue
        ostype = cfg.get('ostype')
        name = vm.get('name') or cfg.get('name')
        tags = vm.get('tags') if vm.get('tags') not in (None, '') else cfg.get('tags')
        entry = {
            'vmid': vmid,
            'name': name,
            'node': node,
            'ostype': ostype,
            'tags': _split_proxmox_tag_list(tags),
        }
        if is_windows_ostype(ostype):
            family, source = windows_family_of(name, tags, ostype)
            entry.update({
                'os_family': 'windows',
                'windows_family': family,
                'windows_family_source': source,
                'workflow': 'sysprep',
                'bulk_allowed': family == 'win11',
                'manage_disks_allowed': family == 'server',
            })
        elif is_linux_ostype(ostype):
            entry.update({'os_family': 'linux', 'workflow': 'cloudinit'})
        else:
            continue
        if os_family in ('windows', 'linux') and entry['os_family'] != os_family:
            continue
        out.append(entry)
    out.sort(key=lambda t: (t['os_family'], str(t.get('name') or ''), int(t['vmid'] or 0)))
    return out


def _field_error(message, **fields):
    payload = {'error': message}
    if fields:
        payload['errors'] = fields
    return jsonify(payload), 400


@app.route('/api/templates', methods=['GET', 'OPTIONS'])
@login_or_api_token_required
@requires('template.view')
def api_list_templates():
    if request.method == 'OPTIONS':
        return ('', 204)
    os_family = (request.args.get('os_family') or 'all').strip().lower()
    if os_family not in ('all', 'windows', 'linux'):
        return _field_error('os_family must be all, windows or linux.', os_family='Invalid.')
    data = {}
    remote_id = (request.args.get('remote_id') or '').strip()
    if remote_id:
        data['remote_id'] = remote_id
    ok, err = resolve_pve_remote(data, _field_error)
    if not ok:
        return err
    try:
        override = attach_pve_override(data)
    except ValueError as e:
        return _field_error(str(e), remote_id=str(e))
    try:
        with use_pve_override(override):
            templates = list_templates(os_family)
    except Exception as e:  # noqa: BLE001
        logging.warning('template listing failed (%s)', type(e).__name__)
        return jsonify({'error': 'Could not list templates from Proxmox.'}), 502
    return jsonify({
        'templates': templates,
        'count': len(templates),
        'remote_id': data.get('remote_id'),
    })


@app.route('/api/domain_profiles', methods=['GET', 'OPTIONS'])
@login_or_api_token_required
@requires('preset.view')
def api_list_domain_profiles():
    if request.method == 'OPTIONS':
        return ('', 204)
    profiles = []
    for name, details in sorted(domain_profiles.profiles().items()):
        details = details if isinstance(details, dict) else {}
        entry = {'name': name}
        for key in _SAFE_PROFILE_KEYS:
            if details.get(key) not in (None, ''):
                entry[key] = details.get(key)
        entry['has_join_credentials'] = bool(
            details.get('domain_username') and details.get('domain_password')
        )
        profiles.append(entry)
    return jsonify({'domain_profiles': profiles, 'count': len(profiles), 'enabled': domain_profiles.enabled()})


@app.route('/api/admin_secrets', methods=['GET', 'OPTIONS'])
@login_or_api_token_required
@requires('preset.view')
def api_list_admin_secrets():
    if request.method == 'OPTIONS':
        return ('', 204)
    names = admin_secret_names()
    return jsonify({'admin_secrets': names, 'count': len(names)})
