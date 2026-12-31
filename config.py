import os
import json
from pathlib import Path
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# Application version (VERSION file at repo root; overridable via APP_VERSION).
_VERSION_FILE = Path(__file__).resolve().parent / 'VERSION'
try:
    _file_version = _VERSION_FILE.read_text(encoding='utf-8').strip()
except OSError:
    _file_version = '0.0.0'
APP_VERSION = os.environ.get('APP_VERSION', _file_version) or _file_version

# Image/build timestamp (Docker writes BUILD_TIMESTAMP; overridable via APP_BUILD_TIME).
_BUILD_TS_FILE = Path(__file__).resolve().parent / 'BUILD_TIMESTAMP'
try:
    _file_build_time = _BUILD_TS_FILE.read_text(encoding='utf-8').strip()
except OSError:
    _file_build_time = ''
APP_BUILD_TIME = (os.environ.get('APP_BUILD_TIME') or _file_build_time or '').strip()

# Machine API tokens for PDM / integrators (Bearer or X-Api-Token).
# Prefer GUESTOS_API_TOKEN for a single token; API_TOKENS may be a comma list
# or a JSON array of strings.
_api_tokens = set()
_single = (os.environ.get('GUESTOS_API_TOKEN') or '').strip()
if _single:
    _api_tokens.add(_single)
_raw_tokens = (os.environ.get('API_TOKENS') or '').strip()
if _raw_tokens:
    try:
        if _raw_tokens.startswith('['):
            _parsed = json.loads(_raw_tokens)
            if isinstance(_parsed, list):
                _api_tokens.update(str(t).strip() for t in _parsed if str(t).strip())
            else:
                print('Warning: API_TOKENS JSON must be an array; ignoring.')
        else:
            _api_tokens.update(t.strip() for t in _raw_tokens.split(',') if t.strip())
    except json.JSONDecodeError:
        print('Warning: Could not decode API_TOKENS. Ignoring.')
API_TOKENS = frozenset(_api_tokens)

# Optional named Proxmox remotes for multi-cluster / PDM (JSON object).
# Example: {"lab": {"host": "pve.lab", "user": "api@pve", "password": "...", "verify_ssl": false}}
PVE_REMOTES_JSON = os.environ.get('PVE_REMOTES_JSON', '{}')
try:
    PVE_REMOTES = json.loads(PVE_REMOTES_JSON)
    if not isinstance(PVE_REMOTES, dict):
        print('Warning: PVE_REMOTES_JSON must be a JSON object. Using empty remotes.')
        PVE_REMOTES = {}
except json.JSONDecodeError:
    print('Warning: Could not decode PVE_REMOTES_JSON. Using empty remotes.')
    PVE_REMOTES = {}

# Helper for parsing boolean environment variables.
def _env_bool(name, default=False):
    return os.environ.get(name, str(default)).lower() in ('true', '1', 't', 'yes')


# Proxmox PVE API credentials
PROXMOX_HOST = os.environ.get('PROXMOX_HOST')
PROXMOX_USER = os.environ.get('PROXMOX_USER')
PROXMOX_PASSWORD = os.environ.get('PROXMOX_PASSWORD')
# 'password' or 'token'. Empty: the token when both of its settings are there.
PROXMOX_AUTH = (os.environ.get('PROXMOX_AUTH') or '').strip().lower()
PROXMOX_TOKEN_ID = (os.environ.get('PROXMOX_TOKEN_ID') or '').strip()
PROXMOX_TOKEN_SECRET = os.environ.get('PROXMOX_TOKEN_SECRET') or ''

# Whether to verify the Proxmox API TLS certificate. Defaults to False to
# preserve the common homelab setup (self-signed PVE certs), but should be set
# to True when a trusted certificate is in place.
PROXMOX_VERIFY_SSL = _env_bool('PROXMOX_VERIFY_SSL', False)

# Domain Profiles - loaded from a JSON string in the environment variable
# See .env.example for the expected format.
DOMAIN_PROFILES_JSON = os.environ.get('DOMAIN_PROFILES_JSON', '{}')
try:
    DOMAIN_PROFILES = json.loads(DOMAIN_PROFILES_JSON)
