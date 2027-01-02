"""Celery tasks for GuestOS Sysprep and Linux cloud-init workflows."""
import logging

from celery.exceptions import SoftTimeLimitExceeded

from app import celery, app, db, job_locks
from app.models import Task, _utcnow
from app.task_janitor import finalize_batch_if_done as _finalize_batch_if_done
from app.proxmox import (
    ProxmoxUnavailableError,
    clone_vm,
    power_on_vm,
    power_off_vm,
    wait_for_guest_agent,
    run_command_in_guest,
    run_shutdown_command_in_guest,
    get_primary_mac_address,
    get_vm_nic_macs,
    use_pve_override,
    require_windows_guest,
    require_linux_guest,
    is_windows_server_template,
    reconcile_vm_disks,
    apply_cloudinit_config,
    freeze_linux_cloudinit,
    set_lifecycle_tag,
    mark_vm_customization_failed,
    is_same_vm,
)
from app.disks import prepare_disk_plan
from app.linux_cloudinit import prepare_linux_payload, clone_nic_list
from app.linux_disks import reconcile_linux_vm_disks
from app.linux_verify import verify_linux_result
from app.remotes import attach_pve_override
from app.task_secrets import load_task_secrets, scrub_workflow_secrets
from app.util import as_bool as _as_bool
from app.validators import ValidationError, validate_mac
from app.task_progress import (
    append_task_log,
    log_clone_left_alone,
    log_prepared_account,
    record_domain_join_method,
    record_host_dc_preflight,
    update_task_progress,
)
from app.sysprep_render import (
    _validate_sysprep_network,
    _prepare_domain_join,
    use_offline_join,
    _render_sysprep_files,
    _decide_skip_oobe,
    _delete_old_markers,
    _start_sysprep_from_cd,
    _write_sysprep_files,
    _ensure_server_product_key,
)
from app.sysprep_verify import (
    _parse_domain_membership,
    _domains_match,
    _read_domain_membership,
    _guest_setup_marker,
    _verify_sysprep_result,
    _verify_disks,
)
from app.guest_readiness import restart_windows_for_pending_reboot, wait_for_windows_ready
from app.appx_guard import block_store_updates, remediate_unprovisioned_apps, summarize_block
from app.setup_cd import EncryptedSetupCdFailed, SetupCd, SetupCdUnusable, wants_cd
from app.sysprep_power import (
    _guest_agent_responsive,
    _wait_for_vm_stopped,
    _wait_for_sysprep_shutdown,
    _complete_sysprep_power_cycle,
    SysprepGuestFailed,
)
import base64
import json
import time


# Re-export helpers so existing tests can monkeypatch ``app.celery_app.*``.
__all__ = [
    'update_task_progress',
    'sysprep_workflow_task',
    'sysprep_existing_vm_task',
    'linux_cloudinit_workflow_task',
    'linux_verify_task',
    '_verify_sysprep_result',
    '_verify_disks',
    '_parse_domain_membership',
    '_domains_match',
    '_read_domain_membership',
    '_guest_setup_marker',
    '_complete_sysprep_power_cycle',
    '_wait_for_sysprep_shutdown',
    '_wait_for_vm_stopped',
    '_guest_agent_responsive',
    'SysprepGuestFailed',
    '_validate_sysprep_network',
    '_prepare_domain_join',
    '_render_sysprep_files',
    '_write_sysprep_files',
    '_ensure_server_product_key',
    '_sysprep_wait_timings',
    '_linux_wait_timings',
    'sysprep_verify_task',
    '_fail_sysprep_task',
    '_abandon_cancelled_clone',
]


# Production defaults for the fixed first-boot sleep and guest-agent stability.
# Request ``fast_waits`` is honored only when TESTING or ALLOW_FAST_WAITS.
_BOOT_SETTLE_DEFAULT = 180
_AGENT_STABLE_DEFAULT = 60
_BOOT_SETTLE_FAST = 30
_AGENT_STABLE_FAST = 15


def _sysprep_wait_timings(data=None):
    """Return (boot_settle_seconds, agent_stable_seconds).

    Priority: gated ``fast_waits`` → app config env overrides → production defaults.
    """
    data = data or {}
    allow_fast = bool(app.config.get('TESTING')) or bool(app.config.get('ALLOW_FAST_WAITS'))
    if _as_bool(data.get('fast_waits')) and allow_fast:
        return _BOOT_SETTLE_FAST, _AGENT_STABLE_FAST
    boot = app.config.get('SYSPREP_BOOT_SETTLE_SECONDS')
    agent = app.config.get('SYSPREP_AGENT_STABLE_SECONDS')
    try:
        boot_settle = int(boot) if boot is not None else _BOOT_SETTLE_DEFAULT
    except (TypeError, ValueError):
        boot_settle = _BOOT_SETTLE_DEFAULT
    try:
        agent_stable = int(agent) if agent is not None else _AGENT_STABLE_DEFAULT
    except (TypeError, ValueError):
        agent_stable = _AGENT_STABLE_DEFAULT
    return max(0, boot_settle), max(0, agent_stable)


def _sysprep_readiness_mode(data=None):
    """'probe' (default) or 'fixed'; gated fast_waits keeps the old fixed path."""
    data = data or {}
    allow_fast = bool(app.config.get('TESTING')) or bool(app.config.get('ALLOW_FAST_WAITS'))
    if _as_bool(data.get('fast_waits')) and allow_fast:
        return 'fixed'
    mode = str(app.config.get('SYSPREP_READINESS') or 'probe').strip().lower()
    return mode if mode in ('probe', 'fixed') else 'probe'


def _sysprep_min_uptime(data=None):
    try:
        return max(0, int(app.config.get('SYSPREP_MIN_UPTIME_SECONDS', 60)))
    except (TypeError, ValueError):
        return 60


_LINUX_BOOT_SETTLE_DEFAULT = 45
_LINUX_AGENT_STABLE_DEFAULT = 20
_LINUX_BOOT_SETTLE_FAST = 5
_LINUX_AGENT_STABLE_FAST = 5


