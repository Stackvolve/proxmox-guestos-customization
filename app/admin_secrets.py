"""Server-held local Administrator passwords, referenced by name.

Machine API callers (agents, PDM, scripts) can send ``admin_secret: "<name>"``
instead of ``administrator_password``. The name is looked up in
``LOCAL_ADMIN_SECRETS`` (``LOCAL_ADMIN_SECRETS_JSON``) and the password is
filled in server-side, so it never travels through the caller. A Customization
Spec may carry the name as well. An explicit ``administrator_password`` in the
request still wins, so the browser wizard is unchanged.
"""
from __future__ import annotations

from app import app
from app.validators import ValidationError


def admin_secret_names():
    """Configured secret names (sorted). Never returns the values."""
    secrets = app.config.get('LOCAL_ADMIN_SECRETS') or {}
    return sorted(
        name for name, value in secrets.items()
        if isinstance(name, str) and isinstance(value, str) and value
    )


def resolve_admin_password(data):
    """Fill ``administrator_password`` from ``admin_secret`` when it is blank.

    Removes ``admin_secret`` from ``data`` either way. Raises
    ``ValidationError`` when the name is unknown, or when neither a password
    nor a secret name is present: a Windows clone without an Administrator
    password would render a blank password into the answer file.
    """
    name = str(data.pop('admin_secret', '') or '').strip()
    if str(data.get('administrator_password') or ''):
        return
    if name:
        value = (app.config.get('LOCAL_ADMIN_SECRETS') or {}).get(name)
        if not isinstance(value, str) or not value:
            raise ValidationError(
                f'Unknown admin_secret {name!r}. Configured names: '
                f'{", ".join(admin_secret_names()) or "(none)"}.'
            )
        data['administrator_password'] = value
        return
    raise ValidationError(
        'administrator_password or admin_secret is required. API clients that '
        'must not handle passwords send admin_secret with the name of a '
        'LOCAL_ADMIN_SECRETS_JSON entry.'
    )
