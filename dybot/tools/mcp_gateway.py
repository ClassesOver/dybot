"""Serve authenticated Streamable HTTP requests for local and bound MCP tools."""

from contextlib import asynccontextmanager
from contextvars import ContextVar
import json
from time import monotonic
from urllib.parse import parse_qs

import anyio
from mcp.server.fastmcp import FastMCP
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from dybot.net import parse_bearer_token
from dybot.tools.core import FunctionContext
from dybot.tools.mcp_proxy import MCPProxy
from dybot.tools.mcp_server import McpServerAdapter

MAX_TRACE_CAPTURE_BYTES = 2 * 1024 * 1024

mcp_user: ContextVar[str] = ContextVar("mcp_user")
mcp_binding: ContextVar[tuple[str, str] | None] = ContextVar("mcp_binding", default=None)
mcp_data_scope: ContextVar[str | None] = ContextVar("mcp_data_scope", default=None)
mcp_environment: ContextVar[str | None] = ContextVar("mcp_environment", default=None)
mcp_token_environment: ContextVar[str | None] = ContextVar("mcp_token_environment", default=None)


def bound_environment():
    return mcp_environment.get()


def _function_context():
    binding = mcp_binding.get()
    return FunctionContext(
        subject=mcp_user.get(), environment_id=bound_environment(),
        binding_id=binding[0] if binding else None, data_scope_id=mcp_data_scope.get(),
    )


