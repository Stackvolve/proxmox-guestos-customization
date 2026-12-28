"""CLI installer helpers: .env render, field checks, live inventory checks."""
import importlib.util
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    'guestos_install', ROOT / 'scripts' / 'guestos_install.py',
)
install = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(install)


def test_normalize_host_strips_url_and_port():
    assert install.normalize_host('https://pve.lab:8006/') == 'pve.lab'
    assert install.normalize_host('192.168.0.215') == '192.168.0.215'


def test_placeholder_and_required_fields():
    env = {
        'SECRET_KEY': 'change_this_to_a_random_string',
        'PROXMOX_HOST': 'pve.example.com',
        'PROXMOX_USER': 'guestos@pve',
        'PROXMOX_PASSWORD': 'secret',
    }
    problems = install.config_problems(env)
    assert any('SECRET_KEY' in item for item in problems)
    assert any('PROXMOX_HOST' in item for item in problems)


def test_encrypt_requires_iso_storage():
    env = {
        'SECRET_KEY': 'a' * 32,
        'PROXMOX_HOST': 'pve.lab',
        'PROXMOX_USER': 'guestos@pve',
        'PROXMOX_PASSWORD': 'secret',
        'WINDOWS_CD_ENCRYPT': 'true',
    }
    assert any('WINDOWS_FILES_STORAGE' in item for item in install.config_problems(env))


def test_domain_profile_username_and_ou():
    profiles = {
        'Lab': {
            'domain_name': 'lab.test',
            'domain_username': 'Administrator',
            'domain_password': 'secret',
            'domain_ou': 'CN=Computers,DC=lab,DC=test',
        }
    }
    problems = install.profile_problems(profiles)
    assert any('UPN' in item for item in problems)
    assert any('OU=' in item for item in problems)


def test_render_env_keeps_comments_and_quotes_json():
    example = '# keep me\nSECRET_KEY=change_this_to_a_random_string\n# PROXMOX_POOL=\n'
    text = install.render_env(example, {
        'SECRET_KEY': 'abc123',
        'PROXMOX_POOL': 'gateway-vms',
        'DOMAIN_PROFILES_JSON': '{"Lab":{"domain_name":"lab.test"}}',
    })
    assert '# keep me' in text
    assert 'SECRET_KEY=abc123' in text
    assert 'PROXMOX_POOL=gateway-vms' in text
    assert "DOMAIN_PROFILES_JSON='{\"Lab\":{\"domain_name\":\"lab.test\"}}'" in text


def test_render_env_leaves_empty_values_unquoted():
    empty = install.render_env('# PROXMOX_POOL=\nDOMAIN_PROFILES_JSON=\n', {
        'PROXMOX_POOL': '',
        'DOMAIN_PROFILES_JSON': '',
    })
    assert 'PROXMOX_POOL=\n' in empty
    assert "PROXMOX_POOL=''" not in empty
    assert 'DOMAIN_PROFILES_JSON=\n' in empty
    assert "DOMAIN_PROFILES_JSON=''" not in empty


def test_write_env_mode(tmp_path):
    path = tmp_path / '.env'
    install.write_env(path, 'SECRET_KEY=abc\n')
    assert path.read_text(encoding='utf-8') == 'SECRET_KEY=abc\n'
    assert oct(path.stat().st_mode & 0o777) == '0o600'


def test_live_inventory_bridge_pool_storage():
    env = {
        'PRIMARY_BRIDGE': 'vmbr0',
        'PROXMOX_POOL': 'gateway-vms',
        'WINDOWS_FILES_STORAGE': 'guestos-cd',
        'WINDOWS_CD_ENCRYPT': 'true',
    }
    inventory = {
        'bridges': {'pve': ['vmbr0']},
        'pools': ['gateway-vms'],
        'storages': {'pve': [{'storage': 'guestos-cd', 'content': 'iso'}]},
        'permissions': {'/': {'VM.Audit': 1, 'VM.Clone': 1, 'VM.Allocate': 1,
                              'VM.Config.Network': 1, 'VM.PowerMgmt': 1,
                              'VM.GuestAgent.FileWrite': 1, 'Datastore.Audit': 1,
                              'VM.Config.HWType': 1}},
    }
    fails, warns = install.live_problems(env, inventory)
    assert fails == []
    assert warns == []

    inventory['bridges'] = {'pve': ['vmbr1']}
    fails, _warns = install.live_problems(env, inventory)
    assert any('PRIMARY_BRIDGE' in item for item in fails)


