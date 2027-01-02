"""Extension registry: lets optional add-on packages plug into GuestOS.

An add-on is a normal Python package that declares an entry point in the
``guestos.extensions`` group. The entry point names a ``register(registry, app)``
function, which is called once at startup (in the web app and in each Celery
worker) after the core routes and tasks are registered::

    # pyproject.toml of an add-on
    [project.entry-points."guestos.extensions"]
    acme = "acme_guestos:register"

    # acme_guestos/__init__.py
    GUESTOS_EXTENSION_API = 2          # or a set of versions, e.g. {1, 2}

    def register(registry, app):
        registry.set_edition('enterprise')
        registry.set_offline_join_provider(MyProvider())

The module that defines ``register`` must declare ``GUESTOS_EXTENSION_API``, the
version(s) of this hook API it was built for. An add-on that does not support
``EXTENSION_API`` is refused at startup.

``GUESTOS_EXTENSIONS`` controls loading: unset or ``all`` loads every installed
add-on, ``none`` loads none, and a comma-separated list loads only those names.

An add-on that fails to load is logged and skipped, and anything it changed
before failing is undone. GuestOS keeps running as the Community edition.
"""
from __future__ import annotations

import logging
import os
import re
import sys
from dataclasses import dataclass
from importlib import metadata
from typing import Any, Callable, Iterable, Optional, Protocol

ENTRY_POINT_GROUP = 'guestos.extensions'

# Version of the hook API below. Bump it only for changes that break existing
# add-ons (a hook removed or its signature changed); adding hooks does not.
#   1: edition, offline join provider
#   2: auth backend, authorizer and permissions
#      (2.10.0 adds add_permission; additive, so still 2)
EXTENSION_API = 2

COMMUNITY = 'community'
ENTERPRISE = 'enterprise'
EDITIONS = (COMMUNITY, ENTERPRISE)

# Permissions the core checks with ``app.auth.requires``. An authorizer decides
# who holds which. Community allows everything to every signed-in caller.
# Add-ons add their own with ``registry.add_permission``.
PERMISSIONS = {
    'template.view': 'List Proxmox templates and their disks',
    'preset.view': 'List domain profiles and admin secret names (never values)',
    'task.view': 'See jobs, batches, job progress and provisioning limits',
    'task.start': 'Start clone and customization jobs (single and bulk)',
    'task.cancel': 'Cancel a running job or batch',
    'spec.view': 'See VM presets',
    'spec.edit': 'Create, change and delete VM presets',
    'domain.test': 'Test domain join credentials against AD',
    'metrics.view': 'Read job metrics',
}

# Add-on permission names: dotted lowercase, e.g. ``users.manage``.
_PERMISSION_NAME = re.compile(r'^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$')

log = logging.getLogger(__name__)


class IncompatibleExtension(RuntimeError):
    """The add-on was built for a different ``EXTENSION_API``."""


class OfflineJoinUnavailable(Exception):
    """Raised by an offline join provider to say why it prepared no join.

    The message is shown in the job log, so it must not contain secrets.
    """


# --- hook interfaces -------------------------------------------------------------

class OfflineJoinProvider(Protocol):
    """Creates the AD computer account ahead of time for an offline domain join.

    ``provision`` returns the base64 provisioning blob for the answer file. The
    join password then stays out of the VM. Without a blob the VM joins later with
    ``Add-Computer``, or the build stops (``DOMAIN_JOIN_REQUIRE_OFFLINE``). Return
    None, or raise ``OfflineJoinUnavailable`` to give the reason. The registry
    treats any other exception as None.
    """

    name: str

    def enabled(self) -> bool:
        ...

    def provision(self, data: dict, hostname: str) -> Optional[str]:
        ...


