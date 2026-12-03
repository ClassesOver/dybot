"""Serve authenticated Streamable HTTP requests for local and bound MCP tools."""

from contextlib import asynccontextmanager
from contextvars import ContextVar
from urllib.parse import parse_qs

from mcp.server.fastmcp import FastMCP
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from dybot.tools.core import FunctionContext
from dybot.tools.mcp_proxy import MCPProxy
from dybot.tools.mcp_server import McpServerAdapter

mcp_user: ContextVar[str] = ContextVar("mcp_user")
mcp_binding: ContextVar[tuple[str, str] | None] = ContextVar("mcp_binding", default=None)
mcp_data_scope: ContextVar[str | None] = ContextVar("mcp_data_scope", default=None)
mcp_environment: ContextVar[str | None] = ContextVar("mcp_environment", default=None)


def bound_environment():
    return mcp_environment.get()


def _function_context():
    binding = mcp_binding.get()
    return FunctionContext(
        subject=mcp_user.get(), environment_id=bound_environment(),
        binding_id=binding[0] if binding else None, data_scope_id=mcp_data_scope.get(),
    )


class MCPGateway:
    def __init__(self, *, identify, catalog, resolve_plugin, scope_environment, function_calling=None):
        self.identify = identify
        self.catalog = catalog
        self.resolve_plugin = resolve_plugin
        self.scope_environment = scope_environment
        self.proxy = MCPProxy(catalog)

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

    async def __call__(self, scope, receive, send):
        headers = Headers(scope=scope)
        if headers.get("origin"):
            await JSONResponse({"detail": "Browser origins are not allowed"}, 403)(scope, receive, send)
            return
        scheme, _, token = headers.get("authorization", "").partition(" ")
        credential = None
        if scheme.lower() == "bearer" and token:
            credential = await run_in_threadpool(self.identify, token, "mcp")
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
            try:
                parameters = parse_qs(query.decode("ascii"), strict_parsing=True,
                                      keep_blank_values=True, max_num_fields=1)
                parameter_name = next(iter(parameters))
                if parameter_name not in ("binding_id", "service_id", "data_scope_id", "environment_id"):
                    raise ValueError("Invalid MCP binding query")
                (identifier,) = parameters[parameter_name]
                if not 1 <= len(identifier) <= 80:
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
                    pinned = self.proxy.pinned_version(headers.get("mcp-session-id"), credential, identifier)
                    managed, upstream = await run_in_threadpool(
                        self.resolve_plugin, credential.username, identifier, pinned,
                    )
                    if not managed:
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
                                plugin_version=pinned if managed else None,
                            )
                        await JSONResponse({"detail": "Binding not found"}, 404)(scope, receive, send)
                    else:
                        await self.proxy.relay(
                            scope, receive, send, credential, *upstream,
                            version=upstream[1].version if managed else None,
                        )
                    return
                binding = identifier, environment_id
            elif parameter_name == "data_scope_id":
                environment_id = await run_in_threadpool(
                    self.scope_environment, credential.username, identifier,
                )
                if environment_id is None or token_environment not in (None, environment_id):
                    await JSONResponse({"detail": "Data scope not found"}, 404)(scope, receive, send)
                    return
                data_scope = identifier
            else:
                environment_id = identifier
        if environment_id is not None and (
            token_environment not in (None, environment_id)
            or not await run_in_threadpool(self.catalog.resolve_environment, credential.username, environment_id)
        ):
            await JSONResponse({"detail": "Environment not found"}, 404)(scope, receive, send)
            return
        context = mcp_user.set(credential.username)
        binding_context = mcp_binding.set(binding)
        data_scope_context = mcp_data_scope.set(data_scope)
        environment_context = mcp_environment.set(environment_id)
        try:
            await self.app(scope, receive, send)
        finally:
            mcp_environment.reset(environment_context)
            mcp_data_scope.reset(data_scope_context)
            mcp_binding.reset(binding_context)
            mcp_user.reset(context)