def test_verify_skip_live_ok(tmp_path, capsys):
    env_file = tmp_path / '.env'
    env_file.write_text(
        'SECRET_KEY=abc123\nPROXMOX_HOST=pve.lab\n'
        'PROXMOX_USER=guestos@pve\nPROXMOX_PASSWORD=secret\n',
        encoding='utf-8',
    )
    rc = install.main(['verify', '--env-file', str(env_file), '--skip-live'])
    assert rc == 0
    assert 'Required .env fields are present' in capsys.readouterr().out


def test_noninteractive_writes_env(tmp_path, monkeypatch):
    env_file = tmp_path / '.env'
    monkeypatch.setattr(install, 'verify_env', lambda *a, **k: 0)
    rc = install.main([
        '--yes', '--skip-live', '--env-file', str(env_file),
        '--proxmox-host', 'https://pve.lab:8006',
        '--proxmox-user', 'guestos@pve',
        '--proxmox-password', 'secret',
        '--bridge', 'vmbr0',
        '--tls-host', 'guestos.lab',
    ])
    assert rc == 0
    text = env_file.read_text(encoding='utf-8')
    assert 'PROXMOX_HOST=pve.lab' in text
    assert 'GUESTOS_TLS_HOST=guestos.lab' in text
    assert 'change_this_to_a_random_string' not in text
    loaded = install.load_env(env_file)
    assert loaded['PROXMOX_PASSWORD'] == 'secret'
    assert loaded['SECRET_KEY']


def test_compose_file_args_ghcr():
    args = install.compose_file_args(ghcr=True)
    assert args[0] == '-f'
    assert args[1].endswith('docker-compose.yml')
    assert args[3].endswith('docker-compose.ghcr.yml')
    assert install.compose_file_args(ghcr=False) == []


def test_start_compose_ghcr_pulls_then_up(monkeypatch):
    calls = []

    def fake_run(args, cwd=None, check=False, env=None):
        calls.append(list(args))
        if env is not None:
            calls.append(['GUESTOS_VERSION', env.get('GUESTOS_VERSION')])
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(install, 'which_compose', lambda: ['docker', 'compose'])
    monkeypatch.setattr(install.subprocess, 'run', fake_run)
    install.start_compose(ghcr=True)
    assert calls[0][-1] == 'pull'
    assert any(str(part).endswith('docker-compose.ghcr.yml') for part in calls[0])
    assert calls[1][0] == 'GUESTOS_VERSION'
    assert calls[1][1]
    assert calls[2][-2:] == ['-d', '--no-build']


def test_image_version_ignores_stale_env_file(monkeypatch):
    monkeypatch.delenv('GUESTOS_VERSION', raising=False)
    assert install.image_version() == (ROOT / 'VERSION').read_text(encoding='utf-8').strip()


def test_bootstrap_help_and_syntax():
    script = ROOT / 'scripts' / 'get-guestos.sh'
    subprocess.run(['bash', '-n', str(script)], check=True)
    help_out = subprocess.run(
        ['bash', str(script), '--help'], check=True, capture_output=True, text=True,
    )
    assert 'Copy-paste bootstrap' in help_out.stdout or 'GuestOS bootstrap' in help_out.stdout
    assert '--check' in help_out.stdout


def test_bootstrap_curl_pipe_does_not_die_on_dev_tty():
    script = (ROOT / 'scripts' / 'get-guestos.sh').read_text(encoding='utf-8')
    proc = subprocess.run(
        ['bash', '-s', '--', '--help'],
        input=script, capture_output=True, text=True,
    )
    assert proc.returncode == 0
    assert 'GuestOS bootstrap' in proc.stdout
    assert '/dev/tty' not in proc.stderr
    assert 'safe.directory' in script
    assert 'exec </dev/tty' not in script