def _linux_wait_timings(data=None):
    """Return (boot_settle_seconds, agent_stable_seconds) for cloud-init clones."""
    data = data or {}
    allow_fast = bool(app.config.get('TESTING')) or bool(app.config.get('ALLOW_FAST_WAITS'))
    if _as_bool(data.get('fast_waits')) and allow_fast:
        return _LINUX_BOOT_SETTLE_FAST, _LINUX_AGENT_STABLE_FAST
    boot = app.config.get('LINUX_BOOT_SETTLE_SECONDS')
    agent = app.config.get('LINUX_AGENT_STABLE_SECONDS')
    try:
        boot_settle = int(boot) if boot is not None else _LINUX_BOOT_SETTLE_DEFAULT
    except (TypeError, ValueError):
        boot_settle = _LINUX_BOOT_SETTLE_DEFAULT
    try:
        agent_stable = int(agent) if agent is not None else _LINUX_AGENT_STABLE_DEFAULT
    except (TypeError, ValueError):
        agent_stable = _LINUX_AGENT_STABLE_DEFAULT
    return max(0, boot_settle), max(0, agent_stable)


def _task_cancelled(task_id):
    task = Task.query.get(task_id)
    return bool(task and task.status == 'CANCELLED')


def _mark_clone_failed(task, vmid, hostname=None, data=None, stop=False):
    """Rename/tag a job's clone on the correct PVE remote; optionally hard-stop it."""
    if not vmid:
        return
    try:
        override = attach_pve_override(data or {})
    except ValueError as e:
        app.logger.warning("Could not resolve PVE remote to mark VM %s: %s", vmid, e)
        override = None
    try:
        with use_pve_override(override):
            if not is_same_vm(vmid, task.vm_uuid):
                log_clone_left_alone(task, vmid)
                return
            ok, detail = mark_vm_customization_failed(vmid, hostname=hostname)
            app.logger.info("Failed customization mark for VM %s: %s (%s)", vmid, ok, detail)
            if stop:
                try:
                    power_off_vm(vmid)
                except Exception as e:
                    app.logger.warning("Could not stop cancelled VM %s: %s", vmid, e)
    except Exception as e:
        app.logger.warning("Could not mark failed VM %s: %s", vmid, e)


def _abandon_cancelled_clone(task_id, vmid=None, hostname=None, data=None):
    """Persist result_vmid and tag/stop a clone when the task was cancelled."""
    task = Task.query.get(task_id)
    batch_id = task.batch_id if task else None
    if task:
        if vmid is not None:
            task.result_vmid = vmid
        if task.message and 'cancel' not in (task.message or '').lower():
            task.message = f"{task.message} Clone abandoned after cancel."
        elif not task.message:
            task.message = 'Cancelled; clone abandoned (tagged failed-customization).'
        append_task_log(task, task.message)
        log_prepared_account(task, hostname)
        db.session.commit()
    if task and vmid:
        _mark_clone_failed(task, vmid, hostname=hostname or task.hostname, data=data, stop=True)
    _finalize_batch_if_done(batch_id)


def _fail_sysprep_task(task_id, message, vmid=None, hostname=None, error_code=None, data=None):
    """Mark task FAILURE and, when a clone exists, rename/tag it for analysis."""
    task = Task.query.get(task_id)
    if not task:
        return
    if task.status == 'CANCELLED':
        _abandon_cancelled_clone(task_id, vmid=vmid, hostname=hostname, data=data)
        return
    task.status = 'FAILURE'
    full = str(message or '')
    task.error_details = full
    # Short badge / list text (DB column historically VARCHAR(512)).
    task.message = full if len(full) <= 512 else (full[:509] + '...')
    append_task_log(task, full)
    log_prepared_account(task, hostname)
    if error_code:
        task.error_code = error_code
    if vmid is not None:
        task.result_vmid = vmid
    batch_id = task.batch_id
    db.session.commit()
    if vmid:
        _mark_clone_failed(task, vmid, hostname=hostname or task.hostname, data=data, stop=False)
    _finalize_batch_if_done(batch_id)


def _log_line(task_id, message):
    """Add a line to the job log without changing the job's status or message."""
    append_task_log(Task.query.get(task_id), message)
    db.session.commit()


def _record_join_method(task_id, data, method):
    """Keep the chosen AD join path on the job, for the job page and later messages."""
    from app.task_options import options_to_json

    data['domain_join_method'] = method
    task = Task.query.get(task_id)
    if task:
        task.options_json = options_to_json(data)
        record_domain_join_method(task, method)
        db.session.commit()


def _prepare_offline_join(task_id, vmid, data, hostname):
    """Prepare an offline domain join, if a provider can. Returns ``(prepared, reason)``.

    Once prepared, the join credentials are gone from ``data``, so nothing written
    into the VM after this can contain them. Preparing it also proves the account.
    """
    from app.extensions import OfflineJoinUnavailable, registry as extensions

    try:
        blob = extensions.provision_offline_join(data, hostname)
        reason = 'the worker log has the details'
    except OfflineJoinUnavailable as e:
        blob, reason = None, str(e).strip().rstrip('.') or 'no reason given'
        app.logger.warning('VM %s: offline join not prepared: %s', vmid, reason)
    if not blob:
        return False, reason
    use_offline_join(data, blob)
    _record_join_method(task_id, data, 'odj')
    return True, ''


def _give_up_setup_cd(task_id, progress, reason, *, encrypted):
    """Say why this build goes on without the setup CD. Returns the new ``use_cd``.

    An encrypted CD has no fallback: the guest agent would write the same files,
    with the passwords in them, unencrypted. The build stops instead.
    """
    if encrypted:
        raise EncryptedSetupCdFailed(
            f'The encrypted setup CD could not be used ({reason}). The build was stopped, because '
            'the guest agent would write the setup files unencrypted. Fix the cause, or start '
            'again with the guest agent selected (file_delivery "agent").')
    app.logger.warning("Task %s: setup CD not used: %s", task_id, reason)
    update_task_progress(
        task_id, progress, f"The setup CD could not be used ({reason}). Using the guest agent instead.")
    return False


