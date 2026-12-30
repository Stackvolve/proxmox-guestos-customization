# Windows golden-image checklist

GuestOS only customizes **Proxmox Windows templates** (clone → Sysprep). Use this
checklist before the first Customize / Clone + Sysprep job.

Validated in lab: see **[VALIDATED_MATRIX.md](VALIDATED_MATRIX.md)** (versions +
editions). Short form: Server **2019 Standard Evaluation**, Server **2022
Standard** (VL), Server **2025 Datacenter Evaluation** (static IP only),
**Windows 11** (incl. 25H2). Other years/editions (2016, Datacenter, VL 2019 /
2025, …) share the same code path — community test reports wanted.

## Required

1. **Install Windows** in a disposable VM (VirtIO drivers recommended for disk/NIC).
2. Install the **QEMU Guest Agent** and confirm it reports online in Proxmox
   (VM → Summary / guest agent).
3. In Proxmox **Options**, enable **QEMU Guest Agent** for the VM.
4. Set QEMU **OS Type** to a Windows value (`win10`, `win11`, …). GuestOS filters
   templates by this `ostype`. Proxmox does **not** encode Server year in `ostype`.
5. Set a known local **Administrator** password (GuestOS Sysprep will set a new
   password from the wizard / API payload).
6. Prefer a **clean** image: no half-finished domain join, guest agent healthy
   after reboot. Every non-built-in local account on the template (for example
   the user you installed Windows with) is **removed** from clones; only the
   built-in Administrator stays enabled.
7. **Finish Windows Update** before converting: reboot until no reboot is
   pending. A template captured with a pending reboot still works, but every
   clone waits for servicing and restarts once before Sysprep (several minutes
   per clone).
8. **Win10/11:** do not update Store apps for the template user. An app
   updated for one user only makes Sysprep fail with 0x80073cf2; GuestOS blocks
   Store updates during customize and, if Sysprep still names such apps,
   removes them and retries once (`SYSPREP_APPX_GUARD`).
9. **Do not** leave the golden image already generalized in a broken state.
   GuestOS runs `sysprep /generalize /oobe` on the **clone**, not on the template.
10. **Convert to template** in Proxmox (right-click → Convert to template).

## Network readiness

- Clones attach to `PRIMARY_BRIDGE` (or the bridge chosen in the wizard).
- The wizard lists **one set of unique bridge names** from the cluster (not a
  per-host dump). Keep bridge / SDN VNet names **identical on every node**
  where clones may land so the chosen bridge exists on the target host.
- **Proxmox SDN:** after you create a VNet and click Apply, it appears as a
  Linux bridge with that VNet’s name. Set `PRIMARY_BRIDGE` / wizard bridge to
  the **VNet name**. Leave GuestOS **VLAN** empty unless the VNet is
  VLAN-aware and you intentionally need a guest tag (many SDN zones reject
  `tag=` on the NIC). DNS/gateway/AD must be reachable **on that VNet**.
- Static IP customize needs a free address, correct prefix/gateway/DNS.
- Domain join needs DNS that can resolve the domain controller (see
  [AD_VALIDATION.md](AD_VALIDATION.md)).

## Template tags (resource family)

GuestOS classifies caps primarily from Proxmox **tags**:

| Tag | Family | Caps (defaults) |
|-----|--------|-----------------|
| `windows11` | Win11 / VDI | 8 cores, 64 GB RAM, 600 GB requested disks |
| `windowsserver2019` / `windowsserver2022` / `windowsserver2025` (or any `windowsserver*`) | Server | 16 cores, 64 GB RAM, 2 TB requested disks |

Lab examples: template **127** → `windows11`; template **120** → `windowsserver2019`.

Also accepted: name heuristics (`server2022`, `ws2025`, …) and tags such as
`guestos-disk`, `server2019`, `server2022`, `server2025`, `win11`, `vdi`.

## Optional: Configure disks (Windows Server family)

`manage_disks` attaches/onlines/extends OS, data, and pagefile volumes at
customize time. It is **not** available for Win11 (flat disk layout) — the Disks
wizard step is hidden for `windows11` templates and the API rejects
`manage_disks=true` for non-Server families.

