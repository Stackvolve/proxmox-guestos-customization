"""VM presets: named defaults for a new Windows or Linux VM.

They were called Customization Specs. The API path (``/api/specs``), the request fields
(``spec_id``, ``spec_name``) and the table keep that name, so existing scripts work.

A preset says what a VM looks like: size, region, network. A domain profile says how it joins
a domain; a Windows preset can name one. Passwords are never in a preset.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from flask import has_request_context

from app.extensions import registry
from app.models import CustomizationSpec
from app.util import as_bool
from app.validators import (
    ValidationError,
    is_blank,
    validate_bridge,
    validate_dns_servers,
    validate_domain,
    validate_ipv4,
    validate_ipv6,
    validate_ipv6_prefix,
    validate_locale,
    validate_netmask,
    validate_timezone,
    validate_vlan,
    validate_workgroup,
)
from app.windows_identity import SPEC_ALLOWED_KEYS, SPEC_SECRET_KEYS

WINDOWS = 'windows'
LINUX = 'linux'
FAMILIES = (WINDOWS, LINUX)
LABELS = {WINDOWS: 'Windows', LINUX: 'Linux'}

NAME_MAX = 128
DESCRIPTION_MAX = 512

# Stored with the values, so it needs no database change and travels with every copy of
# them. Presets from before it existed are Windows presets.
FAMILY_KEY = 'os_family'

_COMMON = frozenset({
    'cores', 'ram', 'bridge', 'vlan', 'network_mode', 'ip_address', 'gateway', 'dns_servers',
    'enable_ipv6', 'ipv6_address', 'ipv6_prefix', 'ipv6_gateway', 'manage_disks', 'disks', 'nics',
})
KEYS = {
    WINDOWS: _COMMON | {
        'admin_secret', 'timezone', 'locale', 'workgroup', 'netmask_cidr',
        'join_domain', 'domain_profile', 'domain_ou', 'domain_name',
    },
    LINUX: _COMMON | {
        'netmask', 'ipv6_mode', 'searchdomain', 'ciuser', 'sshkeys', 'os_disk_gb',
        'packages', 'detach_cloudinit_after_ready',
    },
}

# What the preset page shows. Everything else (disks, more network cards, admin_secret) is
# set through the API, and the page keeps it.
_COMMON_FORM = ('cores', 'ram', 'bridge', 'vlan', 'network_mode', 'ip_address', 'gateway', 'dns_servers',
                'enable_ipv6', 'ipv6_address', 'ipv6_prefix', 'ipv6_gateway')
FORM_KEYS = {
    WINDOWS: _COMMON_FORM + ('timezone', 'locale', 'workgroup', 'netmask_cidr', 'join_domain',
                             'domain_profile', 'domain_ou', 'domain_name'),
    LINUX: _COMMON_FORM + ('netmask', 'ipv6_mode', 'searchdomain', 'ciuser', 'sshkeys', 'os_disk_gb',
                           'detach_cloudinit_after_ready'),
}
CHECKBOXES = ('enable_ipv6', 'join_domain', 'detach_cloudinit_after_ready')

_SSH_KEY = re.compile(r'^(ssh-(ed25519|rsa|dss)|ecdsa-sha2-nistp\d+|sk-(ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com)'
                      r' [A-Za-z0-9+/=]{16,}( .*)?$')
_USER = re.compile(r'^[A-Za-z_][A-Za-z0-9._-]{0,63}$')
_SEARCH = re.compile(r'^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$')


class PresetError(ValidationError):
    """A value a preset cannot hold. ``field`` names it."""

    def __init__(self, message: str, field: str = '') -> None:
        super().__init__(message)
        self.field = field


def sanitize_spec_payload(data):
    """Return a dict safe to store (no secrets, only allowed keys)."""
    return {key: value for key, value in (data or {}).items()
            if key in SPEC_ALLOWED_KEYS and key not in SPEC_SECRET_KEYS}


def family_of(payload) -> str:
    family = (payload or {}).get(FAMILY_KEY)
    return family if family in FAMILIES else WINDOWS


# --- checking values ------------------------------------------------------------------

def _number(low: int, high: int, what: str):
    def check(value):
        try:
            number = int(str(value).strip())
        except ValueError:
            number = None
        if number is None or isinstance(value, bool) or not low <= number <= high:
            raise ValidationError(f'{what}: a whole number from {low} to {high}.')
        return number
    return check


def _mode(what: str):
    def check(value):
        mode = str(value).strip().lower()
        if mode not in ('dhcp', 'static'):
            raise ValidationError(f'{what}: dhcp or static.')
        return mode
    return check


def _text(pattern, message: str):
    def check(value):
        text = str(value).strip()
        if not pattern.match(text):
            raise ValidationError(message)
        return text
    return check


def _plain(what: str, limit: int):
    def check(value):
        text = value.strip() if isinstance(value, str) else ''
        if not text or len(text) > limit or not text.isprintable():
            raise ValidationError(f'{what}: text of at most {limit} characters.')
        return text
    return check


def _ou(value):
    from app.domain_credentials import is_computers_container_dn

    text = _plain('Target OU', 512)(value)
    if is_computers_container_dn(text):
        raise ValidationError('Target OU: CN=Computers is not an OU, and newer Windows versions cannot join there.')
    if '=' not in text:
        raise ValidationError('Target OU: write it like OU=Servers,DC=corp,DC=example,DC=com.')
    return text


def _ssh_keys(value):
    lines = [line.strip() for line in str(value).splitlines() if line.strip()]
    if any('PRIVATE KEY' in line for line in lines):
        raise ValidationError('This is a private key. Enter the public one, from the file that ends in .pub.')
    if not lines or len(lines) > 50 or any(len(line) > 8192 or not _SSH_KEY.match(line) for line in lines):
        raise ValidationError('SSH public keys: one key per line, like "ssh-ed25519 AAAA... name".')
    return '\n'.join(lines)


def _packages(value):
    from app.linux_cloudinit import normalize_packages

    return normalize_packages(value)


def _rows(what: str, limit: int):
    def check(value):
        if not isinstance(value, list) or len(value) > limit or not all(isinstance(row, dict) for row in value):
            raise ValidationError(f'{what}: a list of at most {limit} objects.')
        for row in value:
            for key in SPEC_SECRET_KEYS:
                row.pop(key, None)
        return value
    return check


_CHECKS = {
    'cores': _number(1, 512, 'CPU cores'),
    'ram': _number(128, 16 * 1024 * 1024, 'Memory in MB'),
    'os_disk_gb': _number(1, 65536, 'System disk in GB'),
    'bridge': validate_bridge,
    'vlan': validate_vlan,
    'network_mode': _mode('Network mode'),
    'ipv6_mode': _mode('IPv6 mode'),
    'ip_address': lambda v: validate_ipv4(v, field='IPv4 address'),
    'gateway': lambda v: validate_ipv4(v, field='gateway'),
    'netmask': validate_netmask,
    'netmask_cidr': validate_netmask,
    'dns_servers': lambda v: ', '.join(validate_dns_servers(v, allow_ipv6=True)),
    'enable_ipv6': as_bool,
    'ipv6_address': validate_ipv6,
    'ipv6_prefix': validate_ipv6_prefix,
    'ipv6_gateway': lambda v: validate_ipv6(v, field='IPv6 gateway'),
    'timezone': validate_timezone,
    'locale': validate_locale,
    'workgroup': validate_workgroup,
    'join_domain': as_bool,
    'domain_profile': _plain('Domain profile', 128),
    'domain_name': validate_domain,
    'domain_ou': _ou,
    'admin_secret': _plain('admin_secret', 128),
    'manage_disks': as_bool,
    'disks': _rows('disks', 16),
    'nics': _rows('nics', 8),
    'searchdomain': _text(_SEARCH, 'Search domain: a name like corp.example.com.'),
    'ciuser': _text(_USER, 'User name: letters, digits, dots, dashes and underscores, starting with a letter.'),
    'sshkeys': _ssh_keys,
    'packages': _packages,
    'detach_cloudinit_after_ready': as_bool,
}


def check_preset_payload(data, family: Optional[str] = None) -> dict:
    """The values to store: known to this kind of preset, checked, without blanks or secrets.

    ``family`` is the kind of a preset that exists, which cannot change. Raises PresetError.
    """
    if data is not None and not isinstance(data, dict):
        raise PresetError('payload must be an object.', 'payload')
    data = dict(data or {})
    asked = data.get(FAMILY_KEY)
    if not is_blank(asked) and asked not in FAMILIES:
        raise PresetError('os_family: windows or linux.', FAMILY_KEY)
    if family and not is_blank(asked) and asked != family:
        raise PresetError(f'This is a {LABELS[family]} preset. Create a new one for {LABELS[asked]}.', FAMILY_KEY)
    family = family or (WINDOWS if is_blank(asked) else asked)
    # Windows and Linux starts call the prefix length differently.
    here, there = ('netmask', 'netmask_cidr') if family == LINUX else ('netmask_cidr', 'netmask')
    if is_blank(data.get(here)) and not is_blank(data.get(there)):
        data[here] = data[there]

    clean: dict[str, Any] = {FAMILY_KEY: family}
    for key in sorted(KEYS[family]):
        value = data.get(key)
        if is_blank(value) or value == []:
            continue
        try:
            clean[key] = _CHECKS[key](value)
        except ValidationError as exc:
            raise PresetError(str(exc), key) from None
    return clean


def check_preset_name(name, spec_id: Optional[int] = None) -> str:
    """A usable name no other preset has. Raises PresetError."""
    name = name.strip() if isinstance(name, str) else ''
    if not name:
        raise PresetError('Name is required.', 'name')
    if len(name) > NAME_MAX or not name.isprintable():
        raise PresetError(f'Name: at most {NAME_MAX} characters, on one line.', 'name')
    clash = CustomizationSpec.query.filter(CustomizationSpec.name == name, CustomizationSpec.id != (spec_id or 0))
    if clash.first():
        raise PresetError(f'A preset named "{name}" already exists.', 'name')
    return name


def check_preset_description(text) -> str:
    text = ' '.join(str(text or '').split())
    if len(text) > DESCRIPTION_MAX:
        raise PresetError(f'Description: at most {DESCRIPTION_MAX} characters.', 'description')
    return text


def payload_from_form(form, family: str, stored: Optional[dict] = None) -> dict:
    """Values of the preset page, on top of the stored ones it does not show. Not checked."""
    values = {k: v for k, v in (stored or {}).items() if k not in FORM_KEYS[family]}
    for key in FORM_KEYS[family]:
        if key in CHECKBOXES:
            if as_bool(form.get(key), False):
                values[key] = True
        elif key != 'ram':
            values[key] = form.get(key, '')
    ram_gb = str(form.get('ram_gb') or '').strip()
    if ram_gb:
        try:
            values['ram'] = int(round(float(ram_gb.replace(',', '.')) * 1024))
        except (ValueError, OverflowError):
            raise PresetError('Memory: a number of GB.', 'ram_gb') from None
    values[FAMILY_KEY] = family
    return values


# --- lists ----------------------------------------------------------------------------

def presets(family: Optional[str] = None) -> list[CustomizationSpec]:
    rows = CustomizationSpec.query.order_by(CustomizationSpec.name.asc()).all()
    return [row for row in rows if family is None or row.os_family == family]


def describe(payload: dict) -> str:
    """One line: 4 cores, 8 GB memory, VLAN 5, domain profile Production."""
    parts = []
    if payload.get('cores'):
        parts.append(f"{payload['cores']} core{'' if str(payload['cores']) == '1' else 's'}")
    try:
        if payload.get('ram'):
            parts.append(f"{int(payload['ram']) / 1024:g} GB memory")
    except (TypeError, ValueError):
        pass
    if payload.get('os_disk_gb'):
        parts.append(f"{payload['os_disk_gb']} GB disk")
    if payload.get('network_mode'):
        parts.append('DHCP' if payload['network_mode'] == 'dhcp' else 'fixed address')
    if payload.get('bridge'):
        parts.append(str(payload['bridge']))
    if payload.get('vlan'):
        parts.append(f"VLAN {payload['vlan']}")
    if payload.get('domain_profile'):
        parts.append(f"domain profile {payload['domain_profile']}")
    elif payload.get('join_domain'):
        parts.append(f"joins {payload.get('domain_name') or 'a domain'}")
    return ', '.join(parts)


def beyond_the_page(payload: dict) -> list[str]:
    """What the preset sets that the preset page does not show."""
    parts = []
    nics, disks = payload.get('nics') or [], payload.get('disks') or []
    if nics:
        parts.append(f"{len(nics)} network card{'' if len(nics) == 1 else 's'}")
    if disks and payload.get('manage_disks', True):
        parts.append(f"a disk layout ({len(disks)} disk{'' if len(disks) == 1 else 's'})")
    if payload.get('admin_secret'):
        parts.append(f"the administrator password stored as {payload['admin_secret']}")
    if payload.get('packages'):
        parts.append(f"{len(payload['packages'])} packages")
    return parts


# --- starting a VM ----------------------------------------------------------------------

def _find(spec_id, spec_name):
    if not is_blank(spec_id):
        try:
            return CustomizationSpec.query.filter_by(id=int(spec_id)).first(), None
        except (TypeError, ValueError):
            return None, ('Invalid spec_id.', {'spec_id': 'Must be an integer id.'})
    return CustomizationSpec.query.filter_by(name=spec_name).first(), None


def bulk_row(shared: dict, item) -> dict:
    """One row of a bulk start. What a row leaves empty comes from the shared values."""
    row = dict(shared)
    row.update({k: v for k, v in (item or {}).items()
                if not (is_blank(v) or v == []) or k not in shared})
    return row


def resolve_spec_from_request(data, family: str = WINDOWS, items=None):
    """Fill what the request leaves open from the preset it names, and ask the add-on's policy.

    The request wins over the preset. Blank counts as open, except with ``spec_applied``: the
    web form sends that, because it shows the preset's values and a field the user emptied
    must stay empty. Then only fields missing from the request are filled.

    ``items`` are the rows of a bulk start; each may override a shared value.

    Returns ``(True, None)`` or ``(False, (message, field errors))``.
    """
    if not isinstance(data, dict):
        return True, None
    spec_id = data.pop('spec_id', None)
    spec_name = str(data.pop('spec_name', None) or '').strip()
    applied = as_bool(data.pop('spec_applied', None), False)
    # Only this function may say which preset was used.
    data.pop('applied_spec_id', None)
    data.pop('applied_spec_name', None)
    spec = None
    if not is_blank(spec_id) or spec_name:
        spec, err = _find(spec_id, spec_name)
        if err:
            return False, err
        if not spec:
            return False, ('VM preset not found.', {'spec_id': 'Not found.', 'spec_name': 'Not found.'})
        if spec.os_family != family:
            msg = f'"{spec.name}" is a {LABELS[spec.os_family]} preset. This VM is {LABELS.get(family, family)}.'
            return False, (msg, {'spec_id': msg})

    from app.auth import current_principal

    caller = current_principal() if has_request_context() else None
    if registry.presets_allowed(caller, family) is not None:
        applied = False  # an emptied field must not get around the preset
    wanted = [dict(data)] + [bulk_row(data, item) for item in items or [] if isinstance(item, dict)]
    for request_values in wanted:
        refusal = registry.preset_refusal(caller, family, spec, request_values)
        if refusal:
            return False, (refusal, {'spec_id': refusal})
    if spec is None:
        return True, None

    for key, value in sanitize_spec_payload(spec.payload()).items():
        if key == FAMILY_KEY or is_blank(value):
            continue
        is_open = key not in data if applied else (data.get(key) is None or data.get(key) in ('', []))
        if is_open:
            data[key] = value
    data['applied_spec_id'] = spec.id
    data['applied_spec_name'] = spec.name
    return True, None