def _clone_nics_arg(data):
    """Return nics list for clone_vm (bridge/vlan only), or None for single-NIC path."""
    nics = data.get('nics')
    if not isinstance(nics, list) or len(nics) <= 1:
        return None
    out = []
    for nic in nics:
        out.append({
            'bridge': nic.get('bridge') or data.get('bridge'),
            'vlan': nic.get('vlan') if nic.get('vlan') is not None else data.get('vlan'),
        })
    return out


def _attach_macs_to_nics(data, vmid):
    """Fill primary_mac_address on each nic from the live VM config."""
    macs = get_vm_nic_macs(vmid)
    nics = data.get('nics') or []
    for i, nic in enumerate(nics):
        if i < len(macs) and macs[i]:
            try:
                nic['primary_mac_address'] = validate_mac(macs[i])
            except ValidationError:
                pass
    if nics and nics[0].get('primary_mac_address'):
        data['primary_mac_address'] = nics[0]['primary_mac_address']
    elif not data.get('primary_mac_address'):
        mac = get_primary_mac_address(vmid)
        if mac:
            data['primary_mac_address'] = validate_mac(mac)


@celery.task(bind=True, soft_time_limit=14400, time_limit=14700)
def sysprep_workflow_task(self, task_id, data):
    with app.app_context():
        new_vmid = None
        data = dict(data or {})
        hostname = data.get('hostname')
        try:
            load_task_secrets(task_id, data)
            try:
                pve_override = attach_pve_override(data)
            except ValueError as e:
                _fail_sysprep_task(task_id, str(e), hostname=hostname, error_code='remote', data=data)
                return

            use_cd = wants_cd(data)
            # Leaving this block takes the CD out and deletes it, however the build ends.
            with use_pve_override(pve_override), SetupCd(
                app.config.get('WINDOWS_FILES_STORAGE'),
                log=lambda msg: _log_line(task_id, msg),
            ) as setup_cd:
                try:
                    # Again here: the job may have waited while the setting or the
                    # provider changed, and nothing is cloned yet.
                    from app.domain_preflight import check_offline_join_available
                    check_offline_join_available(data)
                except ValidationError as e:
                    _fail_sysprep_task(
                        task_id, str(e), hostname=hostname,
                        error_code='offline_join_required', data=data,
                    )
                    return
                try:
                    require_windows_guest(data['template_vmid'])
                    _validate_sysprep_network(data)
                    _prepare_domain_join(data)
                    from app.domain_preflight import check_domain_join_preflight
                    # Host DC reachability is advisory; in-clone probe is the hard gate.
                    check_domain_join_preflight(data)
                    record_host_dc_preflight(task_id, data)
                    if _as_bool(data.get('manage_disks')):
                        if not is_windows_server_template(data['template_vmid']):
                            raise ValidationError(
                                'manage_disks requires a Windows Server template '
                                '(name/tag: windowsserver2019|2022|2025, server2022, '
                                'guestos-disk, …). Windows 11 and other guests keep a '
                                'flat disk layout — omit manage_disks or retarget a '
                                'Server template.'
                            )
                        prepare_disk_plan(data)
                        from app.proxmox import classify_windows_guest_family
                        from app.provision_limits import validate_resource_caps, check_storage_for_template
                        family = classify_windows_guest_family(data['template_vmid'])
                        validate_resource_caps(data, family)
                        check_storage_for_template(data['template_vmid'])
                    else:
                        from app.proxmox import classify_windows_guest_family
                        from app.provision_limits import validate_resource_caps, check_storage_for_template
                        family = classify_windows_guest_family(data['template_vmid'])
                        validate_resource_caps(data, family)
                        check_storage_for_template(data['template_vmid'])
                except ValidationError as e:
                    _fail_sysprep_task(
                        task_id, f"Invalid sysprep input: {e}", hostname=hostname, error_code='validation', data=data
                    )
                    return
                except ValueError as e:
                    _fail_sysprep_task(task_id, str(e), hostname=hostname, error_code='validation', data=data)
                    return

                if _task_cancelled(task_id):
                    return
                update_task_progress(task_id, 10, "Cloning VM...")
                clone_result = clone_vm(
                    data['template_vmid'],
                    data['hostname'],
                    data['cores'],
                    data['ram'],
                    data['bridge'],
                    data.get('vlan'),
                    nics=_clone_nics_arg(data),
                    pool=data.get('pool'),
                )
                new_vmid = clone_result['vmid']
                update_task_progress(
                    task_id,
                    25,
                    f"VM cloned successfully. New VMID: {new_vmid}",
                    result_vmid=new_vmid,
                    vm_uuid=clone_result['uuid'],
                )

                if data.get('manage_disks'):
                    set_lifecycle_tag(new_vmid, 'lifecycle-customizing')
                    update_task_progress(task_id, 30, "Reconciling disks on Proxmox...")
                    guest_plan = reconcile_vm_disks(new_vmid, data['disks'])
                    data['disk_guest_plan'] = guest_plan
                    data['disk_plan_b64'] = base64.b64encode(
                        json.dumps(guest_plan).encode('utf-8')
                    ).decode('ascii')
                else:
                    data['disk_guest_plan'] = []
                    data['disk_plan_b64'] = ''

                if _task_cancelled(task_id):
                    _abandon_cancelled_clone(task_id, vmid=new_vmid, hostname=hostname, data=data)
                    return
                set_lifecycle_tag(new_vmid, 'lifecycle-customizing')
                update_task_progress(task_id, 35, "Generating sysprep files...")
                _attach_macs_to_nics(data, new_vmid)
                # Re-pack nics_b64 now that MACs are known.
                _validate_sysprep_network(data)
                unattended_xml, setup_ps1, setup_complete = _render_sysprep_files(data)

                if _task_cancelled(task_id):
                    _abandon_cancelled_clone(task_id, vmid=new_vmid, hostname=hostname, data=data)
                    return
                if use_cd:
                    try:
                        setup_cd.prepare(new_vmid)
                        setup_cd.arm_key()
                    except SetupCdUnusable as e:
                        use_cd = _give_up_setup_cd(task_id, 45, e, encrypted=setup_cd.encrypt)
                set_lifecycle_tag(new_vmid, 'lifecycle-booting')
                update_task_progress(task_id, 50, "Powering on VM...")
                power_on_vm(new_vmid)
                boot_settle, agent_stable = _sysprep_wait_timings(data)
                post_agent_stable = agent_stable
                if _sysprep_readiness_mode(data) == 'probe':
                    update_task_progress(task_id, 55, "Waiting for Windows to finish booting...")
                    ready_kwargs = dict(
                        timeout=1200,
                        agent_stable=min(agent_stable, 15),
                        min_uptime=_sysprep_min_uptime(data),
                        pending_grace=boot_settle,
                    )
                    ready = wait_for_windows_ready(
                        new_vmid,
                        on_progress=lambda msg: update_task_progress(task_id, 60, msg),
                        **ready_kwargs,
                    )
                    if (ready or {}).get('pending') and app.config.get(
                            'SYSPREP_RESTART_IF_PENDING', True):
                        # Once only: a reboot still pending after the grace wait is
                        # baked into the template; let it complete before Sysprep.
                        ready = restart_windows_for_pending_reboot(
                            new_vmid,
                            ready,
                            on_progress=lambda msg: update_task_progress(task_id, 62, msg),
                            **ready_kwargs,
                        )
                    post_agent_stable = min(
                        agent_stable,
                        int(app.config.get('SYSPREP_POST_AGENT_STABLE_SECONDS', 20)),
                    )
                else:
                    if boot_settle:
                        update_task_progress(
                            task_id,
                            55,
                            f"Waiting {boot_settle}s for initial OS reboots...",
                        )
                        time.sleep(boot_settle)

                    if _task_cancelled(task_id):
                        _abandon_cancelled_clone(
                            task_id, vmid=new_vmid, hostname=hostname, data=data
                        )
                        return
                    update_task_progress(
                        task_id, 60, "Waiting for QEMU Guest Agent to stabilize..."
                    )
                    wait_for_guest_agent(
                        new_vmid,
                        timeout=1200,
                        stable_for=agent_stable,
                        on_progress=lambda msg: update_task_progress(task_id, 60, msg),
                    )
                update_task_progress(task_id, 70, "QEMU Guest Agent is ready.")

                # Windows client: stop Store app updates so no user-only app
                # update lands before Sysprep (SysprepGeneralizeValidate).
                appx_guard = _as_bool(app.config.get('SYSPREP_APPX_GUARD'), True)
                if appx_guard:
                    appx_result = block_store_updates(
                        new_vmid,
                        on_progress=lambda msg: update_task_progress(task_id, 74, msg),
                    )
                    update_task_progress(task_id, 75, summarize_block(appx_result))

                if _task_cancelled(task_id):
                    _abandon_cancelled_clone(task_id, vmid=new_vmid, hostname=hostname, data=data)
                    return
                joins_domain = _as_bool(data.get('join_domain'), False)
                joins_offline = False
                if joins_domain:
                    from app.domain_guest_probe import check_domain_network_in_guest
                    from app.domain_preflight import offline_join_required
                    from app.extensions import registry as extensions
                    offline_planned = extensions.offline_join_enabled()
                    if offline_planned:
                        update_task_progress(task_id, 76, 'Checking the network path to the domain...')
                        warning = check_domain_network_in_guest(new_vmid, data)
                        if warning:
                            _log_line(task_id, warning)
                        # Last look before an account is created in AD.
                        if _task_cancelled(task_id):
                            _abandon_cancelled_clone(
                                task_id, vmid=new_vmid, hostname=hostname, data=data)
                            return
                        update_task_progress(task_id, 77, 'Preparing the offline domain join...')
                    joins_offline, reason = _prepare_offline_join(
                        task_id, new_vmid, data, hostname)
                    if not joins_offline and offline_join_required():
                        _fail_sysprep_task(
                            task_id,
                            f'The offline domain join could not be prepared: {reason}. The build was '
                            'stopped, because DOMAIN_JOIN_REQUIRE_OFFLINE keeps the join password '
                            'out of VMs.',
                            vmid=new_vmid,
                            hostname=hostname,
                            error_code='offline_join_required',
                            data=data,
                        )
                        return
                    if not joins_offline and offline_planned:
                        _log_line(
                            task_id,
                            f'The offline domain join could not be prepared: {reason}. The VM '
                            'joins with the password after its first start instead.')
                if joins_domain and not joins_offline:
                    try:
                        from app.domain_guest_probe import probe_domain_credentials_in_guest
                        probe_domain_credentials_in_guest(
                            new_vmid,
                            data,
                            on_progress=lambda msg: update_task_progress(task_id, 77, msg),
                        )
                    except ValidationError as e:
                        _fail_sysprep_task(
                            task_id,
                            str(e),
                            vmid=new_vmid,
                            hostname=hostname,
                            error_code='domain_cred_probe',
                            data=data,
                        )
                        return
                set_lifecycle_tag(new_vmid, 'lifecycle-customizing')
                update_task_progress(task_id, 80, "Resolving product key and writing sysprep files...")
                if joins_domain and not joins_offline:
                    _record_join_method(task_id, data, 'add-computer')
                _ensure_server_product_key(data, new_vmid)
                if _decide_skip_oobe(data, new_vmid):
                    update_task_progress(
                        task_id, 81, "Windows first start (OOBE) will be skipped.")
                # Re-render after MAC attach + optional Server GVLK injection.
                unattended_xml, setup_ps1, setup_complete = _render_sysprep_files(data)
                _delete_old_markers(new_vmid)
                if use_cd:
                    update_task_progress(task_id, 82, "Setup files: putting them on a CD for this VM...")
                    try:
                        _start_sysprep_from_cd(
                            setup_cd, unattended_xml, setup_ps1, setup_complete, data=data,
                            on_progress=lambda msg: update_task_progress(task_id, 84, msg),
                        )
                        update_task_progress(
                            task_id, 85, "Setup files: delivered on a CD, which started Sysprep.")
                    except SetupCdUnusable as e:
                        use_cd = _give_up_setup_cd(task_id, 82, e, encrypted=setup_cd.encrypt)
                if not use_cd:
                    _write_sysprep_files(
                        new_vmid, unattended_xml, setup_ps1, setup_complete, data=data
                    )
                    update_task_progress(
                        task_id, 85, "Setup files: written through the guest agent.")

                if _task_cancelled(task_id):
                    _abandon_cancelled_clone(task_id, vmid=new_vmid, hostname=hostname, data=data)
                    return
                set_lifecycle_tag(new_vmid, 'lifecycle-sysprep')
                update_task_progress(task_id, 88, "Running Sysprep...")
                sysprep_command = (
                    r'cmd.exe /c "C:\Windows\System32\Sysprep\sysprep.exe '
                    r'/generalize /oobe /shutdown '
                    r'/unattend:C:\Windows\System32\Sysprep\unattended.xml"'
                )
                logging.info(
                    'VM %s [sysprep]: starting sysprep.exe /generalize /oobe /shutdown',
                    new_vmid,
                )
                if use_cd:
                    logging.info('VM %s [sysprep]: started from the setup CD', new_vmid)
                else:
                    run_shutdown_command_in_guest(new_vmid, sysprep_command)
                    logging.info(
                        'VM %s [sysprep]: sysprep command accepted by guest agent',
                        new_vmid,
                    )

                power_ok = None
                sysprep_failure = None
                for sysprep_attempt in (1, 2):
                    try:
                        power_ok = _complete_sysprep_power_cycle(
                            task_id, new_vmid, progress_base=92, agent_stable_for=post_agent_stable,
                            before_power_on=setup_cd.remove,
                        )
                        sysprep_failure = None
                        break
                    except SysprepGuestFailed as e:
                        sysprep_failure = e
                        if sysprep_attempt > 1 or not appx_guard:
                            break
                        # Once: remove exactly the user-only Store apps Sysprep
                        # named (0x80073cf2), then run Sysprep again.
                        _pkgs, removed, failed = remediate_unprovisioned_apps(
                            new_vmid,
                            str(e),
                            on_progress=lambda msg: update_task_progress(task_id, 90, msg),
                        )
                        if not removed:
                            break
                        update_task_progress(
                            task_id,
                            90,
                            f"Removed {len(removed)} user-only Store app(s): "
                            + ', '.join(removed[:5])
                            + (f"; {len(failed)} could not be removed" if failed else '')
                            + '. Running Sysprep again...',
                        )
                        run_shutdown_command_in_guest(new_vmid, sysprep_command)
                if sysprep_failure is not None:
                    _fail_sysprep_task(
                        task_id,
                        str(sysprep_failure),
                        vmid=new_vmid,
                        hostname=hostname,
                        error_code='sysprep_guest_failed',
                        data=data,
                    )
                    return
                if not power_ok:
                    _fail_sysprep_task(
                        task_id,
                        "Timed out waiting for the VM to shut down (or reboot) after Sysprep.",
                        vmid=new_vmid,
                        hostname=hostname,
                        error_code='sysprep_timeout',
                        data=data,
                    )
                    return

                if _task_cancelled(task_id):
                    _abandon_cancelled_clone(task_id, vmid=new_vmid, hostname=hostname, data=data)
                    return
                set_lifecycle_tag(new_vmid, 'lifecycle-verifying')
                update_task_progress(task_id, 95, "Clone and Sysprep phase complete; queued for verification...")
                # Do not pass admin/domain secrets (or packed join blob) into verify queue.
                scrub_workflow_secrets(data)
                job_locks.handed_over(self.request.id)
                sysprep_verify_task.apply_async(
                    args=(task_id, new_vmid, data),
                    queue='verify_queue',
                )
                return

        except SoftTimeLimitExceeded:
            app.logger.error("Task %s hit soft time limit", task_id)
            _fail_sysprep_task(
                task_id,
                'Workflow exceeded time limit (soft). Check worker logs / guest state.',
                vmid=new_vmid,
                hostname=hostname,
                error_code='time_limit',
                data=data,
            )
        except EncryptedSetupCdFailed as e:
            app.logger.error("Task %s failed: %s", task_id, e)
            _fail_sysprep_task(
                task_id,
                str(e),
                vmid=new_vmid,
                hostname=hostname,
                error_code='setup_cd_encrypted',
                data=data,
            )
        except ProxmoxUnavailableError as e:
            app.logger.error("Task %s failed: %s", task_id, e)
            _fail_sysprep_task(
                task_id,
                str(e),
                vmid=new_vmid,
                hostname=hostname,
                error_code='proxmox_unavailable',
                data=data,
            )
        except Exception as e:
            app.logger.error(f"Task {task_id} failed: {e}", exc_info=True)
            _fail_sysprep_task(
                task_id,
                f"An error occurred: {e}",
                vmid=new_vmid,
                hostname=hostname,
                error_code='exception',
                data=data,
            )


