"""Relay MCP requests to a privately registered Streamable HTTP endpoint."""

import os
import json
import logging
from secrets import token_urlsafe
from time import monotonic, time

import anyio
import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from dybot.tools.mcp_contract import _is_allowed_token_ref

MAX_REQUEST_BYTES = 8 * 1024 * 1024
REQUEST_HEADERS = ("accept", "content-type", "mcp-protocol-version", "last-event-id")
RESPONSE_HEADERS = ("content-type", "mcp-protocol-version", "retry-after")
logger = logging.getLogger(__name__)


class MCPProxy:
    def __init__(self, catalog, *, call_trace=None):
        self.catalog = catalog
        self.call_trace = call_trace
        self.sessions = {}

    async def record_rejection(self, binding, credential, scope, status_code):
        request = Request(scope)
        await self._record_call(binding, credential, request, None, None,
                                status_code, monotonic())

    async def relay(self, scope, receive, send, credential, binding, upstream):
        started = monotonic()
        request = Request(scope, receive)
        session_id = request.headers.get("mcp-session-id")
        owner = (credential.digest, binding.id, binding.revision, upstream.endpoint)
        headers = {name: request.headers[name] for name in REQUEST_HEADERS if name in request.headers}
        if session_id is not None:
            session = self.sessions.get(session_id)
            if session is None or session[0] != owner or session[2] <= time():
                content = await self._read_body(request) if request.method == "POST" else b""
                if content is None:
                    await JSONResponse({"detail": "MCP request too large"}, 413)(scope, receive, send)
                    return
                rpc_method, tool_name = self._rpc_metadata(content)
                await self._record_call(
                    binding, credential,
                    request, rpc_method, tool_name, 404, started,
                    binding_revision=binding.revision,
                )
                await self._record_trace(binding, credential, content, tool_name, 404, started)
                await JSONResponse({"detail": "MCP session not found"}, 404)(scope, receive, send)
                return
            headers["mcp-session-id"] = session[1]
        token = os.getenv(upstream.token_ref) if _is_allowed_token_ref(upstream.token_ref) else None
        if not token:
            content = await self._read_body(request) if request.method == "POST" else b""
            if content is None:
                await JSONResponse({"detail": "MCP request too large"}, 413)(scope, receive, send)
                return
            rpc_method, tool_name = self._rpc_metadata(content)
            await self._record_call(binding, credential, request, rpc_method, tool_name, 503, started)
            await self._record_trace(binding, credential, content, tool_name, 503, started)
            await JSONResponse({"detail": "Upstream credential unavailable"}, 503)(scope, receive, send)
            return
        headers["authorization"] = f"Bearer {token}"
        content = bytearray()
        if request.method == "POST":
            body = await self._read_body(request)
            if body is None:
                await JSONResponse({"detail": "MCP request too large"}, 413)(scope, receive, send)
                return
            content.extend(body)
        rpc_method, tool_name = self._rpc_metadata(content)
        timeout = httpx.Timeout(15, read=None if request.method == "GET" else 90)
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            outgoing = client.build_request(request.method, upstream.endpoint, headers=headers, content=bytes(content))
            try:
                response = await client.send(outgoing, stream=True)
            except httpx.HTTPError:
                await self._record_call(binding, credential, request, rpc_method, tool_name, 502, started)
                await self._record_trace(binding, credential, content, tool_name, 502, started)
                await JSONResponse({"detail": "MCP upstream unavailable"}, 502)(scope, receive, send)
                return
            try:
                result_headers = {name: response.headers[name] for name in RESPONSE_HEADERS if name in response.headers}
                remote_id = response.headers.get("mcp-session-id")
                if session_id is None and remote_id and response.is_success and request.method == "POST":
                    now = time()
                    expired_keys = [key for key, value in self.sessions.items() if value[2] <= now]
                    for key in expired_keys:
                        self.sessions.pop(key, None)
                    while len(self.sessions) >= 4096:
                        self.sessions.pop(next(iter(self.sessions)), None)
                    session_id = token_urlsafe(32)
                    session_expiry = now + 86400 if credential.expires_at is None else min(credential.expires_at, now + 86400)
                    self.sessions[session_id] = (owner, remote_id, session_expiry)
                    result_headers["mcp-session-id"] = session_id
                elif session_id is not None and (response.status_code == 404
                                                or (request.method == "DELETE" and response.is_success)):
                    self.sessions.pop(session_id, None)

                recorded_status = response.status_code

                async def stream_response():
                    nonlocal recorded_status
                    try:
                        async for chunk in response.aiter_bytes():
                            yield chunk
                    except httpx.HTTPError:
                        recorded_status = 502
                        logging.getLogger(__name__).warning(
                            "MCP upstream stream interrupted for binding %s", binding.id
                        )
                    finally:
                        with anyio.CancelScope(shield=True):
                            await self._record_call(binding, credential, request, rpc_method,
                                                    tool_name, recorded_status, started)
                            await self._record_trace(binding, credential, content, tool_name,
                                                     recorded_status, started)

                await StreamingResponse(stream_response(), status_code=response.status_code,
                                        headers=result_headers)(scope, receive, send)
            finally:
                await response.aclose()

    @staticmethod
    def _rpc_metadata(content):
        if not content:
            return None, None
        try:
            payload = json.loads(content)
        except (UnicodeError, ValueError):
            return None, None
        items = [payload] if isinstance(payload, dict) else (
            [entry for entry in payload if isinstance(entry, dict)] if isinstance(payload, list) else []
        )
        if not items:
            return None, None
        selected = next((entry for entry in items if entry.get("method") == "tools/call"), items[0])
        method = selected.get("method")
        params = selected.get("params")
        tool = params.get("name") if method == "tools/call" and isinstance(params, dict) else None
        clean_method = method.replace("\x00", "")[:80] if isinstance(method, str) else None
        clean_tool = tool.replace("\x00", "")[:80] if isinstance(tool, str) else None
        return (clean_method or None, clean_tool or None)

    async def _read_body(self, request):
        content = bytearray()
        async for chunk in request.stream():
            if len(content) + len(chunk) > MAX_REQUEST_BYTES:
                return None
            content.extend(chunk)
        return bytes(content)

    async def _record_call(self, binding, credential, request, rpc_method, tool_name,
                           status_code, started, binding_revision=None):
        try:
            await run_in_threadpool(
                self.catalog.record_call,
                binding=binding, username=credential.username,
                http_method=request.method, rpc_method=rpc_method, tool_name=tool_name,
                status_code=status_code, duration_ms=max(0, int((monotonic() - started) * 1000)),
                binding_revision=binding_revision,
            )
        except Exception:
            logger.exception("Could not persist MCP call metadata for binding %s", binding.id)

    async def _record_trace(self, binding, credential, content, tool_name, status_code, started):
        if self.call_trace is None:
            return
        calls = []
        try:
            payload = json.loads(content) if content else None
            entries = [payload] if isinstance(payload, dict) else (
                [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []
            )
            for item in entries:
                if item.get("method") != "tools/call":
                    continue
                params = item.get("params")
                if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                    continue
                arguments = params.get("arguments")
                raw_tid = arguments.get("trace_id") if isinstance(arguments, dict) else None
                trace_id = (
                    raw_tid[:128]
                    if isinstance(raw_tid, str) and raw_tid and "\x00" not in raw_tid
                    else None
                )
                clean_name = params["name"].replace("\x00", "")[:80]
                if clean_name:
                    calls.append((clean_name, trace_id))
        except (UnicodeError, ValueError, AttributeError):
            pass
        if not calls and tool_name is not None:
            calls.append((tool_name, None))
        duration_ms = max(0, int((monotonic() - started) * 1000))
        for name, trace_id in calls:
            try:
                await run_in_threadpool(
                    self.call_trace, credential.username, binding.environment_id,
                    name, trace_id, status_code, duration_ms,
                )
            except Exception:
                logger.exception("Could not persist MCP proxy trace for binding %s", binding.id)
