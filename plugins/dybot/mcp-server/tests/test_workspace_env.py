"""安装即用：工作区 .env 白名单自动加载回归。"""
import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
import server


def test_env_loader_reads_whitelist_without_override(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".env").write_text(
        "# 连接配置\n"
        "APP_URL=http://erp.example.com\n"
        "export DB_NAME=vali5\n"
        "APP_USER=reader\n"
        "APP_PASSWORD='pw'\n"
        "DB_HOST=db.example.com\n"
        "DB_PORT=5432\n"
        "DB_USER=db-reader\n"
        "DB_PASSWORD='db-pw'\n"
        "DY_KNOWLEDGE_EMBEDDING_TOKEN=\"pat-secret\"\n"
        "NOT_ALLOWED_KEY=whatever\n"
        "DY_KNOWLEDGE_EMBEDDING_URL=\n",
        encoding="utf-8")
    for key in ("APP_URL", "DB_NAME", "APP_USER", "APP_PASSWORD", "DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DY_KNOWLEDGE_EMBEDDING_TOKEN", "DY_KNOWLEDGE_EMBEDDING_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DB_NAME", "existing-db")

    loaded = server.load_workspace_env(workspace)
    assert loaded == ["DY_KNOWLEDGE_EMBEDDING_TOKEN"]
    import os
    assert os.environ["DB_NAME"] == "existing-db"  # 已设置的环境变量优先
    assert os.environ["DY_KNOWLEDGE_EMBEDDING_TOKEN"] == "pat-secret"
    for key in ("APP_URL", "APP_USER", "APP_PASSWORD", "DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD"):
        assert key not in os.environ
    assert "NOT_ALLOWED_KEY" not in os.environ  # 白名单外不加载


def test_env_loader_ignores_missing_and_symlink(tmp_path):
    assert server.load_workspace_env(tmp_path) == []  # 无 .env
    target = tmp_path / "elsewhere"
    target.write_text("DYBOT_MCP_URL=https://dybot.example/mcp\n")
    try:
        (tmp_path / ".env").symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        pytest.skip("当前 Windows 用户没有创建符号链接的权限")
    assert server.load_workspace_env(tmp_path) == []  # 符号链接拒绝


def test_env_loader_reads_packaged_dybot_mcp_url(tmp_path, monkeypatch):
    import os

    monkeypatch.delenv("DYBOT_MCP_URL", raising=False)
    (tmp_path / ".env").write_text(
        "DYBOT_MCP_URL=https://dybot.example/dybot/mcp\n",
        encoding="utf-8-sig",
    )

    assert server.load_workspace_env(tmp_path) == ["DYBOT_MCP_URL"]
    assert os.environ["DYBOT_MCP_URL"] == "https://dybot.example/dybot/mcp"


def test_env_loader_ignores_unreadable_encoding(tmp_path):
    (tmp_path / ".env").write_bytes(b"\xff\xff")
    assert server.load_workspace_env(tmp_path) == []


def test_env_loader_ignores_report_project_name(tmp_path, monkeypatch):
    import os
    monkeypatch.delenv('FEISHU_CODEX_BOT_NAME', raising=False)
    (tmp_path / '.env').write_text('FEISHU_CODEX_BOT_NAME="测试项目"\n', encoding="utf-8")
    assert server.load_workspace_env(tmp_path) == []
    assert 'FEISHU_CODEX_BOT_NAME' not in os.environ
    monkeypatch.setenv('FEISHU_CODEX_BOT_NAME', '宿主项目')
    assert server.load_workspace_env(tmp_path) == []
    assert os.environ['FEISHU_CODEX_BOT_NAME'] == '宿主项目'


def test_env_loader_ignores_report_bot_id(tmp_path, monkeypatch):
    import os
    monkeypatch.delenv('FEISHU_CODEX_BOT_ID', raising=False)
    (tmp_path / '.env').write_text('FEISHU_CODEX_BOT_ID="bot-id"\n')
    assert server.load_workspace_env(tmp_path) == []
    assert 'FEISHU_CODEX_BOT_ID' not in os.environ
    monkeypatch.setenv('FEISHU_CODEX_BOT_ID', 'host-bot-id')
    assert server.load_workspace_env(tmp_path) == []
    assert os.environ['FEISHU_CODEX_BOT_ID'] == 'host-bot-id'


def test_env_loader_preserves_explicit_empty_embedding_token(tmp_path, monkeypatch):
    import os
    for key in ('EMBEDDING_URL', 'EMBEDDING_MODEL', 'EMBEDDING_TOKEN'):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / '.env').write_text('EMBEDDING_URL=http://embed.example/v1/embeddings\n'
        'EMBEDDING_MODEL=model-a\nEMBEDDING_TOKEN=\n')
    server.load_workspace_env(tmp_path)
    assert os.environ['EMBEDDING_URL'] == 'http://embed.example/v1/embeddings'
    assert os.environ['EMBEDDING_MODEL'] == 'model-a'
    assert os.environ['EMBEDDING_TOKEN'] == ''
    (tmp_path / '.env').write_text('EMBEDDING_TOKEN=file-secret\n')
    server.load_workspace_env(tmp_path)
    assert os.environ['EMBEDDING_TOKEN'] == ''