@celery.task(bind=True, soft_time_limit=14400, time_limit=14700)
def sysprep_verify_task(self, task_id, vmid, data):
    with app.app_context():
        data = dict(data or {})
        hostname = data.get('hostname')
        if _task_cancelled(task_id):
            _abandon_cancelled_clone(task_id, vmid=vmid, hostname=hostname, data=data)
            return
        try:
            try:
                pve_override = attach_pve_override(data)
            except ValueError as e:
                _fail_sysprep_task(
                    task_id, str(e), vmid=vmid, hostname=hostname, error_code='remote', data=data
                )
                return

            with use_pve_override(pve_override):
                set_lifecycle_tag(vmid, 'lifecycle-verifying')
                update_task_progress(task_id, 98, "Verifying hostname and network via guest agent...")
                expected_ip = None if data.get('use_dhcp') else data.get('ip_address')
                expected_ipv6 = data.get('ipv6_address') if data.get('enable_ipv6') else None
                # Conservative: VMs with one or two CPUs skip the agent-pin restart.
                expect_setup_reboot = bool(
                    data.get('join_domain') or app.config.get('WINDOWS_AGENT_PIN'))
                if data.get('manage_disks') and data.get('disk_guest_plan'):
                    expect_setup_reboot = expect_setup_reboot or any(
                        d.get('ensure_pagefile') for d in (data.get('disk_guest_plan') or [])
                    )
                observed = {}
                verify_summary, verify_ok = _verify_sysprep_result(
                    vmid,
                    data.get('hostname'),
                    expected_ip=expected_ip,
                    expected_domain=data.get('domain_name') if data.get('join_domain') else None,
                    expected_ipv6=expected_ipv6,
                    on_progress=lambda msg: update_task_progress(task_id, 98, msg),
                    expect_setup_reboot=expect_setup_reboot,
                    observed=observed,
                    join_meta={
                        'host_dc_reachable': data.get('host_dc_reachable'),
                        'domain_join_method': data.get('domain_join_method'),
                        'domain_ou': data.get('domain_ou'),
                    },
                )
                if data.get('manage_disks') and data.get('disk_guest_plan'):
                    disk_summary, disk_ok = _verify_disks(
                        vmid,
                        data['disk_guest_plan'],
                        on_progress=lambda msg: update_task_progress(task_id, 98, msg),
                    )
                    verify_summary = f'{verify_summary}; {disk_summary}'
                    verify_ok = verify_ok and disk_ok

                task = Task.query.get(task_id)
                if not task:
                    return
                if task.status == 'CANCELLED':
                    _abandon_cancelled_clone(task_id, vmid=vmid, hostname=hostname, data=data)
                    return
                if verify_ok:
                    set_lifecycle_tag(vmid, 'lifecycle-ready')
                    task.status = 'SUCCESS'
                    task.progress = 100
                    if observed.get('ip'):
                        task.result_ip_address = observed['ip']
                    task.message = (
                        f"Sysprep workflow for {data['hostname']} completed. "
                        f"Verify: {verify_summary}"
                    )
                    append_task_log(task, task.message)
                    batch_id = task.batch_id
                    db.session.commit()
                    _finalize_batch_if_done(batch_id)
                else:
                    _fail_sysprep_task(
                        task_id,
                        f"Sysprep finished but verification failed for {data['hostname']}: {verify_summary}",
                        vmid=vmid,
                        hostname=hostname,
                        error_code='verify',
                        data=data,
                    )
        except SoftTimeLimitExceeded:
            app.logger.error("Verify task %s hit soft time limit", task_id)
            _fail_sysprep_task(
                task_id,
                'Verify phase exceeded time limit (soft).',
                vmid=vmid,
                hostname=hostname,
                error_code='time_limit',
                data=data,
            )
        except ProxmoxUnavailableError as e:
            app.logger.error("Verify task %s failed: %s", task_id, e)
            _fail_sysprep_task(
                task_id,
                str(e),
                vmid=vmid,
                hostname=hostname,
                error_code='proxmox_unavailable',
                data=data,
            )
        except Exception as e:
            app.logger.error(f"Verify task {task_id} failed: {e}", exc_info=True)
            _fail_sysprep_task(
                task_id,
                f"An error occurred during verify phase: {e}",
                vmid=vmid,
                hostname=hostname,
                error_code='verify_exception',
                data=data,
            )


