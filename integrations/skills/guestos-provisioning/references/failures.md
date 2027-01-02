# GuestOS failures: what they mean

Condensed from `docs/FAILURE_RUNBOOK.md` in the GuestOS repository. Use it to
explain a failed or slow job; do not act on a VM beyond reading its status.

## Before the clone (HTTP 400 / 409 from a start tool)

- **Validation** (`hostname`, `ip_address`, `cores`, `ram`, `domain_ou`):
  the message names the field. Windows hostnames are at most 15 characters.
- **Unknown domain profile / VM preset / admin_secret / remote_id**: use the names
  from `guestos_list_presets` and `guestos_list_templates`.
- **administrator_password or admin_secret is required**: no admin secret was
  given and the preset does not name one. Pick a configured name; never ask for
  the password.
- **Computer exists / bad OU**: GuestOS checked AD over LDAP. Use another
  hostname or a real `OU=...` (`CN=Computers` is refused).
- **Limits**: daily quota, running-job limit, batch size, storage at or above
  the block threshold. No in-app override; a Proxmox admin decides.
- **Missing settings**: the preview needs cores, RAM and a network mode (plus an
  address and prefix length for static). Ask the user or use a preset.
- **Choose a VM preset / The VM preset … decides …**: this token may build from
  approved presets only. Use one with `allowed: true` and leave out what it sets.
  Never look for another way; ask an administrator.
- **These settings are not the ones previewed**: something changed after the
  preview. Nothing was started; show a new preview and ask again.
- **It is not known whether the job started** (`started: unknown`): GuestOS did
  not answer in time but may still be working. Wait 2 minutes, look for the
  `request_id` with `guestos_list_jobs`, and repeat the same call only if no job
  has it.
- **409 a start with this request_id is still being checked**: the first request
  is still running and will create the job. Wait, then look for the `request_id`
  with `guestos_list_jobs` or repeat the same call. Do not use a new
  `request_id`: that would create a second VM.
- **409 request_id already used for a different workflow**: get a fresh
  preview (new `request_id`).

## Proxmox did not answer (HTTP 503 from a start tool)

- **Could not read VM … from Proxmox**: GuestOS could not check the template.
  The template is not known to be wrong, and nothing was started. Wait a minute
  and repeat the same call with the same `request_id`. If it keeps happening,
  tell the user that GuestOS cannot reach Proxmox.

## While running (by progress)

- **0-50% clone**: a full clone of a large disk takes a while.
- **50-85% boot / readiness**: waiting for the QEMU guest agent and for
  Windows to have no pending reboot. A template captured with pending updates
  adds one restart here; that is expected.
- **88-92% Sysprep**: generalize and shutdown, usually 2-5 minutes. Stuck here
  points at a hung Sysprep; the clone console tells more.
- **95-99% first boot, setup, verify**: OOBE, network, domain join. A Windows
  11 domain join takes 5-10 minutes. Stuck at 95% for a long time with no log
  movement usually means the verify worker is down
  (`guestos_server_info` → `verify_worker`).
- **~98% waiting for setup** on a Server Evaluation image: product key / OOBE
  issue; the operator should check the console.

## Error codes

| `error.code` | Meaning |
|---|---|
| `validation` | Input rejected by the worker; nothing usable was created, or the clone is tagged failed. |
| `domain_cred_probe` | Before Sysprep, the join account could not bind to a DC from inside the clone. The message carries `class=`, `guest_ip=`, `username=` (never a password). Usually VLAN/DHCP/DNS, sometimes the account. |
| `offline_join_required` | `DOMAIN_JOIN_REQUIRE_OFFLINE` keeps the join password out of VMs, and the offline join could not be prepared. Nothing was written into the VM. The message has the reason. |
| `sysprep_guest_failed` | Sysprep failed in the guest. For Windows 11 "installed for a user but not provisioned for all users" the template carries the problem. |
| `sysprep_timeout` | Sysprep did not shut the clone down in time. |
| `verify` | Sysprep ran, verification failed (hostname, IP or domain). The VM may be usable. |
| `verify_exception` | The verify step crashed. Check worker health/logs. |
| `time_limit` | Workflow hit its time limit (~4h). |
| `stale` | The worker that ran the job is gone (restart, upgrade, crash), or no update for `TASK_STALE_AFTER_SECONDS` (default 6h). The job message says which. |
| `proxmox_unavailable` | The worker could not read the template from Proxmox (connection or server problem). The template is not known to be wrong. |
| `secrets_stash` | Server could not stash secrets (Redis/database). Nothing was cloned. |

## Domain results

- `domain.joined: true` and `secure_channel: ok` (with `dc`): clean join.
- `secure_channel: unknown`: joined, but the probe could not confirm the
  channel. Usually fine; worth a look if logons fail.
- `secure_channel: broken`: joined, but the machine account cannot
  authenticate. Time skew, a duplicate computer object, or DC replication.
- `joined: false` with `failure_class`:
  - `not_an_ou`: Target OU empty or `CN=Computers` (Windows 11 24H2/25H2 refuse
    the default container). Set a real OU in the profile.
  - other classes: credentials, DNS, or DC reachability from the guest VLAN.
  The job event log has `join-diag:` lines; ask for `include_log: true` on
  `guestos_get_job` to read them.

## Failed clones

GuestOS never deletes a failed clone. It renames it `failed-<hostname>`, tags it
`failed-customization` and `lifecycle-failed`, and records its VMID on the job.
Report that VMID; removal is the user's decision, made in Proxmox.
