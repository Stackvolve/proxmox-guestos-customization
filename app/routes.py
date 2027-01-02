from flask import render_template, request, Response, redirect, url_for, json, jsonify, flash, make_response
from app import app, db, celery, login_manager, csrf
from app.proxmox import (
    ProxmoxUnavailableError,
    get_template_vms,
    get_linux_template_vms,
    get_network_bridges,
    require_windows_guest,
    require_sysprep_template,
    require_linux_template,
    require_pool,
    require_sysprep_existing_target,
    is_proxmox_template,
    use_pve_override,
    classify_windows_guest_family,
    is_same_vm,
    mark_vm_customization_failed,
    power_off_vm,
    inventory_vm_disks,
)
from app.celery_app import sysprep_workflow_task, linux_cloudinit_workflow_task, appliance_workflow_task
from app.models import Task, BatchRequest, CustomizationSpec
from app.task_progress import append_task_log, log_clone_left_alone
from app import specs as presets
from app.specs import resolve_spec_from_request
from app.windows_identity import (
    WINDOWS_TIMEZONES,
    WINDOWS_LOCALES,
    DEFAULT_TIMEZONE,
    DEFAULT_LOCALE,
    DEFAULT_WORKGROUP,
)
from app import login_throttle, start_claims
from app.api_auth import (
    login_or_api_token_required,
    request_has_valid_api_token,
    with_session_csrf,
)
from app.remotes import resolve_pve_remote, attach_pve_override
from app.launch_token import verify_launch_token
from app.task_options import build_task_options, options_to_json
from app.task_secrets import stash_task_secrets
from app.provision_limits import (
    PVE_ADMIN_HINT,
    validate_resource_caps,
    check_daily_quota,
    check_storage_for_template,
    provision_limits_snapshot,
)
from app.bulk_validate import validate_bulk_items
from app.admin_secrets import resolve_admin_password
from app.validators import ValidationError, is_blank, validate_local_admin, validate_pool
from app.util import public_error_text
from app.extensions import registry as extensions
from app.auth import can, current_principal, requires
from app import domain_profiles
from flask_login import login_user, logout_user, login_required, current_user
import re
import uuid
import logging


def sanitized_domain_profiles():
    """Domain profiles safe to send to the browser (credentials stripped)."""
    return {
        name: {k: v for k, v in details.items() if k not in ('domain_password', 'domain_username')}
        for name, details in domain_profiles.profiles().items()
    }


def _as_request_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('true', '1', 't', 'yes', 'on')


def _json_field_error(message, **field_errors):
    """Additive 400 JSON: keep ``error`` string and optional ``errors`` map."""
    payload = {'error': message}
    if field_errors:
        payload['errors'] = field_errors
    return jsonify(payload), 400


@app.errorhandler(ProxmoxUnavailableError)
def _proxmox_unavailable_response(e):
    """503: Proxmox gave no answer, so the request was neither accepted nor refused.

    Start routes let the error pass through to here. Nothing is started, and a
    claimed idempotency key is given back on the way (``releases_start_claim``).
    """
    resp = jsonify({'error': public_error_text(e), 'code': 'proxmox_unavailable'})
    resp.headers['Retry-After'] = '10'
    return resp, 503


def _request_submitter():
    if current_user.is_authenticated:
        return f'user:{getattr(current_user, "id", "unknown")}'
    # API tokens are not identities; keep this coarse to avoid logging secrets.
    return 'api-token'


def _task_is_running(status):
    return status in ('PENDING', 'STARTED', 'PROGRESS')


def _apply_task_filters(query):
    status = (request.args.get('status') or '').strip()
    remote_id = (request.args.get('remote_id') or '').strip()
    running_only = str(request.args.get('running') or '').lower() in ('1', 'true', 'yes')
    batch_id = (request.args.get('batch_id') or '').strip()
    change_ref = (request.args.get('change_ref') or '').strip()
    if remote_id:
        query = query.filter(Task.remote_id == remote_id)
    if change_ref:
        query = query.filter(Task.change_ref == change_ref)
    if status:
        query = query.filter(Task.status == status)
    if running_only:
        query = query.filter(Task.status.in_(('PENDING', 'STARTED', 'PROGRESS')))
    if batch_id:
        query = query.filter(Task.batch_id == batch_id)
    kind = (request.args.get('kind') or 'customization').strip().lower()
    if kind == 'customization':
        query = query.filter(Task.name.in_(('Sysprep Workflow', 'Sysprep Existing VM', 'Clone for Sysprep')))
    elif kind != 'all':
        query = query.filter(Task.name == kind)
    return query


def _summarize_batch(batch):
    q = Task.query.filter(Task.batch_id == batch.id)
    total = q.count()
    accepted = q.filter(Task.status != 'REJECTED').count()
    rejected = q.filter(Task.status == 'REJECTED').count()
    cancelled = q.filter(Task.status == 'CANCELLED').count()
    running = q.filter(Task.status.in_(('PENDING', 'STARTED', 'PROGRESS'))).count()
    succeeded = q.filter(Task.status == 'SUCCESS').count()
    failed = q.filter(Task.status == 'FAILURE').count()
    return {
        **batch.to_dict(),
        'tasks_total': total,
        'running_items': running,
        'succeeded_items': succeeded,
        'failed_items': failed,
        'accepted_items': accepted,
        'rejected_items': rejected,
        'cancelled_items': cancelled,
    }


def _bulk_admission_ok(remote_id):
    from app.task_janitor import sweep_job_ledger
    sweep_job_ledger()
    inflight_statuses = ('PENDING', 'STARTED', 'PROGRESS')
    global_running = Task.query.filter(Task.status.in_(inflight_statuses)).count()
    if global_running >= app.config.get('BULK_MAX_CONCURRENT_GLOBAL', 10):
        return False, (
            f'Global inflight task limit reached '
            f'({app.config.get("BULK_MAX_CONCURRENT_GLOBAL", 10)}). {PVE_ADMIN_HINT}',
            {'global_limit': app.config.get('BULK_MAX_CONCURRENT_GLOBAL', 10)},
        )
    if remote_id:
        remote_running = Task.query.filter(
            Task.status.in_(inflight_statuses),
            Task.remote_id == remote_id,
        ).count()
        if remote_running >= app.config.get('BULK_MAX_CONCURRENT_PER_REMOTE', 10):
            return False, (
                f'Inflight task limit reached for remote {remote_id!r}. {PVE_ADMIN_HINT}',
                {'remote_limit': app.config.get('BULK_MAX_CONCURRENT_PER_REMOTE', 10)},
            )
    active_batches = BatchRequest.query.filter(
        BatchRequest.status.in_(('ACCEPTED', 'RUNNING'))
    ).count()
    if active_batches >= app.config.get('BULK_MAX_INFLIGHT_BATCHES', 10):
        return False, (
            f'Inflight batch limit reached. {PVE_ADMIN_HINT}',
            {'batch_limit': app.config.get('BULK_MAX_INFLIGHT_BATCHES', 10)},
        )
    return True, None


def _admit_resource_and_quota(payload, template_vmid, extra_items=1):
    """Validate family caps, daily quota, and storage.

    On success: ``(True, warnings_list, family, caps)``
    On failure: ``(False, flask_error_tuple, None, None)`` where flask_error_tuple
    is ``(response, status_code)``.
    """
    from app.task_janitor import sweep_job_ledger
    sweep_job_ledger()
    family = classify_windows_guest_family(template_vmid)
    try:
        caps = validate_resource_caps(payload, family)
        check_daily_quota(extra_items=extra_items)
        _level, storage = check_storage_for_template(template_vmid)
    except ValidationError as e:
        return False, _json_field_error(public_error_text(e)), None, None
    warnings = []
    if storage and storage.get('level') == 'warn' and storage.get('message'):
        warnings.append(storage['message'])
    return True, warnings, family, caps


def apply_domain_profile_network(data):
    """Apply DNS / VLAN from the selected domain profile (independent of join).

    Selecting a profile is a network shortcut only: it fills ``dns_servers`` and
    ``vlan`` when those fields were left blank. It does **not** imply domain
    join. Credentials are never applied here — see ``resolve_domain_join_from_request``.

    Returns ``(True, None)`` on success, or ``(False, (response, status))`` when
    a non-empty profile name does not match a configured profile.
    """
    profile_name = (data.get('domain_profile') or '').strip()
    if not profile_name:
        return True, None
    profile = domain_profiles.find(profile_name)
    if not profile:
        msg = domain_profiles.not_found(profile_name)
        return False, _json_field_error(msg, domain_profile=msg)
    if not (data.get('dns_servers') or '').strip() and profile.get('dns_servers'):
        data['dns_servers'] = profile.get('dns_servers')
    if data.get('vlan') in (None, '', 'None') and profile.get('vlan') is not None:
        data['vlan'] = profile.get('vlan')
    if not (data.get('domain_ou') or '').strip() and profile.get('domain_ou'):
        data['domain_ou'] = profile.get('domain_ou')
    return True, None


def apply_domain_profile_ou_only(data):
    """Fill blank ``domain_ou`` from profile without touching DNS/VLAN."""
    profile_name = (data.get('domain_profile') or '').strip()
    if not profile_name:
        return True, None
    profile = domain_profiles.find(profile_name)
    if not profile:
        msg = domain_profiles.not_found(profile_name)
        return False, _json_field_error(msg, domain_profile=msg)
    if not (data.get('domain_ou') or '').strip() and profile.get('domain_ou'):
        data['domain_ou'] = profile.get('domain_ou')
    return True, None


