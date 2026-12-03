"""Register explicitly selected tools from a Streamable HTTP MCP service."""

from collections.abc import Iterable, Mapping

import httpx
from mcp import types
from mcp.shared.exceptions import McpError

from dybot.tools.core import FunctionCallError, FunctionDefinition, FunctionRegistry, FunctionResult
from dybot.tools.mcp_contract import discover_tools, upstream_session, validate_upstream


class McpClientAdapter:
    def __init__(self, source: str, endpoint: str, token_ref: str):
        if not source.strip():
            raise ValueError("MCP source name is required")
        validate_upstream(endpoint, token_ref, allow_query=True)
        self.source = source
        self._endpoint = endpoint
        self._token_ref = token_ref

    async def register_tools(self, registry: FunctionRegistry, tools: Mapping[str, str], *,
                             permissions: Iterable[str] = (), version: str = "1",
                             publish: bool = False, retry_safe: Iterable[str] = ()) -> tuple[FunctionDefinition, ...]:
        """Map selected upstream names to function aliases using the discovered schemas."""
        permissions = frozenset(permissions)
        retry_safe = frozenset(retry_safe)
        if not retry_safe.issubset(tools):
            raise ValueError("Retries can only be enabled for selected upstream tools")
        if not tools:
            return ()
        try:
            async with upstream_session(self._endpoint, self._token_ref) as (session, capabilities):
                discovered = await discover_tools(session, capabilities)
        except Exception as exc:
            raise _transport_error(exc) from None

        registrations = []
        for upstream_name, alias in tools.items():
            tool = discovered.get(upstream_name)
            if tool is None:
                raise FunctionCallError("upstream_tool_not_found")
            definition = FunctionDefinition(
                alias, tool.description or f"Call {upstream_name}", tool.inputSchema,
                output_schema=tool.outputSchema, source=self.source, upstream_name=upstream_name,
                permissions=permissions, version=version, publish=publish,
            )
            registrations.append((definition, self._handler(definition, upstream_name in retry_safe)))
        registry.register_all(registrations)
        return tuple(definition for definition, _ in registrations)

    def _handler(self, definition, retry_safe):
        async def call(arguments, context):
            try:
                response = await self._call_tool(definition, arguments)
            except Exception as exc:
                cause = _unwrap(exc)
                if not retry_safe or not _is_transient(cause):
                    raise _transport_error(cause) from None
                try:
                    response = await self._call_tool(definition, arguments)
                except Exception as retry_error:
                    raise _transport_error(retry_error) from None

            if response.isError:
                raise FunctionCallError("upstream_tool_failed")
            return FunctionResult(
                response.structuredContent,
                tuple(block.model_dump(mode="json", by_alias=True, exclude_none=True) for block in response.content),
            )

        return call

    async def _call_tool(self, definition, arguments):
        async with upstream_session(self._endpoint, self._token_ref) as (session, capabilities):
            current = (await discover_tools(session, capabilities)).get(definition.upstream_name)
            if (current is None or current.inputSchema != definition.input_schema
                    or current.outputSchema != definition.output_schema):
                raise FunctionCallError("upstream_contract_changed")
            return await session.call_tool(definition.upstream_name, arguments)


def _unwrap(exc: Exception) -> Exception:
    while isinstance(exc, ExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    return exc


def _transport_error(exc: Exception) -> FunctionCallError:
    exc = _unwrap(exc)
    if isinstance(exc, FunctionCallError):
        return exc
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)) or (
        isinstance(exc, McpError) and exc.error.code == 408
    ):
        return FunctionCallError("timeout")
    if _is_transient(exc):
        return FunctionCallError("upstream_unavailable")
    if isinstance(exc, McpError):
        return FunctionCallError("upstream_protocol_error")
    return FunctionCallError("upstream_unavailable")


def _is_transient(exc: Exception) -> bool:
    return isinstance(exc, (httpx.NetworkError, httpx.TimeoutException)) or (
        isinstance(exc, McpError) and exc.error.code == types.CONNECTION_CLOSED
    )
