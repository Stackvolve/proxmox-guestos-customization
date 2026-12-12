# Change contract

The change contract is a small, stable part of the GuestOS API. It lets an outside system run GuestOS as one step of an approved change. That system might be a change gateway driven by Jira or ServiceNow, a CI pipeline, or a script. The contract is part of Community (MIT). It is the same in restore-engine and migration-engine, so one caller can drive all of them.

The contract has four parts:

| Part | What it gives the caller | Since |
|---|---|---|
| Idempotency key | A retried start returns the first job instead of building a second VM. Sent as `Idempotency-Key` or `request_id`. Appliance starts don't take one yet. | batches 2.5, single starts 2.9 |
| Change reference | The ticket or pull request that authorised a job is stored on it, returned by the API and shown in the UI. | contract 1 |
| Dry run | Check a start request without starting anything. | contract 1 |
| Completion callback | A signed HTTP call when a job ends, so the caller does not have to poll. | planned |

A caller can check which parts a server offers with `GET /api/version`:

```json
{
  "version": "2.11.0",
  "change_contract": {"version": 1, "features": ["idempotency_key", "change_ref", "dry_run"]}
}
```

`features` only grows within one contract version. A caller should check for the feature it needs, not for a GuestOS version.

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
- **Not a secret, and not trusted.** GuestOS stores and shows the reference, but it does not check it with any ITSM tool. Checking that a change was approved is the caller's job. Don't put credentials or personal data in it.

The reference is not passed to the Celery workers and is not stored in the job's options.

## Dry run

Add `?dry_run=true` to the URL, or `"dry_run": true` to the body, on any start endpoint. GuestOS then runs every check a real start runs and stops before creating anything.

- **Checks that run:** spec and domain profile resolution, the Proxmox remote and template, resource caps, the daily quota, storage, and for domain joins the DNS preflight and the directory checks (hostname and OU). These talk to Proxmox and the domain controller exactly as a real start does.
- **Nothing is created:** no job, no batch, no stored secrets and nothing queued. The idempotency key is not used up either, so the real start can reuse it.
- **A failing check** returns the same 400 body a real start would return.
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

Use it when a change is requested, attach the answer to the ticket as the plan, and run the real start with the same body once the change is approved.

