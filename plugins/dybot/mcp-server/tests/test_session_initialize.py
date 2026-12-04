import json
import sys
from pathlib import Path

import pytest


PLUGIN_ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(PLUGIN_ROOT / "mcp-server/src"))

import server
from mcp_helpers import listed_tools
from template_qa_helpers import save_answers


def qa_summaries(context):
    payload = context.split('最新模板 QA 概要（不注入答案正文）：', 1)[1].split('\n', 1)[0]
    return {item['module']: item for item in json.loads(payload)}


@pytest.mark.parametrize(('damaged_module', 'pointer_content'), [
    ('expense', '{}'), ('general-ledger', '[]'),
])
def test_session_initialize_isolates_corrupt_module_and_preserves_other_summary(
    tmp_path, monkeypatch, damaged_module, pointer_content
):
    from dybot.superpowers.engine.qa_templates import load_template
    from dybot.superpowers.engine import qa_store

    isolate_codex_home(monkeypatch, tmp_path / 'codex')
    healthy_module = 'general-ledger' if damaged_module == 'expense' else 'expense'
    healthy = save_answers(tmp_path, healthy_module, answer='不应注入的已确认正文')
    healthy_bytes = Path(healthy['path']).read_bytes()
    directory = qa_store._scope_dir(tmp_path, damaged_module, 'a' * 16,
                                    load_template(damaged_module)['revision'])
    directory.mkdir(parents=True)
    pointer = directory / 'current.json'
    pointer.write_text(pointer_content, encoding='utf-8')

    context, error = server.execute_engine_tool('dy_session_initialize',
        {'trace_id': 'session-corrupt-module', 'source': 'startup'}, tmp_path)

    assert error is None
    assert 'dy_memory_read(trace_id, name)' in context
    summaries = qa_summaries(context)
    damaged = summaries[damaged_module]
    assert damaged['read_status'] == 'error' and '状态未核实' in damaged['message']
    assert 'answered' not in damaged and 'confirmed_count' not in damaged
    assert summaries[healthy_module]['confirmed_count'] == 1
    assert summaries[healthy_module]['answer_version'] == healthy['answer_version']
    assert '不应注入的已确认正文' not in context
    assert pointer.read_text(encoding='utf-8') == pointer_content
    assert Path(healthy['path']).read_bytes() == healthy_bytes


def test_session_initialize_isolates_io_error_without_exposing_exception_text(tmp_path, monkeypatch):
    from dybot.superpowers.engine import qa_store
    from dybot.superpowers.engine.qa_templates import load_template

    isolate_codex_home(monkeypatch, tmp_path / 'codex')
    directory = qa_store._scope_dir(tmp_path, 'expense', 'a' * 16, load_template('expense')['revision'])
    directory.mkdir(parents=True)
    pointer = directory / 'current.json'
    pointer.write_text('{}', encoding='utf-8')
    original = Path.read_text
    def inaccessible(path, *args, **kwargs):
        if path == pointer:
            raise PermissionError('不应暴露的异常正文')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', inaccessible)

    context, error = server.execute_engine_tool('dy_session_initialize',
        {'trace_id': 'session-io-error', 'source': 'startup'}, tmp_path)

    assert error is None
    summaries = qa_summaries(context)
    assert summaries['expense']['read_status'] == 'error'
    assert summaries['general-ledger']['confirmed_count'] == 0
    assert '不应暴露的异常正文' not in context


@pytest.mark.parametrize('change', ['modified', 'missing'])
def test_session_initialize_reports_attachment_drift_without_material_details(tmp_path, monkeypatch, change):
    isolate_codex_home(monkeypatch, tmp_path / 'codex')
    save_answers(tmp_path, answer='不应注入的确认正文')
    material = tmp_path / 'evidence.txt'
    if change == 'modified':
        material.write_text('不应注入的附件正文', encoding='utf-8')
    else:
        material.unlink()

    context, error = server.execute_engine_tool('dy_session_initialize',
        {'trace_id': 'session-attachment-drift', 'source': 'resume'}, tmp_path)

    assert error is None
    summary = qa_summaries(context)['expense']
    assert summary['attachment_integrity'] is False
    assert summary['recovery_status'] == 'none'
    assert 'dy_module_memory_read' in context
    assert '不应注入' not in context and 'evidence.txt' not in context


def isolate_codex_home(monkeypatch, codex_home: Path):
    monkeypatch.setenv("CODEX_HOME", str(codex_home))