@celery.task(bind=True)
def sysprep_existing_vm_task(self, task_id, data):
    """Disabled: in-place Sysprep of existing VMs is not supported.

    Kept as a Celery stub so old workers/queue messages fail cleanly instead of
    running generalize against production guests.
    """
    with app.app_context():
        task = Task.query.get(task_id)
        if task:
            task.status = 'FAILURE'
            task.message = (
                'In-place Sysprep of existing VMs is disabled. '
                'Clone from a Windows template instead.'
            )
            task.error_code = 'inplace_disabled'
            append_task_log(task, task.message)
            db.session.commit()


@celery.task(bind=True, soft_time_limit=14400, time_limit=14700)
def linux_cloudinit_workflow_task(self, task_id, data):
    """Clone a Linux template, apply Proxmox cloud-init, verify via QGA."""
    with app.app_context():
        new_vmid = None
        data = dict(data or {})
        data['os_family'] = 'linux'
        hostname = data.get('hostname')
        try:
            load_task_secrets(task_id, data)
            try:
                pve_override = attach_pve_override(data)
            except ValueError as e:
                _fail_sysprep_task(task_id, str(e), hostname=hostname, error_code='remote', data=data)
                return

            with use_pve_override(pve_override):
                try:
                    require_linux_guest(data['template_vmid'])
                    prepare_linux_payload(data)
                    from app.provision_limits import validate_resource_caps, check_storage_for_template
                    validate_resource_caps(data, 'linux')
                    check_storage_for_template(data['template_vmid'])
                except ValidationError as e:
                    _fail_sysprep_task(
                        task_id,
                        f"Invalid Linux customize input: {e}",
                        hostname=hostname,
                        error_code='validation',
                        data=data,
                    )
                    return
                except ValueError as e:
                    _fail_sysprep_task(
                        task_id, str(e), hostname=hostname, error_code='validation', data=data
                    )
                    return

                if _task_cancelled(task_id):
                    return
                update_task_progress(task_id, 10, "Cloning Linux VM...")
                clone_result = clone_vm(
                    data['template_vmid'],
                    data['hostname'],
                    data['cores'],
                    data['ram'],
                    data['bridge'],
                    data.get('vlan'),
                    nics=clone_nic_list(data),
                    os_family='linux',
                    pool=data.get('pool'),
                )
                new_vmid = clone_result['vmid']
                update_task_progress(
                    task_id,
                    30,
                    f"VM cloned successfully. New VMID: {new_vmid}",
                    result_vmid=new_vmid,
                    vm_uuid=clone_result['uuid'],
                )

                if data.get('manage_disks') and data.get('disks'):
                    set_lifecycle_tag(new_vmid, 'lifecycle-customizing')
                    update_task_progress(task_id, 40, "Reconciling Linux disks on Proxmox...")
                    guest_plan = reconcile_linux_vm_disks(new_vmid, data['disks'])
                    data['disk_guest_plan'] = guest_plan
                else:
                    data['disk_guest_plan'] = []

                if _task_cancelled(task_id):
                    _abandon_cancelled_clone(task_id, vmid=new_vmid, hostname=hostname, data=data)
                    return

                set_lifecycle_tag(new_vmid, 'lifecycle-customizing')
                update_task_progress(task_id, 50, "Applying cloud-init network and user...")
                apply_cloudinit_config(
                    new_vmid,
                    nics=data.get('nics'),
                    nameservers=data.get('dns_list') or data.get('dns_servers'),
                    searchdomain=data.get('searchdomain'),
                    ciuser=data.get('ciuser'),
                    sshkeys=data.get('sshkeys'),
                    cipassword=data.get('cipassword'),
                )

                if _task_cancelled(task_id):
                    _abandon_cancelled_clone(task_id, vmid=new_vmid, hostname=hostname, data=data)
                    return

                set_lifecycle_tag(new_vmid, 'lifecycle-booting')
                update_task_progress(task_id, 60, "Powering on VM...")
                power_on_vm(new_vmid)
                boot_settle, agent_stable = _linux_wait_timings(data)
                if boot_settle:
                    update_task_progress(
                        task_id,
                        65,
                        f"Waiting {boot_settle}s for cloud-init boot...",
                    )
                    time.sleep(boot_settle)

                if _task_cancelled(task_id):
                    _abandon_cancelled_clone(task_id, vmid=new_vmid, hostname=hostname, data=data)
                    return

                update_task_progress(task_id, 75, "Waiting for QEMU Guest Agent...")
                wait_for_guest_agent(
                    new_vmid,
                    timeout=900,
                    stable_for=agent_stable,
                    on_progress=lambda msg: update_task_progress(task_id, 75, msg),
                )
                update_task_progress(task_id, 85, "QEMU Guest Agent is ready.")

                if _task_cancelled(task_id):
                    _abandon_cancelled_clone(task_id, vmid=new_vmid, hostname=hostname, data=data)
                    return

                set_lifecycle_tag(new_vmid, 'lifecycle-verifying')
                update_task_progress(task_id, 90, "Queued for Linux verification...")
                scrub_workflow_secrets(data)
                job_locks.handed_over(self.request.id)
                linux_verify_task.apply_async(
                    args=(task_id, new_vmid, data),
                    queue='verify_queue',
                )
                return

        except SoftTimeLimitExceeded:
            app.logger.error("Linux task %s hit soft time limit", task_id)
            _fail_sysprep_task(
                task_id,
                'Linux workflow exceeded time limit (soft).',
                vmid=new_vmid,
                hostname=hostname,
                error_code='time_limit',
                data=data,
            )
        except ProxmoxUnavailableError as e:
            app.logger.error("Task %s failed: %s", task_id, e)
            _fail_sysprep_task(
                task_id,
                str(e),
                vmid=new_vmid,
                hostname=hostname,
                error_code='proxmox_unavailable',
                data=data,
            )
        except Exception as e:
            app.logger.error(f"Linux task {task_id} failed: {e}", exc_info=True)
            _fail_sysprep_task(
                task_id,
                f"An error occurred: {e}",
                vmid=new_vmid,
                hostname=hostname,
                error_code='exception',
                data=data,
            )


