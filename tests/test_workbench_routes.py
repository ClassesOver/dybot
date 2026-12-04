from starlette.testclient import TestClient

from dybot.api import create_app
from dybot.runtime.store import Store


def test_workbench_pages_can_be_opened_directly(tmp_path, monkeypatch):
    (tmp_path / "assets").mkdir()
    shell = "<html>工作台</html>"
    (tmp_path / "index.html").write_text(shell, encoding="utf-8")
    monkeypatch.setenv("DYBOT_WEB_DIST", str(tmp_path))
    pages = ("home", "approvals", "testbot", "project-memory", "environments", "users", "mcp/manage", "traces")
    with TestClient(create_app(Store(f"sqlite:///{tmp_path / 'test.db'}"))) as client:
        for page in pages:
            for suffix in ("", "/"):
                path = f"/{page}{suffix}"
                response = client.get(path, follow_redirects=False)
                assert response.status_code == 200, path
                assert response.text == shell, path
        assert client.get("/api/unknown-page").status_code == 404
