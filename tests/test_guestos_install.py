"""CLI installer helpers: .env render, field checks, live inventory checks."""
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from dotenv import dotenv_values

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


@pytest.mark.parametrize('domain, sample', [
    ('example.com', True), ('corp.example.com', True), ('CORP.Example.com.', True),
    ('myexample.com', False), ('example.com.corp.net', False), ('lab.test', False), ('', False)])
def test_only_sample_domains_count_as_samples(domain, sample):
    """A real domain taken for a sample would skip the checks of its profile."""
    profiles = {'Lab': {'domain_name': domain, 'domain_username': 'nobody', 'domain_password': 'pw'}}
    assert install.example_profiles(json.dumps(profiles)) is sample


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


INVENTORY = {'version': {}, 'nodes': ['pve'], 'bridges': {'pve': ['vmbr0']}, 'storages': {}, 'pools': [],
             'permissions': {}}


@pytest.mark.parametrize('value', [
    'plain', "a'b", 'a$b', "a'$b", 'a\\b', "a\\'b", "a #b'", 'a"b', 'a"b\'c$d\\e', 'ends\\', "'x", ' x ',
    '{"Lab":{"domain_username":"LAB\\\\user"}}',
])
def test_env_values_survive_every_reader(tmp_path, value):
    path = tmp_path / '.env'
    install.write_env(path, install.render_env('', {'K': value}))
    assert install.load_env(path)['K'] == value
    assert dotenv_values(path)['K'] == value


def test_a_second_run_keeps_what_the_first_one_wrote(tmp_path):
    path = tmp_path / '.env'
    text = "# mine\nA=1 # why\nB='it\\'s'\n# C=\nC=old\nexport D=x\n"
    path.write_text(text, encoding='utf-8')
    assert install.render_env(text, install.load_env(path)) == text
    changed = install.render_env(text, {**install.load_env(path), 'C': 'new'})
    assert changed == text.replace('C=old', 'C=new')


def test_the_old_env_is_backed_up(tmp_path):
    path = tmp_path / '.env'
    install.write_env(path, 'A=1\n')
    assert install.write_env(path, 'A=1\n') is None
    backup = install.write_env(path, 'A=2\n')
    assert backup.read_text(encoding='utf-8') == 'A=1\n' and path.read_text(encoding='utf-8') == 'A=2\n'
    assert oct(backup.stat().st_mode & 0o777) == '0o600'
    # It holds passwords: neither Git nor an image build may pick it up.
    for name in ('.gitignore', '.dockerignore'):
        assert '.env.backup-*' in (ROOT / name).read_text(encoding='utf-8').splitlines()


def _answers(monkeypatch, answers):
    asked = []

    def reply(label):
        asked.append(label)
        return next((value for key, value in answers.items() if label.startswith(key)), '')

    monkeypatch.setattr('builtins.input', reply)
    monkeypatch.setattr(install.getpass, 'getpass', reply)
    return asked


def test_adding_a_domain_profile_keeps_the_others(monkeypatch):
    saved = json.dumps({'Prod': {'domain_name': 'prod.test', 'domain_password': 'x'}})
    _answers(monkeypatch, {'Profile name': 'New', 'Domain name': 'new.test', 'Join password': 'pw'})
    assert list(json.loads(install.add_domain_profile(saved))) == ['Prod', 'New']
    _answers(monkeypatch, {'Profile name': 'Prod'})
    assert install.add_domain_profile(saved) == saved


def test_the_short_run_asks_little_and_changes_nothing_else(monkeypatch):
    monkeypatch.setattr(install.Pve, 'login', lambda self: None)
    monkeypatch.setattr(install, 'pve_inventory', lambda _pve: INVENTORY)
    monkeypatch.setattr(install, 'local_address', lambda: '192.0.2.7')
    asked = _answers(monkeypatch, {'Proxmox host': 'pve.lab', 'API token secret': 's3cret'})
    values = install.collect_interactive({'PROXMOX_HOST': 'pve.example.com'})
    assert len(asked) == 7
    assert values['PROXMOX_AUTH'] == 'token' and values['GUESTOS_TLS_HOST'] == '192.0.2.7'
    assert values['PRIMARY_BRIDGE'] == 'vmbr0' and values['SECRET_KEY'] and values['GUESTOS_API_TOKEN']

    profiles = json.dumps({'Prod': {'domain_name': 'prod.test', 'domain_password': 'x'}})
    saved = {**{k: v for k, v in values.items() if k[0] != '_'}, 'DOMAIN_PROFILES_JSON': profiles,
             'PROXMOX_POOL': 'vms', 'WINDOWS_FILES_STORAGE': 'cd', 'REDIS_PASSWORD': 'r'}
    _answers(monkeypatch, {})
    again = install.collect_interactive(saved)
    assert {k: v for k, v in again.items() if k[0] != '_'} == {**saved, 'PROXMOX_PASSWORD': ''}


