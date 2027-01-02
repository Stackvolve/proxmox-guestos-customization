# Change contract

The change contract is a small, stable part of the GuestOS API for automation: a pipeline, a script or any other tool that starts jobs on someone's behalf. It makes retries safe, ties each job to the change that authorised it, lets the caller check a request first, and tells the caller when a job ends.

The contract has five parts:

| Part | What it gives the caller | Since |
|---|---|---|
| Idempotency key | A retried start returns the first job instead of building a second VM. Sent as `Idempotency-Key` or `request_id`. Appliance starts don't take one yet. | batches 2.5, single starts 2.9 |
| Change reference | The ticket or pull request that authorised a job is stored on it, returned by the API and shown in the UI. | contract 1 |
| Dry run | Check a start request without starting anything. | contract 1 |
| Completion callback | A signed HTTP call when a job ends, so the caller does not have to poll. Off until the operator configures it. | contract 1 |
| Resource pool | The VM is created inside a Proxmox resource pool, so each caller's account can be limited to its own pool. | contract 1 |

A caller can check which parts a server offers with `GET /api/version`:

```json
{
  "version": "...",
  "change_contract": {"version": 1, "features": ["idempotency_key", "change_ref", "dry_run", "pool", "local_admin_user"]}
}
```

`features` only grows within one contract version. A caller should check for the feature it needs, not for a GuestOS version. This matters most for `pool`: a server without that feature ignores the field and builds the VM outside any pool. The same goes for `local_admin_user`: without the feature, the account is missing. `completion_callback` is listed only when the server has callbacks configured.

## Idempotency key

- **A repeat returns the first job:** 200 with `idempotent_replay: true` and the existing `task_id` (or `batch_id`), even when that job failed. Use a new key to ask for a new VM.
- **A repeat while the first request is still being checked** returns 409 with `in_progress: true` and a `Retry-After` header, and starts nothing. Wait, then repeat it with the same key. The other 409 answers have no `in_progress`: the key belongs to a different workflow or change, and repeating will not help.
- **A refused start gives the key back,** so the corrected request can use it again. If a server process is killed during the checks, its key stays blocked for up to 3 minutes.
- **A start that Proxmox could not answer gives the key back too:** 503 with `code: "proxmox_unavailable"` and a `Retry-After` header. The template was not checked, so this is not a refusal, and nothing was started. Repeat the same request with the same key later. For a batch this applies to all of its items: none are started.
- **Single starts and batches keep separate keys.** Without a key, every request starts new jobs.

## Change reference

Send the reference in the `X-Change-Ref` header or as `change_ref` in the JSON body. If both are present, the header wins.

```http
POST /start_linux_cloudinit_workflow
Authorization: Bearer <api token>
Idempotency-Key: 6f1d0c2e-web-01
X-Change-Ref: CHG0031234
Content-Type: application/json

{"template_vmid": 9001, "hostname": "web-01", ...}
```

- **Format:** 1–128 characters. It starts with a letter or digit, followed by letters, digits and `. _ : / # -`. Examples: `CHG0031234`, `OPS-1234`, `github:Stackvolve/infra#42`. Anything else returns 400 with `errors.change_ref`.
- **Optional.** Without it, a start works exactly as before.
- **Where it is accepted:** `/start_sysprep_workflow`, `/start_linux_cloudinit_workflow`, `/start_appliance_workflow` and `/start_sysprep_bulk_workflow`.
- **Batches:** send it once, in the header or at the top level of the body, next to `shared` and `items`. Every job in the batch gets it. A `change_ref` inside `shared` or inside an item returns 400, because a batch belongs to one change.
- **Retries:** an idempotent retry may repeat the same `change_ref` or leave it out. A retry with a *different* `change_ref` returns 409, because one request cannot belong to two changes.
- **Where you see it:**
  - the start response (`change_ref`)
  - `GET /api/tasks/<id>` and `GET /api/tasks` (`change_ref` on each job, and a `?change_ref=` filter)
  - `GET /api/batches` and `GET /api/batches/<id>` (`change_ref` and the same filter)
  - the Jobs page and the job page
- **Not a secret, and not checked.** GuestOS stores and shows the reference as given. Don't put credentials or personal data in it.

The reference is not passed to the Celery workers and is not stored in the job's options.

## Dry run

Add `?dry_run=true` to the URL, or `"dry_run": true` to the body, on any start endpoint. GuestOS then runs every check a real start runs and stops before creating anything.

