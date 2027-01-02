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
| 2 | Auth backend, authorizer and permissions. Template folders, blueprints and menu items were added later without a bump. |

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
| `set_offline_join_provider(provider)` | None: Community joins with `Add-Computer` (the Enterprise add-on provides one) | Offline domain join. `provider.enabled()` decides whether the UI plans ODJ. `provider.provision(data, hostname)` returns the base64 provisioning blob. It returns `None`, or raises `OfflineJoinUnavailable(reason)`, when it could not prepare the join. |
| `set_preset_policy(policy)` | everybody builds freely | Which VM presets a caller may build from, and whether the request fits. `allowed(principal, family)` returns the ids, or `None` for no rule; `refusal(principal, family, preset, request)` returns the reason or `None`, and is asked for every start and every row of a batch. An error in the policy refuses the start. Since core 2.14.0-rc.5. |
| `enable_domain_profiles()` | off: Community ignores `DOMAIN_PROFILES_JSON` and refuses a request that names a profile | Named domain profiles in the forms, VM presets and API. They are read from `app.config['DOMAIN_PROFILES']` for every request and job, so an add-on can put its own mapping there. Since core 2.14.0. |
| `set_auth_backend(backend)` | `SinglePasswordBackend` (`app/auth.py`): one operator account, user id 1 | Sign-in for the web UI: `load_user`, `authenticate(form)`, `launch_user()` for PDM one-click launch, `must_change_password(user)`, `default_credentials_in_use()`, `change_password(...)`, `login_template` and `login_error`. See `AuthBackend` in `app/extensions.py`. |
| `set_authorizer(fn)` | `allow_all` | `fn(principal, permission) -> bool` decides every permission check |
| `add_template_folder(path)` | none | Folder searched for templates before the core's own. A file with a core template's name (for example `login.html`) replaces it. |
| `add_blueprint(bp)` | none | A Flask blueprint with the add-on's pages, API routes and static files. It's registered only after `register` returns without error. |
| `add_nav_item(label, endpoint, permission=None, order=100)` | none | A link in the top bar for signed-in users. With `permission`, it's shown only to users who hold it. The core links use order 10–30. An item whose endpoint doesn't exist is logged and left out. |
| `add_permission(name, description)` | none | A permission for the add-on's own pages, for example `users.manage` (dotted lowercase; core names can't be redefined). Usable in `@requires`, `add_nav_item` and `can()`; the authorizer decides who holds it. Call it before importing modules that use the name in `@requires`. Since core 2.10.0. |

`provision` runs after the clone has started and before anything about the domain
is written into it. `data` still has the join credentials then. Once it returns a
blob, the core drops them, so the join password never enters the VM.

While `provider.enabled()` is true, a domain join needs DNS servers that GuestOS can
use to find the domain controller: typed with the join credentials, or in the domain
profile. A start without them is refused with a `dns_servers` error.

Without a blob the VM joins later with `Add-Computer` and the password. With
`DOMAIN_JOIN_REQUIRE_OFFLINE=true` the job fails instead. The core reads that
setting itself, so it also holds when no provider is loaded.

The job log shows the text of `OfflineJoinUnavailable` (in `app.extensions`), so
keep secrets out of it. Any other exception counts as "not prepared", and only the
worker log has its details. Cores before this exception was added treat it the same
way, so raising it did not change `EXTENSION_API`.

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
| `task.cancel` | Cancel a running job or batch |
| `spec.view` | See VM presets |
| `spec.edit` | Create, change and delete VM presets |
| `domain.test` | Test domain join credentials against AD |
| `metrics.view` | Read job metrics |

A denied page request gets HTTP 403. A denied API call gets JSON with
`{"code": "forbidden", "permission": "<name>"}` and status 403. Checks fail
closed: no caller, an unknown permission, an authorizer error, or any return
value other than `True` all deny. An add-on adds its own permissions with
`add_permission`. If the add-on fails to load, they are removed again. CORS preflight (`OPTIONS`) isn't checked.
Signing in, signing out, changing your own password, `/api/health` and
`/api/version` need no permission.

## Pages and templates

An add-on's views follow the same rules as the core routes:

```python
from flask import Blueprint, render_template
from flask_login import login_required
from app.auth import requires

bp = Blueprint("acme", __name__, url_prefix="/acme", template_folder="templates")

@bp.route("/users")
@login_required
@requires("task.start")
def users():
    return render_template("acme/users.html")   # can extend "base.html"

def register(registry, app):
    registry.add_blueprint(bp)
    registry.add_nav_item("Users", "acme.users", permission="task.start")
```

Every template can use these:
- `can("permission")`: true when the current caller holds that permission.
- `nav_items()`: the add-on links the user is allowed to see.
- `odj_available`: true when an offline join provider is installed.

An add-on can show one line at the foot of every page: return `page_footer` from a
blueprint's `app_context_processor`. It is plain text, and without it there is no foot.
Since core 2.14.0.

The core uses `can()` to hide the Jobs and VM presets links from users who lack
`task.view` or `spec.view`.

To add Celery tasks, an add-on imports `from app import celery` and defines them
as normal. Every worker loads the add-on at startup.