def test_bootstrap_curl_pipe_returns_when_terminal_exists(tmp_path):
    """curl | bash must exit after the installer finishes, even with a TTY."""
    import os
    import pty
    import select
    import stat
    import time

    script = (ROOT / 'scripts' / 'get-guestos.sh').read_text(encoding='utf-8')
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    dest = tmp_path / 'guestos'
    git = bindir / 'git'
    git.write_text(
        '#!/bin/bash\n'
        'set -euo pipefail\n'
        'dest=""\n'
        'prev=""\n'
        'for arg in "$@"; do\n'
        '  if [[ "$prev" == "clone" ]]; then dest="$arg"; fi\n'
        '  if [[ "$arg" != -* && "$prev" == "clone" ]]; then dest="$arg"; fi\n'
        '  prev="$arg"\n'
        'done\n'
        'if [[ " $* " == *" clone "* ]]; then\n'
        '  dest="${@: -1}"\n'
        f'  mkdir -p "$dest/scripts"\n'
        f'  cp "{ROOT / "docker-compose.yml"}" "$dest/docker-compose.yml"\n'
        f'  cp "{ROOT / "scripts" / "guestos_install.py"}" "$dest/scripts/guestos_install.py"\n'
        '  exit 0\n'
        'fi\n'
        'if [[ " $* " == *" --version "* || " $* " == *" version "* ]]; then\n'
        '  echo "git version 2.43.0"\n'
        'fi\n'
        'exit 0\n',
        encoding='utf-8',
    )
    git.chmod(git.stat().st_mode | stat.S_IEXEC)
    docker = bindir / 'docker'
    docker.write_text(
        '#!/bin/bash\n'
        'if [[ "$1" == "compose" ]]; then\n'
        '  echo "Docker Compose version v2.29.0"\n'
        '  exit 0\n'
        'fi\n'
        'exit 0\n',
        encoding='utf-8',
    )
    docker.chmod(docker.stat().st_mode | stat.S_IEXEC)

    try:
        pid, fd = pty.fork()
    except OSError:
        return
    log = tmp_path / 'bootstrap.log'
    if pid == 0:
        env = os.environ.copy()
        env['PATH'] = f'{bindir}:{env.get("PATH", "")}'
        try:
            proc = subprocess.run(
                ['bash', '-s', '--', '--dir', str(dest), '--skip-pull', '--', '--help'],
                input=script, capture_output=True, text=True, timeout=8, env=env,
            )
            log.write_text((proc.stdout or '') + (proc.stderr or ''), encoding='utf-8')
            os._exit(proc.returncode)
        except subprocess.TimeoutExpired as exc:
            log.write_text(str(exc), encoding='utf-8')
            os._exit(99)
    deadline = time.time() + 10
    status = None
    while time.time() < deadline:
        waited, status = os.waitpid(pid, os.WNOHANG)
        if waited:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, 9)
        os.waitpid(pid, 0)
        raise AssertionError('piped bootstrap stayed open while a terminal was attached')
    try:
        while True:
            ready, _, _ = select.select([fd], [], [], 0.1)
            if not ready:
                break
            if not os.read(fd, 1024):
                break
    except OSError:
        pass
    text = log.read_text(encoding='utf-8') if log.is_file() else ''
    assert os.WIFEXITED(status), text
    assert os.WEXITSTATUS(status) == 0, text
    assert 'Starting the CLI installer' in text
    assert 'Install and verify GuestOS configuration' in text


def test_token_auth_does_not_require_password():
    env = {
        'SECRET_KEY': 'a' * 32,
        'PROXMOX_HOST': 'pve.lab',
        'PROXMOX_USER': 'guestos@pve',
        'PROXMOX_AUTH': 'token',
        'PROXMOX_TOKEN_ID': 'guestos',
        'PROXMOX_TOKEN_SECRET': 'token-secret',
    }
    assert install.config_problems(env) == []
    env['PROXMOX_TOKEN_SECRET'] = ''
    assert any('PROXMOX_TOKEN_SECRET' in item for item in install.config_problems(env))


def test_prompt_secret_keeps_existing(monkeypatch):
    monkeypatch.setattr(install.getpass, 'getpass', lambda _label: '')
    assert install.prompt_secret('Proxmox API password', 'kept-secret') == 'kept-secret'


def test_prompt_secret_requires_value_when_empty(monkeypatch):
    monkeypatch.setattr(install.getpass, 'getpass', lambda _label: '')
    try:
        install.prompt_secret('Proxmox API password', '')
    except install.InstallError as exc:
        assert 'required' in str(exc)
    else:
        raise AssertionError('expected InstallError')


def test_split_token_id_accepts_full_or_short():
    assert install.split_token_id('guestos@pve', 'api') == ('guestos@pve', 'api')
    assert install.split_token_id('guestos@pve', 'guestos@pve!api') == ('guestos@pve', 'api')