class AuthBackend(Protocol):
    """Who can sign in to the web UI, and how.

    Users are Flask-Login user objects (``is_authenticated``, ``get_id()`` ...).
    Machine API tokens are checked separately and are not users.
    """

    name: str
    # Template rendered by GET /login and on a failed sign-in.
    login_template: str
    # Message flashed when authenticate() returns None.
    login_error: str

    def load_user(self, user_id: str) -> Any:
        """User for a session's stored id, or None."""

    def authenticate(self, form: Any) -> Any:
        """User for the submitted login form, or None when sign-in fails."""

    def launch_user(self) -> Any:
        """User to sign in for a verified PDM one-click launch, or None."""

    def must_change_password(self, user: Any) -> bool:
        """True blocks the user from everything but changing their password."""

    def default_credentials_in_use(self) -> bool:
        """True when any account still has the shipped default password (health check)."""

    def change_password(self, user: Any, current: str, new: str, confirm: str) -> Optional[str]:
        """Change ``user``'s password. Returns an error message, or None on success."""


@dataclass(frozen=True)
class Principal:
    """The caller of a request, as seen by the authorizer.

    ``kind`` is ``user`` (a signed-in session; ``user`` is set) or ``api_token``
    (a machine API token; ``token_fingerprint`` comes from
    ``app.auth.token_fingerprint``, never the token itself).
    """

    kind: str
    user: Any = None
    token_fingerprint: Optional[str] = None


class PresetPolicy(Protocol):
    """Which VM presets (``app.specs``) a caller may build from, and what they may change."""

    def allowed(self, principal: Optional['Principal'], family: str) -> Optional[set]:
        """Ids of the presets this caller must choose from, or None when nothing is enforced."""

    def refusal(self, principal: Optional['Principal'], family: str, spec: Any, requested: dict) -> Optional[str]:
        """Why this start is not allowed, as text for the user, or None.

        ``family`` is ``windows``, ``linux`` or ``appliance``. ``spec`` is the chosen preset or
        None. ``requested`` is the request before the preset filled it. Do not change it.
        """


Authorizer = Callable[[Principal, str], bool]


def allow_all(principal: Principal, permission: str) -> bool:
    """Community authorizer: every signed-in user and API token may do everything."""
    return True


@dataclass(frozen=True)
class NavItem:
    """A link in the top navigation bar, shown to signed-in users holding ``permission``."""

    label: str
    endpoint: str
    permission: Optional[str] = None
    order: int = 100


@dataclass(frozen=True)
class LoadedExtension:
    name: str
    version: Optional[str]


@dataclass(frozen=True)
class FailedExtension:
    name: str
    error: str


# --- registry --------------------------------------------------------------------

