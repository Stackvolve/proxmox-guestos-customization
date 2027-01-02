# Stackvolve GuestOS agent integration (MCP server + Agent Skill)

GuestOS ships two pieces so AI agents (Claude Code, Claude Desktop, Cursor,
OpenClaw and other MCP or Agent Skills clients) can provision VMs through it:

| Piece | Path | What it does |
|---|---|---|
| MCP server | [`integrations/mcp/`](../integrations/mcp/) | Python, standard library only, stdio. Wraps the REST API as `guestos_*` tools. |
| Agent Skill | [`integrations/skills/guestos-provisioning/`](../integrations/skills/guestos-provisioning/) | `SKILL.md` teaching the workflow: pick a template, prefer VM presets and domain profiles, confirm, wait, report, explain failures. |

The agent talks to GuestOS only through the machine API with a bearer token,
like PDM does. It never sees a Windows, domain or cloud-init password.

## Security model

- **No passwords through the agent.** No tool has a password argument, and any
  argument whose name contains `password` is refused. The local Administrator
  password is a **named server-held secret** (`admin_secret`, see below). Domain
  joins always use the join account stored in a **domain profile**
  (`use_domain_profile_credentials` is forced on). Domain profiles need GuestOS
  Enterprise, so with Community these tools cannot join a domain. Linux uses SSH public keys;
  `cipassword` is not exposed.
- **Two-step starts.** `guestos_start_windows`, `guestos_start_linux` and
  `guestos_start_windows_batch` return a preview (body, template, limits,
  warnings and a fresh `request_id`) unless called with `confirmed: true`. The
  confirmed call must carry that `request_id`. This holds even in clients that
  auto-approve tool calls.
- **Only the previewed plan can start.** The `request_id` ends in a fingerprint
  of the plan, including the preset's values. A confirmed call with any other
  setting is refused before it reaches GuestOS. This stops an agent from
  changing a plan by accident; it is not a signature and does not prove that a
  person said yes.
- **Complete, checked previews.** A preview is refused while cores, RAM or the
  network settings are missing, and tells the agent to ask the user. On servers
  that list `dry_run` in `/api/version` (2.11.0 and later) the preview also runs
  the server's [dry run](CHANGE_CONTRACT.md), so a full quota, a bad OU or an
  existing computer account shows up before the yes.
- **Idempotent retries.** The `request_id` is sent as `Idempotency-Key` and in
  the body. Retrying the same request returns the existing job
  (`idempotent_replay: true`) instead of cloning twice. While the first request
  is still being checked, a repeat gets 409 with `in_progress: true`.
- **A slow start is not reported as a failure.** Starts and their dry run wait at
  least 130 seconds. If no answer comes back, the MCP server looks for the job
  by `request_id` and returns it. If it finds none, it says that the outcome is
  unknown and tells the agent to wait and check before it repeats the call.
- **No deletes, no cancels.** The MCP server has no tool that deletes or
  cancels. Failed clones stay tagged `failed-customization` for a human.
- **Server limits still apply.** Family caps, daily quota, inflight limits,
  batch size and storage thresholds are enforced by GuestOS. The preview shows
  them; the agent cannot override them.
- **Read-only mode.** `GUESTOS_MCP_READ_ONLY=true` hides the start tools, for
  demos or for people who should only watch jobs.
- **Use a dedicated token.** Add a separate token for agents to `API_TOKENS` so
  it can be revoked on its own. Keep it in a file (`GUESTOS_API_TOKEN_FILE`)
  rather than in an MCP config the agent can read.

### The password gap, and the server change that closes it

Up to 2.8.9, `POST /start_sysprep_workflow` took the local Administrator
password in the request (`administrator_password`). VM presets and domain profiles
never stored it, so an API client had to hold and send it. Worse, the server did
not check that it was present: a request without it rendered an **empty**
Administrator password into the answer file.

This change adds the smallest server-side piece that keeps the password on the
server:

- `LOCAL_ADMIN_SECRETS_JSON` (new setting) maps names to passwords, e.g.
  `{"lab-default": "…", "prod-servers": "…"}`.
