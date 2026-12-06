"""插件缓存目录启动不能阻断握手，也不能成为业务记忆工作区。"""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

import server


PLUGIN = Path(__file__).resolve().parents[2]


def test_plugin_directory_defers_workspace_instead_of_failing(monkeypatch):
    monkeypatch.chdir(PLUGIN)
    monkeypatch.setenv('PWD', str(PLUGIN))
    monkeypatch.delenv('DY_WORKSPACE_ROOT', raising=False)

    assert server.resolve_workspace([]) is None


def test_plugin_directory_does_not_trust_stale_pwd(tmp_path, monkeypatch):
    monkeypatch.chdir(PLUGIN)
    monkeypatch.setenv('PWD', str(tmp_path))
    monkeypatch.delenv('DY_WORKSPACE_ROOT', raising=False)

    assert server.resolve_workspace([]) is None


@pytest.mark.parametrize('root_kind', ['absent', 'project', 'hint', 'empty', 'multiple',
                                    'plugin', 'missing', 'remote', 'failure', 'timeout'])
def test_shipped_launcher_discovers_tools_before_workspace_binding(tmp_path, root_kind):
    from mcp import ClientSession, StdioServerParameters, types
    from mcp.client.stdio import stdio_client
    from mcp.shared.exceptions import McpError as MCPError

    config = json.loads((PLUGIN / '.mcp.json').read_text(encoding='utf-8'))['mcpServers']['dybot-memory']
    workspace = tmp_path / '项目 with spaces'
    workspace.mkdir()
    other = tmp_path / 'other'
    other.mkdir()
    roots = {
        'project': [workspace.as_uri()],
        'empty': [],
        'multiple': [workspace.as_uri(), other.as_uri()],
        'plugin': [PLUGIN.as_uri()],
        'missing': [(tmp_path / 'missing').as_uri()],
        'remote': ['file://remote-host/project'],
    }
    root_requests = []

    async def list_roots(context):
        root_requests.append(True)
        if root_kind == 'failure':
            return types.ErrorData(code=-32603, message='root-error-secret')
        if root_kind == 'timeout':
            await asyncio.sleep(10)
        return types.ListRootsResult(roots=[types.Root(uri=uri) for uri in roots[root_kind]])

    env = {key: value for key, value in os.environ.items()
           if key not in {*server.ENV_FILE_KEYS, 'DY_WORKSPACE_ROOT', 'VIRTUAL_ENV'}}
    env.update(PWD=str(workspace), CODEX_HOME=str(tmp_path / 'codex'))
    if root_kind == 'hint':
        env['DY_WORKSPACE_ROOT'] = str(workspace)
    (workspace / '.env').write_text('EMBEDDING_TOKEN=workspace-secret\n', encoding='utf-8')
    parameters = StdioServerParameters(
        command=sys.executable, args=[str(PLUGIN / 'mcp-server/src/server.py')], env=env,
        cwd=str(PLUGIN / config.get('cwd', '.')),
    )
    log = tmp_path / 'stderr.txt'

    async def exercise():
        with log.open('w', encoding='utf-8') as errors:
            async with stdio_client(parameters, errlog=errors) as (reader, writer):
                callback = None if root_kind in {'absent', 'hint'} else list_roots
                async with ClientSession(reader, writer, list_roots_callback=callback) as session:
                    await session.initialize()
                    discovered = await session.list_tools()
                    discovered_names = {tool.name for tool in discovered.tools}
                    assert {'dy_memory_read', 'dy_memory_search', 'dy_memory_write'} <= discovered_names
                    assert 'dy_research_answers_save' not in discovered_names
                    assert root_requests == [], '工具发现不得依赖工作区或触发客户端根目录请求'
                    arguments = dict(trace_id='workspace-binding', name='profile.md',
                                     content='已确认工作区记忆', confirmed=True)
                    if root_kind in {'project', 'hint'}:
                        reads = await asyncio.gather(*(session.call_tool('dy_memory_read', {
                            'trace_id': f'concurrent-read-{index}', 'name': 'profile.md'
                        }) for index in range(2)))
                        assert all(not result.is_error for result in reads)
                        result = await session.call_tool('dy_memory_write', arguments)
                        assert not result.is_error
                        read = await session.call_tool('dy_memory_read', {
                            'trace_id': 'workspace-read', 'name': 'profile.md'})
                        assert read.content[0].text == arguments['content']
                        assert len(root_requests) == (1 if root_kind == 'project' else 0)
                    else:
                        with pytest.raises(MCPError, match='工作区') as error:
                            await session.call_tool('dy_memory_write', arguments)
                        assert error.value.code == -32602
                        assert not (workspace / '.dy_superpowers').exists()
                        assert not (other / '.dy_superpowers').exists()
                    assert (await session.list_tools()).tools, '工作区不可用不应导致 MCP 退出'

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert not (PLUGIN / '.dy_superpowers').exists()
    logs = log.read_text(encoding='utf-8')
    assert 'workspace-secret' not in logs
    assert 'root-error-secret' not in logs
    if root_kind in {'project', 'hint'}:
        assert (workspace / '.dy_superpowers/profile.md').read_text(encoding='utf-8') == '已确认工作区记忆'
        records = [json.loads(line.removeprefix('[dybot-memory] '))
                   for line in logs.splitlines() if line.startswith('[dybot-memory] ')]
        environment = next(item for item in records if item['event'] == 'environment_checked')
    else:
        assert not (tmp_path / 'codex').exists(), '拒绝工作区时不得写入 trace'
