"""Sign-in backend and permission checks for the web UI and API.

The registry (``app.extensions``) holds the active ``AuthBackend`` and the
authorizer. Community uses ``SinglePasswordBackend`` (one operator account,
user id 1) and ``allow_all``. An add-on can replace either one.

Routes declare what they need with ``@requires('permission')``, placed below
``@login_required`` / ``@login_or_api_token_required``.
"""
from __future__ import annotations

import hashlib
import logging
from functools import lru_cache, wraps
from typing import Any, Optional

from flask import abort, g, jsonify, request
from flask_login import current_user

from app import app, db
from app.api_auth import extract_api_token, wants_json
from app.extensions import Principal, registry
from app.models import User

log = logging.getLogger(__name__)

DEFAULT_UI_PASSWORD = 'changeme'
MIN_PASSWORD_LENGTH = 8

# Fixed salt, so the same token gives the same fingerprint in every process and
# in add-ons that map tokens to roles. Changing it changes every fingerprint.
_FINGERPRINT_SALT = b'stackvolve-guestos/api-token-fingerprint/v1'


class SinglePasswordBackend:
    """Community sign-in: a single operator account (user id 1) with a password."""

    name = 'single-password'
    login_template = 'login.html'
    login_error = 'Invalid password'

    @staticmethod
    def _operator() -> Optional[User]:
        return db.session.get(User, 1)

    def load_user(self, user_id: str) -> Optional[User]:
        try:
            return db.session.get(User, int(user_id))
        except (TypeError, ValueError):
            return None

    def authenticate(self, form: Any) -> Optional[User]:
        user = self._operator()
        if user and user.check_password(form.get('password') or ''):
            return user
        return None

    def launch_user(self) -> Optional[User]:
        return self._operator()

    def must_change_password(self, user: Any) -> bool:
        check = getattr(user, 'check_password', None)
        return bool(check and check(DEFAULT_UI_PASSWORD))

    def default_credentials_in_use(self) -> bool:
        return self.must_change_password(self._operator())

    def change_password(self, user: Any, current: str, new: str, confirm: str) -> Optional[str]:
        if not user.check_password(current or ''):
            return 'Current password is incorrect.'
        if len(new or '') < MIN_PASSWORD_LENGTH:
            return f'New password must be at least {MIN_PASSWORD_LENGTH} characters long.'
        if new == DEFAULT_UI_PASSWORD:
            return 'Choose a password other than the shipped default.'
        if new != confirm:
            return 'New passwords do not match.'
        user.set_password(new)
        db.session.commit()
        return None


@lru_cache(maxsize=64)
def token_fingerprint(token: str) -> str:
    """Stable, non-reversible 16-hex-character id for an API token.

    Uses scrypt (a slow key-derivation function) so the fingerprint can't be
    brute-forced back to a short token. The result is cached per process; only
    tokens that already passed authentication reach this, so the cache holds at
    most the configured tokens. Add-ons call this to map their configured
    tokens to roles.
    """
    digest = hashlib.scrypt(
        token.encode(), salt=_FINGERPRINT_SALT, n=2**14, r=8, p=1, dklen=16,
    )
    return digest.hex()[:16]


def current_principal() -> Optional[Principal]:
    """The caller of the current request, or None when not signed in."""
    if getattr(g, 'auth_via_api_token', False):
        token = extract_api_token()
        fingerprint = token_fingerprint(token) if token else None
        return Principal('api_token', token_fingerprint=fingerprint)
    if current_user.is_authenticated:
        return Principal('user', user=current_user._get_current_object())
    return None


def can(permission: str) -> bool:
    """True when the current caller holds ``permission`` (for templates and views)."""
    return registry.authorize(current_principal(), permission)


def visible_nav_items():
    """Add-on menu items the current user may see (none when signed out)."""
    if not current_user.is_authenticated:
        return []
    return [item for item in registry.nav_items
            if item.permission is None or can(item.permission)]


@app.context_processor
def _inject_auth_helpers():
    return {
        'can': can,
        'nav_items': visible_nav_items,
        'odj_available': registry.offline_join_available(),
    }


def requires(permission):
    """Deny the view with 403 unless the caller holds ``permission``.

    ``permission`` is a name from ``PERMISSIONS`` (or one an add-on added with
    ``registry.add_permission``), or a dict from HTTP method to name for views
    that serve several methods, e.g. ``{'GET': 'spec.view', 'POST': 'spec.edit'}``.
    OPTIONS (CORS preflight) always passes.
    """
    by_method = permission if isinstance(permission, dict) else {None: permission}
    unknown = [p for p in by_method.values() if not registry.is_permission(p)]
    if unknown:
        raise ValueError(f'unknown permission(s) {unknown}; add them to PERMISSIONS '
                         'or with registry.add_permission')

    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if request.method == 'OPTIONS':
                return view(*args, **kwargs)
            needed = by_method.get(request.method, by_method.get(None))
            if needed and registry.authorize(current_principal(), needed):
                return view(*args, **kwargs)
            # Only server-defined values: the endpoint name and the permission.
            log.warning('authz: denied endpoint=%s needs=%s', request.endpoint, needed)
            if wants_json():
                return jsonify({
                    'error': 'You do not have permission to do this.',
                    'code': 'forbidden',
                    'permission': needed,
                }), 403
            abort(403)

        wrapped.required_permission = by_method
        return wrapped

    return decorator
