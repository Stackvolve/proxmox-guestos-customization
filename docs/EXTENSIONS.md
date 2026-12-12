# Extensions

An add-on is a separate Python package that adds to GuestOS or replaces parts
of it, without changing the core code. `app/extensions.py` defines what an
add-on can hook into.

## How an add-on is found

An add-on declares an entry point in the `guestos.extensions` group, pointing
to a `register(registry, app)` function:

```toml
# pyproject.toml of the add-on
[project.entry-points."guestos.extensions"]
acme = "acme_guestos:register"
```

```python
# acme_guestos/__init__.py
GUESTOS_EXTENSION_API = 2    # or a set, e.g. {2, 3}

def register(registry, app):
    registry.set_edition("enterprise")
    registry.set_offline_join_provider(AcmeOfflineJoin())
```

Each process calls `register` once at startup, after the core routes and
Celery tasks exist. That includes the web app and every Celery worker. Install
the package into the same environment or image as GuestOS.

If an add-on fails to load (an import error, an unsupported API version, or an
exception in `register`), GuestOS logs the error, undoes every hook change that
add-on made, and keeps running without it.

## Extension API version

`app/extensions.py` sets `EXTENSION_API` (currently **2**). The module that
defines `register` must declare `GUESTOS_EXTENSION_API`: the version or set of
versions it was built and tested for. If that doesn't include the core's
`EXTENSION_API`, or the add-on declares nothing, the add-on is refused with a
log message that names both versions.

The core bumps `EXTENSION_API` only for breaking changes, meaning a hook was
removed or its signature changed. Adding a hook doesn't bump it.

| Version | Hooks |
|---|---|
| 1 | Edition, offline join provider |
| 2 | Auth backend, authorizer and permissions |

## Choosing which add-ons load

| `GUESTOS_EXTENSIONS` | Effect |
|---|---|
| unset or `all` | Load every installed add-on |
| `none` | Load none. This runs the Community edition even if add-ons are installed. |
| `acme,other` | Load only the add-ons with these names |

## Hooks

| Hook | Default | What it controls |
|---|---|---|
| `set_edition("community" \| "enterprise")` | `community` | Shown in the page footer and in `GET /api/version` (`edition`) |
| `set_offline_join_provider(provider)` | Built-in Samba provider (`app/domain_odj.py`, turned on with `DOMAIN_JOIN_ODJ`) | Offline domain join. `provider.enabled()` decides whether the UI plans ODJ. `provider.provision(data, hostname)` returns the base64 provisioning blob, or `None` to fall back to `Add-Computer`. |

| `set_auth_backend(backend)` | `SinglePasswordBackend` (`app/auth.py`): one operator account, user id 1 | Sign-in for the web UI: `load_user`, `authenticate(form)`, `launch_user()` for PDM one-click launch, `must_change_password(user)`, `default_credentials_in_use()`, `change_password(...)`, `login_template` and `login_error`. See `AuthBackend` in `app/extensions.py`. |
| `set_authorizer(fn)` | `allow_all` | `fn(principal, permission) -> bool` decides every permission check |

The worker never lets a provider error fail a job. If `provision` raises or
returns nothing, the join falls back to the credential-based `Add-Computer`
path.

## Permissions

Every protected route declares the permission it needs with
`@requires(...)` from `app/auth.py`. A test fails if a route is missing one.
Before calling the view, the core asks the authorizer
`fn(principal, permission)`:

- `principal.kind == "user"`: a signed-in session, with `principal.user` set
  to the user object from the auth backend.
- `principal.kind == "api_token"`: a machine API token. `principal.token_fingerprint`
  is a 16-hex-character id derived from the token with scrypt (see
  `app.auth.token_fingerprint`). The token itself is never passed. To give
  tokens their own roles, call `token_fingerprint(token)` on your configured
  tokens and match the result.

| Permission | Allows |
|---|---|
| `template.view` | List Proxmox templates and their disks |
| `preset.view` | List domain profiles and admin secret names (never values) |
| `task.view` | See jobs, batches, job progress and provisioning limits |
| `task.start` | Start clone and customization jobs (single and bulk) |
| `task.cancel` | Cancel a running batch |
| `spec.view` | See customization specs |
| `spec.edit` | Create, change and delete customization specs |
| `domain.test` | Test domain join credentials against AD |
| `metrics.view` | Read job metrics |

A denied page request gets HTTP 403. A denied API call gets JSON with
`{"code": "forbidden", "permission": "<name>"}` and status 403. Checks fail
closed: no caller, an unknown permission, an authorizer error, or any return
value other than `True` all deny. CORS preflight (`OPTIONS`) isn't checked.
Signing in, signing out, changing your own password, `/api/health` and
`/api/version` need no permission.

Hooks for pages and templates will be added in a later release.
