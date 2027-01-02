# Active Directory join validation

GuestOS can join clones to AD from `setup.ps1` using the account and password entered for the build, or those of a domain profile (GuestOS Enterprise).

## Community: no domain profiles

Since 2.14.0 domain profiles need GuestOS Enterprise. Community joins domains with what
you enter for each build. After an upgrade from an earlier Community version:

- **Web page:** tick **Join Domain** and enter the domain, account and password. Enter DNS and
  VLAN under **Network**.
- **API and scripts:** replace `domain_profile` with `dns_servers`, `vlan`, `domain_ou`,
  `domain_name`, `domain_username` and `domain_password`.
- **VM presets:** open each preset that names a profile and save it once. Presets never store passwords.
- **AI tools (MCP):** they never accept passwords, so they cannot join a domain in Community.
- **Settings:** remove `DOMAIN_PROFILES_JSON` from `.env`. It is not used, and it holds passwords.

A request that still names a profile is refused (HTTP 400). No VM is made without its domain.

## Domain profiles (Enterprise)

A domain profile under **Network** (single Customize) is only a DNS/VLAN shortcut
(blank fields filled from the profile). **Join domain** is a separate step and
reuses that same profile for credentials when “Use Domain Profile Credentials” is
checked.

**Bulk Win11** does not use the Network profile DNS/VLAN shortcut: DNS is optional
on Basics (blank → DHCP DNS), VLAN comes from each CSV row, and a Domain-step
profile select is used for join credentials only.

For the full **OS / edition** lab matrix (not only AD), see
[VALIDATED_MATRIX.md](VALIDATED_MATRIX.md).

## Domain join restrictions (2.8.3+)

Target OU must be a real `OU=…` distinguished name. These rules are admit-time
when LDAP is reachable from the GuestOS host (`DOMAIN_JOIN_VALIDATE_OU`,
default on):

| Target OU | Guest `Add-Computer` | Admit |
|-----------|----------------------|--------|
| Real `OU=Workstations,…` (or any `organizationalUnit`) | Joins that OU | Allowed |
| Explicit `CN=Computers,…` | Windows 11 **24H2/25H2** NetJoin **0x2** (“is not an OU”); **cannot retry downlevel**. Same as production `SCCMJoin`. | **Refused** |
| Blank | Omits `-OUPath`. Some builds still create the account in `CN=Computers` via SAMR/downlevel (lab 25H2). That is **not** a production path (quota, GPO, wrong OU). | **Refused** when the domain default is still `CN=Computers` |
| Blank after `redircmp` to an OU | Joins the redirected OU | Allowed |

Lab-only kill-switch: `DOMAIN_JOIN_VALIDATE_OU=false` admits a Computers-container
DN or a blank field so you can reproduce the guest 0x2 path. Do not set this in
production.

The join account does not need to be Domain Admin. It needs create-computer
rights in the **target OU** (and, for Offline Domain Join, from the GuestOS host).


## Lab status (historical snapshot, 2026-08-16 — GuestOS 2.8.0)