The UI **disk planner** inventories the template (`GET /api/templates/<vmid>/disks`),
shows bus keys and current sizes, and lets the admin assign each secondary as
**Data**, **Pagefile**, or **Leave as-is**, swap roles, and grow target sizes
(never shrink). The submitted `disks[]` plan may include `source_key` (e.g.
`scsi2`) so reconcile binds the chosen slot on the clone. Matching order:
`source_key` → serial → size best-fit → attach new. There is **no** silent
server-side 16/50 GB default — the job must send an explicit plan.

The template must be recognized as **Windows Server** via **name or tags**, for example:

- Name contains: `server2019`, `server2022`, `server2025`, `win2019`, `ws2022`, …
- Or tags such as: `windowsserver2019`, `windowsserver2022`, `windowsserver2025`,
  `guestos-disk`, `guestos-disks`, `server2022`, …

If `manage_disks=true` on a non-Server template, the job **fails validation**
(no silent skip). Disk customize is exposed in the **GuestOS UI / machine API**,
not in the PDM Customize button.

**EFI / TPM:** UEFI templates may include `efidisk0` and optionally `tpmstate0`.
Those firmware volumes are **not** treated as OS/data/pagefile disks and are
left alone. Configure disks allocates new `scsi`/`virtio`/… bus slots for
pagefile/data when needed, or reuses existing non-boot disks via the planner
`source_key` / serial / size match.

## What GuestOS does on the clone

1. Clone the template and power on; wait for a stable guest agent, then wait
   until Windows reports enough uptime, no pending reboot and no servicing work
   (`SYSPREP_READINESS=probe`). If a reboot is still pending after that wait,
   the clone is restarted once. If the guest agent stops answering while files
   are written, GuestOS restarts it from inside the guest (one-off SYSTEM task
   `GuestOS-RestartQGA`).