@celery.task(bind=True, soft_time_limit=7200, time_limit=7500)
def linux_verify_task(self, task_id, vmid, data):
    with app.app_context():
        data = dict(data or {})
        hostname = data.get('hostname')
        if _task_cancelled(task_id):
            _abandon_cancelled_clone(task_id, vmid=vmid, hostname=hostname, data=data)
            return
        try:
            try:
                pve_override = attach_pve_override(data)
            except ValueError as e:
                _fail_sysprep_task(
                    task_id, str(e), vmid=vmid, hostname=hostname, error_code='remote', data=data
                )
                return

            with use_pve_override(pve_override):
                set_lifecycle_tag(vmid, 'lifecycle-verifying')
                update_task_progress(task_id, 95, "Verifying Linux hostname and network...")
                observed = {}
                verify_summary, verify_ok = verify_linux_result(
                    vmid,
                    data,
                    timeout=600,
                    on_progress=lambda msg: update_task_progress(task_id, 95, msg),
                    observed=observed,
                )

                task = Task.query.get(task_id)
                if not task:
                    return
                if task.status == 'CANCELLED':
                    _abandon_cancelled_clone(task_id, vmid=vmid, hostname=hostname, data=data)
                    return
                if verify_ok:
                    extra = ''
                    if _as_bool(data.get('detach_cloudinit_after_ready')):
                        update_task_progress(
                            task_id,
                            98,
                            "Shutting down, detaching Cloud-Init, powering on...",
                        )
                        try:
                            result = freeze_linux_cloudinit(vmid, clear_ci_fields=True)
                            drives = ','.join(result.get('detached_drives') or []) or 'none'
                            extra = f'; froze cloud-init ({drives})'
                        except Exception as e:  # noqa: BLE001
                            app.logger.warning(
                                "Cloud-init freeze failed for VM %s: %s",
                                vmid, type(e).__name__,
                            )
                            extra = f'; cloud-init freeze failed ({type(e).__name__})'
                    set_lifecycle_tag(vmid, 'lifecycle-ready')
                    task.status = 'SUCCESS'
                    task.progress = 100
                    if observed.get('ip'):
                        task.result_ip_address = observed['ip']
                    task.message = (
                        f"Linux cloud-init workflow for {data.get('hostname')} completed. "
                        f"Verify: {verify_summary}{extra}"
                    )
                    append_task_log(task, task.message)
                    batch_id = task.batch_id
                    db.session.commit()
                    _finalize_batch_if_done(batch_id)
                else:
                    _fail_sysprep_task(
                        task_id,
                        f"Linux customize finished but verification failed for "
                        f"{data.get('hostname')}: {verify_summary}",
                        vmid=vmid,
                        hostname=hostname,
                        error_code='verify',
                        data=data,
                    )
        except SoftTimeLimitExceeded:
            app.logger.error("Linux verify task %s hit soft time limit", task_id)
            _fail_sysprep_task(
                task_id,
                'Linux verify exceeded time limit (soft).',
                vmid=vmid,
                hostname=hostname,
                error_code='time_limit',
                data=data,
            )
        except ProxmoxUnavailableError as e:
            app.logger.error("Linux verify task %s failed: %s", task_id, e)
            _fail_sysprep_task(
                task_id,
                str(e),
                vmid=vmid,
                hostname=hostname,
                error_code='proxmox_unavailable',
                data=data,
            )
        except Exception as e:
            app.logger.error(f"Linux verify task {task_id} failed: {e}", exc_info=True)
            _fail_sysprep_task(
                task_id,
                f"An error occurred during Linux verify phase: {e}",
                vmid=vmid,
                hostname=hostname,
                error_code='verify_exception',
                data=data,
            )


