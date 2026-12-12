FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# `apt-get upgrade` applies every pending Debian security update at build time,
# so the image does not inherit CVEs (OpenSSL, zstd, util-linux, zlib, ...) from
# a python:3.12-slim snapshot that lags behind the Debian security archive.
# Replaces the former hand-maintained list of packages to reinstall.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies first for better layer caching.
COPY requirements.txt .
# python:3.12-slim and `pip install --upgrade pip` leave ensurepip wheels and
# sometimes a CycloneDX/SPDX file that Trivy prefers over the runtime pins.
# Purge those copies after the final install, not before (pip restores them).
RUN pip install --no-cache-dir --upgrade 'pip>=26.1.2' \
    && pip uninstall -y setuptools pkg_resources msgpack 2>/dev/null || true \
    && pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir --force-reinstall \
         'setuptools==84.1.0' 'msgpack==1.2.3' \
    && rm -rf /usr/local/lib/python*/ensurepip \
    && find /usr /root /tmp -xdev \( \
         -name 'setuptools-70*' -o -name 'setuptools-83*' -o -name 'msgpack-1.1*' \
         -o -name 'msgpack-1.2.1*' \
         -o -name '*.cdx' -o -name '*.cdx.json' \
         -o -name '*.spdx' -o -name '*.spdx.json' \
         -o -name 'bom.json' -o -name 'sbom.json' \
       \) -exec rm -rf {} + 2>/dev/null || true \
    && python -c "import setuptools, msgpack, importlib.metadata as m; \
assert m.version('setuptools') >= '84.1.0', m.version('setuptools'); \
assert m.version('msgpack') >= '1.2.3', m.version('msgpack'); \
print('setuptools', m.version('setuptools'), 'msgpack', m.version('msgpack'))" \
    && pip check \
    # Load the Celery Redis broker and result backend the way a start does.
    # A module missing from requirements.txt fails the build here, not at runtime.
    && python -c "import kombu.transport.redis, celery.backends.redis"

# Copy the application code.
COPY . .

# Stamp image build time so local rebuilds are distinguishable from VERSION alone.
# CI may pass BUILD_TIMESTAMP explicitly; otherwise use UTC now at build.
ARG BUILD_TIMESTAMP=
RUN if [ -n "$BUILD_TIMESTAMP" ]; then \
      printf '%s\n' "$BUILD_TIMESTAMP" > /app/BUILD_TIMESTAMP; \
    else \
      date -u +%Y-%m-%dT%H:%M:%SZ > /app/BUILD_TIMESTAMP; \
    fi

EXPOSE 5001

# Default command runs the web server; the worker service overrides this in
# docker-compose to run the Celery worker instead.
CMD ["gunicorn", "--bind", "0.0.0.0:5001", "wsgi:app"]
