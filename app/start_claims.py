"""Short-lived claims on idempotency keys, so overlapping starts make one job.

A start registers its job only after the template, limit and directory checks,
which can take most of a minute. Looking for an earlier job at the beginning is
therefore not enough: two requests with the same key would both find none. Each
start with a key first inserts a ``StartClaim`` row. The primary key lets only
one request in, whichever worker or host it runs on.

* The claim is deleted in the same transaction that adds the job (``consume``).
  A request whose claim expired and went to a retry deletes nothing there, and
  must not register its job. So the lifetime never decides whether a VM is
  built twice, only how long a crashed request blocks its key.
* A refused or failed start gives the claim back (``releases_start_claim``), so
  the same key can be used again right away.
"""
from __future__ import annotations

import functools
import logging
import time
import uuid

from flask import g
from sqlalchemy import delete, insert
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import StartClaim

logger = logging.getLogger(__name__)

# How long a killed request can block its key. Longer than the gunicorn request
# timeout in docker-compose.yml (120 s).
CLAIM_SECONDS = 180

# Batches and single starts keep separate keys, as in the job ledger.
SINGLE = 'single'
BATCH = 'batch'


def claim(scope, request_id):
    """Claim the key for this request. False when another request holds it."""
    now = int(time.time())
    token = str(uuid.uuid4())
    try:
        # Also clears what crashed requests left behind.
        db.session.execute(
            delete(StartClaim).where(StartClaim.expires_at <= now),
            execution_options={'synchronize_session': False},
        )
        db.session.execute(insert(StartClaim).values(
            scope=scope, request_id=request_id, token=token, expires_at=now + CLAIM_SECONDS,
        ))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return False
    g.start_claim_token = token
    return True


def _delete_own(token):
    return db.session.execute(
        delete(StartClaim).where(StartClaim.token == token),
        execution_options={'synchronize_session': False},
    ).rowcount


def consume():
    """End this request's claim in the open transaction; the caller adds the job and commits.

    False when the claim is no longer ours: roll back and start nothing. True
    for a start without a key, which has no claim.
    """
    token = g.get('start_claim_token')
    return token is None or _delete_own(token) == 1


def releases_start_claim(view):
    """Give back a claim that the view took and did not turn into a job."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        try:
            return view(*args, **kwargs)
        finally:
            token = g.pop('start_claim_token', None)
            if token is not None:
                try:
                    db.session.rollback()
                    _delete_own(token)
                    db.session.commit()
                except Exception:  # noqa: BLE001 - the claim expires by itself
                    db.session.rollback()
                    logger.warning('Could not release a start claim; it expires in %s s.',
                                   CLAIM_SECONDS, exc_info=True)
    return wrapped
