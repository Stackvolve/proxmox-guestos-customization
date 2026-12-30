# Validated Windows versions and editions

GuestOS supports a **Windows Server family** (2016–2025) and **Windows 11** in
code. The maintainer lab cannot cover every year × edition × channel. This page
is the single source of truth for **what has been live-tested** vs **what still
needs community reports**.

**GuestOS release when this matrix was last updated:** see [VERSION](../VERSION)
(matrix date below). Prefer current `main` / latest GHCR tag when testing.

**Matrix date:** 2026-12-27 (current build: Win11 25H2 DHCP+AD, Server 2019
Eval DHCP+AD, Server 2025 Standard DHCP+AD, Server 2022 workgroup, Ubuntu; see
[Current build](#current-build-2026-12)). Rows not re-run since are from the
2026-08 rounds on GuestOS **2.7.1–2.8.2**.

## What “lab OK” means

A row marked **OK** means a disposable template clone completed Clone + Sysprep
to task `SUCCESS` with the features listed (typically DHCP, optional AD join,
optional Server disks). It does **not** mean Microsoft support, activation
licensing advice, or production certification.

| Symbol | Meaning |
|--------|---------|
| **OK** | Live lab success on maintainer hardware |
| **Code** | Supported in GuestOS (tags/GVLK/unattend branches); **no live report yet** |
| **—** | Out of scope or not applicable |

## Lab-validated (maintainer)

| OS | Channel / edition (as seen by guest) | Tag used | DHCP | Static IP | AD join | Configure disks | Notes |
|----|--------------------------------------|----------|------|-----------|---------|-----------------|-------|
| Windows Server **2019** | **Standard Evaluation** (`ServerStandardEval`) | `windowsserver2019` | OK | OK | OK | OK | Eval path (no VL GVLK); DHCP+AD+disks reconfirmed 2.7.1; static `192.168.123.210` + AD+disks 2026-08-14 (`S19ST224349`); DHCP+AD reconfirmed 2026-12-27 on the 2.12.0 code (`SMKW12271900`, VMID 115) |
| Windows Server **2022** | **Standard** volume-license (`ServerStandard`) | `windowsserver2022` | OK | — | OK | OK | Auto GVLK for OOBE; reconfirmed 2.7.1 (DHCP+AD+disks) |
| Windows Server **2025** | **Standard** volume-license (`ServerStandard`) | `windowsserver2025` | OK | — | OK | OK | DHCP+AD 2026-12-27 on the 2.12.0 code (`SMKW12271942`, template `108`); DHCP+AD+disks same day (`SMKW12272024`: C: OS, P: 8G pagefile, D: 20G, E: 10G); auto GVLK for OOBE |
| Windows Server **2025** | **Datacenter Evaluation** | `windowsserver2025` | — | OK | — | — | Eval path; static IP smoke 2026-08 |
| Windows **11** | Desktop / VDI template | `windows11` | OK | OK | OK | — | Disks N/A (Win11); DHCP+AD reconfirmed 2.7.1; static `192.168.123.211` + AD 2026-08-16 (`W11ST191727`, ODJ). **25H2** (`26200.8894`) DHCP+AD empty OU 2026-08-17 (`W25E190624`) and 2026-08-18 (`W25SJ193708`, `sccmjoin`) joined `CN=Computers` via downlevel (not a production path). Explicit Target OU `CN=Computers` 2026-08-18 (`W25CN201831`) **failed** NetJoin `0x2` / “is not an OU”. From 2.8.3 admit requires a real `OU=…`. |

Lab smoke helpers: `scripts/smoke/guestos_smoke.py` (one clone end to end, see
[SMOKE_BACKLOG.md](SMOKE_BACKLOG.md)) and `scripts/lab_full_feature_smoke.py`
(see [AD_VALIDATION.md](AD_VALIDATION.md)).

### Current build (2026-12)

Runs on 2026-12-09 to 2026-12-11 while building 2.8.8 to 2.8.10 (readiness
probe, OOBE-aware `setup.ps1`, first-boot trigger, Store-app guard, in-guest
QEMU agent restart), plus later 2.12.0 lab rounds. New lab network: VLAN 5,
DC/DNS `192.168.124.191`, domain `lab.test`.

| Template | Run | Result |
|----------|-----|--------|
| `121` Win11 **25H2** (build 26200), tag `windows11` | DHCP + AD via late `Add-Computer`, blank Target OU, Domain Admin join account, 2–6 cores / 4–8 GiB | OK, 11 of 13 runs (2 more on 2026-12-11 with the 2.8.10 UI: 16:35 and 17:31); the 2 failures (a verify failure while fixing the OOBE race, and the lost guest agent on VMID 136) led to fixes in 2.8.8 and 2.8.9. 12–18 min per clone; this template has a reboot pending in every clone (about 3 min of it). Summary `secure channel ok via \\WIN-OP4EHT86289.lab.test`. Store auto-update block and restore confirmed (VMID 135). |
| `127` Win11, tag `windows11` | DHCP + AD, blank Target OU, Domain Admin, 4 cores / 8 GiB | OK 2026-12-27, VMID **115** `SMKW12270036`, 14:28, first `LAB\Administrator` sign-in stayed logged on (`LaunchUserOOBE=0`). |
| `120` Server 2019 **Standard Evaluation**, tag `windowsserver2019` | DHCP + AD via late `Add-Computer`, blank Target OU, Domain Admin, 2 cores / 4 GiB | OK 2026-12-27, VMID **115** `SMKW12271900`, 10:04, DHCP `192.168.124.38`, `domain[lab.test]: joined (lab.test, add-computer, host DC reachable, ou=(empty), secure channel ok via \\WIN-OP4EHT86289.lab.test)`. Guest `17763.8146`. First `Add-Computer` attempt reported the domain unreachable; retry joined. `setup.done=ok-after-reboot`. Setup files came from the CD. |
| `108` Server 2025 **Standard**, tag `windowsserver2025` | DHCP + AD via late `Add-Computer`, blank Target OU, Domain Admin, 4 cores / 8 GiB | OK 2026-12-27, VMID **115** `SMKW12271942`, 8:54, DHCP `192.168.124.39`, `domain[lab.test]: joined (lab.test, add-computer, host DC reachable, ou=(empty), secure channel ok via \\WIN-OP4EHT86289.lab.test)`. Guest `26100.32370`. Worker: `Using Server GVLK` for `ServerStandard`. `setup.done=ok-after-reboot`. Setup files came from the CD. First console sign-in reported fine by the operator. |
| `108` Server 2025 **Standard**, tag `windowsserver2025` | DHCP + AD + disks (OS + 8G pagefile P: + 20G D: + 10G E:), 4 cores / 8 GiB | OK 2026-12-27, VMID **115** `SMKW12272024`, DHCP `192.168.124.40`, join + secure channel ok. Verify: `disks: os=C: 44G ok; pagefile=P: 7G in use; data=D: 19G ok; data=E: 9G ok`. `setup.log`: disks brought online, `P:\pagefile.sys 2048-8192`. `D:\$RECYCLE.BIN` and `E:\$RECYCLE.BIN` absent after setup. |
| Server 2025, tag `windowsserver2025` | AD join into a real `OU=…`, on a GuestOS set up by the suite installer (2.13.0 test build, limited Proxmox account) | OK 2026-12-29, reported by the operator: the computer joined the OU. Join account, VMID and job summary not recorded. |
| `130` Server 2022, tag `windowsserver2022` | Encrypted setup CD, AD join into `OU=GuestOS-Test`, Domain Admin, 2 cores / 4 GiB, GuestOS 2.13.0-rc.3 set up by the suite installer | OK 2026-12-30, VMID **116**, 6:59. One-time key and CD gone afterwards, no files through the guest agent. |
| `121` Win11 25H2, tag `windows11` | Bulk of two, encrypted setup CD, AD join into `OU=GuestOS-Test`, Domain Admin, 2 cores / 4 GiB, same GuestOS | OK 2026-12-30, VMIDs **117** and **118**, but 26:17: `defaultuser0` stayed signed in for 10 min (`win11-oobe-restart` in [SMOKE_BACKLOG.md](SMOKE_BACKLOG.md)). |
| `121` Win11 25H2, tag `windows11` | Encrypted setup CD, AD join into `OU=GuestOS-Test`, Domain Admin, 4 cores / 4 GiB, GuestOS 2.13.0-rc.4 | OK 2026-12-30, VMID **116**, 12:57. Nobody signed in, no automatic sign-in, `defaultuser0` and `GuestOSOobe` gone; no desktop seen during the build. |
| `127` Win11, tag `windows11` (UEFI, TPM 2.0, VirtIO SCSI) | Windows' own first start skipped (`WINDOWS_SKIP_OOBE`), encrypted setup CD, AD join into `OU=GuestOS-Test`, join account with rights on that OU only, 4 cores / 4 GiB, GuestOS 2.13.0-rc.6 | OK 2026-12-30, 3 of 3: 9:40, 9:34, 8:40. First start complete, nobody signed in. |
| `127` Win11, tag `windows11` | The same as a bulk of two, 2 cores / 4 GiB each | OK 2026-12-30, both, 10:11. |
| `121` Win11 25H2, tag `windows11` (SeaBIOS, SATA, restart pending) | The same as the single builds from `127` | OK 2026-12-30, 3 of 3: 11:47, 11:56, 13:17. This is the template of the crash on 2.13.0-rc.4 (`win11-oobe-recovery` in [SMOKE_BACKLOG.md](SMOKE_BACKLOG.md)). |
| `130` Server 2022, tag `windowsserver2022` | Encrypted setup CD, same OU and join account, 2 cores / 4 GiB, GuestOS 2.13.0-rc.6 with `WINDOWS_SKIP_OOBE` on (not used for Server) | OK 2026-12-30, 7:09. With an account that may not upload the CD, the build stopped as intended (3:40). |
| `130` Server 2022 | Encrypted setup CD refused by Proxmox (account without `Datastore.AllocateTemplate`), GuestOS 2.13.0-rc.4 | OK 2026-12-30, VMID **116**, 3:36: the build stopped with `setup_cd_encrypted`, and no setup files, key or CD were left. |
| `130` Server 2022, tag `windowsserver2022` | Workgroup, DHCP, 2 cores / 4 GiB | OK, 7 runs (2 lab-side failures: a PVE permission error, a stale worker); 6:36 with the first-boot trigger change (was 7:45). |
| `137` Ubuntu cloud image, tag `guestos-linux` | cloud-init, DHCP | OK, 6 runs, 1–3 min. |

Not re-run on the current build: static IP, ODJ, Server 2025 Datacenter Eval
(open items in [SMOKE_BACKLOG.md](SMOKE_BACKLOG.md)).

## Lab-validated Linux (maintainer)

| OS | Template notes | DHCP | Static IP | OS disk grow | Freeze/detach cloud-init | Multi-NIC | Notes |
|----|----------------|------|-----------|--------------|--------------------------|-----------|-------|
| **Ubuntu 24.04** cloud | `ostype` `l26`, QEMU GA | — | OK | OK | OK | OK | 2.7.1 lab 2026-08-12 (`scripts/lab_linux_smoke.py`); multi-NIC smoked 2026-08-11 |

See [LINUX_TEMPLATE.md](LINUX_TEMPLATE.md).

## Supported in code — community testing wanted

These are first-class in tags / GVLK tables / Server disk path, but the
maintainer has **not** run a full live Sysprep+verify (or has only partial
coverage). **Please report** success or failure.

| OS | Edition / channel | GuestOS support | Priority ask |
|----|-------------------|-----------------|--------------|
| Server **2019** | Standard (VL / MAK / KMS client) | Code (GVLK Standard) | High — mirror of Eval lab, VL SKU |
| Server **2019** | Datacenter (VL or Eval) | Code (GVLK DC / Eval skip) | High |
| Server **2022** | Datacenter (VL or Eval) | Code | High |
| Server **2022** | Standard **Evaluation** | Code (Eval skip) | Medium |
| Server **2025** | Datacenter **VL** | Code (tags + GVLK) | High — Standard VL DHCP+AD smoked 2026-12-27; Datacenter VL and disks still open |
| Server **2025** | Datacenter Eval + AD and/or disks | Partial lab (static only) | High — extend the Eval row |
| Server **2016** | Standard / Datacenter (VL or Eval) | Code (GVLK 2016) | Medium |
| Windows **11** | Other builds / editions than the lab template | Code (Win11 family) | Medium — note build |
| Windows **10** | Desktop | Not a separate family | Low — may work as `win10` ostype; report if used |

**Not requested (unless you hit a bug):** in-place Sysprep of existing VMs
(disabled), Server disk customize on Win11.

## How to report a test result

Open a GitHub issue (or comment on an existing matrix issue) with:

1. **GuestOS version** (`GET /api/version` → `version` + `build_time` if present).
2. **Windows:** year, edition/channel (Eval vs VL), caption from WMI if known  
   (`Win32_OperatingSystem.Caption` / `OperatingSystemSKU` / edition id).
3. **Proxmox template tag(s)** and approximate guest build number.
4. **Features exercised:** DHCP or static; AD join yes/no; `manage_disks` yes/no.
5. **Outcome:** `SUCCESS` / `FAILURE` + task message or worker log lines  
   (`Using Server GVLK…` / `Skipping GVLK for Evaluation…` / errors).
6. Optional: confirm hostname, domain membership, drive letters after SUCCESS.

Suggested issue title:

```text
Validation: Server 2025 Standard VL — SUCCESS (DHCP + AD, no disks)
```

or

```text
Validation: Server 2019 Datacenter Eval — FAILURE at 98% (paste log)
```

Maintainers will update this matrix when reports are confirmed.

## Feature coverage (lab)

| Feature | 2019 Eval | 2022 Standard VL | 2025 Datacenter Eval | Win11 | Ubuntu 24.04 |
|---------|-----------|------------------|----------------------|-------|--------------|
| Clone + customize + verify | OK | OK | OK | OK | OK (cloud-init) |
| DHCP | OK | OK | — | OK | — |
| Static IP | OK | — | OK | OK | OK |
| AD join (`lab.test`) | OK | OK | — | OK | N/A |
| Disks (OS + pagefile + data) | OK | OK | — | N/A | OS grow OK |
| Bulk Win11 batch | — | — | — | Lab-exercised separately | N/A |
| IPv6 / multi-NIC | Not smoked | Not smoked | Not smoked | Not smoked | Lab OK (2-NIC) |

Static IP is lab-OK on Server **2019** Eval (DHCP+AD path also OK; static+AD+disks
2026-08-14), **Win11** (`192.168.123.211` + AD, ODJ, 2026-08-16), Server **2025**
Datacenter Eval, and Ubuntu. Windows IPv6/multi-NIC remain unit-covered only.

## Related docs

- Golden image prep: [WINDOWS_TEMPLATE.md](WINDOWS_TEMPLATE.md), [LINUX_TEMPLATE.md](LINUX_TEMPLATE.md)
- AD join checklist: [AD_VALIDATION.md](AD_VALIDATION.md)
- vs vSphere Customization Spec: [VMWARE_GAP_ANALYSIS.md](VMWARE_GAP_ANALYSIS.md)
- Next-round smoke backlog (NTP, etc.): [SMOKE_BACKLOG.md](SMOKE_BACKLOG.md)
- Eval vs GVLK: [FAILURE_RUNBOOK.md](FAILURE_RUNBOOK.md#evaluation-vs-gvlk-server-2019-regression)
- Failure triage: [FAILURE_RUNBOOK.md](FAILURE_RUNBOOK.md)
