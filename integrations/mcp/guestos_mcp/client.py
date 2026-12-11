"""Small HTTP client for the GuestOS machine API (urllib, no dependencies).

The API token is read from the environment (or a file) by the MCP server
process. It is sent as a Bearer header and never appears in tool output,
errors or logs.
"""
from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

# transport(method, url, headers, body_bytes_or_None, timeout) -> (status, body_bytes)
Transport = Callable[[str, str, Dict[str, str], Optional[bytes], float], Tuple[int, bytes]]

_TRUE = ('1', 'true', 'yes', 'on')
_FALSE = ('0', 'false', 'no', 'off')


class ConfigError(Exception):
    """The MCP server is not configured well enough to reach GuestOS."""


class GuestOSError(Exception):
    """A GuestOS API call failed. ``status`` is 0 for network errors."""

    def __init__(self, message: str, status: int = 0, payload: Any = None):
        super().__init__(message)
        self.status = status
        self.payload = payload

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {'error': str(self), 'http_status': self.status}
        if isinstance(self.payload, dict):
            for key in ('errors', 'warnings', 'code', 'continue_allowed', 'advisory'):
                if key in self.payload:
                    out[key] = self.payload[key]
        return out


@dataclass
class Settings:
    base_url: str
    token: str
    verify_tls: bool = True
    ca_bundle: Optional[str] = None
    timeout: float = 30.0
    read_only: bool = False

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> 'Settings':
        env = dict(os.environ if env is None else env)
        base_url = (env.get('GUESTOS_URL') or '').strip().rstrip('/')
        if not base_url:
            raise ConfigError('GUESTOS_URL is not set (e.g. https://guestos.lab.example).')
        if not base_url.startswith(('http://', 'https://')):
            raise ConfigError('GUESTOS_URL must start with http:// or https://.')
        token = (env.get('GUESTOS_API_TOKEN') or '').strip()
        token_file = (env.get('GUESTOS_API_TOKEN_FILE') or '').strip()
        if not token and token_file:
            try:
                with open(os.path.expanduser(token_file), encoding='utf-8') as fh:
                    token = fh.read().strip()
            except OSError as e:
                raise ConfigError(f'Cannot read GUESTOS_API_TOKEN_FILE ({e.strerror}).') from None
        if not token:
            raise ConfigError(
                'Set GUESTOS_API_TOKEN or GUESTOS_API_TOKEN_FILE to one of the '
                "server's API_TOKENS."
            )
        ca_bundle = (env.get('GUESTOS_CA_BUNDLE') or '').strip() or None
        return cls(
            base_url=base_url,
            token=token,
            verify_tls=_env_bool(env.get('GUESTOS_VERIFY_TLS'), True),
            ca_bundle=os.path.expanduser(ca_bundle) if ca_bundle else None,
            timeout=_env_float(env.get('GUESTOS_TIMEOUT'), 30.0),
            read_only=_env_bool(env.get('GUESTOS_MCP_READ_ONLY'), False),
        )


def _env_bool(raw: Optional[str], default: bool) -> bool:
    if raw is None or not str(raw).strip():
        return default
    value = str(raw).strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return default


def _env_float(raw: Optional[str], default: float) -> float:
    try:
        value = float(raw) if raw not in (None, '') else default
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def urllib_transport(settings: Settings) -> Transport:
    context: Optional[ssl.SSLContext] = None
    if settings.base_url.startswith('https://'):
        if settings.verify_tls:
            context = ssl.create_default_context(cafile=settings.ca_bundle)
        else:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        # A redirect means the token was not accepted (browser login page);
        # following it would only return HTML.
        def redirect_request(self, *args, **kwargs):  # noqa: D401
            return None

    handlers = [_NoRedirect()]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    opener = urllib.request.build_opener(*handlers)

    def _send(method, url, headers, body, timeout):
        # Scheme is limited to http(s) by Settings.from_env.
        req = urllib.request.Request(url, data=body, headers=headers, method=method)  # nosec B310
        try:
            with opener.open(req, timeout=timeout) as resp:  # nosec B310
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read() or b''

    return _send


class GuestOSClient:
    def __init__(self, settings: Settings, transport: Optional[Transport] = None):
        self.settings = settings
        self._transport = transport or urllib_transport(settings)

    def request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Any = None,
        headers: Optional[Dict[str, str]] = None,
        ok_statuses: Tuple[int, ...] = (),
    ) -> Any:
        url = self.settings.base_url + path
        if params:
            clean = {k: _param(v) for k, v in params.items() if v not in (None, '')}
            if clean:
                url += '?' + urllib.parse.urlencode(clean)
        hdrs = {
            'Accept': 'application/json',
            'Authorization': f'Bearer {self.settings.token}',
            'User-Agent': 'guestos-mcp',
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            hdrs['Content-Type'] = 'application/json'
        if headers:
            hdrs.update(headers)
        try:
            status, raw = self._transport(method, url, hdrs, data, self.settings.timeout)
        except ssl.SSLError as e:
            raise GuestOSError(
                f'TLS error talking to GuestOS ({e.__class__.__name__}). Set GUESTOS_CA_BUNDLE '
                'to the CA that signed the GuestOS certificate (or, lab only, '
                'GUESTOS_VERIFY_TLS=false).'
            ) from None
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, 'reason', None) or e.__class__.__name__
            raise GuestOSError(f'Cannot reach GuestOS at {self.settings.base_url} ({reason}).') from None
        payload = _decode(raw)
        if 200 <= status < 300 or status in ok_statuses:
            return payload
        raise GuestOSError(_error_message(status, payload, path), status=status, payload=payload)

    def get(self, path: str, params: Optional[Dict[str, Any]] = None, **kw) -> Any:
        return self.request('GET', path, params=params, **kw)

    def post(self, path: str, body: Any, headers: Optional[Dict[str, str]] = None) -> Any:
        return self.request('POST', path, body=body, headers=headers)


def _param(value: Any) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return str(value)


def _decode(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {'raw': raw[:300].decode('utf-8', 'replace')}


def _error_message(status: int, payload: Any, path: str) -> str:
    if status == 401:
        return 'GuestOS rejected the API token (401). Check GUESTOS_API_TOKEN against API_TOKENS.'
    if status in (301, 302, 303, 307, 308):
        return 'GuestOS redirected to the login page: the API token was not accepted.'
    if status == 404 and not (isinstance(payload, dict) and payload.get('error')):
        return f'GuestOS has no endpoint {path} (404). The server may be older than this MCP server.'
    if isinstance(payload, dict) and payload.get('error'):
        return str(payload['error'])
    return f'GuestOS returned HTTP {status} for {path}.'