except json.JSONDecodeError:
    print("Warning: Could not decode DOMAIN_PROFILES_JSON. Using empty profiles.")
    DOMAIN_PROFILES = {}

# Named local Administrator passwords held server-side, e.g.
# {"lab-default": "..."}. API callers (agents, PDM) send ``admin_secret`` with
# the *name*; the password never travels in the request. Specs may carry the
# name too. See docs/AGENT_INTEGRATION.md.
LOCAL_ADMIN_SECRETS_JSON = os.environ.get('LOCAL_ADMIN_SECRETS_JSON', '{}')
try:
    LOCAL_ADMIN_SECRETS = json.loads(LOCAL_ADMIN_SECRETS_JSON)
    if not isinstance(LOCAL_ADMIN_SECRETS, dict):
        print("Warning: LOCAL_ADMIN_SECRETS_JSON must be an object; ignoring.")
        LOCAL_ADMIN_SECRETS = {}
except json.JSONDecodeError:
    print("Warning: Could not decode LOCAL_ADMIN_SECRETS_JSON. Using none.")
    LOCAL_ADMIN_SECRETS = {}

# Network Configuration
PRIMARY_BRIDGE = os.environ.get('PRIMARY_BRIDGE', 'vmbr0')

# Optional Proxmox resource pool for clones whose start names no ``pool``.
# Empty (default): clones join no pool. See docs/INSTALL.md (resource pool).
PROXMOX_POOL = (os.environ.get('PROXMOX_POOL') or '').strip()

# Secret key for session management. Required: without it Flask sessions and
# CSRF tokens are insecure, so fail fast rather than starting up with None.
SECRET_KEY = os.environ.get('SECRET_KEY')
if not SECRET_KEY:
    raise RuntimeError(
        "SECRET_KEY is not set. Add it to your .env file "
        "(generate one with: python -c 'import secrets; print(secrets.token_hex())')."
    )

# Application Port
PORT = int(os.environ.get('PORT', 5001))

# Database (env-driven; defaults to a local SQLite file under instance/)
SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL', 'sqlite:///site.db')
SQLALCHEMY_TRACK_MODIFICATIONS = False

# Celery configuration (env-driven; defaults to a local Redis instance)
CELERY_BROKER_URL = os.environ.get('CELERY_BROKER_URL', 'redis://localhost:6379/0')
CELERY_RESULT_BACKEND = os.environ.get('CELERY_RESULT_BACKEND', 'redis://localhost:6379/0')

# Reverse Proxy Setup
BEHIND_REVERSE_PROXY = os.environ.get('BEHIND_REVERSE_PROXY', 'False').lower() in ('true', '1', 't')