class Registry:
    """What the core asks of installed add-ons. One instance: ``registry``."""

    # Fields an add-on can change; restored if its register() fails.
    _HOOK_FIELDS = (
        '_edition', '_offline_join', '_domain_profiles', '_preset_policy', '_auth_backend', '_authorizer',
        'template_folders', 'blueprints', 'nav_items', 'permissions',
    )

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.loaded: list[LoadedExtension] = []
        self.failed: list[FailedExtension] = []
        self._edition = COMMUNITY
        self._offline_join: Optional[OfflineJoinProvider] = None
        self._domain_profiles = False
        self._preset_policy: Optional[PresetPolicy] = None
        self._auth_backend: Optional[AuthBackend] = None
        self._authorizer: Optional[Authorizer] = None
        self.template_folders: list[str] = []
        self.blueprints: list[Any] = []
        self.nav_items: list[NavItem] = []
        # Permissions added by add-ons (name -> description), on top of PERMISSIONS.
        self.permissions: dict[str, str] = {}

    def _snapshot(self) -> dict:
        snap = {}
        for field in self._HOOK_FIELDS:
            value = getattr(self, field)
            if isinstance(value, list):
                value = list(value)
            elif isinstance(value, dict):
                value = dict(value)
            snap[field] = value
        return snap

    def _restore(self, snapshot: dict) -> None:
        for field, value in snapshot.items():
            setattr(self, field, value)

    # --- edition ---------------------------------------------------------------
    @property
    def edition(self) -> str:
        return self._edition

    def set_edition(self, edition: str) -> None:
        if edition not in EDITIONS:
            raise ValueError(f'unknown edition {edition!r}; expected one of {EDITIONS}')
        self._edition = edition

    # --- offline domain join ---------------------------------------------------
    @property
    def offline_join_provider(self) -> Optional[OfflineJoinProvider]:
        return self._offline_join

    def set_offline_join_provider(self, provider: Optional[OfflineJoinProvider]) -> None:
        """Install (or with None, remove) the offline domain join provider.

        The last call wins, so an add-on can replace the built-in provider.
        """
        self._offline_join = provider

    def offline_join_available(self) -> bool:
        """True when any offline join provider is installed (enabled or not)."""
        return self._offline_join is not None

    def offline_join_enabled(self) -> bool:
        """True when a provider is installed and turned on in its configuration."""
        provider = self._offline_join
        if provider is None:
            return False
        try:
            return bool(provider.enabled())
        except Exception:  # noqa: BLE001 - a broken add-on must not break the UI
            log.exception('offline join provider %r: enabled() failed', getattr(provider, 'name', '?'))
            return False

    def provision_offline_join(self, data: dict, hostname: str) -> Optional[str]:
        """Return an ODJ blob for ``hostname``, or None when no join was prepared.

        Raises only ``OfflineJoinUnavailable``: no join was prepared, and this is why.
        """
        provider = self._offline_join
        if provider is None:
            logging.info('join-path: provision=add-computer reason=no-odj-provider')
            return None
        try:
            return provider.provision(data, hostname) or None
        except OfflineJoinUnavailable:
            raise
        except Exception:  # noqa: BLE001 - the caller decides what happens without a blob
            log.exception('offline join provider %r failed', getattr(provider, 'name', '?'))
            return None

    # --- domain profiles ---------------------------------------------------------
    @property
    def domain_profiles_enabled(self) -> bool:
        return self._domain_profiles

    def enable_domain_profiles(self) -> None:
        """Use the named profiles in ``app.config['DOMAIN_PROFILES']``.

        Community ignores them. The add-on may also replace that config value with
        its own mapping; the core reads it again for every request and job.
        """
        self._domain_profiles = True

    # --- VM presets ----------------------------------------------------------------
    def set_preset_policy(self, policy: Optional[PresetPolicy]) -> None:
        """Install (or with None, remove) the rule for building from presets."""
        self._preset_policy = policy

    def presets_allowed(self, principal: Optional[Principal], family: str) -> Optional[set]:
        """Ids the caller must choose from; None means any preset, or none at all."""
        if self._preset_policy is None:
            return None
        try:
            return self._preset_policy.allowed(principal, family)
        except Exception:  # noqa: BLE001 - a broken add-on must not open what it closes
            log.exception('preset policy failed; offering no presets')
            return set()

    def preset_refusal(self, principal: Optional[Principal], family: str, spec: Any,
                       requested: dict) -> Optional[str]:
        """Why this start is not allowed, or None. Refuses when the policy itself fails."""
        if self._preset_policy is None:
            return None
        try:
            return self._preset_policy.refusal(principal, family, spec, requested) or None
        except Exception:  # noqa: BLE001
            log.exception('preset policy failed; refusing the start')
            return 'The rules for VM presets could not be checked, so nothing was started. See the log.'

    # --- sign-in -----------------------------------------------------------------
    @property
    def auth_backend(self) -> AuthBackend:
        if self._auth_backend is None:
            raise RuntimeError('no auth backend installed; call load_extensions() first')
        return self._auth_backend

    def set_auth_backend(self, backend: AuthBackend) -> None:
        """Replace the sign-in backend. The last call wins."""
        if backend is None:
            raise ValueError('an auth backend is required')
        self._auth_backend = backend

    # --- permissions ---------------------------------------------------------------
    def set_authorizer(self, authorizer: Authorizer) -> None:
        """Replace the permission check: ``authorizer(principal, permission) -> bool``."""
        if not callable(authorizer):
            raise ValueError('authorizer must be callable')
        self._authorizer = authorizer

    def add_permission(self, name: str, description: str) -> None:
        """Add a permission for the add-on's own pages, e.g. ``users.manage``.

        The authorizer decides who holds it, as for the core's PERMISSIONS. Call
        it before importing modules that use the name in ``app.auth.requires``.
        Core permissions cannot be redefined.
        """
        if not isinstance(name, str) or not _PERMISSION_NAME.match(name):
            raise ValueError(f'invalid permission name {name!r}; use dotted lowercase, e.g. users.manage')
        if name in PERMISSIONS:
            raise ValueError(f'{name!r} is a core permission')
        if not str(description or '').strip():
            raise ValueError(f'permission {name!r} needs a description')
        self.permissions[name] = str(description).strip()

    def is_permission(self, name: str) -> bool:
        """True for a core permission or one an add-on added."""
        return name in PERMISSIONS or name in self.permissions

    def all_permissions(self) -> dict[str, str]:
        """Core and add-on permissions, name -> description."""
        return {**PERMISSIONS, **self.permissions}

    def authorize(self, principal: Optional[Principal], permission: str) -> bool:
        """True when ``principal`` holds ``permission``. Fails closed: no caller,
        no authorizer, an unknown permission or an authorizer error all deny."""
        if principal is None or not self.is_permission(permission):
            return False
        authorizer = self._authorizer
        if authorizer is None:
            return False
        try:
            return authorizer(principal, permission) is True
        except Exception:  # noqa: BLE001 - deny on error, never crash the request
            log.exception('authorizer failed for %s; denying', permission)
            return False


    # --- UI: templates, pages, menu ---------------------------------------------------
    def add_template_folder(self, path: str) -> None:
        """Search ``path`` for templates before the core's own.

        A template with the same name as a core one (e.g. ``login.html``)
        replaces it. Folders added later are searched first.
        """
        path = os.path.abspath(str(path))
        if not os.path.isdir(path):
            raise ValueError(f'template folder {path!r} does not exist')
        if path not in self.template_folders:
            self.template_folders.insert(0, path)

    def add_blueprint(self, blueprint: Any) -> None:
        """Register a Flask blueprint (pages, API routes, static files).

        It is registered with the app only once the add-on's ``register`` has
        returned without error. Protect its views with ``@login_required`` and
        ``app.auth.requires`` like the core routes.
        """
        self.blueprints.append(blueprint)

    def add_nav_item(self, label: str, endpoint: str, permission: Optional[str] = None,
                     order: int = 100) -> None:
        """Add a link to the top navigation bar for signed-in users.

        ``permission`` (core or added with ``add_permission``) hides the link
        from users without it. Lower ``order`` comes first; the core links use 10-30.
        """
        if permission is not None and not self.is_permission(permission):
            raise ValueError(f'unknown permission {permission!r}')
        self.nav_items.append(NavItem(label, endpoint, permission, order))


