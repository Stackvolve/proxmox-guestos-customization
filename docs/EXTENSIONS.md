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
def register(registry, app):
    registry.set_edition("enterprise")
    registry.set_offline_join_provider(AcmeOfflineJoin())
```

Each process calls `register` once at startup, after the core routes and
Celery tasks exist. That includes the web app and every Celery worker. Install
the package into the same environment or image as GuestOS.

If an add-on fails to load (an import error or an exception in `register`),
GuestOS logs the error, undoes the edition and provider changes that add-on
made, and keeps running without it.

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

The worker never lets a provider error fail a job. If `provision` raises or
returns nothing, the join falls back to the credential-based `Add-Computer`
path.

More hooks (authentication and permissions, pages and templates) will be added
in later releases.