class MCPGateway:
    def __init__(self, *, identify, catalog, scope_for_environment, function_calling=None,
                 trace=None):
        self.identify = identify
        self.catalog = catalog
        self.scope_for_environment = scope_for_environment
        self.trace = trace
        self.proxy = MCPProxy(catalog, call_trace=self._record_proxy_trace)

        settings = {"name": "dybot", "host": "0.0.0.0", "stateless_http": True, "json_response": True}
        self.server = (FastMCP(**settings) if function_calling is None
                       else McpServerAdapter(function_calling, _function_context, **settings))
        self.app = self.server.streamable_http_app()

    @asynccontextmanager
    async def lifespan(self, app):
        if isinstance(self.server, McpServerAdapter):
            await self.server.check_conflicts()
        async with self.server.session_manager.run():
            yield

    async def __call__(self, scope, receive, send, *, use_environment_project=False):
        headers = Headers(scope=scope)
        if headers.get("origin"):
            await JSONResponse({"detail": "Browser origins are not allowed"}, 403)(scope, receive, send)
            return
        token = parse_bearer_token(headers)
        credential = await run_in_threadpool(self.identify, token, "mcp") if token else None
        if credential is None:
            await JSONResponse({"detail": "Bearer token required"}, 401,
                               headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
            return
        binding = None
        data_scope = None
        token_environment = credential.environment_id
        environment_id = token_environment
        query = scope.get("query_string", b"")
        if query:
            if use_environment_project:
                await JSONResponse({"detail": "Use the environment MCP token without query parameters"}, 400)(scope, receive, send)
                return
            try:
                parameters = parse_qs(query.decode("ascii"), strict_parsing=True,
                                      keep_blank_values=True, max_num_fields=1)
                parameter_name = next(iter(parameters))
                if parameter_name not in ("binding_id", "service_id", "environment_id"):
                    raise ValueError("Invalid MCP binding query")
                (identifier,) = parameters[parameter_name]
                if not 1 <= len(identifier) <= 80 or "\x00" in identifier:
                    raise ValueError("Invalid MCP binding identifier")
            except (UnicodeError, ValueError, KeyError):
                await JSONResponse({"detail": "Invalid MCP binding query"}, 400)(scope, receive, send)
                return
            if parameter_name == "service_id":
                if token_environment is None:
                    await JSONResponse({"detail": "Environment token required"}, 403)(scope, receive, send)
                    return
                identifier = await run_in_threadpool(
                    self.catalog.private_service_binding, credential.username, identifier, token_environment,
                )
                if identifier is None:
                    await JSONResponse({"detail": "Service not found"}, 404)(scope, receive, send)
                    return
            if parameter_name in ("binding_id", "service_id"):
                environment_id = await run_in_threadpool(self.catalog.resolve, credential.username, identifier)
                if environment_id is None:
                    upstream = await run_in_threadpool(self.catalog.resolve_upstream, credential.username, identifier)
                    if upstream is not None and (
                        token_environment not in (None, upstream[0].environment_id)
                        or not await run_in_threadpool(
                            self.catalog.resolve_environment, credential.username, upstream[0].environment_id,
                        )
                    ):
                        await JSONResponse({"detail": "Binding not found"}, 404)(scope, receive, send)
                        return
                    if upstream is None:
                        audit_binding = await run_in_threadpool(
                            self.catalog.upstream_binding_for_audit, credential.username, identifier,
                        )
                        if audit_binding is not None and token_environment in (None, audit_binding.environment_id):
                            await self.proxy.record_rejection(
                                audit_binding, credential, scope, 404,
                            )
                        await JSONResponse({"detail": "Binding not found"}, 404)(scope, receive, send)
                    else:
                        await self.proxy.relay(
                            scope, receive, send, credential, *upstream,
                        )
                    return
                binding = identifier, environment_id
            else:
                environment_id = identifier
        if environment_id is not None and (
            token_environment not in (None, environment_id)
            or not await run_in_threadpool(self.catalog.resolve_environment, credential.username, environment_id)
        ):
            await JSONResponse({"detail": "Environment not found"}, 404)(scope, receive, send)
            return
        if use_environment_project:
            if token_environment is None:
                await JSONResponse({"detail": "Environment token required"}, 403)(scope, receive, send)
                return
            data_scope = await run_in_threadpool(self.scope_for_environment, credential.username, token_environment)
            if data_scope is None:
                await JSONResponse({"detail": "Environment project not found"}, 404)(scope, receive, send)
                return
        context = mcp_user.set(credential.username)
        binding_context = mcp_binding.set(binding)
        data_scope_context = mcp_data_scope.set(data_scope)
        environment_context = mcp_environment.set(environment_id)
        token_environment_context = mcp_token_environment.set(token_environment)
        try:
            await self._call_with_trace(scope, receive, send, credential, environment_id, data_scope)
        finally:
            mcp_token_environment.reset(token_environment_context)
            mcp_environment.reset(environment_context)
            mcp_data_scope.reset(data_scope_context)
            mcp_binding.reset(binding_context)
            mcp_user.reset(context)

    async def _call_with_trace(self, scope, receive, send, credential, environment_id, data_scope):
        if self.trace is None or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        request_body = bytearray()
        response_body = bytearray()
        request_truncated = False
        response_truncated = False
        started = monotonic()
        response_status = 200
        recorded = False

        async def traced_receive():
            nonlocal request_truncated
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body", b"")
                if not request_truncated:
                    remaining = MAX_TRACE_CAPTURE_BYTES - len(request_body)
                    if len(chunk) > remaining:
                        request_body.extend(chunk[:remaining])
                        request_truncated = True
                    else:
                        request_body.extend(chunk)
            return message

        async def traced_send(message):
            nonlocal response_status, recorded, response_truncated
            if message.get("type") == "http.response.start":
                response_status = message.get("status", 200)
            if message.get("type") == "http.response.body":
                chunk = message.get("body", b"")
                if not response_truncated:
                    remaining = MAX_TRACE_CAPTURE_BYTES - len(response_body)
                    if len(chunk) > remaining:
                        response_body.extend(chunk[:remaining])
                        response_truncated = True
                    else:
                        response_body.extend(chunk)
            await send(message)
            if message.get("type") == "http.response.body" and not message.get("more_body", False):
                recorded = True
                req_snapshot = bytes(request_body)
                resp_snapshot = bytes(response_body)
                with anyio.CancelScope(shield=True):
                    await run_in_threadpool(
                        self._record_http_trace, req_snapshot, resp_snapshot, response_status,
                        credential, environment_id, data_scope,
                        round((monotonic() - started) * 1000),
                        response_truncated=response_truncated,
                    )

        try:
            await self.app(scope, traced_receive, traced_send)
        except Exception:
            if not recorded and request_body:
                recorded = True
                req_snapshot = bytes(request_body)
                with anyio.CancelScope(shield=True):
                    await run_in_threadpool(
                        self._record_http_trace, req_snapshot, b"", 500,
                        credential, environment_id, data_scope,
                        round((monotonic() - started) * 1000),
                    )
            raise

    @staticmethod
    def _rpc_id_key(value):
        if type(value) is bool or not isinstance(value, (str, int, float, type(None))):
            return None
        if value is None:
            return ("null", None)
        if isinstance(value, str):
            return ("str", value)
        return ("num", value)

    def _record_http_trace(self, request_body, response_body, status_code, credential, environment_id,
                           data_scope, duration_ms, *, response_truncated=False):
        try:
            request = json.loads(request_body)
        except (UnicodeError, ValueError):
            return
        parsed_ok = True
        try:
            responses = json.loads(response_body) if response_body else []
        except (UnicodeError, ValueError):
            parsed_ok = False
            responses = []
        requests = request if isinstance(request, list) else [request]
        responses = responses if isinstance(responses, list) else [responses]
        by_id = {}
        for item in responses:
            if isinstance(item, dict):
                key = self._rpc_id_key(item.get("id")) if "id" in item else None
                if key is not None:
                    by_id[key] = item
        null_error = by_id.get(("null", None))
        for item in requests:
            if not isinstance(item, dict) or item.get("method") != "tools/call":
                continue
            params = item.get("params")
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                continue
            arguments = params.get("arguments")
            raw_trace_id = arguments.get("trace_id") if isinstance(arguments, dict) else None
            trace_id = (
                raw_trace_id[:128]
                if isinstance(raw_trace_id, str) and raw_trace_id and "\x00" not in raw_trace_id
                else None
            )
            clean_tool_name = params["name"].replace("\x00", "")[:80]
            if not clean_tool_name:
                continue
            has_id = "id" in item
            req_key = self._rpc_id_key(item.get("id")) if has_id else None
            response_item = by_id.get(req_key) if req_key is not None else None
            if response_item is None and isinstance(null_error, dict) and null_error.get("error") is not None:
                response_item = null_error
            rpc_error = response_item.get("error") if isinstance(response_item, dict) else None
            result = response_item.get("result", {}) if isinstance(response_item, dict) else {}
            unmatched_or_malformed = (
                not response_truncated and ((not parsed_ok) or (has_id and response_item is None))
            )
            is_tool_error = (
                unmatched_or_malformed
                or rpc_error is not None
                or (isinstance(result, dict) and bool(result.get("isError")))
            )
            tool_status = "error" if is_tool_error else "ok"
            rpc_error_code = rpc_error.get("code") if isinstance(rpc_error, dict) and type(rpc_error.get("code")) is int else None
            error_code = status_code if status_code != 200 else rpc_error_code
            try:
                self.trace.record_http_call(
                    credential.username, environment_id, data_scope, trace_id, clean_tool_name,
                    tool_status if status_code == 200 else "error", duration_ms,
                    error_code=error_code,
                )
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Could not persist HTTP MCP tool trace")

    def _record_proxy_trace(self, username, environment_id, tool_name, trace_id, status_code, duration_ms):
        if self.trace is None or tool_name is None:
            return
        try:
            self.trace.record_http_call(username, environment_id, None, trace_id, tool_name,
                                        "ok" if status_code == 200 else "error", duration_ms,
                                        error_code=status_code if status_code != 200 else None)
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Could not persist upstream MCP tool trace")