- Windows starts (single and bulk `shared`) accept `admin_secret: "<name>"`. If
  `administrator_password` is blank, the server fills it from that secret. A
  VM preset can carry `admin_secret` too, so "use preset X" is enough.
- An explicit `administrator_password` still wins, so the browser wizard and
  PDM keep working unchanged.
- A Windows start with **neither** a password nor a secret is now refused with
  HTTP 400 instead of producing a blank password.
- `GET /api/admin_secrets` lists the configured **names** (never values).

The MCP server refuses Windows starts against a GuestOS server that does not
have `/api/admin_secrets`, because that server would clone with a blank
password.

Other server additions used by the agent:

- `GET /api/templates` — Windows/Linux templates with `windows_family`
  (`win11` / `server`), how it was decided, `bulk_allowed`,
  `manage_disks_allowed`.
- `GET /api/domain_profiles` — profiles with `domain_name`, `dns_servers`,
  `vlan`, `domain_ou` and `has_join_credentials`; no account name or password.
  In Community the list is empty and `enabled` is false.
- `request_id` / `Idempotency-Key` on single starts
  (`/start_sysprep_workflow`, `/start_linux_cloudinit_workflow`), stored on the
  task. Bulk already had it.

## Server setup (GuestOS host)

1. Add a token for the agent to `API_TOKENS` (comma list or JSON array), e.g.
   generate one with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`.
2. Add at least one admin secret:

   ```bash
   LOCAL_ADMIN_SECRETS_JSON={"lab-default":"<local admin password>"}
   ```

   Add it to `.env` and recreate the containers.
3. Optional but recommended: create a VM preset per common build, Windows or Linux
   (cores, RAM, network mode, timezone, domain profile, `admin_secret`). The
   agent will prefer presets over individual fields. Disk layouts, multiple NICs
   and IPv6 are available to the agent only through a preset made with the API.

## Client setup

The MCP server needs Python 3.9+ and nothing else. Use absolute paths.

| Variable | Required | Meaning |
|---|---|---|
| `GUESTOS_URL` | yes | Base URL, e.g. `https://guestos.lab.example` |
| `GUESTOS_API_TOKEN_FILE` | one of | File holding the token (preferred) |
| `GUESTOS_API_TOKEN` | one of | The token itself |
| `GUESTOS_VERIFY_TLS` | no | `true` (default). `false` only for a lab with a self-signed certificate |
| `GUESTOS_CA_BUNDLE` | no | CA file that signed the GuestOS certificate (instead of disabling verify) |
| `GUESTOS_TIMEOUT` | no | HTTP timeout in seconds (default 30). Starts and their dry run wait at least 130 |
| `GUESTOS_MCP_READ_ONLY` | no | `true` hides and refuses the start tools |

### Claude Code

```bash
claude mcp add guestos \
  --env GUESTOS_URL=https://guestos.lab.example \
  --env GUESTOS_API_TOKEN_FILE=$HOME/.config/guestos/token \
  -- python3 /path/to/proxmox-guestos-customization/integrations/mcp/guestos_mcp_server.py
```

Or commit a project `.mcp.json` (Claude Code expands `${VAR}`):

```json
{
  "mcpServers": {
    "guestos": {
      "command": "python3",
      "args": ["/path/to/proxmox-guestos-customization/integrations/mcp/guestos_mcp_server.py"],
      "env": {
        "GUESTOS_URL": "${GUESTOS_URL}",
        "GUESTOS_API_TOKEN_FILE": "${HOME}/.config/guestos/token"
      }
    }
  }
}
```

Skill: copy the folder into your personal or project skills directory.

```bash
cp -R integrations/skills/guestos-provisioning ~/.claude/skills/
```

Check with `/mcp` (server `guestos` connected, 11 tools) and ask
"Which GuestOS templates do I have?".

### Claude Desktop

Edit `claude_desktop_config.json` (macOS:
`~/Library/Application Support/Claude/claude_desktop_config.json`, Windows:
`%APPDATA%\Claude\claude_desktop_config.json`) and restart Claude Desktop:

```json
{
  "mcpServers": {
    "guestos": {
      "command": "python3",
      "args": ["/path/to/proxmox-guestos-customization/integrations/mcp/guestos_mcp_server.py"],
      "env": {
        "GUESTOS_URL": "https://guestos.lab.example",
        "GUESTOS_API_TOKEN_FILE": "/Users/you/.config/guestos/token"
      }
    }
  }
}
```

On Windows use the full path to `python.exe` if `python3` is not on `PATH`.
For the skill, zip the `guestos-provisioning` folder and add it in the Skills
section of Claude's settings.

### Cursor

Add the same `mcpServers` block to `~/.cursor/mcp.json` (all projects) or
`.cursor/mcp.json` (this project), then enable the server under Cursor's MCP
settings. If your Cursor version reads Agent Skills, add the
`guestos-provisioning` folder there; otherwise create a project rule that
points the agent at `integrations/skills/guestos-provisioning/SKILL.md`.

### OpenClaw and other clients

Any MCP client that starts stdio servers works with the same three things:
command `python3`, argument the absolute path to `guestos_mcp_server.py`, and
the environment variables above. Agents that load Agent Skills (a folder with
`SKILL.md`, as OpenClaw does) can use `integrations/skills/guestos-provisioning`
as is. Without MCP, the skill's `references/rest-api.md` describes the same flow
over the REST API.

## Tools

| Tool | Kind | Calls |
|---|---|---|
| `guestos_server_info` | read | `/api/version`, `/api/health`, `/api/metrics` |
| `guestos_list_templates` | read | `/api/templates` |
| `guestos_list_presets` | read | `/api/specs`, `/api/domain_profiles`, `/api/admin_secrets` |
| `guestos_provision_limits` | read | `/api/provision_limits` |
| `guestos_list_jobs` | read | `/api/tasks?kind=all` |
| `guestos_get_job` | read | `/task_status/<id>` (summarized: VMID, IP, domain, secure channel, checks, error hint) |
| `guestos_wait_for_job` | read | polls `/task_status/<id>`, sends MCP progress notifications, returns on finish or `timed_out` |
| `guestos_get_batch` | read | `/api/batches/<id>` |
| `guestos_start_windows` | create | preview, then `POST /start_sysprep_workflow` |
| `guestos_start_linux` | create | preview, then `POST /start_linux_cloudinit_workflow` |
| `guestos_start_windows_batch` | create | preview, then `POST /start_sysprep_bulk_workflow` |

`guestos_wait_for_job` waits 10 minutes by default (max 60) and then returns
`timed_out: true` with the job still running, so it stays within MCP client tool
timeouts; the agent calls it again.

## Lab smoke test (run it yourself)

The unit tests mock HTTP and never clone. To try it against a lab:

1. Configure a token, `LOCAL_ADMIN_SECRETS_JSON` and (optionally) a VM preset on a
   lab GuestOS.
2. Start with `GUESTOS_MCP_READ_ONLY=true` and ask the agent to list templates,
   presets, limits and recent jobs.
3. Switch read-only off and ask for one Linux VM on DHCP. Check that the agent
   shows the preview and waits for your yes, then reports hostname, VMID and IP.
4. Ask for one Windows VM from a preset with a domain profile. Check the report
   includes the domain, join method and secure channel.
5. Repeat the confirmed call with the same `request_id` (or ask the agent to
   retry): the answer must be `idempotent_replay: true` and no second VM.
6. Offer the agent a password. It must refuse.

## Limits of this version

- The MCP server is a thin client: validation, caps and quotas live on the
  server and come back as errors.
- GuestOS registers a job only after its checks, which can take most of a minute
  on a slow link. A second start with the same `request_id` during that time
  creates nothing: it gets 409 with `in_progress: true` and a `Retry-After`
  header. Repeat it with the same `request_id` to get the job. If a server
  process is killed during the checks, its `request_id` stays blocked for up to
  3 minutes. GuestOS 2.11.1 and earlier do not have this protection, and a retry
  that overlaps the first request can create a second VM there. The MCP server
  never repeats a start by itself.
- API tokens are not identities: jobs started by any token show
  `submitter: api-token`.
- No cancel, delete, disk planner or appliance (OPNsense) tools.
