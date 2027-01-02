# GuestOS over the REST API (no MCP server)

Use only when the `guestos_*` MCP tools are not available. The rules in
SKILL.md still apply: no passwords, preview and confirm before any POST, never
delete.

The URL and token come from the environment (`GUESTOS_URL`,
`GUESTOS_API_TOKEN`). Reference the variable; never print, echo or paste the
token.

```bash
H="Authorization: Bearer $GUESTOS_API_TOKEN"
curl -fsS -H "$H" "$GUESTOS_URL/api/templates?os_family=windows"
curl -fsS -H "$H" "$GUESTOS_URL/api/specs"
curl -fsS -H "$H" "$GUESTOS_URL/api/domain_profiles"
curl -fsS -H "$H" "$GUESTOS_URL/api/admin_secrets"
curl -fsS -H "$H" "$GUESTOS_URL/api/provision_limits?template_vmid=100"
```

Show the user the JSON body you are about to send and wait for a yes. Generate
one `request_id` per VM (for example `uuidgen`) and reuse it only for retries of
that same request.

```bash
curl -fsS -H "$H" -H 'Content-Type: application/json' \
  -H "Idempotency-Key: $REQUEST_ID" \
  -d '{"template_vmid":100,"hostname":"WEB01","spec_name":"win11-lab","request_id":"'"$REQUEST_ID"'"}' \
  "$GUESTOS_URL/start_sysprep_workflow"
```

- Linux: `POST /start_linux_cloudinit_workflow` (`template_vmid`, `hostname`,
  `cores`, `ram`, network fields, `ciuser`, `sshkeys`; no `cipassword`).
- Windows 11 batch: `POST /start_sysprep_bulk_workflow` with
  `{"request_id": ..., "shared": {...}, "items": [{"hostname": ...}, ...]}`.
- Windows bodies must carry `admin_secret` (or a preset that names one) and, for
  a domain join, `domain_profile` with `join_domain: true` and
  `use_domain_profile_credentials: true`. Never `administrator_password`,
  `domain_password` or `domain_username`.

Poll a job every 15-30 seconds until `status` is `SUCCESS`, `FAILURE` or
`CANCELLED`:

```bash
curl -fsS -H "$H" "$GUESTOS_URL/task_status/$TASK_ID"
```

The final `message` holds the verify summary, e.g.
`Verify: hostname WEB01 ok; IP 10.0.0.21 present; domain[lab.test]: joined (..., secure channel ok via \\DC01)`.
`result_vmid` and `result_ip_address` hold the VM id and address. Full schema:
`docs/openapi.yaml`.