def resolve_domain_join_from_request(data, apply_network=True, check_dns=True):
    """Resolve domain-join fields on ``data`` server-side.

    When ``apply_network`` is true (single customize), applies network defaults
    from the selected profile (DNS/VLAN) when blanks; that step alone does not
    join the domain. Bulk passes ``apply_network=False`` so Basics DNS and CSV
    VLAN are not overwritten by the profile used for credentials.

    When ``join_domain`` is set and ``use_domain_profile_credentials`` is true
    (the default), credentials and domain name are taken from the domain profile
    — never from the request body.

    ``check_dns=False`` leaves out the DNS servers an offline join needs, for the shared
    part of a bulk request whose items all bring their own.

    Returns ``(True, None)`` on success, or ``(False, (response, status))`` when
    the named profile is missing, or profiles are off (``app.domain_profiles``).
    """
    if apply_network:
        ok, err = apply_domain_profile_network(data)
        if not ok:
            return False, err
    else:
        ok, err = apply_domain_profile_ou_only(data)
        if not ok:
            return False, err

    join_domain = _as_request_bool(data.get('join_domain'), False)
    data['join_domain'] = join_domain
    if not join_domain:
        data.pop('domain_password', None)
        return True, None

    # Without profiles, a request that does not say means the credentials it brings.
    use_profile = _as_request_bool(data.get('use_domain_profile_credentials'), domain_profiles.enabled())
    data['use_domain_profile_credentials'] = use_profile
    if use_profile:
        profile_name = (data.get('domain_profile') or '').strip()
        profile = domain_profiles.find(profile_name)
        if not profile:
            if not profile_name and domain_profiles.enabled():
                msg = (
                    'Select a domain profile when using profile credentials.'
                )
            else:
                msg = domain_profiles.not_found(profile_name)
            return False, _json_field_error(msg, domain_profile=msg)
        data['domain_name'] = profile.get('domain_name')
        data['domain_username'] = profile.get('domain_username')
        data['domain_password'] = profile.get('domain_password')
    # else: domain_name / username / password come from the request body as typed
    try:
        from app.domain_preflight import check_offline_join_available
        check_offline_join_available(data)
    except ValidationError as e:
        msg = str(e)
        return False, _json_field_error(msg, join_domain=msg)
    try:
        from app.domain_credentials import prepare_join_credentials
        prepare_join_credentials(data)
    except ValidationError as e:
        msg = str(e)
        return False, _json_field_error(msg, domain_username=msg)
    if check_dns:
        try:
            from app.domain_preflight import check_offline_join_dns
            check_offline_join_dns(data)
        except ValidationError as e:
            msg = str(e)
            return False, _json_field_error(msg, dns_servers=msg)
    return True, None


def _admit_domain_directory_checks(data):
    """Hostname uniqueness + OU DN validate after TCP preflight (join only)."""
    from app.domain_credentials import run_admit_directory_checks
    run_admit_directory_checks(data)


_REQUEST_ID_MAX = 64
# What callers can rely on (docs/CHANGE_CONTRACT.md). ``features`` only grows
# within one ``version``.
CHANGE_CONTRACT = {'version': 1, 'features': ['idempotency_key', 'change_ref', 'dry_run', 'pool', 'local_admin_user', 'preset']}
_CHANGE_REF_MAX = 128
_CHANGE_REF_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/#-]*$')


def _change_ref_from_request(data):
    """Pop the optional change reference (docs/CHANGE_CONTRACT.md).

    Taken from the ``X-Change-Ref`` header or ``change_ref`` in the body
    (header wins). Returns ``(change_ref_or_None, error_response_or_None)``.
    """
    body_value = data.pop('change_ref', None) if isinstance(data, dict) else None
    raw = request.headers.get('X-Change-Ref') or body_value or ''
    change_ref = str(raw).strip()
    if not change_ref:
        return None, None
    if len(change_ref) > _CHANGE_REF_MAX or not _CHANGE_REF_RE.match(change_ref):
        msg = (
            f'change_ref must be 1-{_CHANGE_REF_MAX} characters: letters, digits '
            'and . _ : / # -, starting with a letter or digit.'
        )
        return None, _json_field_error(msg, change_ref=msg)
    return change_ref, None


def _resolve_pool(data):
    """Settle the Proxmox resource pool of one start (docs/CHANGE_CONTRACT.md).

    The request's ``pool`` wins over ``PROXMOX_POOL``. Afterwards ``data['pool']``
    is a pool that Proxmox lists, or absent when neither is set. Call it inside
    ``use_pve_override``. Returns the 400 response for a pool that cannot be used,
    else None.
    """
    source = ''
    try:
        pool = validate_pool(data.pop('pool', None))
        if not pool:
            source = ' This is the server default from PROXMOX_POOL.'
            pool = validate_pool(app.config.get('PROXMOX_POOL'))
        if pool:
            data['pool'] = require_pool(pool)
    except ValueError as e:
        msg = public_error_text(e) + source
        return _json_field_error(msg, pool=msg)
    return None


def _resolve_file_delivery(data):
    """Settle how the Windows setup files reach the clone. Returns a 400 response or None."""
    choice = data.pop('file_delivery', None)
    if is_blank(choice):
        choice = None
    elif choice not in ('agent', 'cd'):
        msg = "file_delivery must be 'agent' or 'cd'."
        return _json_field_error(msg, file_delivery=msg)
    elif choice == 'cd' and not app.config.get('WINDOWS_FILES_STORAGE'):
        msg = 'Delivery by CD is not set up on this server (WINDOWS_FILES_STORAGE).'
        return _json_field_error(msg, file_delivery=msg)
    data['file_delivery'] = choice or app.config.get('WINDOWS_FILE_DELIVERY') or 'agent'
    return None


def _callback_url_from_request(data):
    """Pop and check the optional ``callback_url`` (app/callbacks.py).

    Returns ``(url_or_None, error_response_or_None)``.
    """
    from app.callbacks import CallbackError, validate_callback_url

    raw = data.pop('callback_url', None) if isinstance(data, dict) else None
    if raw in (None, ''):
        return None, None
    try:
        return validate_callback_url(raw), None
    except CallbackError as e:
        msg = str(e)
        return None, _json_field_error(msg, callback_url=msg)


def _change_contract():
    """``change_contract`` for /api/version: completion_callback only when configured."""
    from app.callbacks import callbacks_enabled

    features = list(CHANGE_CONTRACT['features'])
    if callbacks_enabled():
        features.append('completion_callback')
    return {'version': CHANGE_CONTRACT['version'], 'features': features}


def _dry_run_requested(data):
    """Pop ``dry_run`` from the body; ``?dry_run=true`` in the URL also counts."""
    body_value = data.pop('dry_run', None) if isinstance(data, dict) else None
    return _as_request_bool(body_value) or _as_request_bool(request.args.get('dry_run'))


def _dry_run_response(workflow, data, request_id, change_ref, warnings=None, **extra):
    """What a start would do, without doing it (docs/CHANGE_CONTRACT.md).

    Built only from secret-free fields: the options snapshot never holds
    passwords, and server-held secrets are resolved but not returned.
    """
    tvmid = data.get('template_vmid')
    resp = {
        'dry_run': True,
        'would_start': True,
        'workflow': workflow,
        'hostname': data.get('hostname') or None,
        'template_vmid': int(tvmid) if str(tvmid or '').isdigit() else None,
        'remote_id': data.get('remote_id') or None,
        'options': build_task_options(data),
    }
    if request_id:
        resp['request_id'] = request_id
    if change_ref:
        resp['change_ref'] = change_ref
    if warnings:
        resp['warnings'] = list(warnings)
    resp.update({k: v for k, v in extra.items() if v is not None})
    return jsonify(resp)


def _callback_host(url):
    if not url:
        return None
    from app.callbacks import callback_host

    return callback_host(url)


def _error_text(err):
    """The ``error`` text of a ``(response, status)`` pair from a validator."""
    response = err[0] if isinstance(err, tuple) else err
    try:
        return (response.get_json(silent=True) or {}).get('error') or 'Invalid request.'
    except AttributeError:
        return 'Invalid request.'


def _change_ref_conflict(stored, sent):
    """409 when an idempotent retry names a different change than the first call."""
    if sent and stored != sent:
        msg = 'request_id was already used with a different change_ref.'
        return jsonify({'error': msg, 'errors': {'change_ref': msg}}), 409
    return None


def _single_start_request_id(data):
    """Pop the optional idempotency key for a single start.

    Taken from the ``Idempotency-Key`` header or ``request_id`` in the body
    (header wins). Returns ``(request_id_or_None, error_response_or_None)``.
    """
    body_value = data.pop('request_id', None)
    raw = request.headers.get('Idempotency-Key') or body_value or ''
    request_id = str(raw).strip()
    if not request_id:
        return None, None
    if len(request_id) > _REQUEST_ID_MAX:
        msg = f'request_id must be at most {_REQUEST_ID_MAX} characters.'
        return None, _json_field_error(msg, request_id=msg)
    return request_id, None


def _single_start_replay(request_id, task_name, change_ref=None, dry_run=False):
    """Return the earlier response when ``request_id`` already started a job.

    Only single (non-batch) tasks are matched, so a bulk ``request_id`` cannot
    collide with a single start. A failed or finished job is replayed too:
    retrying with a new ``request_id`` is how a caller asks for a new VM.
    """
    if not request_id:
        return None
    task = (
        Task.query.filter(Task.request_id == request_id, Task.batch_id.is_(None))
        .order_by(Task.timestamp.asc())
        .first()
    )
    if not task:
        return None
    if task.name != task_name:
        msg = 'request_id was already used for a different workflow.'
        return jsonify({'error': msg, 'errors': {'request_id': msg}}), 409
    conflict = _change_ref_conflict(task.change_ref, change_ref)
    if conflict:
        return conflict
    resp = {
        'task_id': task.id,
        'request_id': request_id,
        'idempotent_replay': True,
        'status': task.status,
    }
    if task.change_ref:
        resp['change_ref'] = task.change_ref
    if dry_run:
        # A real start with this key would return the existing job.
        resp.update({'dry_run': True, 'would_start': False})
    return jsonify(resp)


def _batch_replay(request_id, change_ref=None, dry_run=False):
    """Return the earlier batch when ``request_id`` already started one."""
    existing = BatchRequest.query.filter_by(request_id=request_id).first()
    if not existing:
        return None
    conflict = _change_ref_conflict(existing.change_ref, change_ref)
    if conflict:
        return conflict
    if dry_run:
        # A real start with this key would return the existing batch.
        return jsonify({
            'dry_run': True,
            'would_start': False,
            'batch_id': existing.id,
            'request_id': existing.request_id,
            'change_ref': existing.change_ref,
            'idempotent_replay': True,
            'summary': _summarize_batch(existing),
        }), 200
    existing.idempotent_replay = True
    existing.updated_at = db.func.now()
    db.session.commit()
    return jsonify({
        'batch_id': existing.id,
        'request_id': existing.request_id,
        'change_ref': existing.change_ref,
        'idempotent_replay': True,
        'summary': _summarize_batch(existing),
    }), 200


def _start_in_progress():
    """409 for a start whose key another request is still working on."""
    msg = (
        'A start with this request_id is still being checked. Nothing was started by this '
        'request. Wait, then repeat it with the same request_id to get the job.'
    )
    resp = jsonify({'error': msg, 'errors': {'request_id': msg}, 'in_progress': True})
    resp.headers['Retry-After'] = '10'
    return resp, 409


