"""Discover and fingerprint the tool contracts of a Streamable HTTP MCP server."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import timedelta
from hashlib import sha256
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


FORBIDDEN_TOKEN_REF_PREFIXES = (
    "DYBOT_", "DY_", "PYTHON", "PYTEST_", "LD_", "DYLD_",
    "NODE_", "PLAYWRIGHT_", "UV_", "PIP_", "SSL_", "REQUESTS_", "CURL_",
    "AWS_", "GITHUB_",
)
FORBIDDEN_TOKEN_REFS = frozenset({
    "DATABASE_URL", "SECRET_KEY", "PATH", "HOME", "USERPROFILE",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
})
MAX_DISCOVERY_PAGES = 100
MAX_DISCOVERY_ITEMS = 5000


def _is_allowed_token_ref(token_ref: str) -> bool:
    if not isinstance(token_ref, str) or not token_ref.isascii() or not token_ref.isidentifier() or len(token_ref) > 128:
        return False
    upper = token_ref.upper()
    if upper in FORBIDDEN_TOKEN_REFS or upper.startswith(FORBIDDEN_TOKEN_REF_PREFIXES):
        return False
    return True


def validate_upstream(endpoint, token_ref, *, allow_query=False):
    url = urlsplit(endpoint)
    try:
        _ = url.port
    except ValueError as exc:
        raise ValueError("Expected a private MCP endpoint and token environment variable") from exc
    if (not url.hostname or url.username is not None or url.password is not None
            or url.fragment or (url.query and not allow_query)
            or (url.scheme != "https" and not (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1")))
            or len(endpoint) > 500 or not _is_allowed_token_ref(token_ref)):
        raise ValueError("Expected a private MCP endpoint and token environment variable")


def discover_contract_digests(endpoint, token_ref):
    try:
        return asyncio.run(_discover_contract(endpoint, token_ref))
    except Exception:
        raise ValueError("Could not discover the upstream MCP contract") from None


@asynccontextmanager
async def upstream_session(endpoint, token_ref, *, verify=True):
    token = os.getenv(token_ref) if _is_allowed_token_ref(token_ref) else None
    if not token:
        raise ValueError("Upstream credential unavailable")
    async with asyncio.timeout(60), httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}"}, trust_env=False, timeout=15, verify=verify,
    ) as client, streamable_http_client(endpoint, http_client=client) as (read, write, _):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=15)) as session:
            yield session, (await session.initialize()).capabilities


async def discover_tools(session, capabilities):
    tools = {}
    if capabilities.tools is None:
        return tools
    cursor = None
    seen_cursors = set()
    pages = 0
    while True:
        pages += 1
        if pages > MAX_DISCOVERY_PAGES:
            raise ValueError("Upstream tool pagination limit exceeded")
        page = await session.list_tools(cursor)
        for tool in page.tools:
            if tool.name in tools:
                raise ValueError("Duplicate tool name")
            if len(tools) >= MAX_DISCOVERY_ITEMS:
                raise ValueError("Upstream tool count limit exceeded")
            tools[tool.name] = tool
        cursor = page.nextCursor
        if cursor is None:
            return tools
        if cursor in seen_cursors:
            raise ValueError("Repeated pagination cursor")
        seen_cursors.add(cursor)


async def discover_resources(session, capabilities):
    resources = {}
    if capabilities.resources is None:
        return resources
    cursor = None
    seen_cursors = set()
    pages = 0
    while True:
        pages += 1
        if pages > MAX_DISCOVERY_PAGES:
            raise ValueError("Upstream resource pagination limit exceeded")
        page = await session.list_resources(cursor)
        for resource in page.resources:
            uri = str(resource.uri)
            if uri in resources:
                raise ValueError("Duplicate resource URI")
            if len(resources) >= MAX_DISCOVERY_ITEMS:
                raise ValueError("Upstream resource count limit exceeded")
            resources[uri] = resource.model_dump(mode="json", exclude_none=True)
        cursor = page.nextCursor
        if cursor is None:
            return resources
        if cursor in seen_cursors:
            raise ValueError("Repeated pagination cursor")
        seen_cursors.add(cursor)


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _schema_digest(schemas):
    return sha256(canonical_json(schemas).encode()).hexdigest()


def tool_schema_digest(tools):
    schemas = {name: [tool.inputSchema, tool.outputSchema] for name, tool in tools.items()}
    return _schema_digest(schemas)


def resource_schema_digest(resources):
    return _schema_digest(resources)


async def _discover_contract(endpoint, token_ref):
    async with upstream_session(endpoint, token_ref) as (session, capabilities):
        tools = await discover_tools(session, capabilities)
        resources = await discover_resources(session, capabilities)
        return tool_schema_digest(tools), resource_schema_digest(resources), resources
