"""Runtime dependencies that the test environment would otherwise hide.

The test environment installs pytest and pip-audit, which bring ``packaging``
with them. The image installs only requirements.txt, so a module that Celery
or kombu imports without declaring it fails only in the image. The Dockerfile
imports the Redis transport at build time; these tests keep the pins in place.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _pins():
    pins = {}
    for line in (ROOT / 'requirements.txt').read_text(encoding='utf-8').splitlines():
        line = line.split('#', 1)[0].strip()
        if '==' in line:
            name, version = line.split('==', 1)
            pins[name.strip().lower()] = version.strip()
    return pins


def test_packaging_is_pinned_for_kombu():
    # kombu 5.7's Redis transport does `from packaging.version import Version`
    # without declaring packaging; GuestOS 2.11.0 shipped without it.
    assert 'packaging' in _pins()


def test_celery_redis_broker_and_backend_import():
    import celery.backends.redis  # noqa: F401
    import kombu.transport.redis  # noqa: F401


def test_dockerfile_checks_the_redis_transport():
    dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
    assert 'import kombu.transport.redis' in dockerfile