@celery.task(bind=True, soft_time_limit=3600, time_limit=3900)
def appliance_workflow_task(self, task_id, data):
    """Clone an OPNsense template, attach two untagged NICs, and enable outbound NAT."""
    with app.app_context():
        new_vmid = None
        data = dict(data or {})
        hostname = data.get('hostname')
        try:
            try:
                pve_override = attach_pve_override(data)
            except ValueError as e:
                _fail_sysprep_task(task_id, str(e), hostname=hostname, error_code='remote', data=data)
                return

            with use_pve_override(pve_override):
                from app.appliance import prepare_appliance_payload, opnsense_setup_script
                from app.provision_limits import validate_resource_caps, check_storage_for_template

                try:
                    prepare_appliance_payload(data)
                    validate_resource_caps(data, 'linux')
                    check_storage_for_template(data['template_vmid'])
                except (ValidationError, ValueError) as e:
                    _fail_sysprep_task(
                        task_id,
                        f"Invalid appliance input: {e}",
                        hostname=hostname,
                        error_code='validation',
                        data=data,
                    )
                    return

                if _task_cancelled(task_id):
                    return
                update_task_progress(task_id, 10, "Cloning firewall...")
                clone_result = clone_vm(
                    data['template_vmid'],
                    data['hostname'],
                    data.get('cores') or 1,
                    data.get('ram') or 2048,
                    data['bridge'],
                    None,
                    nics=clone_nic_list(data),
                    os_family='appliance',
                    pool=data.get('pool'),
                )
                new_vmid = clone_result['vmid']
                update_task_progress(
                    task_id,
                    40,
                    f"Firewall cloned. New VMID: {new_vmid}",
                    result_vmid=new_vmid,
                    vm_uuid=clone_result['uuid'],
                )
                if _task_cancelled(task_id):
                    _abandon_cancelled_clone(task_id, vmid=new_vmid, hostname=hostname, data=data)
                    return

                set_lifecycle_tag(new_vmid, 'lifecycle-booting')
                update_task_progress(task_id, 50, "Powering on firewall...")
                power_on_vm(new_vmid)
                update_task_progress(task_id, 60, "Waiting for the guest agent...")
                wait_for_guest_agent(new_vmid, timeout=300, stable_for=10, poll=5, drop_reset=20)
                if _task_cancelled(task_id):
                    _abandon_cancelled_clone(task_id, vmid=new_vmid, hostname=hostname, data=data)
                    return

                update_task_progress(task_id, 80, "Setting WAN, LAN, and outbound NAT...")
                script = opnsense_setup_script(data['nics'])
                encoded = base64.b64encode(script.encode('utf-8')).decode('ascii')
                run_command_in_guest(
                    new_vmid,
                    f"sh -c 'echo {encoded} | base64 -d | sh'",
                    retries=2,
                    retry_delay=10,
                )
                set_lifecycle_tag(new_vmid, 'lifecycle-ready')
                task = Task.query.get(task_id)
                if not task or task.status == 'CANCELLED':
                    return
                task.status = 'SUCCESS'
                task.progress = 100
                task.result_vmid = new_vmid
                task.message = f"Appliance workflow for {hostname} completed."
                append_task_log(task, task.message)
                db.session.commit()
        except SoftTimeLimitExceeded:
            _fail_sysprep_task(
                task_id,
                'Appliance workflow exceeded time limit.',
                vmid=new_vmid,
                hostname=hostname,
                error_code='time_limit',
                data=data,
            )
        except ProxmoxUnavailableError as e:
            app.logger.error("Task %s failed: %s", task_id, e)
            _fail_sysprep_task(
                task_id,
                str(e),
                vmid=new_vmid,
                hostname=hostname,
                error_code='proxmox_unavailable',
                data=data,
            )
        except Exception as e:
            app.logger.error("Appliance task %s failed: %s", task_id, e, exc_info=True)
            _fail_sysprep_task(
                task_id,
                f"An error occurred: {e}",
                vmid=new_vmid,
                hostname=hostname,
                error_code='appliance',
                data=data,
            )
