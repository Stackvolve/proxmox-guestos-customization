# Stackvolve GuestOS — guest OS customization for Proxmox VE

[![Tests](https://github.com/Stackvolve/proxmox-guestos-customization/actions/workflows/tests.yml/badge.svg)](https://github.com/Stackvolve/proxmox-guestos-customization/actions/workflows/tests.yml)
[![Security](https://github.com/Stackvolve/proxmox-guestos-customization/actions/workflows/security.yml/badge.svg)](https://github.com/Stackvolve/proxmox-guestos-customization/actions/workflows/security.yml)
[![CodeQL](https://github.com/Stackvolve/proxmox-guestos-customization/actions/workflows/codeql.yml/badge.svg)](https://github.com/Stackvolve/proxmox-guestos-customization/actions/workflows/codeql.yml)

**Current release: [2.13.0](https://github.com/Stackvolve/proxmox-guestos-customization/releases/tag/v2.13.0)** — community project for **guest OS customization** of Windows (**Sysprep**) and Linux (**cloud-init**) VMs in Proxmox VE (golden image template → clone → customize), including **bulk Win11 desktop provisioning** with safeguards.

> **2.14.0-rc.6 — release candidate, for tests.** When an add-on prepares the
> domain join before Sysprep, the join password no longer goes into the VM.
> `DOMAIN_JOIN_REQUIRE_OFFLINE=true` stops a build instead of using the
> password (off by default). Without such an add-on nothing changes. In the
> Windows form, joining a domain no longer locks DNS and VLAN when no domain
> profile fills them in. An offline domain join now needs DNS servers, typed or
> in the domain profile. Through the API, a Windows build can create a second local
> administrator account for a person, next to `Administrator`. See
> [the change contract](docs/CHANGE_CONTRACT.md#a-second-local-administrator-windows).
>
> **Specs are now VM presets,** for Windows and for Linux. They stay optional, and
> the saved ones keep working as Windows presets. Wrong values are refused when a
> preset is saved. A Linux build through the API that names an unknown or a Windows
> preset is now refused; before, the preset was ignored. See
> [the change contract](docs/CHANGE_CONTRACT.md#vm-presets).
>
> When GuestOS removes the Cloud-Init drive of a finished Linux VM
> (`detach_cloudinit_after_ready`, off by default), Linux now shuts down first
> instead of losing its power, and the VM always starts again.
>
> **Can break an existing setup: domain profiles (`DOMAIN_PROFILES_JSON`) now need
> GuestOS Enterprise.** Community still joins domains: enter the domain, account
> and password for each build. A build, script or VM preset that names a profile is
> refused with a clear message, and the saved profiles are ignored. See
> [Domain profiles](docs/AD_VALIDATION.md#community-no-domain-profiles).
>
> This candidate is not `latest`, and the commands below install 2.13.0.
>
> **2.13.0 — Windows 11 builds no longer depend on Windows' own first start.**
> That app can crash and leave a VM at "Why did my PC restart?". GuestOS now
> skips it on Windows 10/11 (Microsoft advises against the setting behind this;
> `WINDOWS_SKIP_OOBE=false` turns it off, see
> [docs/WINDOWS_TEMPLATE.md](docs/WINDOWS_TEMPLATE.md#windows-1011-first-start)),
> and a build no longer reports success while the first start is unfinished.
> `defaultuser0` no longer stays signed in for 10 minutes (since 2.12.0).
> Also new: optional encrypted Windows setup CDs (`WINDOWS_CD_ENCRYPT`), a
> copy-paste CLI installer with password or API-token auth, a **Cancel job**
> button, jobs that close by themselves when their worker is gone, and a check
> that GuestOS renames, tags or stops a VM only while it is still the clone of
> that job. Lab-checked on Win11 and Server 2022 (DHCP + AD).
> If you used 2.13.0-rc.1 or rc.2: remove the task `GuestOS-CdWatch` from any
> template that has it.
>
> **2.12.0 — Windows setup is more reliable, and first sign-in stays logged on.**
> Windows builds put the setup files on a small CD by default once
> `WINDOWS_FILES_STORAGE` is set, so a lost guest-agent reply no longer stalls
> Sysprep. A template that was itself customized no longer leaves old
> `setup.done` markers that skip the new run. First sign-in skips User OOBE
> (`LaunchUserOOBE=0`), so the operator does not have to log on twice.
> Verify reads setup markers with native file-read, quotes Windows paths so
> backslashes survive, and treats a short Proxmox outage as unavailable rather
> than a missing VM. Starts can name a Proxmox resource `pool`. Lab-checked on
> Win11, Server 2019, and Server 2025 Standard (DHCP + AD, and disks).
> `.env.example` now lists the new settings, including `WINDOWS_AGENT_PIN`.
>
> **2.11.2 — repeated starts no longer create a second VM.** Two overlapping
> starts with the same `request_id` now create one job. The second gets HTTP
> 409 with `in_progress: true` and a `Retry-After` header; repeat it later with
> the same key to get the job
> ([docs/CHANGE_CONTRACT.md](docs/CHANGE_CONTRACT.md#idempotency-key)). Starts
> without a `request_id` are unchanged. The MCP server (0.2.1) shows a complete
> preview, ties the confirmation to it, and handles slow starts without sending
> them twice. The database gains one table automatically on upgrade.
>
> **2.11.1 — fixes every start failing in 2.11.0.** The 2.11.0 image lacked
> the `packaging` module that Celery's Redis transport (kombu 5.7) imports, so
> each start answered HTTP 500 before the job was queued. Dry runs were not
> affected. The image build now checks that the Redis transport loads.
> Do not use 2.11.0.

> **New in 2.11.0 — change contract for automation.** Starts accept a
> change reference (`X-Change-Ref`) that is stored on each job, a dry run
> (`?dry_run=true`) that runs every check without starting anything, and an
> optional signed callback when a job finishes. Callbacks are off until
> `CALLBACK_ALLOWED_HOSTS` and `CALLBACK_SECRET` are set
> ([docs/CHANGE_CONTRACT.md](docs/CHANGE_CONTRACT.md)). The database gains
> new columns automatically on upgrade. Dependencies updated (SQLAlchemy 2.1).
>
> **New in 2.10.0 — add-on permissions.** Add-ons can define their own
> permissions with `registry.add_permission` ([docs/EXTENSIONS.md](docs/EXTENSIONS.md)).
> The Enterprise edition uses this for user accounts and roles. No change for
> Community installs; extension API stays 2.
>
> **New in 2.9.0 — Community and Enterprise editions.** This repository is the
> open **Community** edition (MIT). Add-on packages can now extend it through
> extension hooks ([docs/EXTENSIONS.md](docs/EXTENSIONS.md)): edition, sign-in
> backend, permissions, pages and menu items. **Offline Domain Join moved to the
> Enterprise edition.** Community joins domains with late `Add-Computer`. An
> install that had `DOMAIN_JOIN_ODJ=true` switches to `Add-Computer` after this
> upgrade, and the image no longer includes Samba.

> **Not an official Proxmox product.** Stackvolve GuestOS is an independent community project, not affiliated with or endorsed by Proxmox Server Solutions GmbH. Lab-validated matrix (versions + editions):
> [docs/VALIDATED_MATRIX.md](docs/VALIDATED_MATRIX.md) (Windows Server / Win11 + Linux
> cloud-init). Other SKUs and feature combos welcome as community reports.
> Support is community / GitHub issues only —
> [open an issue](https://github.com/Stackvolve/proxmox-guestos-customization/issues).

Windows path is **Sysprep-only** (template → clone → guest agent). In-place Sysprep of existing/production VMs is **disabled**. Linux uses Proxmox **cloud-init** + guest-agent verify.

| Path | Status | How it works |
|------|--------|----------------|
| **Sysprep customize** | **Supported** | Windows template → clone → guest-agent writes unattend + `setup.ps1` → `sysprep /generalize` → verify |
| **Linux cloud-init** | **Supported** (2.7+) | Linux template (`l24`/`l26`) → clone → Proxmox cloud-init → guest-agent verify; optional OS disk grow + detach |
| **Bulk Win11 batch** | **Supported** (Win11 tagged templates) | CSV/API batch → one task per desktop → shared network/DNS defaults |

## Start here

1. **Deploy GuestOS alone** (recommended first step): copy-paste bootstrap, then Docker Compose + TLS — follow [docs/INSTALL.md](docs/INSTALL.md) §1–2.
2. Prepare a **Windows** and/or **Linux** golden image template — [docs/WINDOWS_TEMPLATE.md](docs/WINDOWS_TEMPLATE.md), [docs/LINUX_TEMPLATE.md](docs/LINUX_TEMPLATE.md). Tag Windows templates (`windows11` / `windowsserver2019` / `windowsserver2022` / `windowsserver2025`) so caps and UI modes classify correctly.
3. Open the UI, change the default password, run one **Clone + Sysprep** or **Linux cloud-init** smoke.
4. *(Optional)* For VDI fleets, use **Bulk desktops** on a Win11 template — [docs/BULK_PROVISIONING.md](docs/BULK_PROVISIONING.md).
5. *(Optional / advanced)* Wire **Proxmox Datacenter Manager** with the AGPL GuestOS fork — [docs/INSTALL.md](docs/INSTALL.md) §3 and [PDM integration](docs/PDM_INTEGRATION.md).
6. *(Optional)* Let **Claude, Cursor or another agent** drive GuestOS through the bundled MCP server and Agent Skill — [docs/AGENT_INTEGRATION.md](docs/AGENT_INTEGRATION.md).

### Screenshots

| Template select | Sysprep wizard | Bulk Win11 | Jobs / batches | PDM Customize |
|-----------------|----------------|------------|----------------|---------------|
| ![Initial](screenshots/Initial.png) | ![Clone](screenshots/Clone.png) | ![Bulk](screenshots/Bulk.png) | ![Progress](screenshots/Progress.png) | ![PDM](screenshots/PDM-2.jpg) |

## What’s stable vs advanced

| Area | Notes |
|------|--------|
| Clone + Sysprep (hostname, static/DHCP, optional AD join) | **Stable** for lab-tested rows in [VALIDATED_MATRIX.md](docs/VALIDATED_MATRIX.md) (2019 Eval, 2022 Std VL, 2025 Datacenter Eval static, Win11); other editions welcome as reports |
| Linux cloud-init (hostname, static/DHCP, optional multi-NIC) | **Stable for lab** on Ubuntu 24.04 cloud image — see matrix; other distros welcome as reports |
| Bulk Win11 batch (CSV / API) | **Stable for lab** — max 10/batch, 20/day; Win11 only |
| Configure disks (OS / data / pagefile) | **Windows Server family** — lab OK on 2019 Eval + 2022 Standard VL; see matrix for gaps |
| Provisioning safeguards (cores/RAM/disk/storage) | **Stable** — no in-app override; use PVE for exceptions |
| PDM Customize + GuestOS tab | **Optional** AGPL fork; build/install `.deb`s yourself (no public APT feed yet) |

## Features

- Clone Windows templates and run **Clone + Sysprep (customize)** in one job.
- Clone Linux templates and apply **Proxmox cloud-init** (hostname, DNS, user/SSH/password, optional OS disk grow + detach after ready).
- Sysprep applies hostname, **timezone**, **locale**, **static** or **DHCP** networking (optional **IPv6**), **workgroup** or AD join, optional multi-NIC on single deploys.
- Domain join: TCP preflight to DC (53/88/389) when joining; Target OU must be a real `OU=…` (`CN=Computers` and a blank field that still maps there are refused at admit); soft warning path if join fails after Sysprep.
- **VM presets** tab (called Specs before): what a VM looks like, saved under a name, for Windows and for Linux. Choose one in the form, or name it in the API with `spec_id` or `spec_name`. No password is stored. Building from approved presets only, and presets in tickets, are part of Enterprise.
- **Bulk Win11 provisioning:** CSV rows (`hostname,ip/prefix[,vlan]`), shared gateway/DNS, batch monitor, idempotent API (single NIC).
- **Windows readiness and self-recovery:** Sysprep starts when the clone reports no pending reboot and no servicing work (not after a fixed sleep), with one restart when a template carries a pending reboot; `setup.ps1` waits for Windows OOBE to finish before it removes template accounts or joins the domain; on Win10/11 a Store-app guard keeps Store updates from breaking Sysprep; a hung QEMU guest agent is restarted from inside the guest.
- **Domain verify:** after the join the guest checks its secure channel to a DC, and the job summary names the DC that answered.
- **Safeguards:** batch/day/inflight limits; Win11 vs Server cores/RAM/disk caps; storage warn@65% / block@80%; live CSV duplicate hostname/IP checks; clone VMID collision retries.
- **PVE visibility:** `lifecycle-*` stage tags during deploy; failed clones renamed `failed-<host>` and tagged `failed-customization` (no auto-delete).
- **Family-aware UI:** bulk mode for `windows11` only; Configure disks for Server templates only.
- Background tasks with Celery + Redis (clone + verify queues); web UI + machine API for PDM.

## Workflow overview

1. Pick a **Windows** (`win10`/`win11`/…) or **Linux** (`l24`/`l26`) Proxmox template.
2. **Windows single:** Clone + Sysprep → guest agent writes unattend + `setup.ps1` → `sysprep /generalize /oobe /shutdown`.
3. **Linux:** Clone + cloud-init → power on → guest-agent verify (optional OS disk grow / detach cloud-init drive).
4. **Bulk (Win11):** submit shared settings + CSV desktops → one Celery task per row → Jobs filtered by `batch_id`.
5. After Windows OOBE, scheduled task **`GuestOS-Setup`** (SYSTEM; at startup, plus a first-boot trigger every minute) runs `setup.ps1` once OOBE has finished (network, template account cleanup, optional domain join) and leaves the login screen — **no AutoLogon**.
6. GuestOS verifies setup markers / hostname / expected static IP via the guest agent.

From **PDM** (optional): template → **Customize (GuestOS)** → signed `/launch` → wizard.

## Prerequisites (short)

- GuestOS host packages: **`git`**, **`curl`**, and **Docker Engine + Compose v2** (or **Podman** with Compose **v2** / `podman-compose` — not the old Python `docker-compose` 1.x).
- Proxmox VE API reachable from the GuestOS **worker** (clone, config, start/stop, guest agent).
- Windows **template** with working QEMU Guest Agent — details: [docs/WINDOWS_TEMPLATE.md](docs/WINDOWS_TEMPLATE.md).
- Linux **template** with cloud-init + QEMU Guest Agent — details: [docs/LINUX_TEMPLATE.md](docs/LINUX_TEMPLATE.md).
- For local/venv instead of Compose: Python 3.12+ (plus Redis for Celery).

## Installation

**Full guide (GuestOS + optional PDM fork):** [docs/INSTALL.md](docs/INSTALL.md).

| Doc | Topic |
|-----|--------|
| [docs/WINDOWS_TEMPLATE.md](docs/WINDOWS_TEMPLATE.md) | Windows golden-image checklist + tags |
| [docs/LINUX_TEMPLATE.md](docs/LINUX_TEMPLATE.md) | Linux cloud-init golden image + API |
| [docs/VALIDATED_MATRIX.md](docs/VALIDATED_MATRIX.md) | Lab-tested OS/edition matrix + community asks |
| [docs/SMOKE_BACKLOG.md](docs/SMOKE_BACKLOG.md) | Lab smoke runner, open checks and recent results |
| [scripts/get-guestos.sh](scripts/get-guestos.sh) | Copy-paste bootstrap: check Docker/Podman, pull images, start the CLI installer |
| [scripts/guestos_install.py](scripts/guestos_install.py) | CLI installer: fill `.env`, verify Proxmox and health |
| [docs/BULK_PROVISIONING.md](docs/BULK_PROVISIONING.md) | Batch provisioning, quotas, caps |
| [docs/TLS_PRODUCTION.md](docs/TLS_PRODUCTION.md) | Trusted TLS / `PROXMOX_VERIFY_SSL` |
| [docs/PDM_INTEGRATION.md](docs/PDM_INTEGRATION.md) | Machine API + PDM + lab notes |
| [docs/openapi.yaml](docs/openapi.yaml) | Start / bulk / limits API schema |
| [docs/CHANGE_CONTRACT.md](docs/CHANGE_CONTRACT.md) | Run GuestOS from a change process: idempotency key, `change_ref` (ticket or PR) on every job, dry run, signed completion callback, resource pool |
| [docs/FAILURE_RUNBOOK.md](docs/FAILURE_RUNBOOK.md) | Failure triage + limit saturation |
| [docs/VMWARE_GAP_ANALYSIS.md](docs/VMWARE_GAP_ANALYSIS.md) | Security + functionality assessment vs vSphere Customization Spec |
| [docs/AD_VALIDATION.md](docs/AD_VALIDATION.md) | AD join layers, profiles, lab smoke notes |
| [docs/AGENT_INTEGRATION.md](docs/AGENT_INTEGRATION.md) | MCP server + Agent Skill so Claude, Cursor and other agents can drive GuestOS (no passwords through the agent) |

### Docker Compose (recommended)

**Copy-paste bootstrap** (Docker or Podman must already be installed). From a
checkout:

```bash
bash scripts/get-guestos.sh
```

That checks Compose v2, pulls the GHCR images, and starts the CLI installer.
The same bootstrap can be fetched with:

```bash
curl -fsSL https://raw.githubusercontent.com/Stackvolve/proxmox-guestos-customization/v2.13.0/scripts/get-guestos.sh | bash -s -- --ref v2.13.0
```

**CLI installer:** `python3 scripts/guestos_install.py` fills `.env`, verifies
Proxmox login / bridge / storage, and can start Compose. Details:
[docs/INSTALL.md](docs/INSTALL.md#20-copy-paste-bootstrap-recommended).

**Option A — pull pre-built image from GHCR** (no local build; needs a published release image):

```bash
git clone https://github.com/Stackvolve/proxmox-guestos-customization/
cd proxmox-guestos-customization
cp .env.example .env
# Required: SECRET_KEY, PROXMOX_HOST/USER/PASSWORD.
# Compose HTTPS: GUESTOS_TLS_HOST, BEHIND_REVERSE_PROXY=True; set PRIMARY_BRIDGE to your PVE bridge.
chmod +x deploy/caddy/gen-selfsigned.sh
./deploy/caddy/gen-selfsigned.sh "$GUESTOS_TLS_HOST"   # lab self-signed; use real certs in prod
export GUESTOS_VERSION=2.13.0   # or omit for :latest
docker compose -f docker-compose.yml -f docker-compose.ghcr.yml pull
docker compose -f docker-compose.yml -f docker-compose.ghcr.yml up -d --no-build
curl -fsS "https://${GUESTOS_TLS_HOST}/api/version"
# Lab self-signed cert: add -k (or --insecure), e.g. curl -fsSk "https://${GUESTOS_TLS_HOST}/api/version"
```

Image: `ghcr.io/stackvolve/proxmox-guestos-customization` ([package](https://github.com/orgs/Stackvolve/packages/container/package/proxmox-guestos-customization)). Always use `--no-build` with the GHCR overlay.

> **Moved:** the project now lives under the Stackvolve organization. Releases up to
> **2.8.6** were published as `ghcr.io/robertlukan/proxmox-guestos-customization` and
> stay there; newer releases are only published to `ghcr.io/stackvolve/...`. Existing
> GHCR installs: pull the updated `docker-compose.ghcr.yml` (or change the `image:`
> lines) before upgrading past 2.8.6.

**Option B — build from source** (dev, or when you want a local image for an unreleased commit):

```bash
git clone https://github.com/Stackvolve/proxmox-guestos-customization/
cd proxmox-guestos-customization
cp .env.example .env
# Required: SECRET_KEY, PROXMOX_HOST/USER/PASSWORD.
# Compose HTTPS: GUESTOS_TLS_HOST, BEHIND_REVERSE_PROXY=True; set PRIMARY_BRIDGE to your PVE bridge.
# Optional: GUESTOS_API_TOKEN / GUESTOS_LAUNCH_SECRET (PDM), etc.
chmod +x deploy/caddy/gen-selfsigned.sh
./deploy/caddy/gen-selfsigned.sh "$GUESTOS_TLS_HOST"   # lab self-signed; use real certs in prod
docker compose up -d --build   # need Compose v2; on Podman prefer: podman compose up -d --build
curl -fsS "https://${GUESTOS_TLS_HOST}/api/version"
# Lab self-signed cert: add -k (or --insecure), e.g. curl -fsSk "https://${GUESTOS_TLS_HOST}/api/version"
```

- **HTTPS:** `https://<GUESTOS_TLS_HOST>/` (Caddy `:443`)
- **HTTP loopback debug:** `http://127.0.0.1:5001` on the GuestOS host only
- **Podman note:** `podman-docker` alone is not enough if `docker compose` still invokes Python **`docker-compose` 1.29** (fails on Python 3.12 with `No module named 'distutils'`). Install `docker-compose-v2` or `podman-compose` and confirm `docker compose version` / `podman compose version` shows **v2**. Details: [docs/INSTALL.md](docs/INSTALL.md#packages--tools-guestos-host).

Default UI password: `changeme` — **required** to change via **Change Password**
before the UI will allow provisioning (API tokens still work for machine clients).

### Quick local / venv setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # set SECRET_KEY + PROXMOX_*; see Configuration below
python3 init_db.py
```

### Platform notes

GuestOS container images are published for **`linux/amd64`** only (typical Proxmox
utility VM). **Compose v1 (`docker-compose` 1.x) is not supported.**

**Air-gapped hosts** (no registry access): on a connected machine pull **amd64**
images and save them, copy the archive across, then load and start with the
GHCR + **offline** overlays (`pull_policy: never`, `--no-build`). You still need
the repo (or release tarball) for `docker-compose*.yml` and `.env`. Caddy/TLS is
optional — omit redis/caddy from the save list and disable the `caddy` service if
you expose trusted-network `:5001` only. Always pin `--platform linux/amd64`
when pulling.

```bash
# Connected machine (force amd64 even on Apple Silicon / ARM builders)
PLATFORM=linux/amd64
VER=2.13.0
docker pull --platform "$PLATFORM" "ghcr.io/stackvolve/proxmox-guestos-customization:${VER}"
docker pull --platform "$PLATFORM" redis:7-alpine
# optional if using Compose Caddy:
docker pull --platform "$PLATFORM" caddy:2.8-alpine
docker save \
  "ghcr.io/stackvolve/proxmox-guestos-customization:${VER}" \
  redis:7-alpine \
  caddy:2.8-alpine \
  | gzip > "guestos-${VER}-amd64-images.tar.gz"

# Air-gapped amd64 machine (after unpacking the release / git tree and configuring .env)
gunzip -c "guestos-${VER}-amd64-images.tar.gz" | docker load
export GUESTOS_VERSION="${VER}"
export DOCKER_DEFAULT_PLATFORM=linux/amd64
# Prefer REDIS_PASSWORD in .env for non-lab
docker compose -f docker-compose.yml -f docker-compose.ghcr.yml \
  -f docker-compose.offline.yml up -d --no-build
```

## Configuration

Full list and comments: [`.env.example`](.env.example). Summary by necessity:

### Required (app will not work usefully without these)

| Variable | Notes |
|----------|--------|
| `SECRET_KEY` | **Hard required** — app refuses to start without it (sessions + CSRF). Generate: `python -c 'import secrets; print(secrets.token_hex())'` |
| `PROXMOX_HOST` | PVE API hostname or IP (no default) |
| `PROXMOX_USER` | PVE API user, e.g. `guestos@pve` (dedicated least-privilege user preferred) |
| `PROXMOX_PASSWORD` | Password for that user. Leave unset when using an API token |
| `PROXMOX_AUTH` | `password` (default) or `token` |
| `PROXMOX_TOKEN_ID` / `PROXMOX_TOKEN_SECRET` | API token name and secret when `PROXMOX_AUTH=token` |

### Strongly recommended for real clones

| Variable | Default | Notes |
|----------|---------|--------|
| `PRIMARY_BRIDGE` | `vmbr0` | Bridge for cloned VM NICs — set explicitly to match your cluster |
| `PROXMOX_POOL` | empty | Resource pool for clones whose start names no `pool`. Lets the PVE account have rights on that pool only ([how](docs/INSTALL.md#least-privilege-with-a-resource-pool)) |
| `WINDOWS_FILE_DELIVERY` | `cd` with `WINDOWS_FILES_STORAGE`, otherwise `agent` | `cd` hands Windows its setup files on a small CD, `agent` sends them through the guest agent. The CD is more reliable with more than two CPUs ([how](docs/INSTALL.md#windows-setup-files-on-a-cd)) |
| `WINDOWS_FILES_STORAGE` | empty | Proxmox ISO storage for those CDs. **Recommended for Windows.** Setting it makes the CD the default and offers the choice per build |

### Required for Docker Compose HTTPS (recommended deploy)

| Variable | Notes |
|----------|--------|
| `GUESTOS_TLS_HOST` | Public DNS or IP operators use in the browser; used by Caddy / cert SAN |
| `BEHIND_REVERSE_PROXY` | Set `True` with Compose Caddy (or any TLS reverse proxy) — Secure cookies + ProxyFix |

### Strongly recommended in production

| Variable | Default | Notes |
|----------|---------|--------|
| `PROXMOX_VERIFY_SSL` | `False` | Set `True` when PVE has a trusted cert (or trust your CA in the containers) |
| `REDIS_PASSWORD` | unset | Protects Redis; Compose rewrites Celery URLs when set |

### Optional — PDM / machine API

| Variable | Notes |
|----------|--------|
| `GUESTOS_API_TOKEN` / `API_TOKENS` | Bearer / `X-Api-Token` for sysprep start/poll without a browser session |
| `GUESTOS_LAUNCH_SECRET` | HMAC secret for PDM one-click `/launch` (must match PDM `guestos.cfg`) |
| `GUESTOS_LAUNCH_TTL` | Launch token lifetime seconds (default `300`) |
| `GUESTOS_CORS_ORIGINS` | Empty disables CORS (preferred). Comma-separated origins, or `*` for lab-only direct browser calls |
| `PVE_REMOTES_JSON` | Named remotes for multi-cluster; omit `remote_id` in requests to use default `PROXMOX_*` |
| `LOCAL_ADMIN_SECRETS_JSON` | Named local Administrator passwords held server-side, e.g. `{"lab-default": "…"}`. API callers and VM presets send `admin_secret` (the name) instead of `administrator_password` — used by the [agent integration](docs/AGENT_INTEGRATION.md) |

### Optional — AD, paths, runtime plumbing

| Variable | Default | Notes |
|----------|---------|--------|
| `DOMAIN_PROFILES_JSON` | `{}` | GuestOS Enterprise only, since 2.14.0: named AD / DNS / VLAN profiles for domain join. Community ignores it. |
| `DOMAIN_JOIN_CRED_PROBE` | `true` | Pre-Sysprep in-clone QGA LDAP/ADSI credential check |
| `DOMAIN_JOIN_CRED_PROBE_WAIT_SECONDS` | `90` | Max wait for guest IP during cred probe |
| `DOMAIN_JOIN_VALIDATE_OU` | `true` | Admit refuses `CN=Computers`, other non-OU DNs, and a blank Target OU whose domain default is still that container. Lab-only: `false` to let those through |
| `DOMAIN_JOIN_REQUIRE_OFFLINE` | `false` | `true` never copies the join password into a VM. Domain joins then need an add-on with an offline join provider ([docs/EXTENSIONS.md](docs/EXTENSIONS.md)); without a prepared join they are refused or the build stops. See [docs/AD_VALIDATION.md](docs/AD_VALIDATION.md#where-the-join-password-goes) |
| `GUESTOS_PATH_PREFIX` | empty | Subpath mount (e.g. `/guestos`); leave empty at site root |
| `DATABASE_URL` | `sqlite:///site.db` | SQLAlchemy URL |
| `CELERY_BROKER_URL` / `CELERY_RESULT_BACKEND` | local Redis | Compose overrides to the `redis` service |
| `PORT` | `5001` | Web listen port (Compose maps loopback `5001`) |

### Optional — limits and Sysprep timing

| Variable | Default | Notes |
|----------|---------|--------|
| `BULK_MAX_ITEMS` | `10` | Max hosts per bulk request |
| `BULK_MAX_INFLIGHT_BATCHES` | `10` | Max concurrent bulk batches |
| `BULK_MAX_CONCURRENT_PER_REMOTE` / `BULK_MAX_CONCURRENT_GLOBAL` | `10` / `10` | Inflight clone/sysprep caps |
| `PROVISION_MAX_PER_DAY` | `20` | Daily task quota |
| `WIN11_MAX_CORES` / `WIN11_MAX_RAM_MB` / `WIN11_MAX_DISK_GB` | `8` / `65536` / `600` | Win11 template family ceilings |
| `SERVER_MAX_CORES` / `SERVER_MAX_RAM_MB` / `SERVER_MAX_DISK_GB` | `16` / `65536` / `2048` | Windows Server family ceilings |
| `LINUX_MAX_CORES` / `LINUX_MAX_RAM_MB` / `LINUX_MAX_DISK_GB` | `16` / `65536` / `2048` | Linux template ceilings |
| `LINUX_BOOT_SETTLE_SECONDS` / `LINUX_AGENT_STABLE_SECONDS` | `45` / `20` | Linux: wait after first boot / agent hold before verify |
| `STORAGE_WARN_PCT` / `STORAGE_BLOCK_PCT` | `65` / `80` | Storage used% warn / block |
| `SYSPREP_BOOT_SETTLE_SECONDS` / `SYSPREP_AGENT_STABLE_SECONDS` | `180` / `60` | `fixed` mode: first-boot sleep / agent hold. `probe` mode: grace for a servicing flag that never clears / upper bound for the agent hold |
| `SYSPREP_READINESS` | `probe` | `probe`: wait until Windows reports uptime, no pending reboot and no TiWorker before Sysprep. `fixed`: previous sleep-based waits |
| `SYSPREP_MIN_UPTIME_SECONDS` / `SYSPREP_POST_AGENT_STABLE_SECONDS` | `60` / `20` | `probe` mode: minimum uptime before Sysprep / agent hold after Sysprep |
| `SYSPREP_RESTART_IF_PENDING` | `true` | `probe` mode: if Windows still reports a pending reboot after the readiness wait (template captured mid-servicing), restart the clone once before Sysprep. Fixing the template removes the extra restart. |
| `SYSPREP_APPX_GUARD` | `true` | Windows 10/11 clones: block Store auto-updates before Sysprep (restored by `setup.ps1` afterwards). If Sysprep still fails with "installed for a user, but not provisioned for all users" (0x80073cf2), remove exactly the apps Sysprep named and run Sysprep once more. Server editions are skipped. |
| `WINDOWS_AGENT_PIN` | `false` | Not widely tested yet. Windows clones: keep the VirtIO serial interrupt and the guest agent on CPU 0, so that agent replies are not lost with more than two CPUs. Adds one restart to workgroup builds with more than two CPUs ([details and undo](docs/WINDOWS_TEMPLATE.md#guest-agent-on-one-cpu)) |
| `WINDOWS_CD_ENCRYPT` | `false` | Encrypt the setup CD. The one-time key goes in SMBIOS `sku`, not on the ISO. If the CD fails, the build stops instead of using the agent ([how](docs/INSTALL.md#windows-setup-files-on-a-cd)) |

Proxmox privilege checklist: [docs/INSTALL.md](docs/INSTALL.md#proxmox-privileges).

## Usage

1. Open `https://<GUESTOS_TLS_HOST>/`.
2. Log in; change the default password.
3. Run **Clone + Sysprep** from a Windows template — or **Bulk desktops** on a Win11 template.

Smoke helpers (after `.env` is set):

```bash
# One clone end to end (Windows or Linux), masked logs in tmp/smoke-logs/; --help lists options
venv/bin/python scripts/smoke/guestos_smoke.py --help
venv/bin/python scripts/smoke_check.py
python3 scripts/pdm_api_smoke.py --base-url "https://${GUESTOS_TLS_HOST}" --token "$GUESTOS_API_TOKEN"
# Lab self-signed: add --insecure to pdm_api_smoke.py
# Full-feature lab smoke (AD join + disks on Server; --no-disks for Win11):
# python3 scripts/lab_full_feature_smoke.py --base-url http://127.0.0.1:5001 --template-vmid 130 --poll
# python3 scripts/lab_full_feature_smoke.py --template-vmid 127 --no-disks --poll
# Win11 bulk AD (2 VDIs, DHCP; pass --dns-servers for your lab, default is the old lab DC):
# python3 scripts/lab_bulk_win11_ad_smoke.py --poll
```

## Development / Testing

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

To run the same checks as CI locally (tests, Bandit, pip-audit, gitleaks, Trivy),
use `scripts/ci-local.sh`. See [docs/LOCAL_CI.md](docs/LOCAL_CI.md) for that, the
pre-push hook and local releases.

## Trust & security

**Not an official Proxmox product.** This is a community project. AI tools may
assist with drafting; changes are reviewed, tested, and released by the
maintainer. Treat GuestOS like any automation that holds infrastructure
credentials: isolate the host, use least-privilege PVE access, and rotate
secrets.

Assurance signals (public repo):

- [SECURITY.md](SECURITY.md) — how to report issues and a short threat model
- CI: unit/API tests, **CodeQL**, **Bandit**, **pip-audit**, **gitleaks**, **Trivy**
  (see `.github/workflows/`)
- Dependabot for Python and GitHub Actions
- Version tags `v*` publish a GitHub Release with **SHA256SUMS** and a CycloneDX
  **SBOM** of runtime dependencies

These checks reduce risk; they do not replace your own review or lab testing.

Operator notes:

- Run behind TLS (`BEHIND_REVERSE_PROXY=True`). Production: [docs/TLS_PRODUCTION.md](docs/TLS_PRODUCTION.md).
- Proxmox API privileges (clone / config / power / guest agent): [docs/INSTALL.md](docs/INSTALL.md#proxmox-privileges).
- Keep `GUESTOS_LAUNCH_SECRET` / `GUESTOS_API_TOKEN` on the GuestOS host and in PDM `guestos.cfg` only (not in UI wasm).
- Do not re-enable in-place Sysprep on arbitrary VMs.
- There is **no** superadmin bypass for provisioning caps — size exceptions in Proxmox VE.
- Change the default UI password (`changeme`) immediately after first login.

## License

- **This repository (Stackvolve GuestOS Community):** [MIT](LICENSE), © 2025–2026 Stackvolve Systems Ltd.
- **Third-party components** bundled in the repo and the container image: see
  [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- **Optional PDM UI/server fork** ([proxmox-datacenter-manager-guestos](https://github.com/RobertLukan/proxmox-datacenter-manager-guestos)): **AGPL-3** — see that repo’s `README.GUESTOS.md`.

## Trademarks

"Stackvolve" and "Stackvolve GuestOS", and the related names and logos, are
trademarks of Stackvolve Systems Ltd. The MIT license covers the code only. It
grants no rights to these names or logos. A modified version or fork that you
distribute must use a different name, and must not suggest that Stackvolve
Systems Ltd. made or endorses it.

Proxmox® is a registered trademark of Proxmox Server Solutions GmbH. VMware® and vSphere® are trademarks of Broadcom Inc. and/or its subsidiaries. Windows® is a trademark of Microsoft Corporation. They are used here only to describe compatibility; Stackvolve GuestOS is not affiliated with or endorsed by any of these companies.
