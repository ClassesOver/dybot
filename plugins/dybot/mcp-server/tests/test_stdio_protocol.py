"""Verify the local Memory MCP boundary with the official MCP client."""

import asyncio
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def release_installed_plugin(tmp_path):
    yield
    shutil.rmtree(tmp_path / "installed-plugin", ignore_errors=True)


@pytest.mark.skipif(importlib.util.find_spec("mcp") is None, reason="MCP SDK required")
def test_stdio_exposes_memory_only_and_keeps_workspace_files_local(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    plugin = Path(__file__).parents[2]
    config = json.loads((plugin / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["dybot-memory"]
    assert config["command"] == "./mcp-server/start.sh"
    workspace = tmp_path / "project"
    workspace.mkdir()
    codex_home = tmp_path / "codex"
    env = {**os.environ, "CODEX_HOME": str(codex_home), "DY_WORKSPACE_ROOT": str(workspace)}
    env.pop("VIRTUAL_ENV", None)
    params = StdioServerParameters(
        command=sys.executable, args=[str(plugin / "mcp-server/src/server.py")], env=env, cwd=str(workspace),
    )

    async def exercise():
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools = {tool.name for tool in (await session.list_tools()).tools}
                assert {"dy_memory_read", "dy_memory_search", "dy_memory_write"} <= tools
                assert "dy_research_answers_import" not in tools
                assert "dy_module_memory_read" not in tools
                assert "dy_session_initialize" not in tools
                assert "dy_trace_read" not in tools
                assert "dy_odoo_environment_info" not in tools

                write = await session.call_tool("dy_memory_write", {
                    "trace_id": "memory-write", "name": "profile.md", "content": "local memory",
                    "confirmed": True,
                })
                assert getattr(write, 'is_error', getattr(write, 'isError', None)) is False
                read = await session.call_tool("dy_memory_read", {
                    "trace_id": "memory-read", "name": "profile.md",
                })
                assert getattr(read, 'is_error', getattr(read, 'isError', None)) is False
                assert read.content[0].text == "local memory"

    asyncio.run(asyncio.wait_for(exercise(), timeout=60))
    assert (workspace / ".dy_superpowers" / "profile.md").read_text(encoding="utf-8") == "local memory"
    assert not (codex_home / "dy_superpowers" / "traces").exists()
