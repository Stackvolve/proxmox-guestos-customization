# Third-party notices

Stackvolve GuestOS is © 2025–2026 Stackvolve Systems Ltd. and licensed under
[MIT](LICENSE). It includes or installs the third-party components below. They
remain under their own licenses, and nothing in GuestOS's license changes
those terms.

## Bundled in this repository (web UI assets)

| Component | Files | License |
|---|---|---|
| Bootstrap 4.5.2 and 5.3.0 | `app/static/css/bootstrap-*.css`, `app/static/js/bootstrap-*.js` | MIT, © The Bootstrap Authors |
| jQuery 3.5.1 | `app/static/js/jquery-3.5.1.min.js` | MIT, © OpenJS Foundation and other contributors |
| Popper.js 1.16.1 | `app/static/js/popper-1.16.1.min.js` | MIT, © Federico Zivolo |

Each file keeps its original copyright header.

## Python packages in the container image

These are installed from PyPI by `requirements.txt`, together with their
dependencies. Every GitHub release includes `sbom.cdx.json` with the exact
versions of the declared requirements. To list everything installed in a given
image, run `docker run --rm --entrypoint pip <image> list`.

| License | Packages |
|---|---|
| BSD | amqp, billiard, celery, click, click-plugins, Flask, Flask-SQLAlchemy, Flask-WTF, idna, itsdangerous, Jinja2, kombu, MarkupSafe, prompt_toolkit, pyasn1, python-dateutil, python-dotenv, vine, Werkzeug, WTForms |
| MIT | blinker, charset-normalizer, click-didyoumean, click-repl, Flask-Login, gunicorn, pip, proxmoxer, redis, setuptools, SQLAlchemy, tzlocal, urllib3, wcwidth |
| Apache-2.0 | msgpack, requests, tzdata, packaging (Apache-2.0 or BSD-2-Clause) |
| MIT and PSF-2.0 | greenlet |
| PSF-2.0 | typing_extensions |
| MPL-2.0 | certifi |
| **LGPL-3.0** | **ldap3**: used unmodified, as a separate, replaceable Python package |

## Debian packages in the container image

The image is based on the official `python:3.12-slim` image (Debian). On top of
it, it installs `samba-common-bin`, which provides the `net` tool used for
offline domain join, and that package's dependencies.

These include programs and libraries under the **GPL** and **LGPL**, among
them Samba (GPL-3.0-or-later), GnuTLS, OpenLDAP and MIT Kerberos. GuestOS runs
Samba's `net` as a separate program and does not link to it. Each Debian
package's copyright and license text is in the image under
`/usr/share/doc/<package>/copyright`. The full license texts are under
`/usr/share/common-licenses/`.

To list the exact package versions in an image:

```bash
docker run --rm --entrypoint dpkg-query <image> -W -f '${Package} ${Version}\n'
```

### Source code for GPL and LGPL components

The complete corresponding source code for every Debian package in the image,
at the exact version shipped, is available from the Debian archive:
<https://snapshot.debian.org/> (search by package name and version) or
<https://sources.debian.org/>.

Stackvolve Systems Ltd. will also provide that source code on request. This
offer is valid for at least three years after we last distribute the image
version in question. To request it, open an issue at
<https://github.com/Stackvolve/proxmox-guestos-customization/issues> and give
the image tag.

## Trademarks

See the Trademarks section of the [README](README.md#trademarks).
