---
name: guestos-provisioning
description: Provision customized Windows and Linux VMs on Proxmox VE through Stackvolve GuestOS (clone a template, Sysprep with optional Active Directory join, or cloud-init, then verify through the QEMU guest agent). Use when the user asks to create, clone, deploy or customize a VM on Proxmox with GuestOS, join a new Windows VM to a domain, roll out several Windows 11 desktops, or check or explain a GuestOS job.
---

# Stackvolve GuestOS provisioning

GuestOS clones a Proxmox **template** and customizes the clone: Windows through
Sysprep (hostname, network, optional AD join), Linux through cloud-init. It then
verifies the result through the QEMU guest agent. You drive it with the
`guestos_*` MCP tools.

## Hard rules

1. **Never ask for, accept, type or pass a password.** Not the local
   Administrator password, not a domain join password, not a cloud-init
   password. If the user offers one, decline and tell them it belongs on the
   GuestOS server. Windows uses `admin_secret` (the *name* of a server-held
   password) and domain join uses a `domain_profile` (the join account lives on
   the server). If no admin secret is configured, stop and tell the user an
   operator must add one to `LOCAL_ADMIN_SECRETS_JSON` on the GuestOS server.
2. **Confirm before creating anything.** Start tools are two-step: call
   without `confirmed` to get a preview, show the user the plan, and only after
   a clear yes call again with `confirmed: true` and the preview's
   `request_id`. A yes for one VM is not a yes for the next. If anything
   changes after the yes (size, network, template), the tool refuses the call:
   get a new preview, show it and ask again.
3. **Never delete or cancel.** Failed clones stay in Proxmox, renamed
   `failed-<hostname>` and tagged `failed-customization`. Tell the user; a human
   decides what to remove.
4. **Respect the limits.** Caps (cores, RAM), the daily quota, running-job
   limits and the batch size are enforced by the server. If a request is
   refused for a limit, report it; do not split or retry to get around it.
5. **Reuse `request_id` only for retries of the same request.** A retry with the
   same id returns the existing job instead of a second VM. A new VM needs a
   new preview and a new id.

## Workflow

### 1. Look around

- `guestos_server_info`: version and health. If `verify_worker` or
  `clone_worker` is not `ok`, warn the user before starting jobs (they will
  stall around 95%).
- `guestos_list_templates`: pick a template by what the user wants.
  - Windows Server → `windows_family: server` (single VMs only; disk layout
    allowed).
  - Windows 11 desktop → `windows_family: win11` (batches allowed).
  - Linux → `os_family: linux`.
  - If `windows_family_source` is `default`, the template has no tag or name
    hint and gets desktop caps; mention that if the user expects a Server.
  - Several matches? Ask the user which one; do not guess between, say, two
    Server versions.
- `guestos_list_presets`: saved **VM presets** (Windows and Linux), **domain profiles** and **admin
  secret names**.

### 2. Build the request (prefer presets)

Order of preference:

1. A **VM preset** that matches the request (`spec_id` or `spec_name`). Presets carry
   cores, RAM, network mode, timezone, domain profile and often `admin_secret`.
   Arguments you pass override the preset, so pass only what the user asked to
   change (usually just `hostname`, maybe `ip_address`).
2. A **domain profile** for anything AD-related. It fills DNS, VLAN and the
   target OU. Set `join_domain: true` only when the user wants the VM joined.
   Domain profiles need GuestOS Enterprise. If `guestos_list_presets` says there are
   none, tell the user to join the domain from the GuestOS web page.
3. Individual fields, only for what no preset covers.

Ask the user for anything you cannot infer: hostname (Windows max 15
characters), CPU cores and RAM, static IP vs DHCP, which domain. A Windows
preview is refused until cores, RAM and the network mode are known. Do not
invent sizes or IP addresses; you may suggest values, but the user decides.

### 3. Preview, confirm, start

- Call `guestos_start_windows`, `guestos_start_linux` or
  `guestos_start_windows_batch` **without** `confirmed`.
