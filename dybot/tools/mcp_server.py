"""Expose selected functions over the dybot Streamable HTTP MCP endpoint."""

import json
import logging
from collections.abc import Callable

from mcp import types
from mcp.server.fastmcp import FastMCP
from pydantic import ValidationError

from dybot.tools.core import FunctionCallError, FunctionCallingService, FunctionContext

logger = logging.getLogger(__name__)


class McpServerAdapter(FastMCP):
    def __init__(self, service: FunctionCallingService, context: Callable[[], FunctionContext], **settings):
        super().__init__(**settings)
        self.service = service
        self.context = context
        self._published = frozenset(
            definition.name for definition in service.registry.definitions() if definition.publish
        )
        self._native_names = frozenset()

    async def check_conflicts(self) -> None:
        self._native_names = frozenset(tool.name for tool in await super().list_tools())
        conflicts = self._published & self._native_names
        if conflicts:
            raise ValueError(f"Published functions conflict with MCP tools: {', '.join(sorted(conflicts))}")

    async def list_tools(self) -> list[types.Tool]:
        tools = await super().list_tools()
        context = self.context()
        if context.environment_id is None:
            return tools
        try:
            definitions = await self.service.list_functions(context, published_only=True)
        except FunctionCallError as exc:
            logger.warning("Could not authorize function discovery: %s", exc.code)
            return tools
        return tools + [
            types.Tool(
                name=definition.name, description=definition.description,
                inputSchema=definition.input_schema, outputSchema=definition.output_schema,
            )
            for definition in definitions if definition.name in self._published
        ]

    async def call_tool(self, name: str, arguments: dict):
        if name in self._native_names:
            return await super().call_tool(name, arguments)

        context = self.context()
        meta = {"dybot/request_id": context.request_id}
        try:
            if name not in self._published:
                raise FunctionCallError("function_not_found")
            if context.environment_id is None:
                raise FunctionCallError("environment_required")
            result = await self.service.invoke(name, arguments, context, published_only=True)
            content = list(result.content)
            if not content and result.structured_content is not None:
                content.append({
                    "type": "text",
                    "text": json.dumps(result.structured_content, ensure_ascii=False, allow_nan=False),
                })
            return types.CallToolResult(
                content=content, structuredContent=result.structured_content, _meta=meta,
            )
        except (FunctionCallError, ValidationError, TypeError, ValueError) as exc:
            code = exc.code if isinstance(exc, FunctionCallError) else "invalid_result"
            if code == "forbidden":
                code = "function_not_found"
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=code)], isError=True, _meta=meta,
            )
