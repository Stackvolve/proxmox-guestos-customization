"""Named domain profiles, for an add-on that turns them on.

A profile holds DNS, VLAN, OU and the join account of a domain. Community does not
use them: the domain, account and password are entered for each build. Profiles that
are still in ``DOMAIN_PROFILES_JSON`` are then ignored, and a build that names one is
refused, so that no VM quietly ends up with other settings or outside the domain.
"""
from __future__ import annotations

import logging
from typing import Any, Mapping, Optional

from app import app
from app.extensions import registry

NEEDS_ENTERPRISE = (
    'Domain profiles need GuestOS Enterprise. Enter the domain, account and password '
    'instead. If a spec names the profile, open the spec and save it once.'
)


def enabled() -> bool:
    return registry.domain_profiles_enabled


def profiles() -> Mapping[str, Any]:
    """All usable profiles by name. Empty when no add-on turned them on."""
    return (app.config.get('DOMAIN_PROFILES') or {}) if enabled() else {}


def find(name: str) -> Optional[dict]:
    return profiles().get(name)


def not_found(name: str) -> str:
    """Why ``find(name)`` returned nothing, for the person who asked."""
    return f'Unknown domain profile: {name!r}' if enabled() else NEEDS_ENTERPRISE


def ignored() -> int:
    """How many profiles are in the settings but not used."""
    return 0 if enabled() else len(app.config.get('DOMAIN_PROFILES') or {})


def warn_if_ignored() -> None:
    count = ignored()
    if count:
        logging.getLogger(__name__).warning(
            'DOMAIN_PROFILES_JSON has %d domain profile(s) that are not used: domain profiles need '
            'GuestOS Enterprise. Joining a domain still works with the account and password entered '
            'for each build. Remove the setting if you no longer need it; it holds passwords.', count)