registry = Registry()


# --- built-ins -----------------------------------------------------------------------
# Community ships no offline join provider: domain joins use Add-Computer.
# Offline Domain Join is provided by the Enterprise add-on.

def _register_builtins(reg: Registry) -> None:
    from app.auth import SinglePasswordBackend

    reg.set_auth_backend(SinglePasswordBackend())
    reg.set_authorizer(allow_all)


# --- loading ---------------------------------------------------------------------------

def _selected(name: str, setting: str) -> bool:
    setting = (setting or '').strip().lower()
    if setting in ('', 'all'):
        return True
    if setting == 'none':
        return False
    return name.lower() in {s.strip() for s in setting.split(',') if s.strip()}


def _dist_version(ep: Any) -> Optional[str]:
    dist = getattr(ep, 'dist', None)
    return getattr(dist, 'version', None) if dist is not None else None


def _declared_api(register: Any) -> set:
    """The ``GUESTOS_EXTENSION_API`` versions declared by ``register``'s module."""
    module = sys.modules.get(getattr(register, '__module__', '') or '')
    declared = getattr(module, 'GUESTOS_EXTENSION_API', None)
    if declared is None:
        return set()
    if isinstance(declared, int):
        return {declared}
    try:
        return {int(v) for v in declared}
    except (TypeError, ValueError):
        return set()