# Failed-login throttling (per client IP; see app/login_throttle.py).
# After LOGIN_MAX_FAILURES failures within LOGIN_LOCKOUT_SECONDS, /login returns
# 429 for that IP until the window expires. 0 for either disables throttling.
def _int_env(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


LOGIN_MAX_FAILURES = _int_env('LOGIN_MAX_FAILURES', 5)
LOGIN_LOCKOUT_SECONDS = _int_env('LOGIN_LOCKOUT_SECONDS', 300)

# Optional URL path prefix when mounted under a subpath (e.g. /guestos).
# Leave empty when the reverse proxy serves GuestOS at the site root.
GUESTOS_PATH_PREFIX = (os.environ.get('GUESTOS_PATH_PREFIX') or '').strip().rstrip('/')

# Optional add-on packages (``guestos.extensions`` entry points, see app/extensions.py).
# Unset or "all" loads every installed add-on, "none" loads none, or list names: "acme,other".
GUESTOS_EXTENSIONS = (os.environ.get('GUESTOS_EXTENSIONS') or 'all').strip()

# Comma-separated browser Origins allowed to call the machine API (PDM UI).
# Empty (default) disables CORS — prefer the PDM server proxy.
# Use * only for lab browsers that call GuestOS directly with an API token.
GUESTOS_CORS_ORIGINS = (os.environ.get('GUESTOS_CORS_ORIGINS') or '').strip()

# Signed completion callbacks (docs/CHANGE_CONTRACT.md). Off unless both
# CALLBACK_ALLOWED_HOSTS (comma-separated host or host:port, *.example.com for
# subdomains) and CALLBACK_SECRET (32+ characters) are set.
CALLBACK_ALLOWED_HOSTS = (os.environ.get('CALLBACK_ALLOWED_HOSTS') or '').strip()
CALLBACK_SECRET = (os.environ.get('CALLBACK_SECRET') or '').strip()
CALLBACK_ALLOW_HTTP = _env_bool('CALLBACK_ALLOW_HTTP', False)
CALLBACK_VERIFY_SSL = _env_bool('CALLBACK_VERIFY_SSL', True)

# Shared HMAC secret for PDM → GuestOS one-click launch URLs (short-lived).
# Must match launch-secret in PDM /etc/proxmox-datacenter-manager/guestos.cfg.
GUESTOS_LAUNCH_SECRET = (os.environ.get('GUESTOS_LAUNCH_SECRET') or '').strip()
try:
    GUESTOS_LAUNCH_TTL = int(os.environ.get('GUESTOS_LAUNCH_TTL') or '300')
except ValueError:
    GUESTOS_LAUNCH_TTL = 300

# Sysprep workflow waits (production defaults). Lab/smoke may lower via env.
try:
    SYSPREP_BOOT_SETTLE_SECONDS = int(os.environ.get('SYSPREP_BOOT_SETTLE_SECONDS') or '180')
except ValueError:
    SYSPREP_BOOT_SETTLE_SECONDS = 180
try:
    SYSPREP_AGENT_STABLE_SECONDS = int(os.environ.get('SYSPREP_AGENT_STABLE_SECONDS') or '60')
except ValueError:
    SYSPREP_AGENT_STABLE_SECONDS = 60

# How the Windows workflow decides the clone is ready for Sysprep:
#   probe (default): check uptime, pending-reboot flags and TiWorker in the guest
#                    (app/guest_readiness.py); SYSPREP_BOOT_SETTLE_SECONDS is the
#                    grace period for a servicing flag that never clears.
#   fixed:           previous behaviour, sleep SYSPREP_BOOT_SETTLE_SECONDS then
#                    hold the agent for SYSPREP_AGENT_STABLE_SECONDS.
SYSPREP_READINESS = (os.environ.get('SYSPREP_READINESS') or 'probe').strip().lower()
if SYSPREP_READINESS not in ('probe', 'fixed'):
    SYSPREP_READINESS = 'probe'
try:
    SYSPREP_MIN_UPTIME_SECONDS = max(0, int(os.environ.get('SYSPREP_MIN_UPTIME_SECONDS') or '60'))
except ValueError:
    SYSPREP_MIN_UPTIME_SECONDS = 60
# Agent hold after Sysprep in probe mode (verify then polls setup.done itself).
try:
    SYSPREP_POST_AGENT_STABLE_SECONDS = max(
        0, int(os.environ.get('SYSPREP_POST_AGENT_STABLE_SECONDS') or '20')
    )
except ValueError:
    SYSPREP_POST_AGENT_STABLE_SECONDS = 20
# Probe mode: if Windows still reports a pending reboot when the readiness wait
# ends (a template captured mid-servicing), restart the clone once before
# Sysprep so servicing completes and OOBE's update check does not hang.
SYSPREP_RESTART_IF_PENDING = _env_bool('SYSPREP_RESTART_IF_PENDING', True)
# Store-app guard on Windows client clones (app/appx_guard.py): block Store
# auto-update before Sysprep; if Sysprep rejects user-only Store apps, remove
# exactly the ones it named and run Sysprep once more.
SYSPREP_APPX_GUARD = _env_bool('SYSPREP_APPX_GUARD', True)

# Proxmox storage (content type ISO) for the small CDs that hand Windows its setup
# files. They hold the Administrator password for a few minutes, so use one that
# only GuestOS can read.
WINDOWS_FILES_STORAGE = (os.environ.get('WINDOWS_FILES_STORAGE') or '').strip()
# How the Windows setup files reach a clone, for starts that send no file_delivery:
#   cd:    on a small CD that starts Sysprep on its own (app/setup_cd.py). Default
#          when WINDOWS_FILES_STORAGE is set; falls back to the agent, unless
#          WINDOWS_CD_ENCRYPT is on.
#   agent: written through the QEMU guest agent. Default without that storage.
WINDOWS_FILE_DELIVERY = (os.environ.get('WINDOWS_FILE_DELIVERY') or '').strip().lower()
if WINDOWS_FILE_DELIVERY not in ('agent', 'cd'):
    WINDOWS_FILE_DELIVERY = 'cd' if WINDOWS_FILES_STORAGE else 'agent'

# Windows clones: keep the VirtIO serial interrupt and the guest agent's threads on
# CPU 0. With more than two CPUs the driver otherwise loses some agent replies.
# Costs one more restart in workgroup builds with more than two CPUs. Off by
# default until it has been tested on more hardware and Windows versions.
WINDOWS_AGENT_PIN = _env_bool('WINDOWS_AGENT_PIN', False)

# Encrypt the setup CD and put the one-time key in SMBIOS sku. Off by default.
# Applies to builds that use the CD. If that CD cannot be used, the build stops: the
# guest agent would write the same files unencrypted.
WINDOWS_CD_ENCRYPT = _env_bool('WINDOWS_CD_ENCRYPT', False)

# Windows 10/11 clones: skip Windows' own first-start app (OOBE) instead of only
# answering its pages in advance. That app can crash and leave the VM at "Why did my
# PC restart?". Microsoft advises against the answer-file setting behind this and may
# drop it, so GuestOS checks after every build that the first start is complete.
# On by default, also when the line in .env is empty; false lets that app run.
# Never applies to Server.
WINDOWS_SKIP_OOBE = not os.environ.get('WINDOWS_SKIP_OOBE') or _env_bool('WINDOWS_SKIP_OOBE')

# Lab/smoke only: honor request fast_waits=true. Off by default in production.
ALLOW_FAST_WAITS = _env_bool('ALLOW_FAST_WAITS', False)

# Pre-Sysprep in-clone AD credential probe (QGA LDAP/ADSI bind). Default on.
DOMAIN_JOIN_CRED_PROBE = _env_bool('DOMAIN_JOIN_CRED_PROBE', True)
# Admit-time Target OU must be an organizationalUnit (rejects CN=Computers and
# a blank field whose domain default is still that container). Lab-only
# kill-switch: false lets those DNs through so guest Add-Computer can
# reproduce the 24H2/25H2 NetJoin 0x2 / "is not an OU" path. Default on.
DOMAIN_JOIN_VALIDATE_OU = _env_bool('DOMAIN_JOIN_VALIDATE_OU', True)
try:
    DOMAIN_JOIN_CRED_PROBE_WAIT_SECONDS = max(
        30, int(os.environ.get('DOMAIN_JOIN_CRED_PROBE_WAIT_SECONDS') or '90')
    )
except ValueError:
    DOMAIN_JOIN_CRED_PROBE_WAIT_SECONDS = 90

# Offline Domain Join (DOMAIN_JOIN_ODJ*) moved to the Enterprise add-on, which
# reads those settings itself. Community joins with late Add-Computer.

# Never copy the join password into a VM: a domain join then needs an offline join
# provider (docs/EXTENSIONS.md), and without a prepared join the build stops. Read
# here and not by the provider, so it also holds when no provider is loaded. Off by
# default: the VM joins with the password after its first start. Anything but a clear
# "no" turns it on, so a typo cannot let a password through.
DOMAIN_JOIN_REQUIRE_OFFLINE = (
    os.environ.get('DOMAIN_JOIN_REQUIRE_OFFLINE') or ''
).strip().lower() not in ('', 'false', '0', 'f', 'no', 'off')

# Bulk / provisioning safeguards (no superadmin bypass — use PVE for exceptions).
try:
    BULK_MAX_ITEMS = max(1, int(os.environ.get('BULK_MAX_ITEMS') or '10'))
except ValueError:
    BULK_MAX_ITEMS = 10
try:
    BULK_MAX_INFLIGHT_BATCHES = max(1, int(os.environ.get('BULK_MAX_INFLIGHT_BATCHES') or '10'))
except ValueError:
    BULK_MAX_INFLIGHT_BATCHES = 10
try:
    BULK_MAX_CONCURRENT_PER_REMOTE = max(1, int(os.environ.get('BULK_MAX_CONCURRENT_PER_REMOTE') or '10'))
except ValueError:
    BULK_MAX_CONCURRENT_PER_REMOTE = 10
try:
    BULK_MAX_CONCURRENT_GLOBAL = max(1, int(os.environ.get('BULK_MAX_CONCURRENT_GLOBAL') or '10'))
except ValueError:
    BULK_MAX_CONCURRENT_GLOBAL = 10
try:
    PROVISION_MAX_PER_DAY = max(1, int(os.environ.get('PROVISION_MAX_PER_DAY') or '20'))
except ValueError:
    PROVISION_MAX_PER_DAY = 20
# Orphan inflight (PENDING/STARTED/PROGRESS) with no updated_at activity this long
# are auto-failed by the job janitor (default 6h). Minimum enforced: 1h.
try:
    TASK_STALE_AFTER_SECONDS = max(3600, int(os.environ.get('TASK_STALE_AFTER_SECONDS') or '21600'))
except ValueError:
    TASK_STALE_AFTER_SECONDS = 21600
try:
    WIN11_MAX_CORES = max(1, int(os.environ.get('WIN11_MAX_CORES') or '8'))
except ValueError:
    WIN11_MAX_CORES = 8
try:
    WIN11_MAX_RAM_MB = max(512, int(os.environ.get('WIN11_MAX_RAM_MB') or '65536'))
except ValueError:
    WIN11_MAX_RAM_MB = 65536
try:
    WIN11_MAX_DISK_GB = max(1, int(os.environ.get('WIN11_MAX_DISK_GB') or '600'))
except ValueError:
    WIN11_MAX_DISK_GB = 600
try:
    SERVER_MAX_CORES = max(1, int(os.environ.get('SERVER_MAX_CORES') or '16'))
except ValueError:
    SERVER_MAX_CORES = 16
try:
    SERVER_MAX_RAM_MB = max(512, int(os.environ.get('SERVER_MAX_RAM_MB') or '65536'))
except ValueError:
    SERVER_MAX_RAM_MB = 65536
try:
    SERVER_MAX_DISK_GB = max(1, int(os.environ.get('SERVER_MAX_DISK_GB') or '2048'))
except ValueError:
    SERVER_MAX_DISK_GB = 2048
try:
    LINUX_MAX_CORES = max(1, int(os.environ.get('LINUX_MAX_CORES') or '16'))
except ValueError:
    LINUX_MAX_CORES = 16
try:
    LINUX_MAX_RAM_MB = max(512, int(os.environ.get('LINUX_MAX_RAM_MB') or '65536'))
except ValueError:
    LINUX_MAX_RAM_MB = 65536
try:
    LINUX_MAX_DISK_GB = max(1, int(os.environ.get('LINUX_MAX_DISK_GB') or '2048'))
except ValueError:
    LINUX_MAX_DISK_GB = 2048
# Optional snippets storage id for advanced Linux cicustom (e.g. local).
GUESTOS_SNIPPETS_STORAGE = (os.environ.get('GUESTOS_SNIPPETS_STORAGE') or '').strip()
try:
    LINUX_BOOT_SETTLE_SECONDS = max(0, int(os.environ.get('LINUX_BOOT_SETTLE_SECONDS') or '45'))
except ValueError:
    LINUX_BOOT_SETTLE_SECONDS = 45
try:
    LINUX_AGENT_STABLE_SECONDS = max(0, int(os.environ.get('LINUX_AGENT_STABLE_SECONDS') or '20'))
except ValueError:
    LINUX_AGENT_STABLE_SECONDS = 20
try:
    STORAGE_WARN_PCT = float(os.environ.get('STORAGE_WARN_PCT') or '65')
except ValueError:
    STORAGE_WARN_PCT = 65.0
try:
    STORAGE_BLOCK_PCT = float(os.environ.get('STORAGE_BLOCK_PCT') or '80')
except ValueError:
    STORAGE_BLOCK_PCT = 80.0