- **Checks that run:** VM preset and domain profile resolution, the Proxmox remote and template, resource caps, the daily quota, storage, and for domain joins the DNS preflight and the directory checks (hostname and OU). These talk to Proxmox and the domain controller exactly as a real start does.
- **Nothing is created:** no job, no batch, no stored secrets and nothing queued. The idempotency key is not used up either, so the real start can reuse it.
- **A failing check** returns the same 400 body a real start would return.
- **A check that could not run** because Proxmox did not answer returns the same 503 as a real start (`code: "proxmox_unavailable"`). It says nothing about the request; try again later.
- **A passing check** returns 200 with the plan:

```json
{
  "dry_run": true,
  "would_start": true,
  "workflow": "Linux Cloud-Init Workflow",
  "hostname": "web-01",
  "template_vmid": 9001,
  "remote_id": null,
  "request_id": "6f1d0c2e-web-01",
  "change_ref": "CHG0031234",
  "options": {"network_mode": "static", "bridge": "vmbr0", "vlan": 20},
  "caps": {"family": "linux"}
}
```

`warnings` appears only when there are some, for example low storage. `options` is the same secret-free summary the job will show. Passwords and server-held secrets are checked but never returned.

- **Retries:** if the idempotency key already started a job, the dry run returns `would_start: false`, `idempotent_replay: true` and the existing `task_id` (or `batch_id`), because that is what a real start would do.
- **Batches:** send `dry_run` at the top level, not in `shared` or an item. The answer lists every item with `would_start` and, for a rejected item, `error`, plus `accepted_count` and `rejected_count`. A real start rejects exactly the same items.
- **Permission:** a dry run needs the same `task.start` permission as a start.

## Resource pool

Send `pool` in the JSON body of a start to create the VM in that Proxmox resource pool:

```json
{"template_vmid": 9001, "hostname": "web-01", "pool": "tests", ...}
```

