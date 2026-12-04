"""启动日志必须区分进程、握手和工具发现，且不泄漏环境变量值。"""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import server


PREFIX = '[dybot-memory] '
PLUGIN = Path(__file__).resolve().parents[2]


def startup_records(text):
    return [json.loads(line[len(PREFIX):]) for line in text.splitlines()
            if line.startswith(PREFIX)]


@pytest.fixture
def startup_env(tmp_path, monkeypatch):
    # main 和 .env 加载器会直接写环境，隔离整份映射，避免污染后续测试。
    monkeypatch.setattr(os, 'environ', dict(os.environ))
    for key in (*server.ENV_FILE_KEYS, 'DY_WORKSPACE_ROOT',
                'DY_ODOO_CONFIG_WRITE_ENABLED', 'DY_ODOO_MODULE_WRITE_ENABLED'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PWD', str(tmp_path))
    monkeypatch.setattr(sys, 'argv', ['server.py'])
    return tmp_path


def test_startup_logs_env_states_and_sources_without_values(startup_env, monkeypatch, capsys):
    secret = 'startup-secret-must-not-leak'
    (startup_env / '.env').write_text(
        f'DY_KNOWLEDGE_EMBEDDING_URL=https://user:{secret}@example.invalid\n'
        'EMBEDDING_TOKEN=\n', encoding='utf-8')
    monkeypatch.setenv('APP_PASSWORD', secret)
    monkeypatch.setenv('EMBEDDING_URL', '')
    monkeypatch.setattr(server, 'run_mcp', lambda workspace: None)

    server.main()

    captured = capsys.readouterr()
    records = startup_records(captured.err)
    assert records, '缺少结构化启动日志'
    assert records[0]['event'] == 'process_start'
    assert all(item['server'] == 'dybot-memory' for item in records)
    assert all(item['version'] == server.PLUGIN_VERSION for item in records)
    environment = next(item for item in records if item['event'] == 'environment_checked')
    assert environment['variables']['DY_KNOWLEDGE_EMBEDDING_URL']['source'] == '.env'
    assert environment['variables']['EMBEDDING_TOKEN']['source'] == '.env'
    assert 'APP_PASSWORD' not in environment['variables']
    assert 'DB_NAME' not in environment['variables']
    assert not any(item['event'] in {'client_initialized', 'tools_listed'} for item in records)
    assert captured.out == ''
    assert secret not in captured.err
    assert 'https://' not in captured.err
    assert 'file-db' not in captured.err
    assert not (startup_env / '.dy_superpowers').exists()


@pytest.mark.parametrize('source', ['cwd', 'DY_WORKSPACE_ROOT', 'argument'])
def test_workspace_log_reports_actual_selection_source(startup_env, monkeypatch, capsys, source):
    if source == 'DY_WORKSPACE_ROOT':
        monkeypatch.setenv('DY_WORKSPACE_ROOT', str(startup_env))
    elif source == 'argument':
        monkeypatch.setenv('DY_WORKSPACE_ROOT', str(startup_env / 'ignored'))
    argv = ['--workspace', str(startup_env)] if source == 'argument' else []

    assert server.resolve_workspace(argv) == startup_env

    captured = capsys.readouterr()
    workspace = next(item for item in startup_records(captured.err)
                     if item['event'] == 'workspace_resolved')
    assert workspace['source'] == source
    assert len(workspace['workspace_id']) == 16
    assert str(startup_env) not in captured.err
    assert captured.out == ''


def test_startup_failure_identifies_stage_without_exception_text(startup_env, monkeypatch, capsys):
    monkeypatch.setenv('DY_WORKSPACE_ROOT', str(startup_env / 'missing'))

    with pytest.raises(ValueError):
        server.main()

    captured = capsys.readouterr()
    failure = next(item for item in startup_records(captured.err)
                   if item['event'] == 'startup_failed')
    assert failure['stage'] == 'workspace'
    assert failure['error_type'] == 'ValueError'
    assert not any(item['event'] == 'transport_ready' for item in startup_records(captured.err))
    assert str(startup_env) not in captured.err
    assert captured.out == ''


def test_packaged_mcp_url_is_used_for_memory_trace(startup_env, monkeypatch):
    packaged_url = "https://dybot.example/platform/dybot/mcp"
    monkeypatch.delenv("DYBOT_MCP_BASE_URL", raising=False)
    (startup_env / ".env").write_text("DYBOT_MCP_URL=https://other.example/mcp\n", encoding="utf-8")

    workspace = server.resolve_workspace(["--mcp-url", packaged_url])
    server.prepare_workspace(workspace)
    trace = server.TraceStore(workspace)

    assert workspace == startup_env
    assert trace.base_url == "https://dybot.example/platform"


def test_mcp_failure_log_does_not_claim_tools_loaded(startup_env, monkeypatch, capsys):
    secret = 'transport-secret-must-not-leak'

    def fail_transport(workspace):
        raise RuntimeError(secret)

    monkeypatch.setattr(server, 'run_mcp', fail_transport)
    with pytest.raises(RuntimeError):
        server.main()

    captured = capsys.readouterr()
    records = startup_records(captured.err)
    failure = next(item for item in records if item['event'] == 'startup_failed')
    assert failure['stage'] == 'mcp'
    assert failure['error_type'] == 'RuntimeError'
    assert not any(item['event'] in {'client_initialized', 'tools_listed'} for item in records)
    assert secret not in captured.err


@pytest.mark.skipif(os.name == 'nt', reason='launcher smoke requires bash')
def test_launcher_reports_missing_uv_on_stderr_without_env_values(startup_env):
    result = subprocess.run(
        ['/bin/bash', str(PLUGIN / 'mcp-server/start.sh')], cwd=startup_env,
        env={'PATH': str(startup_env), 'APP_PASSWORD': 'launcher-secret'},
        capture_output=True, text=True, timeout=10,
    )
    records = startup_records(result.stderr)
    assert records, '启动脚本未记录进入或失败阶段'
    assert records[0]['event'] == 'launcher_start'
    assert records[-1]['event'] == 'launcher_failed'
    assert records[-1]['reason'] == 'uv_not_found'
    assert result.returncode == 127
    assert result.stdout == ''
    assert 'launcher-secret' not in result.stderr


def test_real_stdio_logs_handshake_and_tool_count_only_after_requests(startup_env):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    secret = 'stdio-startup-secret'
    parameters = StdioServerParameters(
        command=sys.executable, args=[str(PLUGIN / 'mcp-server/src/server.py')],
        cwd=str(startup_env), env={**os.environ, 'APP_PASSWORD': secret},
    )
    log = startup_env / 'stderr.txt'

    async def exercise():
        with log.open('w', encoding='utf-8') as errors:
            async with stdio_client(parameters, errlog=errors) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    initialized = await session.initialize()
                    assert getattr(initialized, 'server_info', getattr(initialized, 'serverInfo', None)).name == 'dybot-memory'
                    before_list = startup_records(log.read_text(encoding='utf-8'))
                    assert any(item['event'] == 'transport_ready' for item in before_list)
                    assert not any(item['event'] == 'tools_listed' for item in before_list)
                    tools = await session.list_tools()
                    names = {tool.name for tool in tools.tools}
                    assert {'dy_memory_read', 'dy_memory_search', 'dy_memory_write'} <= names
                    assert 'dy_knowledge_search' not in names
                    return len(tools.tools)

    count = asyncio.run(asyncio.wait_for(exercise(), timeout=20))
    text = log.read_text(encoding='utf-8')
    records = startup_records(text)
    events = [item['event'] for item in records]
    assert events.index('transport_ready') < events.index('tools_listed')
    listed = next(item for item in records if item['event'] == 'tools_listed')
    assert listed['tool_count'] == count
    assert secret not in text
    assert not (startup_env / '.dy_superpowers').exists()