def test_session_initialize_injects_memory_index_without_reading_memory_bodies(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "project"
    memory_dir = workspace / ".dy_superpowers"
    memory_dir.mkdir(parents=True)
    memory_content = {
        "preferences.md": "偏好标记" + "x" * 1500,
        "profile.md": "项目背景标记",
        "decisions.md": "决策标记",
        "delivery-register.md": "交付台账标记",
        "skill-candidates.md": "不应注入的候选标记",
        "module-research.md": "不应注入的调研正文标记",
    }
    for name, content in memory_content.items():
        (memory_dir / name).write_text(content, encoding="utf-8")
    isolate_codex_home(monkeypatch, tmp_path / "codex")

    result, error = server.execute_engine_tool(
        "dy_session_initialize",
        {"trace_id": "session-123", "source": "resume"},
        workspace,
    )

    assert error is None
    assert "按需读取" in result
    assert "dy_memory_read(trace_id, name)" in result
    assert "dy_memory_read" in result
    assert "preferences.md" in result
    assert "profile.md" in result
    assert "decisions.md" in result
    assert "delivery-register.md" in result
    assert "dy_module_memory_read" in result
    assert "偏好标记" not in result
    assert "项目背景标记" not in result
    assert "决策标记" not in result
    assert "交付台账标记" not in result
    assert "不应注入的调研正文标记" not in result

    assert not (tmp_path / "codex/dy_superpowers/traces").exists()


def test_session_initialize_with_no_memory_does_not_create_memory_directory(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "empty-project"
    isolate_codex_home(monkeypatch, tmp_path / "codex")

    result, error = server.execute_engine_tool(
        "dy_session_initialize",
        {"trace_id": "session-empty", "source": "startup"},
        workspace,
    )

    assert error is None
    assert "按需读取" in result
    assert "preferences.md" in result
    assert "dy_module_memory_read" in result
    assert not (workspace / ".dy_superpowers").exists()


def test_memory_read_returns_full_memory_without_truncation(tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    memory_dir = workspace / ".dy_superpowers"
    memory_dir.mkdir(parents=True)
    content = "完整记忆内容" * 1500
    (memory_dir / "profile.md").write_text(content, encoding="utf-8")
    isolate_codex_home(monkeypatch, tmp_path / "codex")

    result, error = server.execute_engine_tool(
        "dy_memory_read",
        {"trace_id": "memory-long", "name": "profile.md"},
        workspace,
    )

    assert error is None
    assert result == content


def test_session_initialize_does_not_read_memory_files(tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    memory_dir = workspace / ".dy_superpowers"
    memory_dir.mkdir(parents=True)
    (memory_dir / "preferences.md").write_text("仅供记忆读取", encoding="utf-8")
    isolate_codex_home(monkeypatch, tmp_path / "codex")

    result, error = server.execute_engine_tool(
        "dy_session_initialize",
        {"trace_id": "session-index", "source": "startup"},
        workspace,
    )

    assert error is None
    assert "仅供记忆读取" not in result
    assert not (tmp_path / "codex/dy_superpowers/traces").exists()


def test_session_initialize_rejects_unknown_source(tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    isolate_codex_home(monkeypatch, tmp_path / "codex")

    result, error = server.execute_engine_tool(
        "dy_session_initialize",
        {"trace_id": "session-invalid", "source": "unknown"},
        workspace,
    )

    assert result is None
    assert error["code"] == -32602
    assert not (workspace / ".dy_superpowers").exists()


def test_plugin_session_start_hook_targets_registered_mcp_tool():
    manifest = json.loads(
        (PLUGIN_ROOT / ".codex-plugin/plugin.json").read_text(encoding="utf-8")
    )
    mcp_config = json.loads((PLUGIN_ROOT / ".mcp.json").read_text(encoding="utf-8"))
    hook_file = json.loads(
        (PLUGIN_ROOT / "hooks/hooks.json").read_text(encoding="utf-8")
    )

    assert manifest["hooks"] == "./hooks/hooks.json"
    assert list(mcp_config["mcpServers"]) == ["dybot-http", "dybot-memory"]
    hook_groups = hook_file["hooks"]["SessionStart"]
    assert len(hook_groups) == 1
    hook = hook_groups[0]["hooks"][0]
    assert hook["type"] == "mcp_tool"
    assert hook["server"] in mcp_config["mcpServers"]
    assert hook["tool"] == "dy_session_initialize"
    assert hook["server"] == "dybot-http"
    assert hook["input"] == {
        "trace_id": "${session_id}",
        "source": "${source}",
    }


def test_session_initialize_is_not_exposed_by_local_memory_mcp():
    local_names = {name for name, _ in server.enabled_tools()}
    assert "dy_session_initialize" not in local_names
    from dybot.superpowers.engine.tools.session import TOOLS
    schema = TOOLS["dy_session_initialize"][1]
    assert schema["required"] == ["trace_id", "source"]
    assert schema["properties"]["source"]["enum"] == ["clear", "compact", "fork", "resume", "startup"]