- **In the pool from the start.** The pool is part of the clone call, not a later step. A Proxmox account with rights only on the pool can therefore build the VM, and cannot touch VMs outside it. [INSTALL.md](INSTALL.md#least-privilege-with-a-resource-pool) lists the exact rights.
- **Optional.** Without `pool`, the server default `PROXMOX_POOL` applies. A blank value counts as not sent, so a caller cannot opt out of the default. With neither set, the VM joins no pool, as before.
- **Where it is accepted:** the Windows, Linux, appliance and batch starts, and their dry runs. In a batch, send it in `shared`, in an item, or both; the item wins.
- **Format:** letters, digits, `.`, `_` and `-`. Nested pools use `/`, at most three levels: `lab/tests`. The name is case-sensitive.
- **Refused with 400 and `errors.pool`:** an invalid name, or a pool that does not exist or that the account cannot see. Proxmox does not tell these last two apart. In a batch, an unusable shared or default pool refuses the whole batch if any item uses it; an unusable pool on one item rejects only that item.
- **If Proxmox does not answer** the check, the start returns 503 with `code: "proxmox_unavailable"`, as for the template.
- **Retries:** a repeat with a used idempotency key returns the first job without looking at `pool`. The VM stays in the pool of the first request.
- **Where you see it:** `options.pool` in the dry run answer and on each job.

If the pool is deleted between the start and the clone, Proxmox refuses the clone and the job fails. The VM is never built outside the pool instead.

## VM presets

Send `spec_name` (or `spec_id`) to fill what the request leaves open from a [VM preset](../README.md). The feature `preset` in the change contract says that Linux and firewall starts look at it too; before, they ignored it.

- **The request wins** over the preset. A blank value counts as not sent, also in the rows of a batch.
- **Refused with 400 and `errors.spec_id`:** an unknown preset, and a Windows preset for a Linux VM or the other way round.
- **`GET /api/specs`** lists the presets with `os_family` and `payload`. `allowed` says whether the caller may build from it, and `preset_required` that it may build from nothing else. Both matter only when an add-on enforces presets.
- **Where you see it:** `options.preset` in the dry run answer and on each job.

## A second local administrator (Windows)

Send `local_admin_user` and `local_admin_password` in a single Windows start to give a person their own local account with administrator rights, next to `Administrator`, which keeps its own password:

```json
{"template_vmid": 100, "hostname": "web-01", "administrator_password": "...", "local_admin_user": "rita.meyer", "local_admin_password": "...", ...}
```

- **Name:** 1 to 20 letters, digits, `.`, `_` and `-`, starting with a letter. Names that Windows uses itself and the VM's own hostname are refused.
- **Refused with 400 and `errors.local_admin_user`:** a name that cannot be used, or one of the two fields without the other. Batches refuse both fields.
- **If Windows did not create the account,** the job fails. It never reports a VM as ready without it.
- **Secrets:** the password is handled like `administrator_password`. It is in no job record and no log, and the answer file is deleted in the VM. `options.local_admin_user` shows the name.
- **Linux** needs no extra field: `ciuser` names the account.

## Completion callback

A start can name a `callback_url`. When the job reaches a final status (`SUCCESS`, `FAILURE`, `CANCELLED`), GuestOS sends one signed `POST` to that URL, so the caller does not have to poll.

### Turning it on (operator)

Callbacks are off until both settings are present:

| Setting | Meaning |
|---|---|
| `CALLBACK_ALLOWED_HOSTS` | Comma-separated hosts GuestOS may call. `gw.example.com` allows port 443 only; `gw.example.com:8443` allows that port; `*.example.com` allows any subdomain, but not `example.com` itself. |
| `CALLBACK_SECRET` | HMAC key, at least 32 characters. Share it with the receiver. Generate one with `python3 -c 'import secrets; print(secrets.token_hex(32))'`. |
| `CALLBACK_ALLOW_HTTP` | `false` by default. Set `true` only in a lab to allow `http://` URLs. |
| `CALLBACK_VERIFY_SSL` | `true` by default. Checks the receiver's TLS certificate. |

The allowlist is what stops a caller from turning GuestOS into a tool for reaching internal addresses. Name only the hosts that should receive callbacks. If the hosts are set but the secret is missing or short, callbacks stay off and a warning is logged at startup.

### Asking for one (caller)

- Send `callback_url` in the JSON body of any start. For a batch, send it at the top level: every job in the batch calls back on its own, and each message carries the `batch_id`.
- The URL must use https, must not contain credentials or a fragment, and its host must be on the allowlist. Otherwise the start returns 400 with `errors.callback_url`, and nothing starts. The same 400 comes back when callbacks are off.
- A dry run checks the URL too, and returns `callback_host`.
- The API never returns the URL itself, because it may carry a token. Jobs show `callback: {"host": ..., "status": ...}`, where status is `waiting`, `pending`, `delivered` or `failed`. The job page shows the same, and the job log records each attempt.

### The message

```http
POST /hooks/guestos HTTP/1.1
Content-Type: application/json
User-Agent: Stackvolve-GuestOS/2.11.0
X-GuestOS-Event: job.finished
X-GuestOS-Delivery: 0b7f5c1e-6a0e-4c1d-9b0a-3f4b8f1f2a10
X-GuestOS-Signature: t=1765540000,v1=5f2b...e91c

{"attempt":1,"delivery_id":"0b7f5c1e-...","event":"job.finished","sent_at":"2026-12-12T13:06:40Z","task":{"id":"...","status":"SUCCESS","change_ref":"CHG0031234","result_vmid":214,...}}
```

`task` is the same object `GET /api/tasks/<id>` returns, without the event log.

### Checking the signature (receiver)

The signature is HMAC-SHA256, keyed with `CALLBACK_SECRET`, over the timestamp, a dot, and the raw body bytes:

```python
import hashlib, hmac, time

def verify(headers, body: bytes, secret: str, tolerance=300) -> bool:
    parts = dict(p.split('=', 1) for p in headers['X-GuestOS-Signature'].split(','))
    if abs(time.time() - int(parts['t'])) > tolerance:
        return False  # too old: possibly replayed
    expected = hmac.new(secret.encode(), parts['t'].encode() + b'.' + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(parts['v1'], expected)
```

Check the signature before you parse the body, and reject old timestamps.

### Delivery

- Any 2xx answer counts as delivered.
- Network errors, 5xx, 408 and 429 are retried: up to 7 attempts in all, after waits of 30 s, 1, 2, 4, 8 and 16 minutes. `X-GuestOS-Delivery` stays the same across retries, so the receiver can drop duplicates. `attempt` counts up.
- Other answers, including redirects (3xx), are not retried. GuestOS never follows a redirect.
- The URL is checked against the allowlist again at send time, so removing a host stops callbacks to it.
- Delivery runs on the verify workers (`verify_queue`), not on the clone workers.
- A job that reaches a final status twice (for example, failed and then cleaned up by the janitor) calls back once.

Callbacks are a convenience, not a guarantee: if the broker is down when a job finishes, its callback can stay `pending`. A caller that must not miss a result should still poll `GET /api/tasks?change_ref=...` now and then.

