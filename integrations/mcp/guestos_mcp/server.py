"""MCP stdio transport: newline-delimited JSON-RPC 2.0 on stdin/stdout.

Implements the parts of the Model Context Protocol a tools-only server needs:
``initialize``, ``ping``, ``tools/list``, ``tools/call`` (with progress
notifications) and ``notifications/cancelled``. Tool calls run on worker
threads so a long ``guestos_wait_for_job`` does not block pings or cancels.
Diagnostics go to stderr; stdout carries protocol messages only.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from typing import Any, Callable, Dict, Optional, TextIO

from guestos_mcp import __version__
from guestos_mcp.client import ConfigError, GuestOSClient, Settings, _env_bool
from guestos_mcp.tools import ToolContext, ToolError, run_tool, tools_for

SUPPORTED_PROTOCOLS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
LATEST_PROTOCOL = SUPPORTED_PROTOCOLS[0]
_STRUCTURED_FROM = '2025-06-18'

INSTRUCTIONS = (
    'GuestOS clones Proxmox templates and customizes them (Windows Sysprep with optional AD '
    'join, Linux cloud-init), then verifies through the QEMU guest agent. Workflow: '
    'guestos_list_templates and guestos_list_presets first; prefer a saved spec and a domain '
    'profile; call a start tool without confirmed to get a preview, show it to the user, and '
    'only after a clear yes call it again with confirmed=true and the preview request_id; then '
    'guestos_wait_for_job and report hostname, VMID, IP, domain and secure channel. Never ask '
    'for, accept or pass any password: admin passwords are server-held (admin_secret) and join '
    'credentials live in domain profiles. Nothing here deletes VMs; failed clones are left '
    'tagged failed-customization for a human.'
)

ErrorCodes = {'parse': -32700, 'invalid_request': -32600, 'method': -32601, 'params': -32602,
              'internal': -32603}


def _log(msg: str) -> None:
    print(f'[guestos-mcp] {msg}', file=sys.stderr, flush=True)


class Server:
    def __init__(
        self,
        out: TextIO,
        client_factory: Optional[Callable[[], GuestOSClient]] = None,
        context_factory: Optional[Callable[..., ToolContext]] = None,
        env: Optional[Dict[str, str]] = None,
        threaded: bool = True,
    ):
        self._out = out
        self._lock = threading.Lock()
        self._env = dict(os.environ if env is None else env)
        self._client_factory = client_factory or self._default_client
        self._context_factory = context_factory or ToolContext
        self._client: Optional[GuestOSClient] = None
        self._config_error: Optional[str] = None
        self._threaded = threaded
        self._cancel: Dict[Any, threading.Event] = {}
        self.protocol_version = LATEST_PROTOCOL
        self._workers: list = []

    # --- plumbing ---------------------------------------------------------------
    def _default_client(self) -> GuestOSClient:
        return GuestOSClient(Settings.from_env(self._env))

    def _get_client(self) -> GuestOSClient:
        if self._client is None:
            self._client = self._client_factory()
        return self._client

    def send(self, message: Dict[str, Any]) -> None:
        line = json.dumps(message, separators=(',', ':'), default=str)
        with self._lock:
            self._out.write(line + '\n')
            self._out.flush()

    def _result(self, msg_id: Any, result: Dict[str, Any]) -> None:
        self.send({'jsonrpc': '2.0', 'id': msg_id, 'result': result})

    def _error(self, msg_id: Any, code: int, message: str) -> None:
        self.send({'jsonrpc': '2.0', 'id': msg_id, 'error': {'code': code, 'message': message}})

    def _read_only(self) -> bool:
        if self._client is not None:
            return self._client.settings.read_only
        return _env_bool(self._env.get('GUESTOS_MCP_READ_ONLY'), False)

    # --- dispatch -----------------------------------------------------------------
    def handle_line(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            self._error(None, ErrorCodes['parse'], 'Parse error')
            return
        for item in message if isinstance(message, list) else [message]:
            self.handle(item)

    def handle(self, msg: Any) -> None:
        if not isinstance(msg, dict) or msg.get('jsonrpc') != '2.0':
            self._error(msg.get('id') if isinstance(msg, dict) else None,
                        ErrorCodes['invalid_request'], 'Invalid request')
            return
        method = msg.get('method')
        msg_id = msg.get('id')
        params = msg.get('params') or {}
        if method is None:
            return  # a response to something we never send; ignore
        is_notification = 'id' not in msg
        if method == 'notifications/cancelled':
            event = self._cancel.get(params.get('requestId'))
            if event:
                event.set()
            return
        if is_notification:
            return  # notifications/initialized and others need no reply
        if method == 'initialize':
            requested = params.get('protocolVersion')
            self.protocol_version = requested if requested in SUPPORTED_PROTOCOLS else LATEST_PROTOCOL
            self._result(msg_id, {
                'protocolVersion': self.protocol_version,
                'capabilities': {'tools': {'listChanged': False}},
                'serverInfo': {'name': 'guestos', 'title': 'GuestOS for Proxmox',
                               'version': __version__},
                'instructions': INSTRUCTIONS,
            })
        elif method == 'ping':
            self._result(msg_id, {})
        elif method == 'tools/list':
            self._result(msg_id, {'tools': [t.definition() for t in tools_for(self._read_only())]})
        elif method == 'tools/call':
            if not isinstance(params.get('name'), str):
                self._error(msg_id, ErrorCodes['params'], 'tools/call needs a tool name')
                return
            if self._threaded:
                worker = threading.Thread(target=self._call_tool, args=(msg_id, params), daemon=True)
                self._workers.append(worker)
                worker.start()
            else:
                self._call_tool(msg_id, params)
        else:
            self._error(msg_id, ErrorCodes['method'], f'Method not found: {method}')

    def _call_tool(self, msg_id: Any, params: Dict[str, Any]) -> None:
        name = params['name']
        args = params.get('arguments')
        token = (params.get('_meta') or {}).get('progressToken')
        cancelled = threading.Event()
        self._cancel[msg_id] = cancelled

        def progress(value: float, total: Optional[float], message: Optional[str]) -> None:
            if token is None:
                return
            note: Dict[str, Any] = {'progressToken': token, 'progress': value}
            if total is not None:
                note['total'] = total
            if message:
                note['message'] = message
            self.send({'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': note})

        try:
            try:
                client = self._get_client()
            except ConfigError as e:
                raise ToolError(f'GuestOS MCP server is not configured: {e}') from None
            ctx = self._context_factory(client=client, progress=progress,
                                        is_cancelled=cancelled.is_set)
            if args is not None and not isinstance(args, dict):
                raise ToolError('arguments must be an object.')
            data = run_tool(ctx, name, args)
            is_error = False
        except ToolError as e:
            data = {'error': str(e), **e.details}
            is_error = True
        except Exception as e:  # noqa: BLE001 - report, never crash the server
            _log(f'tool {name} failed: {e.__class__.__name__}')
            data = {'error': f'Internal error in {name} ({e.__class__.__name__}).'}
            is_error = True
        finally:
            self._cancel.pop(msg_id, None)
        if cancelled.is_set():
            return  # the client cancelled this request; MCP expects no response
        result: Dict[str, Any] = {
            'content': [{'type': 'text', 'text': json.dumps(data, indent=2, default=str)}],
            'isError': is_error,
        }
        if isinstance(data, dict) and self.protocol_version >= _STRUCTURED_FROM:
            result['structuredContent'] = data
        self._result(msg_id, result)

    def join(self, timeout: Optional[float] = None) -> None:
        for worker in list(self._workers):
            worker.join(timeout)


def main(argv=None) -> int:
    stdin = sys.stdin
    stdout = sys.stdout
    try:
        stdin.reconfigure(encoding='utf-8')  # type: ignore[attr-defined]
        stdout.reconfigure(encoding='utf-8', newline='\n')  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    server = Server(stdout)
    try:
        settings = Settings.from_env()
        _log(f'GuestOS at {settings.base_url} (TLS verify: {settings.verify_tls}, '
             f'read-only: {settings.read_only})')
    except ConfigError as e:
        _log(f'not configured yet: {e}')
    for line in stdin:
        server.handle_line(line)
    server.join(timeout=5)
    return 0