def _replay_or_claim(scope, request_id, find_replay, dry_run=False):
    """The response for a repeated start, or None when this request may go on.

    A real start with a ``request_id`` then holds the claim on it. A dry run
    never claims, so it leaves nothing behind.
    """
    replay = find_replay()
    if replay or dry_run or not request_id:
        return replay
    claimed = start_claims.claim(scope, request_id)
    # The other request may have registered its job since the first look.
    replay = find_replay()
    if replay or claimed:
        return replay
    return _start_in_progress()


@login_manager.user_loader
def load_user(user_id):
    return extensions.auth_backend.load_user(user_id)


def _must_change_password(user):
    """True when ``user`` must change the shipped default password first."""
    if app.config.get('TESTING'):
        return False
    return extensions.auth_backend.must_change_password(user)


@app.before_request
def _gate_default_ui_password():
    """Block authenticated UI/API session use until default password is changed.

    Machine API tokens are unaffected (no Flask-Login session). Health/version
    stay public. Does not require TLS/Caddy. Skipped under TESTING so unit
    suites can keep the shipped default hash without changing every fixture.
    """
    if app.config.get('TESTING'):
        return None
    if not current_user.is_authenticated:
        return None
    endpoint = (request.endpoint or '')
    if endpoint in {
        'change_password',
        'logout',
        'static',
        'api_health',
        'api_version',
        'login',
    }:
        return None
    if not _must_change_password(current_user):
        return None
    if (
        request.path.startswith('/api/')
        or request.path.startswith('/start_')
        or request.path.startswith('/task_status')
    ):
        return jsonify({
            'error': 'Default UI password must be changed before provisioning.',
            'code': 'default_password',
        }), 403
    flash('Change the default password before using GuestOS.', 'warning')
    return redirect(url_for('change_password'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    backend = extensions.auth_backend
    if current_user.is_authenticated:
        if _must_change_password(current_user):
            return redirect(url_for('change_password'))
        return redirect(url_for('index'))
    if request.method == 'POST':
        client = login_throttle.client_key()
        wait = login_throttle.retry_after(client)
        if wait:
            # Refuse before the (deliberately slow) password check.
            minutes = max(1, (wait + 59) // 60)
            flash(
                f'Too many failed login attempts. Try again in {minutes} minute'
                f'{"s" if minutes != 1 else ""}.'
            )
            resp = make_response(render_template(backend.login_template), 429)
            resp.headers['Retry-After'] = str(wait)
            return resp
        user = backend.authenticate(request.form)
        if user is not None:
            login_throttle.reset(client)
            login_user(user)
            if _must_change_password(user):
                flash('Change the default password before using GuestOS.', 'warning')
                return redirect(url_for('change_password'))
            return redirect(url_for('index'))
        login_throttle.record_failure(client)
        flash(getattr(backend, 'login_error', 'Invalid password'))
    return render_template(backend.login_template)


@app.route('/launch')
def launch_from_pdm():
    """One-click session from a short-lived PDM HMAC launch token.

    Query: template_vmid, remote_id, exp, jti, sig
    On success: log in the operator user and redirect to the clone+Sysprep wizard.
    """
    ok, err = verify_launch_token(
        request.args.get('exp'),
        request.args.get('template_vmid'),
        request.args.get('remote_id') or '',
        request.args.get('jti'),
        request.args.get('sig'),
    )
    if not ok:
        flash(err)
        return redirect(url_for('login'))

    user = extensions.auth_backend.launch_user()
    if not user:
        flash('GuestOS has no operator user configured.')
        return redirect(url_for('login'))
    login_user(user)
    if _must_change_password(user):
        flash('Change the default password before using GuestOS.', 'warning')
        return redirect(url_for('change_password'))

    template_vmid = (request.args.get('template_vmid') or '').strip()
    remote_id = (request.args.get('remote_id') or '').strip()
    return redirect(url_for(
        'sysprep_form',
        template_vmid=template_vmid,
        remote_id=remote_id or None,
    ))


@app.route('/logout')
def logout():
    logout_user()
    return redirect(url_for('index'))

@app.route('/change_password', methods=['GET', 'POST'])
@login_required
def change_password():
    if request.method == 'POST':
        error = extensions.auth_backend.change_password(
            current_user,
            request.form.get('current_password', ''),
            request.form.get('new_password', ''),
            request.form.get('confirm_password', ''),
        )
        if error:
            flash(error)
        else:
            flash('Password changed successfully.')
            return redirect(url_for('index'))
    return render_template('change_password.html')

@app.route('/')
@login_required
@requires('template.view')
def index():
    templates = get_template_vms()
    linux_templates = get_linux_template_vms()
    return render_template(
        'index.html',
        templates=templates,
        linux_templates=linux_templates,
    )


def _reject_non_sysprep_template(template_vmid):
    """Flash + redirect home unless VMID is a Windows Proxmox template (golden image)."""
    if not template_vmid:
        flash('Missing template_vmid')
        return redirect(url_for('index'))
    try:
        require_sysprep_template(template_vmid)
    except (ValueError, ProxmoxUnavailableError) as e:
        flash(public_error_text(e))
        return redirect(url_for('index'))
    return None


def _reject_non_linux_template(template_vmid):
    """Flash + redirect home unless VMID is a Linux Proxmox template."""
    if not template_vmid:
        flash('Missing template_vmid')
        return redirect(url_for('index'))
    try:
        require_linux_template(template_vmid)
    except (ValueError, ProxmoxUnavailableError) as e:
        flash(public_error_text(e))
        return redirect(url_for('index'))
    return None

@app.route('/select', methods=['POST'])
@login_required
@requires('task.start')
def select_template():
    template_vmid = request.form.get('template_vmid')
    rejected = _reject_non_sysprep_template(template_vmid)
    if rejected:
        return rejected
    return redirect(url_for('sysprep_form', template_vmid=template_vmid))


@app.route('/select_linux', methods=['POST'])
@login_required
@requires('task.start')
def select_linux_template():
    template_vmid = request.form.get('template_vmid')
    rejected = _reject_non_linux_template(template_vmid)
    if rejected:
        return rejected
    return redirect(url_for('linux_form', template_vmid=template_vmid))

@app.route('/task_status/<task_id>')
@login_or_api_token_required
@requires('task.view')
def task_status(task_id):
    task = Task.query.get(task_id)
    if task:
        from app.job_view import job_view

        payload = task.to_dict(include_log=True)
        payload['view'] = job_view(task)
        return jsonify(payload)
    return jsonify({'error': 'Task not found'}), 404

@app.route('/api/health')
def api_health():
    """Liveness plus shallow dependency checks for Compose/load balancers.

    Also reports Celery worker/queue visibility (clone_queue / verify_queue).
    Missing workers degrade status so Compose/operators can spot stuck-at-95%
    verify handoffs early. Does not require Caddy/TLS.

    The endpoint stays public for probes, but ``checks.default_password`` is
    only included for a logged-in session or a valid API token: telling an
    anonymous caller that the UI password is still the default tells an
    attacker what to try, and the password-hash check is deliberately slow.
    """
    checks = {'app': 'ok'}
    status = 'ok'
    # SQLite / DB
    try:
        db.session.execute(db.text('SELECT 1'))
        checks['database'] = 'ok'
    except Exception as e:  # noqa: BLE001
        logging.warning('health database check failed: %s', public_error_text(e, fallback='unavailable'))
        checks['database'] = 'error'
        status = 'degraded'
    # Redis (Celery broker) — skip in unit tests so CI does not require Redis.
    broker = (app.config.get('CELERY_BROKER_URL') or '').strip()
    if app.config.get('TESTING'):
        checks['redis'] = 'skipped'
        checks['clone_worker'] = 'skipped'
        checks['verify_worker'] = 'skipped'
    elif broker.startswith('redis'):
        try:
            import redis  # type: ignore
            client = redis.Redis.from_url(
                broker, socket_connect_timeout=1, socket_timeout=1
            )
            client.ping()
            checks['redis'] = 'ok'
        except Exception as e:  # noqa: BLE001
            logging.warning('health redis check failed: %s', public_error_text(e, fallback='unavailable'))
            checks['redis'] = 'error'
            status = 'degraded'
        clone_ok, verify_ok, worker_detail = _celery_queue_worker_checks()
        checks['clone_worker'] = 'ok' if clone_ok else 'error'
        checks['verify_worker'] = 'ok' if verify_ok else 'error'
        if worker_detail:
            checks['celery_detail'] = worker_detail
        if not clone_ok or not verify_ok:
            status = 'degraded'
    else:
        checks['redis'] = 'skipped'
        checks['clone_worker'] = 'skipped'
        checks['verify_worker'] = 'skipped'

    # Default UI password still in use (ops risk; does not alone degrade readiness).
    # Authenticated callers only; see docstring.
    if request_has_valid_api_token() or current_user.is_authenticated:
        try:
            checks['default_password'] = (
                'true' if extensions.auth_backend.default_credentials_in_use() else 'false'
            )
        except Exception:  # noqa: BLE001
            checks['default_password'] = 'unknown'

    code = 200 if status == 'ok' else 503
    return jsonify({
        'status': status,
        'version': app.config.get('APP_VERSION', '0.0.0'),
        'build_time': app.config.get('APP_BUILD_TIME') or None,
        'checks': checks,
    }), code


def _celery_queue_worker_checks():
    """Return (clone_ok, verify_ok, detail) via Celery inspect active_queues."""
    try:
        from app import celery as celery_app
        insp = celery_app.control.inspect(timeout=1.0)
        if insp is None:
            return False, False, 'inspect unavailable'
        active_queues = insp.active_queues() or {}
        if not active_queues:
            ping = insp.ping() or {}
            if not ping:
                return False, False, 'no workers responded'
            return False, False, 'workers up but no active_queues'
        clone_ok = False
        verify_ok = False
        for _worker, queues in active_queues.items():
            names = {q.get('name') for q in (queues or []) if isinstance(q, dict)}
            if 'clone_queue' in names:
                clone_ok = True
            if 'verify_queue' in names:
                verify_ok = True
        detail = f'workers={len(active_queues)} clone={clone_ok} verify={verify_ok}'
        return clone_ok, verify_ok, detail
    except Exception as e:  # noqa: BLE001
        logging.warning(
            'health celery worker check failed: %s',
            public_error_text(e, fallback='unavailable'),
        )
        return False, False, type(e).__name__


@app.route('/api/version')
def api_version():
    return jsonify({
        'version': app.config.get('APP_VERSION', '0.0.0'),
        'edition': extensions.edition,
        'build_time': app.config.get('APP_BUILD_TIME') or None,
        'min_pdm_guestos': '2.3.0',
        'change_contract': _change_contract(),
    })


@app.route('/api/tasks', methods=['GET', 'OPTIONS'])
@login_or_api_token_required
@requires('task.view')
def api_list_tasks():
    """List customization jobs for PDM / operators (newest first)."""
    if request.method == 'OPTIONS':
        return ('', 204)

    try:
        limit = min(max(int(request.args.get('limit') or 100), 1), 500)
    except ValueError:
        limit = 100
    try:
        offset = max(int(request.args.get('offset') or 0), 0)
    except ValueError:
        offset = 0

    if str(request.args.get('running') or '').lower() in ('1', 'true', 'yes'):
        # Tools ask this before they start work: leave out jobs that are gone.
        from app.task_janitor import sweep_job_ledger
        sweep_job_ledger()

    q = _apply_task_filters(Task.query)
    total = q.count()
    cursor = (request.args.get('cursor') or '').strip()
    ordered = q.order_by(Task.timestamp.desc(), Task.id.desc())
    if cursor:
        try:
            rows = ordered.filter(Task.id < cursor).limit(limit).all()
        except Exception:
            rows = ordered.offset(offset).limit(limit).all()
    else:
        rows = ordered.offset(offset).limit(limit).all()
    next_cursor = rows[-1].id if rows else None
    return jsonify({
        'tasks': [t.to_dict() for t in rows],
        'count': len(rows),
        'total': total,
        'limit': limit,
        'offset': offset,
        'next_cursor': next_cursor,
    })


@app.route('/api/tasks/<task_id>', methods=['GET', 'OPTIONS'])
@login_or_api_token_required
@requires('task.view')
def api_get_task(task_id):
    if request.method == 'OPTIONS':
        return ('', 204)
    task = Task.query.get(task_id)
    if not task:
        return jsonify({'error': 'Task not found'}), 404
    return jsonify(task.to_dict(include_log=True))


@app.route('/jobs')
@login_required
@requires('task.view')
def jobs_page():
    """Simple GuestOS job history page (same ledger as the PDM tab)."""
    from app.task_janitor import sweep_job_ledger
    sweep_job_ledger()
    batch_id = (request.args.get('batch_id') or '').strip()
    q = Task.query
    if batch_id:
        q = q.filter(Task.batch_id == batch_id)
    rows = q.order_by(Task.timestamp.desc()).limit(500).all()
    batch = BatchRequest.query.get(batch_id) if batch_id else None
    return render_template('jobs.html', tasks=rows, batch_id=batch_id or None, batch=batch)


@app.route('/api/metrics')
@login_or_api_token_required
@requires('metrics.view')
def api_metrics():
    from app.task_janitor import sweep_job_ledger
    sweep = sweep_job_ledger()
    inflight_statuses = ('PENDING', 'STARTED', 'PROGRESS')
    by_status = {
        s: Task.query.filter(Task.status == s).count()
        for s in ('PENDING', 'STARTED', 'PROGRESS', 'SUCCESS', 'FAILURE', 'CANCELLED')
    }
    by_remote = {}
    remote_rows = (
        db.session.query(Task.remote_id, db.func.count(Task.id))
        .filter(Task.status.in_(inflight_statuses))
        .group_by(Task.remote_id)
        .all()
    )
    for remote_id, count in remote_rows:
        by_remote[remote_id or 'default'] = int(count)
    return jsonify({
        'app_version': app.config.get('APP_VERSION', '0.0.0'),
        'build_time': app.config.get('APP_BUILD_TIME') or None,
        'tasks': {
            'inflight': sum(by_status.get(s, 0) for s in inflight_statuses),
            'by_status': by_status,
            'inflight_by_remote': by_remote,
        },
        'batches': {
            'running': BatchRequest.query.filter(BatchRequest.status == 'RUNNING').count(),
            'accepted': BatchRequest.query.filter(BatchRequest.status == 'ACCEPTED').count(),
            'cancelled': BatchRequest.query.filter(BatchRequest.status == 'CANCELLED').count(),
            'failed': BatchRequest.query.filter(BatchRequest.status == 'FAILED').count(),
            'success': BatchRequest.query.filter(BatchRequest.status == 'SUCCESS').count(),
        },
        'janitor': {
            'batches_finalized': len(sweep.get('batches_finalized') or []),
            'tasks_reaped': len(sweep.get('tasks_reaped') or []),
            'stale_after_seconds': app.config.get('TASK_STALE_AFTER_SECONDS', 21600),
        },
    })


@app.route('/api/provision_limits', methods=['GET', 'OPTIONS'])
@login_or_api_token_required
@requires('task.view')
def api_provision_limits():
    """Return resource ceilings, remaining daily/batch quota, and storage status."""
    if request.method == 'OPTIONS':
        return ('', 204)
    template_vmid = (request.args.get('template_vmid') or '').strip() or None
    remote_id = (request.args.get('remote_id') or '').strip() or None
    family = 'win11'
    from app.remotes import attach_pve_override
    data = {}
    if template_vmid:
        data['template_vmid'] = template_vmid
    if remote_id:
        data['remote_id'] = remote_id
    try:
        if data:
            ok, err = resolve_pve_remote(data, _json_field_error)
            if not ok:
                snap = provision_limits_snapshot(family='win11', template_vmid=None)
                snap['warning'] = 'Could not resolve remote; showing default Win11 caps only.'
                return jsonify(snap)
            try:
                pve_override = attach_pve_override(data)
            except ValueError:
                pve_override = None
            with use_pve_override(pve_override):
                if template_vmid:
                    family = classify_windows_guest_family(template_vmid)
                return jsonify(
                    provision_limits_snapshot(family=family, template_vmid=template_vmid)
                )
    except Exception as e:
        logging.warning('provision_limits failed (%s)', type(e).__name__)
        snap = provision_limits_snapshot(family='win11', template_vmid=None)
        snap['warning'] = 'Could not query provisioning limits; showing defaults.'
        return jsonify(snap)
    return jsonify(provision_limits_snapshot(family='win11', template_vmid=None))


@app.route('/api/templates/<int:vmid>/disks', methods=['GET', 'OPTIONS'])
@login_or_api_token_required
@requires('template.view')
def api_template_disks(vmid):
    """Inventory bus disks on a template for the Configure disks planner."""
    if request.method == 'OPTIONS':
        return ('', 204)
    remote_id = (request.args.get('remote_id') or '').strip() or None
    data = {'template_vmid': vmid}
    if remote_id:
        data['remote_id'] = remote_id
    ok, err = resolve_pve_remote(data, _json_field_error)
    if not ok:
        return err
    try:
        pve_override = attach_pve_override(data)
    except ValueError as e:
        return _json_field_error(str(e), remote_id=str(e))
    try:
        with use_pve_override(pve_override):
            if not is_proxmox_template(vmid):
                return _json_field_error(
                    f'VM {vmid} is not a Proxmox template.',
                    template_vmid=f'VM {vmid} is not a template.',
                )
            return jsonify(inventory_vm_disks(vmid))
    except ProxmoxUnavailableError:
        raise
    except Exception as e:
        # Log only safe scalars — CodeQL treats path params / exception text as
        # user-controlled for py/log-injection even after string scrubbing.
        logging.warning(
            'template disks inventory failed for vmid=%d (%s)',
            int(vmid),
            type(e).__name__,
        )
        return _json_field_error(
            f'Could not inventory disks for template {int(vmid)}.',
            template_vmid=public_error_text(e, fallback='Disk inventory failed.'),
        )


@app.route('/workflow/<task_id>')
@login_required
@requires('task.view')
def workflow(task_id):
    task = Task.query.get(task_id)
    return render_template('workflow.html', task_id=task_id, task=task)

def _preset_choice(family):
    """The presets this user may pick on the form, and whether they have to pick one."""
    allowed = extensions.presets_allowed(current_principal(), family)
    rows = presets.presets(family) if can('spec.view') else []
    return {
        'specs': [s for s in rows if allowed is None or s.id in allowed],
        'preset_required': allowed is not None,
    }


@app.route('/sysprep_form', methods=['GET', 'POST'])
@login_required
@requires('task.start')
def sysprep_form():
    """Golden-image path: Windows template → clone → Sysprep (VMware-style)."""
    if request.method == 'GET':
        template_vmid = request.args.get('template_vmid')
    else:
        template_vmid = request.form.get('template_vmid')
    rejected = _reject_non_sysprep_template(template_vmid)
    if rejected:
        return rejected
    remote_id = (request.values.get('remote_id') or request.args.get('remote_id') or '').strip()
    bridges = get_network_bridges()
    return render_template(
        'sysprep_form.html',
        template_vmid=template_vmid,
        bridges=bridges,
        primary_bridge=app.config.get('PRIMARY_BRIDGE') or 'vmbr0',
        domain_profiles=sanitized_domain_profiles(),
        profiles_enabled=domain_profiles.enabled(),
        profiles_ignored=domain_profiles.ignored(),
        remote_id=remote_id,
        timezones=WINDOWS_TIMEZONES,
        locales=WINDOWS_LOCALES,
        default_timezone=DEFAULT_TIMEZONE,
        default_locale=DEFAULT_LOCALE,
        default_workgroup=DEFAULT_WORKGROUP,
        **_preset_choice(presets.WINDOWS),
        workflow_flags={
            'odj': extensions.offline_join_enabled(),
            'odj_required': bool(app.config.get('DOMAIN_JOIN_REQUIRE_OFFLINE')),
            'appx_guard': bool(app.config.get('SYSPREP_APPX_GUARD', True)),
            'readiness': (app.config.get('SYSPREP_READINESS') or 'probe'),
            'restart_if_pending': bool(app.config.get('SYSPREP_RESTART_IF_PENDING', True)),
            'file_delivery': app.config.get('WINDOWS_FILE_DELIVERY') or 'agent',
            'cd_available': bool(app.config.get('WINDOWS_FILES_STORAGE')),
        },
    )


@app.route('/linux_form', methods=['GET', 'POST'])
@login_required
@requires('task.start')
def linux_form():
    """Linux golden-image path: template → clone → Proxmox cloud-init."""
    if request.method == 'GET':
        template_vmid = request.args.get('template_vmid')
    else:
        template_vmid = request.form.get('template_vmid')
    rejected = _reject_non_linux_template(template_vmid)
    if rejected:
        return rejected
    remote_id = (request.values.get('remote_id') or request.args.get('remote_id') or '').strip()
    bridges = get_network_bridges()
    return render_template(
        'linux_form.html',
        template_vmid=template_vmid,
        bridges=bridges,
        primary_bridge=app.config.get('PRIMARY_BRIDGE') or 'vmbr0',
        remote_id=remote_id,
        **_preset_choice(presets.LINUX),
    )

@app.route('/start_sysprep_workflow', methods=['POST'])
@csrf.exempt
@login_or_api_token_required
@with_session_csrf
@requires('task.start')
@start_claims.releases_start_claim
def start_sysprep_workflow():
    data = request.json or {}
    request_id, err = _single_start_request_id(data)
    if err:
        return err
    change_ref, err = _change_ref_from_request(data)
    if err:
        return err
    dry_run = _dry_run_requested(data)
    callback_url, err = _callback_url_from_request(data)
    if err:
        return err

    def find_replay():
        return _single_start_replay(request_id, 'Sysprep Workflow', change_ref, dry_run)

    replay = _replay_or_claim(start_claims.SINGLE, request_id, find_replay, dry_run)
    if replay:
        return replay
    ok, err = resolve_spec_from_request(data)
    if not ok:
        msg, fields = err
        return _json_field_error(msg, **fields)
    ok, err = resolve_domain_join_from_request(data)
    if not ok:
        return err
    ok, err = resolve_pve_remote(data, _json_field_error)
    if not ok:
        return err

    template_vmid = data.get('template_vmid')
    if not template_vmid:
        return _json_field_error('template_vmid is required.', template_vmid='Required.')
    err = _resolve_file_delivery(data)
    if err:
        return err
    try:
        resolve_admin_password(data)
    except ValidationError as e:
        msg = public_error_text(e)
        return _json_field_error(msg, administrator_password=msg)
    try:
        validate_local_admin(data)
    except ValidationError as e:
        msg = public_error_text(e)
        return _json_field_error(msg, local_admin_user=msg)

    # Validate template with resolved remotes, but never enqueue PVE secrets.
    from app.remotes import attach_pve_override
    try:
        pve_override = attach_pve_override(data)
    except ValueError as e:
        msg = public_error_text(e, fallback='Invalid remote.')
        return _json_field_error(msg, remote_id=msg)
    with use_pve_override(pve_override):
        try:
            require_sysprep_template(template_vmid)
        except ValueError as e:
            return jsonify({'error': public_error_text(e, fallback='Invalid template.')}), 400
        err = _resolve_pool(data)
        if err:
            return err
        ok_admit, admit_result, _family, _caps = _admit_resource_and_quota(
            data, template_vmid, extra_items=1
        )
        if not ok_admit:
            return admit_result
        warnings = admit_result
        try:
            from app.domain_preflight import check_domain_join_preflight
            host_warn = check_domain_join_preflight(data)
            if host_warn:
                warnings = list(warnings or [])
                warnings.append(host_warn)
            _admit_domain_directory_checks(data)
        except ValidationError as e:
            return _json_field_error(public_error_text(e), dns_servers=public_error_text(e))
        family = classify_windows_guest_family(template_vmid)
        if _as_request_bool(data.get('manage_disks')) and family != 'server':
            return _json_field_error(
                'manage_disks / Configure disks is only available for Windows Server '
                'templates. Windows 11 keeps a flat disk layout.',
                manage_disks='Not allowed for Win11.',
            )

    # API / PDM clients may omit bridge; default to the configured primary bridge.
    if not (data.get('bridge') or '').strip():
        data['bridge'] = app.config.get('PRIMARY_BRIDGE') or 'vmbr0'

    # Celery payload must not carry server-side PVE credentials.
    data.pop('_pve', None)

    if dry_run:
        return _dry_run_response(
            'Sysprep Workflow', data, request_id, change_ref, warnings, family=family,
            callback_host=_callback_host(callback_url),
        )

    task_id = str(uuid.uuid4())
    vm_uuid = str(uuid.uuid4())
    hostname = data.get('hostname')

    task = Task(
        id=task_id,
        name='Sysprep Workflow',
        description=f'Starting Sysprep workflow for {hostname}',
        vm_uuid=vm_uuid,
        hostname=(hostname or None),
        template_vmid=int(data['template_vmid']) if str(data.get('template_vmid', '')).isdigit() else None,
        remote_id=(data.get('remote_id') or None),
        request_id=request_id,
        change_ref=change_ref,
        callback_url=callback_url,
        submitter=_request_submitter(),
        options_json=options_to_json(data),
    )
    if not start_claims.consume():
        db.session.rollback()
        return find_replay() or _start_in_progress()
    db.session.add(task)
    db.session.commit()

    try:
        stash_task_secrets(task_id, data)
    except RuntimeError as e:
        task.status = 'FAILURE'
        task.message = str(e)
        task.error_code = 'secrets_stash'
        task.error_details = str(e)
        db.session.commit()
        return jsonify({'error': str(e), 'task_id': task_id}), 503

    sysprep_workflow_task.apply_async(
        args=(task_id, data),
        queue='clone_queue',
    )

    resp = {'task_id': task_id}
    if request_id:
        resp['request_id'] = request_id
        resp['idempotent_replay'] = False
    if change_ref:
        resp['change_ref'] = change_ref
    if warnings:
        resp['warnings'] = warnings
    return jsonify(resp)


@app.route('/start_appliance_workflow', methods=['POST'])
@csrf.exempt
@login_or_api_token_required
@with_session_csrf
@requires('task.start')
def start_appliance_workflow():
    """Clone an OPNsense template onto an untagged WAN NIC and an untagged LAN NIC."""
    data = request.json or {}
    change_ref, err = _change_ref_from_request(data)
    if err:
        return err
    dry_run = _dry_run_requested(data)
    callback_url, err = _callback_url_from_request(data)
    if err:
        return err
    ok, err = resolve_spec_from_request(data, 'appliance')
    if not ok:
        msg, fields = err
        return _json_field_error(msg, **fields)
    data['os_family'] = 'appliance'
    ok, err = resolve_pve_remote(data, _json_field_error)
    if not ok:
        return err

    template_vmid = data.get('template_vmid')
    if not template_vmid:
        return _json_field_error('template_vmid is required.', template_vmid='Required.')

    from app.appliance import prepare_appliance_payload
    from app.remotes import attach_pve_override

    try:
        pve_override = attach_pve_override(data)
    except ValueError as e:
        msg = public_error_text(e, fallback='Invalid remote.')
        return _json_field_error(msg, remote_id=msg)
    with use_pve_override(pve_override):
        try:
            if not is_proxmox_template(template_vmid):
                raise ValueError('The firewall source must be a template.')
        except ValueError as e:
            return _json_field_error(public_error_text(e, fallback='Invalid appliance request.'))
        err = _resolve_pool(data)
        if err:
            return err
        try:
            prepare_appliance_payload(data)
            validate_resource_caps(data, 'linux')
            check_daily_quota(extra_items=1)
            _level, storage = check_storage_for_template(template_vmid)
        except (ValidationError, ValueError) as e:
            return _json_field_error(public_error_text(e, fallback='Invalid appliance request.'))
        warnings = []
        if storage and storage.get('level') == 'warn' and storage.get('message'):
            warnings.append(storage['message'])

    data.pop('_pve', None)
    if dry_run:
        return _dry_run_response(
            'Appliance Workflow', data, None, change_ref, warnings,
            callback_host=_callback_host(callback_url),
        )
    task_id = str(uuid.uuid4())
    hostname = data.get('hostname')
    task = Task(
        id=task_id,
        name='Appliance Workflow',
        description=f'Starting appliance workflow for {hostname}',
        vm_uuid=str(uuid.uuid4()),
        hostname=(hostname or None),
        template_vmid=int(data['template_vmid']) if str(data.get('template_vmid', '')).isdigit() else None,
        remote_id=(data.get('remote_id') or None),
        change_ref=change_ref,
        callback_url=callback_url,
        submitter=_request_submitter(),
        options_json=options_to_json(data),
    )
    db.session.add(task)
    db.session.commit()
    appliance_workflow_task.apply_async(args=(task_id, data), queue='clone_queue')
    resp = {'task_id': task_id}
    if change_ref:
        resp['change_ref'] = change_ref
    if warnings:
        resp['warnings'] = warnings
    return jsonify(resp)


@app.route('/start_linux_cloudinit_workflow', methods=['POST'])
@csrf.exempt
@login_or_api_token_required
@with_session_csrf
@requires('task.start')
@start_claims.releases_start_claim
def start_linux_cloudinit_workflow():
    """Clone a Linux template and customize via Proxmox cloud-init + QGA verify."""
    data = request.json or {}
    request_id, err = _single_start_request_id(data)
    if err:
        return err
    change_ref, err = _change_ref_from_request(data)
    if err:
        return err
    dry_run = _dry_run_requested(data)
    callback_url, err = _callback_url_from_request(data)
    if err:
        return err

    def find_replay():
        return _single_start_replay(request_id, 'Linux Cloud-Init Workflow', change_ref, dry_run)

    replay = _replay_or_claim(start_claims.SINGLE, request_id, find_replay, dry_run)
    if replay:
        return replay
    ok, err = resolve_spec_from_request(data, presets.LINUX)
    if not ok:
        msg, fields = err
        return _json_field_error(msg, **fields)
    data['os_family'] = 'linux'
    ok, err = resolve_pve_remote(data, _json_field_error)
    if not ok:
        return err

    template_vmid = data.get('template_vmid')
    if not template_vmid:
        return _json_field_error('template_vmid is required.', template_vmid='Required.')

    from app.remotes import attach_pve_override
    from app.linux_cloudinit import prepare_linux_payload

    try:
        pve_override = attach_pve_override(data)
    except ValueError as e:
        msg = public_error_text(e, fallback='Invalid remote.')
        return _json_field_error(msg, remote_id=msg)
    with use_pve_override(pve_override):
        try:
            require_linux_template(template_vmid)
        except ValueError as e:
            return jsonify({'error': public_error_text(e, fallback='Invalid template.')}), 400
        err = _resolve_pool(data)
        if err:
            return err
        try:
            prepare_linux_payload(data)
            caps = validate_resource_caps(data, 'linux')
            check_daily_quota(extra_items=1)
            _level, storage = check_storage_for_template(template_vmid)
        except ValidationError as e:
            return _json_field_error(public_error_text(e))
        warnings = []
        if storage and storage.get('level') == 'warn' and storage.get('message'):
            warnings.append(storage['message'])

    if not (data.get('bridge') or '').strip():
        data['bridge'] = app.config.get('PRIMARY_BRIDGE') or 'vmbr0'

    data.pop('_pve', None)

    if dry_run:
        return _dry_run_response(
            'Linux Cloud-Init Workflow', data, request_id, change_ref, warnings,
            caps={'family': caps.get('family')} if caps else None,
            callback_host=_callback_host(callback_url),
        )

    task_id = str(uuid.uuid4())
    vm_uuid = str(uuid.uuid4())
    hostname = data.get('hostname')

    task = Task(
        id=task_id,
        name='Linux Cloud-Init Workflow',
        description=f'Starting Linux cloud-init workflow for {hostname}',
        vm_uuid=vm_uuid,
        hostname=(hostname or None),
        template_vmid=int(data['template_vmid']) if str(data.get('template_vmid', '')).isdigit() else None,
        remote_id=(data.get('remote_id') or None),
        request_id=request_id,
        change_ref=change_ref,
        callback_url=callback_url,
        submitter=_request_submitter(),
        options_json=options_to_json(data),
    )
    if not start_claims.consume():
        db.session.rollback()
        return find_replay() or _start_in_progress()
    db.session.add(task)
    db.session.commit()

    try:
        stash_task_secrets(task_id, data)
    except RuntimeError as e:
        task.status = 'FAILURE'
        task.message = str(e)
        task.error_code = 'secrets_stash'
        task.error_details = str(e)
        db.session.commit()
        return jsonify({'error': str(e), 'task_id': task_id}), 503

    linux_cloudinit_workflow_task.apply_async(
        args=(task_id, data),
        queue='clone_queue',
    )

    resp = {'task_id': task_id}
    if request_id:
        resp['request_id'] = request_id
        resp['idempotent_replay'] = False
    if change_ref:
        resp['change_ref'] = change_ref
    if warnings:
        resp['warnings'] = warnings
    if caps:
        resp['caps'] = {'family': caps.get('family')}
    return jsonify(resp)


def _bulk_item_admit(shared, item):
    """Check one bulk item. Returns ``(data, None)`` or ``(None, reason)``.

    Shared by real starts and dry runs, so a dry run rejects exactly the items
    a real start would.
    """
    from app.remotes import attach_pve_override

    data = presets.bulk_row(shared, item)
    err = _resolve_file_delivery(data)
    if err:
        return None, _error_text(err)
    if not (data.get('hostname') or '').strip():
        return None, 'hostname is required.'
    ok, err = resolve_domain_join_from_request(data, apply_network=False)
    if not ok:
        return None, _error_text(err)
    try:
        _admit_domain_directory_checks(data)
    except ValidationError as e:
        return None, public_error_text(e)
    ok, err = resolve_pve_remote(data, _json_field_error)
    if not ok:
        return None, _error_text(err)
    tvmid = data.get('template_vmid')
    if not tvmid:
        return None, 'template_vmid is required.'
    try:
        pve_override = attach_pve_override(data)
    except ValueError as e:
        return None, public_error_text(e, fallback='Invalid remote.')
    with use_pve_override(pve_override):
        try:
            require_sysprep_template(tvmid)
        except ValueError as e:
            return None, public_error_text(e, fallback='Invalid template.')
        err = _resolve_pool(data)
        if err:
            return None, _error_text(err)
    if not (data.get('bridge') or '').strip():
        data['bridge'] = app.config.get('PRIMARY_BRIDGE') or 'vmbr0'
    data.pop('_pve', None)
    return data, None


@app.route('/start_sysprep_bulk_workflow', methods=['POST'])
@csrf.exempt
@login_or_api_token_required
@with_session_csrf
@requires('task.start')
@start_claims.releases_start_claim
def start_sysprep_bulk_workflow():
    payload = request.json or {}
    shared = dict(payload.get('shared') or {})
    items = payload.get('items') or []
    if not isinstance(items, list) or not items:
        return _json_field_error('items is required and must be a non-empty array.', items='Required.')
    for key, where in (
        ('change_ref', 'or in X-Change-Ref'),
        ('dry_run', 'or as ?dry_run=true'),
        ('callback_url', ''),
    ):
        if key in shared or any(isinstance(i, dict) and key in i for i in items):
            msg = f'{key} applies to the whole batch: send it at the top level {where}'.rstrip() + '.'
            return _json_field_error(msg, **{key: msg})
    for key in ('local_admin_user', 'local_admin_password'):
        if any(isinstance(i, dict) and not is_blank(i.get(key)) for i in (shared, *items)):
            return _json_field_error(f'{key} is only available for single starts.', **{key: 'Not available for bulk.'})
    change_ref, err = _change_ref_from_request(payload)
    if err:
        return err
    dry_run = _dry_run_requested(payload)
    callback_url, err = _callback_url_from_request(payload)
    if err:
        return err
    # Fill the shared values from the preset (request values still win).
    ok, err = resolve_spec_from_request(shared, items=items)
    if not ok:
        msg, fields = err
        return _json_field_error(msg, **fields)
    # Bulk is Win11 single-NIC only — reject multi-NIC layouts.
    if isinstance(shared.get('nics'), list) and len(shared.get('nics')) > 1:
        return _json_field_error(
            'Bulk provisioning supports a single NIC only (Windows 11).',
            nics='Multi-NIC is not available for bulk.',
        )
    max_items = app.config.get('BULK_MAX_ITEMS', 10)
    if len(items) > max_items:
        return _json_field_error(
            f'Batch exceeds max items ({max_items}). {PVE_ADMIN_HINT}',
            items=f'Max {max_items}.',
        )

    network_mode = (shared.get('network_mode') or 'static').strip().lower()
    try:
        validate_bulk_items(items, network_mode=network_mode)
    except ValidationError as e:
        msg = public_error_text(e, fallback='Invalid bulk items.')
        return _json_field_error(msg, items=msg)
    try:
        resolve_admin_password(shared)
    except ValidationError as e:
        msg = public_error_text(e)
        return _json_field_error(msg, administrator_password=msg)

    supplied_request_id = (request.headers.get('Idempotency-Key') or payload.get('request_id') or '').strip()
    request_id = (
        request.headers.get('Idempotency-Key')
        or payload.get('request_id')
        or str(uuid.uuid4())
    ).strip()
    if not request_id:
        request_id = str(uuid.uuid4())

    def find_replay():
        return _batch_replay(request_id, change_ref, dry_run)

    # A generated key cannot be repeated, so only a supplied one is claimed.
    replay = _replay_or_claim(start_claims.BATCH, supplied_request_id, find_replay, dry_run)
    if replay:
        return replay

    template_vmid = shared.get('template_vmid')
    remote_id = (shared.get('remote_id') or '').strip() or None
    ok, details = _bulk_admission_ok(remote_id)
    if not ok:
        return _json_field_error(details[0], **details[1])

    # Shared resource/quota/storage admit (uses shared payload + template).
    from app.remotes import attach_pve_override
    try:
        pve_override_shared = attach_pve_override(dict(shared))
    except ValueError as e:
        msg = public_error_text(e, fallback='Invalid remote.')
        return _json_field_error(msg, remote_id=msg)
    warnings = []
    with use_pve_override(pve_override_shared):
        if template_vmid:
            try:
                require_sysprep_template(template_vmid)
            except ValueError as e:
                return jsonify({'error': public_error_text(e, fallback='Invalid template.')}), 400
            family = classify_windows_guest_family(template_vmid)
            if family != 'win11':
                return _json_field_error(
                    'Bulk/batch provisioning is only available for Windows 11 '
                    'templates (tag windows11). Windows Server templates must use '
                    'single Customize. ' + PVE_ADMIN_HINT,
                    template_vmid='Bulk not allowed for Server templates.',
                )
            if _as_request_bool(shared.get('manage_disks')):
                return _json_field_error(
                    'manage_disks / Configure disks is not available for Windows 11 '
                    'bulk provisioning (flat disk layout).',
                    manage_disks='Not allowed for Win11.',
                )
            ok_admit, admit_result, _family, _caps = _admit_resource_and_quota(
                shared, template_vmid, extra_items=len(items)
            )
            if not ok_admit:
                return admit_result
            warnings = admit_result
            # Resolve join credentials on shared first (no profile DNS/VLAN fill)
            # so domain preflight can use domain_name when dns_servers is blank.
            ok, err = resolve_domain_join_from_request(
                shared, apply_network=False,
                check_dns=any(is_blank(item.get('dns_servers')) for item in items))
            if not ok:
                return err
            try:
                from app.domain_preflight import check_domain_join_preflight
                host_warn = check_domain_join_preflight(shared)
                if host_warn:
                    warnings = list(warnings or [])
                    warnings.append(host_warn)
                _admit_domain_directory_checks(shared)
            except ValidationError as e:
                return _json_field_error(public_error_text(e), dns_servers=public_error_text(e))
        if any(is_blank(item.get('pool')) for item in items):
            # Items without their own pool share this one, so refuse the whole batch.
            err = _resolve_pool(shared)
            if err:
                return err

    if dry_run:
        results = []
        for idx, item in enumerate(items, start=1):
            data, reason = _bulk_item_admit(shared, item)
            row = {'sequence_no': idx, 'hostname': (item or {}).get('hostname') or None}
            if reason:
                row.update({'would_start': False, 'error': reason})
            else:
                row.update({'would_start': True, 'options': build_task_options(data)})
            results.append(row)
        accepted_count = sum(1 for r in results if r['would_start'])
        resp = {
            'dry_run': True,
            'would_start': accepted_count > 0,
            'workflow': 'Sysprep Workflow',
            'change_ref': change_ref,
            'accepted_count': accepted_count,
            'rejected_count': len(results) - accepted_count,
            'items': results,
        }
        if supplied_request_id:
            resp['request_id'] = request_id
        if callback_url:
            resp['callback_host'] = _callback_host(callback_url)
        if warnings:
            resp['warnings'] = warnings
        return jsonify(resp), 200

    # Check every item before writing: these checks use the network, and an open
    # write transaction would lock out other starts on SQLite.
    admitted = [_bulk_item_admit(shared, item) for item in items]

    if not start_claims.consume():
        db.session.rollback()
        return find_replay() or _start_in_progress()
    batch_id = str(uuid.uuid4())
    batch = BatchRequest(
        id=batch_id,
        request_id=request_id,
        change_ref=change_ref,
        status='RUNNING',
        submitted_by=_request_submitter(),
        remote_id=remote_id,
        template_vmid=int(template_vmid) if str(template_vmid or '').isdigit() else None,
        total_items=len(items),
        message='Batch accepted.',
    )
    db.session.add(batch)
    db.session.flush()

    accepted = 0
    rejected = 0
    task_refs = []

    for idx, (data, reason) in enumerate(admitted, start=1):
        if reason:
            rejected += 1
            continue

        task_id = str(uuid.uuid4())
        vm_uuid = str(uuid.uuid4())
        hostname = data.get('hostname')
        task = Task(
            id=task_id,
            name='Sysprep Workflow',
            description=f'Batch {batch_id} item {idx}: {hostname}',
            vm_uuid=vm_uuid,
            hostname=(hostname or None),
            template_vmid=int(data['template_vmid']) if str(data.get('template_vmid', '')).isdigit() else None,
            remote_id=(data.get('remote_id') or None),
            batch_id=batch_id,
            request_id=request_id,
            change_ref=change_ref,
            callback_url=callback_url,
            sequence_no=idx,
            submitter=batch.submitted_by,
            options_json=options_to_json(data),
        )
        db.session.add(task)
        accepted += 1
        task_refs.append((task_id, data))

    batch.accepted_items = accepted
    batch.rejected_items = rejected
    batch.status = 'RUNNING' if accepted else 'FAILED'
    if not accepted:
        batch.message = 'No valid items were accepted from this batch.'
    db.session.commit()

    enqueued_ids = []
    stash_failures = []
    for task_id, data in task_refs:
        try:
            stash_task_secrets(task_id, data)
        except RuntimeError as e:
            task = Task.query.get(task_id)
            if task:
                task.status = 'FAILURE'
                task.message = str(e)
                task.error_code = 'secrets_stash'
                task.error_details = str(e)
                db.session.commit()
            stash_failures.append(task_id)
            continue
        sysprep_workflow_task.apply_async(
            args=(task_id, data),
            queue='clone_queue',
        )
        enqueued_ids.append(task_id)

    if stash_failures and not enqueued_ids:
        batch.status = 'FAILED'
        batch.message = 'Could not stash task secrets; no jobs were started.'
        db.session.commit()
        return jsonify({
            'batch_id': batch_id,
            'request_id': request_id,
            'accepted_count': 0,
            'rejected_count': rejected + len(stash_failures),
            'task_ids': [],
            'error': 'Unable to stash task secrets securely.',
            'idempotent_replay': False,
        }), 503

    resp = {
        'batch_id': batch_id,
        'request_id': request_id,
        'change_ref': change_ref,
        'accepted_count': len(enqueued_ids),
        'rejected_count': rejected + len(stash_failures),
        'task_ids': enqueued_ids,
        'idempotent_replay': False,
    }
    if warnings:
        resp['warnings'] = warnings
    return jsonify(resp), 200


@app.route('/api/batches', methods=['GET', 'OPTIONS'])
@login_or_api_token_required
@requires('task.view')
def api_list_batches():
    if request.method == 'OPTIONS':
        return ('', 204)
    try:
        limit = min(max(int(request.args.get('limit') or 100), 1), 500)
    except ValueError:
        limit = 100
    try:
        offset = max(int(request.args.get('offset') or 0), 0)
    except ValueError:
        offset = 0
    status = (request.args.get('status') or '').strip()
    remote_id = (request.args.get('remote_id') or '').strip()
    change_ref = (request.args.get('change_ref') or '').strip()
    q = BatchRequest.query
    if status:
        q = q.filter(BatchRequest.status == status)
    if change_ref:
        q = q.filter(BatchRequest.change_ref == change_ref)
    if remote_id:
        q = q.filter(BatchRequest.remote_id == remote_id)
    total = q.count()
    rows = q.order_by(BatchRequest.timestamp.desc()).offset(offset).limit(limit).all()
    return jsonify({
        'batches': [_summarize_batch(b) for b in rows],
        'count': len(rows),
        'total': total,
        'limit': limit,
        'offset': offset,
    })


@app.route('/api/batches/<batch_id>', methods=['GET', 'OPTIONS'])
@login_or_api_token_required
@requires('task.view')
def api_get_batch(batch_id):
    if request.method == 'OPTIONS':
        return ('', 204)
    batch = BatchRequest.query.get(batch_id)
    if not batch:
        return jsonify({'error': 'Batch not found'}), 404
    # Heal stuck RUNNING batches whose tasks already finished.
    from app.task_janitor import finalize_batch_if_done, sweep_job_ledger
    sweep_job_ledger()
    finalize_batch_if_done(batch_id)
    batch = BatchRequest.query.get(batch_id)
    tasks = (
        Task.query.filter(Task.batch_id == batch_id)
        .order_by(Task.sequence_no.asc(), Task.timestamp.asc())
        .limit(1000)
        .all()
    )
    return jsonify({
        'batch': _summarize_batch(batch),
        'tasks': [t.to_dict() for t in tasks],
    })


def _mark_cancelled(tasks):
    """Set jobs to CANCELLED; the caller commits. A worker stops at its next check."""
    for task in tasks:
        task.status = 'CANCELLED'
        task.progress = 100
        task.message = 'Cancelled by operator.'
        append_task_log(task, task.message)


def _stop_cancelled_clones(tasks):
    """Best-effort: rename, tag and stop clones that are already known. Never deletes one."""
    for task in tasks:
        if not task.result_vmid:
            continue
        try:
            override = attach_pve_override({'remote_id': task.remote_id or ''})
            with use_pve_override(override):
                if not is_same_vm(task.result_vmid, task.vm_uuid):
                    log_clone_left_alone(task, task.result_vmid)
                    continue
                mark_vm_customization_failed(task.result_vmid, hostname=task.hostname)
                try:
                    power_off_vm(task.result_vmid)
                except Exception as e:
                    app.logger.warning(
                        'Cancel stop failed for VM %s: %s', task.result_vmid, e
                    )
        except Exception as e:
            app.logger.warning(
                'Cancel mark failed for VM %s: %s', task.result_vmid, e
            )


@app.route('/api/tasks/<task_id>/cancel', methods=['POST', 'OPTIONS'])
@csrf.exempt
@login_or_api_token_required
@with_session_csrf
@requires('task.cancel')
def api_cancel_task(task_id):
    """Cancel one job, whether or not its worker is still there."""
    if request.method == 'OPTIONS':
        return ('', 204)
    task = Task.query.get(task_id)
    if not task:
        return jsonify({'error': 'Task not found'}), 404
    if not _task_is_running(task.status):
        return jsonify({
            'error': f'This job has already finished ({task.status}).',
            'status': task.status,
        }), 409
    _mark_cancelled([task])
    db.session.commit()
    _stop_cancelled_clones([task])
    if task.batch_id:
        from app.task_janitor import finalize_batch_if_done
        batch = BatchRequest.query.get(task.batch_id)
        if batch:
            batch.cancelled_items = Task.query.filter_by(
                batch_id=batch.id, status='CANCELLED').count()
            db.session.commit()
            finalize_batch_if_done(batch.id)
    return jsonify({
        'task_id': task.id,
        'status': task.status,
        'result_vmid': task.result_vmid,
    }), 200


@app.route('/api/batches/<batch_id>/cancel', methods=['POST', 'OPTIONS'])
@csrf.exempt
@login_or_api_token_required
@with_session_csrf
@requires('task.cancel')
def api_cancel_batch(batch_id):
    if request.method == 'OPTIONS':
        return ('', 204)
    batch = BatchRequest.query.get(batch_id)
    if not batch:
        return jsonify({'error': 'Batch not found'}), 404
    cancellable = (
        Task.query.filter(
            Task.batch_id == batch_id,
            Task.status.in_(('PENDING', 'STARTED', 'PROGRESS')),
        )
        .all()
    )
    _mark_cancelled(cancellable)
    batch.status = 'CANCELLED'
    batch.cancelled_items = len(cancellable)
    batch.message = 'Batch cancelled; running tasks marked cancelled best-effort.'
    db.session.commit()
    _stop_cancelled_clones(cancellable)

    return jsonify({
        'batch_id': batch_id,
        'cancelled_items': len(cancellable),
    }), 200

@app.route('/specs')
@login_required
@requires('spec.view')
def specs_page():
    rows = presets.presets()
    return render_template(
        'specs.html',
        groups=[(presets.LABELS[f], f, [r for r in rows if r.os_family == f]) for f in presets.FAMILIES],
        describe=presets.describe,
        beyond=presets.beyond_the_page,
        when=lambda row: (row.updated_at or row.timestamp).strftime('%d %b %Y, %H:%M UTC'),
    )


def _preset_form(spec, family, error='', typed=None):
    """The preset page. After a mistake it comes back with everything as typed."""
    values = spec.payload() if spec else {}
    if typed is not None:
        values = {k: v for k, v in values.items() if k not in presets.FORM_KEYS[family]}
        values.update({k: v for k, v in typed.items() if k != 'csrf_token'})
    elif spec is None and family == presets.WINDOWS:
        values = {'timezone': DEFAULT_TIMEZONE, 'locale': DEFAULT_LOCALE, 'workgroup': DEFAULT_WORKGROUP}
    if 'ram_gb' not in values and values.get('ram'):
        try:
            values['ram_gb'] = f"{int(values['ram']) / 1024:g}"
        except (TypeError, ValueError):
            values['ram_gb'] = values['ram']
    source = typed if typed is not None else {}
    return render_template(
        'spec_form.html',
        spec=spec,
        family=family,
        label=presets.LABELS[family],
        p=values,
        name=source.get('name', spec.name if spec else ''),
        description=source.get('description', (spec.description or '') if spec else ''),
        error=error,
        kept=presets.beyond_the_page(spec.payload()) if spec else [],
        timezones=WINDOWS_TIMEZONES,
        locales=WINDOWS_LOCALES,
        domain_profiles=sanitized_domain_profiles() if family == presets.WINDOWS else {},
        profiles_enabled=domain_profiles.enabled(),
    ), 400 if error else 200


def _save_preset(spec, family):
    """Store the posted preset page. Returns an error text, or ''."""
    stored = spec.payload() if spec else {}
    try:
        name = presets.check_preset_name(request.form.get('name'), spec.id if spec else None)
        description = presets.check_preset_description(request.form.get('description'))
        payload = presets.check_preset_payload(presets.payload_from_form(request.form, family, stored), family)
    except ValidationError as e:
        return public_error_text(e)
    if spec is None:
        spec = CustomizationSpec()
        db.session.add(spec)
    spec.name, spec.description = name, description
    spec.set_payload(payload)
    db.session.commit()
    return ''


@app.route('/specs/new', methods=['GET', 'POST'])
@login_required
@requires('spec.edit')
def specs_new():
    family = request.values.get('type')
    family = family if family in presets.FAMILIES else presets.WINDOWS
    if request.method == 'GET':
        return _preset_form(None, family)
    error = _save_preset(None, family)
    if error:
        return _preset_form(None, family, error, request.form)
    flash('Preset created.')
    return redirect(url_for('specs_page'))


@app.route('/specs/<int:spec_id>/edit', methods=['GET', 'POST'])
@login_required
@requires('spec.edit')
def specs_edit(spec_id):
    spec = CustomizationSpec.query.get_or_404(spec_id)
    if request.method == 'GET':
        return _preset_form(spec, spec.os_family)
    error = _save_preset(spec, spec.os_family)
    if error:
        return _preset_form(spec, spec.os_family, error, request.form)
    flash('Preset saved.')
    return redirect(url_for('specs_page'))


@app.route('/specs/<int:spec_id>/delete', methods=['POST'])
@login_required
@requires('spec.edit')
def specs_delete(spec_id):
    spec = CustomizationSpec.query.get_or_404(spec_id)
    db.session.delete(spec)
    db.session.commit()
    flash('Preset deleted.')
    return redirect(url_for('specs_page'))


@app.route('/api/domain/test_credentials', methods=['POST', 'OPTIONS'])
@csrf.exempt
@login_or_api_token_required
@with_session_csrf
@requires('domain.test')
def api_domain_test_credentials():
    """LDAP bind test for profile or manual join credentials (no clone)."""
    if request.method == 'OPTIONS':
        return '', 204
    body = request.json or {}
    data = dict(body)
    profile_name = (data.get('domain_profile') or '').strip()
    if profile_name and _as_request_bool(data.get('use_domain_profile_credentials'), True):
        profile = domain_profiles.find(profile_name)
        if not profile:
            return jsonify({
                'ok': False,
                'class': 'other',
                'result': domain_profiles.not_found(profile_name),
            }), 400
        data['domain_name'] = profile.get('domain_name')
        data['domain_username'] = profile.get('domain_username')
        data['domain_password'] = profile.get('domain_password')
        data['use_domain_profile_credentials'] = True
        # Bind/ODJ always use profile DNS (credential_dns_servers). Overwrite
        # request dns_servers on this test-only payload so a rogue listener
        # cannot be named here either.
        if profile.get('dns_servers'):
            data['dns_servers'] = profile.get('dns_servers')
        # Same as join: blank Target OU is filled from the profile when present.
        if not (data.get('domain_ou') or '').strip() and profile.get('domain_ou'):
            data['domain_ou'] = profile.get('domain_ou')
    try:
        from app.domain_credentials import (
            format_cred_probe_failure,
            host_ldap_bind,
            host_ldap_check_join_ou,
        )
        result = host_ldap_bind(data)
    except ValidationError as e:
        return jsonify({
            'ok': False,
            'class': 'other',
            'result': str(e),
            'domain': (data.get('domain_name') or '').strip() or None,
            'username': (data.get('domain_username') or '').strip() or None,
            'domain_ou': (data.get('domain_ou') or '').strip() or None,
        }), 400
    payload = {
        'ok': bool(result.get('ok')),
        'class': result.get('class'),
        'result': result.get('result'),
        'bind_target': result.get('bind_target'),
        'domain': result.get('domain'),
        'username': result.get('username'),
        'dns_servers': (data.get('dns_servers') or '').strip() or None,
        'domain_profile': profile_name or None,
        'domain_ou': (data.get('domain_ou') or '').strip() or None,
        # UI may continue after a failed host test; in-clone probe is authoritative.
        'continue_allowed': True,
    }
    if payload['ok']:
        ou_info = host_ldap_check_join_ou(data)
        payload['domain_ou'] = ou_info.get('domain_ou') or payload.get('domain_ou')
        payload['default_computer_container'] = ou_info.get(
            'default_computer_container'
        )
        if ou_info.get('warning'):
            payload['ou_warning'] = ou_info['warning']
        if ou_info.get('skipped'):
            payload['ou_skipped'] = True
        elif not ou_info.get('ok'):
            payload['ok'] = False
            payload['class'] = ou_info.get('class') or 'invalid_ou'
            payload['result'] = ou_info.get('result')
    if not payload['ok']:
        payload['message'] = format_cred_probe_failure(
            error_class=payload['class'] or 'other',
            domain=payload['domain'] or '',
            username=payload['username'] or '',
            dns_servers=payload.get('dns_servers'),
            bind_target=payload.get('bind_target'),
            result=payload.get('result'),
            domain_profile=payload.get('domain_profile'),
            domain_ou=payload.get('domain_ou'),
        )
        if payload['class'] in ('not_an_ou', 'invalid_ou', 'empty_default_container'):
            payload['advisory'] = (
                'Target OU is not a usable organizationalUnit. '
                'Windows 11 24H2/25H2 cannot join CN=Computers '
                '(NetJoin 0x2, no downlevel retry). Set a real OU=… DN. '
                'You may still submit, but domain join will fail on those builds.'
            )
        else:
            payload['advisory'] = (
                'Host credential test failed; you may still submit. '
                'This often means the GuestOS host cannot reach DNS/AD '
                '(firewall, routing, or VLAN), not only bad passwords. '
                'The in-clone probe still validates join credentials after the guest has network.'
            )
    return jsonify(payload), 200 if payload['ok'] else 400


@app.route('/api/specs', methods=['GET', 'POST', 'OPTIONS'])
@csrf.exempt
@login_or_api_token_required
@with_session_csrf
@requires({'GET': 'spec.view', 'POST': 'spec.edit'})
def api_specs():
    if request.method == 'OPTIONS':
        return '', 204
    if request.method == 'GET':
        # ``allowed``: the caller may build from it. ``preset_required``: and from nothing else.
        caller = current_principal()
        allowed = {f: extensions.presets_allowed(caller, f) for f in presets.FAMILIES}
        return jsonify({
            'specs': [{**s.to_dict(), 'allowed': allowed[s.os_family] is None or s.id in allowed[s.os_family]}
                      for s in presets.presets()],
            'preset_required': any(ids is not None for ids in allowed.values()),
        })
    body = request.json or {}
    payload = body.get('payload') or body
    try:
        if isinstance(payload, dict) and body.get('os_family'):
            payload = {**payload, 'os_family': body['os_family']}
        spec = CustomizationSpec(
            name=presets.check_preset_name(body.get('name')),
            description=presets.check_preset_description(body.get('description')),
        )
        spec.set_payload(presets.check_preset_payload(payload))
    except presets.PresetError as e:
        return _json_field_error(public_error_text(e), **{e.field or 'payload': public_error_text(e)})
    db.session.add(spec)
    db.session.commit()
    return jsonify(spec.to_dict()), 201


@app.route('/api/specs/<int:spec_id>', methods=['GET', 'PUT', 'DELETE', 'OPTIONS'])
@csrf.exempt
@login_or_api_token_required
@with_session_csrf
@requires({'GET': 'spec.view', 'PUT': 'spec.edit', 'DELETE': 'spec.edit'})
def api_spec_detail(spec_id):
    if request.method == 'OPTIONS':
        return '', 204
    spec = CustomizationSpec.query.get(spec_id)
    if not spec:
        return jsonify({'error': 'Not found.'}), 404
    if request.method == 'GET':
        return jsonify(spec.to_dict())
    if request.method == 'DELETE':
        db.session.delete(spec)
        db.session.commit()
        return jsonify({'ok': True})
    body = request.json or {}
    try:
        name = presets.check_preset_name(body['name'], spec.id) if 'name' in body else spec.name
        description = (presets.check_preset_description(body['description'])
                       if 'description' in body else spec.description)
        asked = body.get('os_family')
        payload = None
        if 'payload' in body or asked:
            payload = body['payload'] if 'payload' in body else spec.payload()
            if isinstance(payload, dict) and asked:
                payload = {**payload, 'os_family': asked}
            payload = presets.check_preset_payload(payload, spec.os_family)
    except presets.PresetError as e:
        return _json_field_error(public_error_text(e), **{e.field or 'payload': public_error_text(e)})
    spec.name, spec.description = name, description
    if payload is not None:
        spec.set_payload(payload)
    db.session.commit()
    return jsonify(spec.to_dict())


@app.route('/clone_form')
@login_required
@requires('task.start')
def clone_form():
    """Deep-link: old PDM/bookmarks land on the Clone + Sysprep wizard."""
    template_vmid = request.args.get('template_vmid')
    remote_id = (request.args.get('remote_id') or '').strip()
    return redirect(url_for(
        'sysprep_form',
        template_vmid=template_vmid,
        remote_id=remote_id or None,
    ))


@app.route('/sysprep_existing_vm_form/<vmid>')
@login_required
@requires('task.start')
def sysprep_existing_vm_form(vmid):
    """Disabled: in-place Sysprep risks production VMs. Templates → clone+Sysprep."""
    remote_id = (request.args.get('remote_id') or '').strip()
    try:
        is_template = is_proxmox_template(vmid)
    except ProxmoxUnavailableError as e:
        flash(public_error_text(e))
        return redirect(url_for('index'))
    if is_template:
        flash(
            f'VMID {vmid} is a template. Starting Clone + Sysprep '
            '(golden image → clone → customize).'
        )
        return redirect(url_for(
            'sysprep_form',
            template_vmid=vmid,
            remote_id=remote_id or None,
        ))
    flash(
        'In-place Sysprep of existing VMs is disabled to protect production guests. '
        'Use a Windows template with Clone + Sysprep.'
    )
    return redirect(url_for('index'))

@app.route('/start_sysprep_existing_vm_task', methods=['POST'])
@csrf.exempt
@login_or_api_token_required
@with_session_csrf
@requires('task.start')
def start_sysprep_existing_vm_task():
    """Always reject: in-place Sysprep of existing/production VMs is not allowed."""
    data = request.json or {}
    vmid = data.get('vmid')
    try:
        require_sysprep_existing_target(vmid or '?')
    except ValueError as e:
        return jsonify({'error': public_error_text(e, fallback='In-place Sysprep is disabled.')}), 403
    return jsonify({'error': 'In-place Sysprep is disabled.'}), 403