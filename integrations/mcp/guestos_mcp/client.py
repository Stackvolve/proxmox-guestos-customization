"""Small HTTP client for the GuestOS machine API (urllib, no dependencies).

The API token is read from the environment (or a file) by the MCP server
process. It is sent as a Bearer header and never appears in tool output,
errors or logs.
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

# transport(method, url, headers, body_bytes_or_None, timeout) -> (status, body_bytes)
Transport = Callable[[str, str, Dict[str, str], Optional[bytes], float], Tuple[int, bytes]]

# A start (or its dry run) checks the template, limits and AD before GuestOS answers,
# which can take most of a minute on a slow link. The shipped web server gives up on a
# request after 120 seconds, so waiting a little longer always outlasts it.
START_TIMEOUT = 130.0

_TRUE = ('1', 'true', 'yes', 'on')
_FALSE = ('0', 'false', 'no', 'off')


class ConfigError(Exception):
    """The MCP server is not configured well enough to reach GuestOS."""


class GuestOSError(Exception):
    """A GuestOS API call failed. ``status`` is 0 for network errors.

    ``uncertain`` is True when the request may have reached GuestOS even though
    no answer came back, so a start may still have created its job.
    """

    def __init__(self, message: str, status: int = 0, payload: Any = None,
                 uncertain: bool = False):
        super().__init__(message)
        self.status = status
        self.payload = payload
        self.uncertain = uncertain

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

    @property
    def start_timeout(self) -> float:
        return max(self.timeout, START_TIMEOUT)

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
        timeout: Optional[float] = None,
    ) -> Any:
        timeout = timeout or self.settings.timeout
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
            status, raw = self._transport(method, url, hdrs, data, timeout)
        except ssl.SSLError as e:
            raise GuestOSError(
                f'TLS error talking to GuestOS ({e.__class__.__name__}). Set GUESTOS_CA_BUNDLE '
                'to the CA that signed the GuestOS certificate (or, lab only, '
                'GUESTOS_VERIFY_TLS=false).',
                # A dropped TLS connection says nothing about the request; a bad certificate does.
                uncertain=not isinstance(e, ssl.SSLCertVerificationError),
            ) from None
        except (OSError, http.client.HTTPException) as e:
            raise _network_error(e, self.settings.base_url, timeout) from None
        payload = _decode(raw)
        if 200 <= status < 300 or status in ok_statuses:
            return payload
        # 502/504 can come from a proxy that gave up while GuestOS was still working.
        raise GuestOSError(_error_message(status, payload, path), status=status, payload=payload,
                           uncertain=status in (502, 504))

    def get(self, path: str, params: Optional[Dict[str, Any]] = None, **kw) -> Any:
        return self.request('GET', path, params=params, **kw)

    def post(self, path: str, body: Any, headers: Optional[Dict[str, str]] = None,
             **kw) -> Any:
        return self.request('POST', path, body=body, headers=headers, **kw)


def _network_error(e: Exception, base_url: str, timeout: float) -> GuestOSError:
    cause = getattr(e, 'reason', None) or e
    if isinstance(cause, (ConnectionRefusedError, socket.gaierror, ssl.SSLError)):
        # Never connected, so GuestOS cannot have received the request.
        return GuestOSError(f'Cannot reach GuestOS at {base_url} ({cause}).')
    if isinstance(cause, (TimeoutError, socket.timeout)):
        return GuestOSError(f'GuestOS at {base_url} did not answer within {timeout:g} seconds.',
                            uncertain=True)
    reason = cause if isinstance(cause, str) else cause.__class__.__name__
    return GuestOSError(f'No answer from GuestOS at {base_url} ({reason}).', uncertain=True)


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