def test_the_chosen_login_is_the_one_that_is_checked():
    env = {'PROXMOX_HOST': 'h', 'PROXMOX_USER': 'u@pve', 'PROXMOX_PASSWORD': 'pw', 'PROXMOX_TOKEN_ID': 't',
           'PROXMOX_TOKEN_SECRET': 'old', 'PROXMOX_AUTH': 'password'}
    assert install.pve_from_env(env).token_secret == ''
    assert install.pve_from_env({**env, 'PROXMOX_AUTH': 'token'}).token_secret == 'old'


def test_a_password_on_the_command_line_replaces_a_saved_token():
    args = install.build_parser().parse_args(['--yes', '--proxmox-password', 'pw'])
    values = install.collect_noninteractive(args, {'PROXMOX_AUTH': 'token', 'PROXMOX_TOKEN_SECRET': 'old'})
    assert values['PROXMOX_AUTH'] == 'password'


def test_health_is_retried_while_guestos_starts(monkeypatch):
    results = [install.InstallError('HTTP 502'), install.InstallError('no'), {'version': {}, 'health': {}}]

    def check(_url, insecure=False):
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(install, 'check_health', check)
    monkeypatch.setattr(install.time, 'sleep', lambda _s: None)
    assert install.wait_for_health('https://x') == {'version': {}, 'health': {}}


def test_local_compose_changes_stay_in_use(tmp_path, monkeypatch):
    monkeypatch.setattr(install, 'REPO_ROOT', tmp_path)
    assert install.compose_files() == ['docker-compose.yml', 'docker-compose.ghcr.yml']
    (tmp_path / 'docker-compose.override.yml').write_text('services: {}\n', encoding='utf-8')
    assert install.compose_files()[-1] == 'docker-compose.override.yml'


@pytest.mark.parametrize('host, entry', [('guestos.lab', 'DNS:guestos.lab'), ('192.0.2.7', 'IP Address:192.0.2.7')])
def test_self_signed_certificate_for_a_name_or_an_address(tmp_path, host, entry):
    script = tmp_path / 'gen-selfsigned.sh'
    shutil.copy(ROOT / 'deploy' / 'caddy' / 'gen-selfsigned.sh', script)
    subprocess.run(['bash', str(script), host], check=True, capture_output=True)
    shown = subprocess.run(['openssl', 'x509', '-in', str(tmp_path / 'certs' / 'cert.pem'), '-noout', '-text'],
                           check=True, capture_output=True, text=True).stdout
    assert entry in shown


def _bootstrap(tmp_path, commands):
    script = (ROOT / 'scripts' / 'get-guestos.sh').read_text(encoding='utf-8')
    (tmp_path / 'lib.sh').write_text(script.split('# Keep this call last.')[0], encoding='utf-8')
    return subprocess.run(['bash', '-c', f'source ./lib.sh; {commands}'], cwd=tmp_path,
                          capture_output=True, text=True)


def test_an_update_does_not_overwrite_local_edits(tmp_path):
    def git(*args, cwd='origin'):
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t.test', *args],
                       cwd=tmp_path / cwd, check=True, capture_output=True)

    (tmp_path / 'origin').mkdir()
    compose = tmp_path / 'origin' / 'docker-compose.yml'
    git('init', '-q')
    for tag in ('v1', 'v2'):
        compose.write_text(f'{tag}\n', encoding='utf-8')
        git('add', '.')
        git('commit', '-qm', tag)
        git('tag', tag)
    git('clone', '-q', '--branch', 'v1', 'origin', 'here', cwd='.')
    mine = tmp_path / 'here' / 'docker-compose.yml'
    mine.write_text('my edit\n', encoding='utf-8')
    refused = _bootstrap(tmp_path, 'fetch_project here v2')
    assert refused.returncode == 1 and 'docker-compose.override.yml' in refused.stderr
    assert mine.read_text(encoding='utf-8') == 'my edit\n'
    git('checkout', '--', 'docker-compose.yml', cwd='here')
    assert _bootstrap(tmp_path, 'fetch_project here v2').returncode == 0
    assert mine.read_text(encoding='utf-8') == 'v2\n'


def test_the_installer_starts_without_extra_arguments(tmp_path):
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts' / 'guestos_install.py').write_text('import sys; print(sys.argv[1:])', encoding='utf-8')
    ran = _bootstrap(tmp_path, 'run_installer .')
    assert ran.returncode == 0 and "['--ghcr']" in ran.stdout, ran.stderr
