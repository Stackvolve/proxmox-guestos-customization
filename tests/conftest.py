import os
import tempfile

import dotenv

# Never read a developer's real .env: config.py calls load_dotenv() at import,
# which would hand the tests real PROXMOX_* credentials, and any code path that
# is not mocked would then call the live Proxmox API. Disabling it makes a local
# run behave exactly like CI, where no .env exists.
dotenv.load_dotenv = lambda *args, **kwargs: False

# Configure the environment before importing the app so config.py loads cleanly
# without a real .env (SECRET_KEY is required, and we want an isolated test DB).
os.environ.setdefault('SECRET_KEY', 'test-secret-key')
# Empty, so that a developer's .env does not change the defaults under test.
for _name in ('WINDOWS_FILES_STORAGE', 'WINDOWS_FILE_DELIVERY', 'WINDOWS_AGENT_PIN',
              'WINDOWS_CD_ENCRYPT', 'WINDOWS_SKIP_OOBE'):
    os.environ[_name] = ''
_db_fd, _db_path = tempfile.mkstemp(suffix='.db')
os.environ.setdefault('DATABASE_URL', f'sqlite:///{_db_path}')
# Avoid CI/unit tests hitting a real Redis for Celery / JTI / task-secrets.
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')
os.environ.setdefault('CELERY_RESULT_BACKEND', 'memory://')

import pytest

from app import app as flask_app, db
from app.models import User


@pytest.fixture()
def app():
    from app import login_throttle

    login_throttle.reset_all_local()
    flask_app.config.update(TESTING=True)
    with flask_app.app_context():
        db.create_all()
        if not db.session.get(User, 1):
            user = User(id=1)
            user.set_password('changeme')
            db.session.add(user)
            db.session.commit()
    yield flask_app
    with flask_app.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def domain_profiles_on(monkeypatch):
    """Domain profiles as an add-on turns them on. Community has none."""
    from app.extensions import registry
    monkeypatch.setattr(registry, '_domain_profiles', True)


@pytest.fixture()
def domain_profiles_off(monkeypatch):
    """Community, also when the tests run with an add-on installed."""
    from app.extensions import registry
    monkeypatch.setattr(registry, '_domain_profiles', False)
