"""Extension registry: lets optional add-on packages plug into GuestOS.

An add-on is a normal Python package that declares an entry point in the
``guestos.extensions`` group. The entry point names a ``register(registry, app)``
function, which is called once at startup (in the web app and in each Celery
worker) after the core routes and tasks are registered::

    # pyproject.toml of an add-on
    [project.entry-points."guestos.extensions"]
    acme = "acme_guestos:register"

    # acme_guestos/__init__.py
    def register(registry, app):
        registry.set_edition('enterprise')
        registry.set_offline_join_provider(MyProvider())

``GUESTOS_EXTENSIONS`` controls loading: unset or ``all`` loads every installed
add-on, ``none`` loads none, and a comma-separated list loads only those names.

An add-on that fails to load is logged and skipped. GuestOS keeps running as
the Community edition without it.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from importlib import metadata
from typing import Any, Callable, Iterable, Optional, Protocol

ENTRY_POINT_GROUP = 'guestos.extensions'

COMMUNITY = 'community'
ENTERPRISE = 'enterprise'
EDITIONS = (COMMUNITY, ENTERPRISE)

log = logging.getLogger(__name__)


class OfflineJoinProvider(Protocol):
    """Creates the AD computer account ahead of time for an offline domain join.

    ``provision`` returns the base64 provisioning blob for the answer file, or
    None to fall back to the credential-based ``Add-Computer`` join. It should
    not raise; the registry treats an exception as None.
    """

    name: str

    def enabled(self) -> bool:
        ...

    def provision(self, data: dict, hostname: str) -> Optional[str]:
        ...


@dataclass(frozen=True)
class LoadedExtension:
    name: str
    version: Optional[str]


@dataclass(frozen=True)
class FailedExtension:
    name: str
    error: str


class Registry:
    """What the core asks of installed add-ons. One instance: ``registry``."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.loaded: list[LoadedExtension] = []
        self.failed: list[FailedExtension] = []
        self._edition = COMMUNITY
        self._offline_join: Optional[OfflineJoinProvider] = None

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
        """Return an ODJ blob for ``hostname``, or None to use ``Add-Computer``. Never raises."""
        provider = self._offline_join
        if provider is None:
            logging.info('join-path: provision=add-computer reason=no-odj-provider')
            return None
        try:
            return provider.provision(data, hostname) or None
        except Exception:  # noqa: BLE001 - every ODJ failure falls back to Add-Computer
            log.exception('offline join provider %r failed; falling back to Add-Computer',
                          getattr(provider, 'name', '?'))
            return None


registry = Registry()


class _BuiltinOfflineJoin:
    """Samba ``net offlinejoin`` provider shipped in the core (``app.domain_odj``)."""

    name = 'builtin-samba'

    def enabled(self) -> bool:
        from app.domain_odj import odj_enabled

        return odj_enabled()

    def provision(self, data: dict, hostname: str) -> Optional[str]:
        from app.domain_odj import provision_odj_blob

        return provision_odj_blob(data, hostname)


def _register_builtins(reg: Registry) -> None:
    reg.set_offline_join_provider(_BuiltinOfflineJoin())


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
        # Undo anything a half-registered add-on changed before it failed.
        before = (reg._edition, reg._offline_join)
        try:
            register: Callable[[Registry, Any], None] = ep.load()
            register(reg, app)
        except Exception as exc:  # noqa: BLE001 - keep running without the add-on
            reg._edition, reg._offline_join = before
            log.exception('extension %s: failed to load; continuing without it', ep.name)
            reg.failed.append(FailedExtension(ep.name, f'{type(exc).__name__}: {exc}'))
            continue
        version = _dist_version(ep)
        reg.loaded.append(LoadedExtension(ep.name, version))
        log.info('extension %s %s: loaded', ep.name, version or '')

    if reg.loaded or reg.failed:
        log.info('GuestOS edition: %s', reg.edition)
    return reg