Current-build results (2026-12, Win11 25H2 late join with secure-channel check)
are in [VALIDATED_MATRIX.md](VALIDATED_MATRIX.md#current-build-2026-12).

| Check | Result |
|-------|--------|
| Profile JSON loads | OK (2 profiles in lab `.env`) |
| Profile shape (domain, user, password) | OK |
| Placeholder detection | Lab may still have placeholders — replace before production |
| Live Sysprep+join on **Windows Server 2019** (Eval) + disks | **OK** (reconfirmed 2.7.1) |
| Live Sysprep+join + disks on **Windows Server 2022** (VL) | **OK** (reconfirmed 2.7.1) |
| Live Sysprep+join on **Windows 11** (no disks) | **OK** (reconfirmed 2.7.1) |
| Domain reachability preflight (TCP 53/88/389) | **OK** (advisory from GuestOS host; in-clone probe is the hard gate) |

Dry-run command used:

```bash
python3 scripts/ad_join_validate.py --env-file .env --check-dns
# exit 1 with placeholder profiles is expected (issues>0)
python3 scripts/ad_join_validate.py --env-file .env --require-real-ad
# exit 3 until real AD is configured
```

Full-feature lab smoke (domain + optional disks):

```bash
# Server 2022 VL + disks
python3 scripts/lab_full_feature_smoke.py --template-vmid 130 --poll
# Server 2019 Eval + disks
python3 scripts/lab_full_feature_smoke.py --template-vmid 120 --poll
# Win11 + domain, no disk customize
python3 scripts/lab_full_feature_smoke.py --template-vmid 127 --no-disks --poll
# Win11 bulk: 2 VDIs, DHCP, DNS=lab DC, AD join
python3 scripts/lab_bulk_win11_ad_smoke.py --poll
```

Lab smokes refuse to start when Proxmox free RAM is below
`(guests × ram) + 4 GiB` reserve (`scripts/lab_smoke_preflight.py`).
Override with `--skip-ram-check` (`LAB_SMOKE_SKIP_RAM_CHECK=1` is honoured only by
`scripts/lab_bulk_dhcp_smoke.py`).

## Credential hardening (pre-Sysprep)

GuestOS validates join credentials in layers (similar in spirit to vSphere
customization-spec “test” / Horizon pool credential checks, without Instant ClonePrep).
For a full security and functionality comparison to vSphere Guest Customization
Specifications, see [VMWARE_GAP_ANALYSIS.md](VMWARE_GAP_ANALYSIS.md).

Credential layers:

1. **Normalize** usernames to UPN (`user@domain.tld`) or `DOMAIN\user` (bare names rejected);
   trim trailing `\r`/`\n` on passwords only.
2. **Admit TCP** preflight to DC ports 53/88/389 from the **GuestOS host** —
   **advisory** when unreachable (response `warnings[]`); the guest VLAN may still
   reach AD. Continuing is allowed; in-clone probe is the hard gate.
3. **Admit LDAP** (best-effort from GuestOS host): refuse if the computer account
   for `hostname` already exists **when LDAP is reachable**; validate `domain_ou`
   when reachable. A specified DN must be an `organizationalUnit`
   (`CN=Computers` is rejected). A blank Target OU is refused when the domain
   default computer location is still `CN=Computers`. Kill-switch:
   `DOMAIN_JOIN_VALIDATE_OU=false` (lab only — guest `Add-Computer -OUPath`
   can then hit 24H2/25H2 NetJoin `0x2`). Unreachable LDAP skips uniqueness/OU
   with a log warning (does not block admit). Wrong join password while LDAP
   *is* reachable still fails admit.
4. **Profile / manual Test credentials** (`POST /api/domain/test_credentials`) —
   host LDAP bind from the GuestOS instance, then an OU check on the same bind
   path. **Profile credentials always bind to that profile's `dns_servers`**
   (never request DNS). Manual credentials use Network-step DNS (required for a
   meaningful manual test). After a successful bind:
   - a specified `domain_ou` must exist and be an `organizationalUnit`
     (`CN=Computers` is rejected — Windows 11 24H2/25H2 cannot join a container);
   - a blank Target OU looks up the domain default computer location
     (`wellKnownObjects` / `redircmp`) and fails the test (`empty_default_container`)
     when it is still `CN=Computers`.
   A failed UI test is advisory only — the wizard can continue; failure often means
   routing/firewall between GuestOS and DNS/AD, not necessarily bad passwords.
   The in-clone probe remains authoritative for the guest network path.
5. **In-clone QGA probe** after agent-up, before Sysprep write: wait for a non–link-local
   IPv4, then ADSI bind. Kill-switch: `DOMAIN_JOIN_CRED_PROBE=false`.

At probe time the Proxmox NIC (bridge/VLAN) is already configured; the guest IP is
usually still template/DHCP, not the final unattend static address.

Jobs history stores `domain_username` (and profile/domain) but never
`domain_password` / `domain_join_b64`. A failed live join writes
`C:\ProgramData\GuestOS\join-diag.txt` (OS build, Target OU, error class,
`NetSetup.LOG` hits — no password) and copies those lines into the job event
log so operators can diagnose without using the join account. See
[FAILURE_RUNBOOK.md](FAILURE_RUNBOOK.md).

### Where the join password goes

| | Join password in the VM |
|---|---|
| Community, or no offline join prepared | Yes: for the credential check before Sysprep, and in `setup.ps1` until the join is done. Both are deleted afterwards. |
| Offline join prepared by an add-on | Never. The answer file has the data for this one computer account, including that account's own password, until setup deletes it. |
| `DOMAIN_JOIN_REQUIRE_OFFLINE=true` | Never. Without a prepared join the start is refused, or the build stops with `offline_join_required`. |

With a prepared offline join:

- The credential check in the VM (step 5) is skipped, because preparing the join has
  already proved the account. Instead the VM tests whether it reaches a DC on port 389.
  That only warns in the job log: the VM does not have its final address yet. The secure
  channel check at the end decides.
- `setup.ps1` only checks that Windows joined. If it did not, the build fails with
  `domain-join-failed:offline_join`. There is no second attempt with the password.
- The computer account is in AD before Windows is set up. If the build then fails, is
  cancelled or gets lost, the job log names the account. GuestOS does not delete it. A
  new build with the same name is refused until someone does.

The **Enterprise** edition (from 2.9.0) can also join during **specialize**
(Offline Domain Join, off by default), with no credentials in the answer file and
`Add-Computer` as the fallback. The Community edition always uses late
`Add-Computer`. See
[UNATTENDED_JOIN_INVESTIGATION.md](UNATTENDED_JOIN_INVESTIGATION.md) for why the
credential-based `JoinDomain` path was abandoned (always `0x52e`, ~15 min cost).

## What “validated” means here

1. **Code path:** unattend + `setup.ps1` domain-join blob packing is covered by unit tests (`tests/test_sysprep.py`, `tests/test_domain_credentials.py`).
2. **Config dry-run:** `scripts/ad_join_validate.py` confirms profiles are complete and optionally resolves DNS.
3. **Live join:** requires a real DC reachable from the guest VLAN, correct DNS in the profile, and a one-time Clone+Sysprep with **Join domain** checked.

## Operator checklist (live)

1. Enterprise: replace placeholder entries in `DOMAIN_PROFILES_JSON` (or on the Domain profiles page) with your AD domain, join account (UPN or `DOMAIN\user`), DNS IPs, optional VLAN/OU.
2. `python3 scripts/ad_join_validate.py --check-dns --require-real-ad` → must exit 0.
3. Optionally **Test profile credentials** / **Test credentials** in the Customize UI (or `POST /api/domain/test_credentials`).
4. From GuestOS (or PDM Customize), run Clone+Sysprep on a **disposable** template clone:
   - **Single Customize:** Under **Network**, enable **Use domain profile for DNS/VLAN**
     and pick the profile (fills blank DNS/VLAN only — does **not** join AD by itself).
     On the Domain step, enable **Join domain** and **Use Domain Profile Credentials**.
   - **Bulk Win11:** On Basics set optional DNS (or leave blank for DHCP) and CSV rows
     with optional VLAN; on Domain pick the profile for credentials only (no Network
     DNS/VLAN profile control).
   - Prefer DNS that can reach the DC (explicit list, profile DNS on single Customize,
     or DHCP that hands out the DC).
5. After SUCCESS, confirm in the guest: domain membership + reboot completed.
6. Keep this table updated when re-validating Server / Win11.

## Security

Join passwords stay server-side when using profile credentials; they are never sent to the browser.
On the guest (2.6.7+), `setup.ps1` scrubs `SetupPs1B64` / `C:\GuestOS\setup.ps1` at final completion (after the post-join reboot) so the AD password is not left on disk.