def check_api(register: Any) -> None:
    """Raise IncompatibleExtension unless ``register``'s module supports ``EXTENSION_API``."""
    declared = _declared_api(register)
    if not declared:
        raise IncompatibleExtension(
            f'declares no GUESTOS_EXTENSION_API; this GuestOS needs {EXTENSION_API}'
        )
    if EXTENSION_API not in declared:
        raise IncompatibleExtension(
            f'built for extension API {sorted(declared)}, but this GuestOS provides '
            f'{EXTENSION_API}; install a matching version of the add-on'
        )


def load_extensions(
    app: Any,
    reg: Registry = registry,
    entry_points: Optional[Iterable[Any]] = None,
) -> Registry:
    """Reset ``reg``, register the built-ins, then run each selected add-on's ``register``.

    ``entry_points`` is for tests; by default the installed ``guestos.extensions``
    entry points are used.
    """
    reg.reset()
    _register_builtins(reg)

    setting = str(app.config.get('GUESTOS_EXTENSIONS') or '')
    if entry_points is None:
        entry_points = metadata.entry_points(group=ENTRY_POINT_GROUP)

    for ep in sorted(entry_points, key=lambda e: e.name):
        if not _selected(ep.name, setting):
            log.info('extension %s: installed but not enabled (GUESTOS_EXTENSIONS)', ep.name)
            continue
        before = reg._snapshot()
        try:
            register: Callable[[Registry, Any], None] = ep.load()
            check_api(register)
            register(reg, app)
        except Exception as exc:  # noqa: BLE001 - keep running without the add-on
            reg._restore(before)
            if isinstance(exc, IncompatibleExtension):
                log.error('extension %s: not loaded: %s', ep.name, exc)
            else:
                log.exception('extension %s: failed to load; continuing without it', ep.name)
            reg.failed.append(FailedExtension(ep.name, f'{type(exc).__name__}: {exc}'))
            continue
        version = _dist_version(ep)
        reg.loaded.append(LoadedExtension(ep.name, version))
        log.info('extension %s %s: loaded', ep.name, version or '')

    _apply_ui(app, reg)
    if reg.loaded or reg.failed:
        log.info('GuestOS edition: %s', reg.edition)
    return reg


def _apply_ui(app: Any, reg: Registry) -> None:
    """Wire add-on template folders, blueprints and menu items into the Flask app."""
    from jinja2 import ChoiceLoader, FileSystemLoader

    # Keep the core loader once, so reloading does not stack loaders.
    core_loader = getattr(app, '_guestos_core_loader', None)
    if core_loader is None:
        core_loader = app.jinja_env.loader
        app._guestos_core_loader = core_loader
    if reg.template_folders:
        app.jinja_env.loader = ChoiceLoader(
            [FileSystemLoader(p) for p in reg.template_folders] + [core_loader]
        )
    else:
        app.jinja_env.loader = core_loader

    for bp in reg.blueprints:
        if bp.name in app.blueprints:
            continue
        try:
            app.register_blueprint(bp)
        except Exception:  # noqa: BLE001 - a bad blueprint must not stop the app
            log.exception('extension blueprint %s: could not be registered', bp.name)

    valid = []
    for item in reg.nav_items:
        if item.endpoint in app.view_functions:
            valid.append(item)
        else:
            log.error('extension menu item %r: unknown endpoint %r; not shown',
                      item.label, item.endpoint)
    reg.nav_items = sorted(valid, key=lambda i: (i.order, i.label))