- Show the user, briefly: template (name, VMID, family), hostname(s), CPU/RAM,
  network (DHCP or IP/gateway/DNS, VLAN), domain and OU if joining, where the
  admin password comes from (secret name, never a value), and every entry in
  `warnings` (quota, storage, caps, running jobs). `settings` holds the values
  after the preset was applied. `server_check: passed` means GuestOS ran its own
  checks; if it is `failed` or `not available`, say so.
- After an explicit yes, call the same tool with the same arguments plus
  `confirmed: true` and `request_id` from the preview.
- If GuestOS does not answer, the tool looks for the job itself. When it reports
  `started: unknown`, **do not repeat the call right away**: a second copy could
  create a second VM. Wait 2 minutes, then look for the `request_id` with
  `guestos_list_jobs`. Only if no job has it, repeat the call **with the same
  arguments and `request_id`**; `idempotent_replay: true` means the job already
  exists.

### 4. Wait and report

- `guestos_wait_for_job` with the `task_id` (for a batch, each `task_id`). It
  polls and streams progress. A Windows job usually takes 15-40 minutes (a
  domain join adds 5-10 minutes at about 95%). If it returns
  `timed_out: true`, the job is still running; call it again.
- Report from the result:
  - `outcome`: `success`, `success_with_warnings`, `failure`, `cancelled`.
  - `hostname`, `vmid`, `ip_address`.
  - `domain.name`, `domain.joined`, `domain.method`, and
    `domain.secure_channel` (`ok` with `domain.dc`, `broken`, or `unknown`).
  - Any check in `checks` with `ok: false`.
- `success_with_warnings` is **not** a clean success: the VM exists, but
  something (usually the domain join or IP) did not verify. Say what.

### 5. When something fails

Use `error.code`, `error.hint` and the `checks`. Read
[references/failures.md](references/failures.md) for the common cases. Short
version:

| Signal | Meaning | Tell the user |
|---|---|---|
| HTTP 400 at start | Validation: hostname, IP, caps, OU, unknown profile/preset/secret, or a value the preset decides | Fix the named field; start again with a new preview |
| HTTP 503 `Could not read VM … from Proxmox` | GuestOS could not reach Proxmox; the template was not checked and nothing was started | Wait a minute, repeat the same call with the same `request_id` |
| `Missing settings` at preview | Cores, RAM or network not given and no preset sets them | Ask for the values; do not choose them |
| `not the ones previewed` | The confirmed call differs from the approved plan | Show a new preview and ask again |
| Limit / quota / inflight / storage message | Server-side cap | Report it; no in-app override (Proxmox admin decides) |
| `domain_cred_probe` | Join account could not reach/bind a DC from the clone's VLAN | Check VLAN/DHCP/DNS and the profile account; do not re-run Sysprep on that clone |
| `offline_join_required`, or HTTP 400 naming `DOMAIN_JOIN_REQUIRE_OFFLINE` | This GuestOS keeps the join password out of VMs, and no offline join could be prepared | Report the reason from the message; a GuestOS administrator has to fix it |
| `domain.failure_class: not_an_ou` | Target OU empty or `CN=Computers` | Set a real `OU=...` in the profile or `domain_ou` |
| `domain.secure_channel: broken` | Joined, but the machine account cannot authenticate to a DC | Reset the computer account or rejoin; check time sync and DC health |
| `sysprep_guest_failed` | Sysprep failed in the guest (often Windows 11 AppX) | The template needs fixing |
| Stuck about 95% for a long time | verify worker down or slow domain join | Check `guestos_server_info` health |
| `stale` / `time_limit` | No progress for hours / workflow time limit | Check the clone console and worker health |

Never fix a failure by deleting the clone or re-running in place. Say which VM
is left (`vmid`, tagged `failed-customization`) and let the user decide.

## Batches (Windows 11 only)

`guestos_start_windows_batch` takes `shared` settings and `items` (one per VM:
`hostname`, optional `ip_address`, `vlan`, `domain_profile`). The server batch
limit (default 10) and the daily quota apply; the preview shows both. Server
templates cannot be batched.

## Without the MCP server

If the `guestos_*` tools are not available, see
[references/rest-api.md](references/rest-api.md) for the same flow over the REST
API. The same rules apply, and never print or echo the API token.