2. For Windows Server **volume-license** templates, detect edition and inject a
   Microsoft GVLK into unattend specialize `ProductKey` when the request omits
   `product_key`, so OOBE does not stop on Enter product key. (Unattend cannot
   click **Do this later**; empty Setup `ProductKey`/`WillShowUI` in specialize
   fails.) Pass `product_key` to use your own key instead.
   **Evaluation** images never get a VL GVLK — that combination fails OOBE
   `InstallPid` (`0xC004F015`) and blocks post-OOBE setup (regression found when
   Server 2022 GVLK auto-inject was added; fixed in 2.6.3 — see
   [FAILURE_RUNBOOK.md](FAILURE_RUNBOOK.md#evaluation-vs-gvlk-server-2019-regression)).
3. Write `unattended.xml` and persist `setup.ps1` as
   `HKLM\SOFTWARE\GuestOS\SetupPs1B64` (specialize deletes loose Sysprep/ProgramData
   copies; embedding in unattend hung Sysprep). Specialize registers scheduled task
   **`GuestOS-Setup`** (SYSTEM AtStartup) which extracts and runs setup — **no AutoLogon**.
   Unattend creates a short-lived `GuestOSOobe` local admin so Win10/11 client OOBE
   does not stop on “Who's going to use this device?” (`HideLocalAccountScreen` is
   Server-only); `setup.ps1` removes that account after enabling built-in Administrator.
   The scheduled task also has a first-boot trigger (30 s after registration,
   repeating every minute for 24 h) because AtStartup is missed when the task
   is registered during specialize on the same boot.
   Large staging writes use chunked guest-agent transfers.
4. On Win10/11, block Store auto-updates (restored by `setup.ps1`), then run
   Sysprep generalize/OOBE. After OOBE the task runs `setup.ps1`: it waits for
   Windows to finish OOBE and for the OOBE session to end, then does network /
   template account cleanup / optional domain join / disk letters and leaves
   the login screen.
5. Verify durable setup markers, expected hostname/IP, for a domain join the
   guest's secure channel to a DC, and that Windows finished its own first start,
   before marking SUCCESS.

If a job fails mid-flight, the clone may remain on the cluster — see
[FAILURE_RUNBOOK.md](FAILURE_RUNBOOK.md).

## Windows 10/11 first start

After Sysprep, Windows 10/11 runs its own first-start app (OOBE), the one that asks
for a language and an account on a new PC. That app can crash: Windows then restarts
by itself and the console stays at “Why did my PC restart?”. We saw this once in our
lab with Windows 11 25H2 (2026-12-30). The cause inside Windows is not known.

So GuestOS **skips that app by default** since 2.13.0: it adds `SkipMachineOOBE` and
`SkipUserOOBE` to the answer file of Windows 10/11 clones. Windows Server is never
changed. Eight of eight Windows 11 lab builds were clean this way
([VALIDATED_MATRIX.md](VALIDATED_MATRIX.md)); Windows 10 has not been run in our lab.

**Microsoft advises against `SkipMachineOOBE`** and may drop it in a later Windows
version. GuestOS still answers the pages of the app in advance, the way
[Microsoft recommends](https://learn.microsoft.com/en-us/windows-hardware/customize/desktop/automate-oobe),
so a Windows that ignores the setting runs the app as before. To always run it that
way, set `WINDOWS_SKIP_OOBE=false` in `.env` and recreate the containers.

With either way, a build only ends with SUCCESS when Windows reports its first start
as complete (`ImageState=IMAGE_STATE_COMPLETE`, no OOBE or setup in progress). If it
does not, the job fails with “Windows did not finish its first start”.

## Guest agent on one CPU

On Windows VMs with more than two CPUs, some guest agent replies never reach
Proxmox. The command runs, but the VirtIO serial driver refuses the reply. In our
lab (Server 2022, virtio-win 0.1.271) about one ping in eight was lost with four
CPUs when several callers used the agent at once, and none with two.

`WINDOWS_AGENT_PIN=true` works around it. It is **off by default**, because it has
only been tested on one Proxmox server with Server 2022: not with backups,
Windows 11 or a pagefile disk. `setup.ps1` then changes two things on every new
clone, and the template needs no change:

- the interrupt of the VirtIO serial device goes to CPU 0 (its `Affinity Policy`
  registry key);
- the scheduled task `GuestOS-AgentPin` (SYSTEM) puts the threads of `qemu-ga` on
  CPU 0, at startup and after a restart of the agent service. It runs
  `C:\Windows\GuestOS\agent-pin.ps1` and writes the result to `agent-pin.log`
  next to it.

Programs that the agent starts still use all CPUs. The setting needs a restart:
domain joins and pagefile disks restart anyway, other builds with more than two
CPUs restart once more. If a domain join fails, GuestOS does not restart the VM,
and the setting starts with the next restart.

Limits:

- It works around the driver. It does not cure an agent that hangs for good
  ([virtio-win issue 1416](https://github.com/virtio-win/kvm-guest-drivers-windows/issues/1416)).
- It covers the finished VM. While GuestOS prepares the clone, before Sysprep,
  replies can still be lost. Use
  [setup files on a CD](INSTALL.md#windows-setup-files-on-a-cd) for that part.
- Reinstalling the VirtIO serial driver, or moving the device to another PCI
  slot, can drop the interrupt part.
- A group policy that allows only signed PowerShell scripts blocks the task.

Turning the setting off again affects new builds only. To undo it in a finished VM,
run this in PowerShell as administrator, then restart Windows:

```powershell
Unregister-ScheduledTask -TaskName GuestOS-AgentPin -Confirm:$false
Remove-Item C:\Windows\GuestOS\agent-pin.* -Force
Get-PnpDevice -PresentOnly | Where-Object InstanceId -match 'VEN_1AF4&DEV_1(003|043)' | ForEach-Object {
    Remove-Item "HKLM:\SYSTEM\CurrentControlSet\Enum\$($_.InstanceId)\Device Parameters\Interrupt Management\Affinity Policy" -Recurse
}
```

## Smoke tip

Use a **disposable** template clone (or accept that failed smoke jobs leave
orphaned VMs to delete). Do not point first tests at production golden images
you cannot recreate. Lab-validated: Server 2019 Eval, Server 2022 VL, Win11;
Server 2025 Datacenter Eval with static IP only. For Server 2025, run at least
one single Customize (with your join and disk settings) before production.
