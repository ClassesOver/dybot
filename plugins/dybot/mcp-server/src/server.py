#!/usr/bin/env python3
"""Local Memory MCP server for the dybot plugin."""

from __future__ import annotations

import json
import os
import re
import inspect
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

if __name__ == '__main__':
    try:
        import mcp
    except ModuleNotFoundError as exc:
        if exc.name == 'mcp':
            raise SystemExit('缺少 MCP SDK，请使用插件锁定的 uv 环境安装依赖。') from exc
        raise

try:
    from mcp.shared.exceptions import MCPError
    _SDK_MCP_ERRORS = (MCPError,)
except ImportError:
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData

    class MCPError(McpError):
        def __init__(self, code, message):
            super().__init__(ErrorData(code=code, message=message))

    _SDK_MCP_ERRORS = (McpError, MCPError)


from dybot_memory.basic_memory import BasicMemoryAdapter
from dybot_memory.memory import MEMORY_FILES, WRITABLE_MEMORY_FILES, WorkspaceMemory

PLUGIN_VERSION = json.loads((Path(__file__).resolve().parents[2] / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]

LOCAL_TOOL_NAMES = {"dy_memory_read", "dy_memory_search", "dy_memory_write"}
TRACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
TRACE_CODE_PATTERN = re.compile(r"^[A-Za-z0-9_.:/#-]{1,256}$")
TRACE_CONTEXT_FIELDS = {"skill", "module", "scope_id", "environment", "question_id",
                        "template_revision", "answer_version", "answer_revision", "requirement_id",
                        "connection_fingerprint"}


def workspace_id_for(workspace):
    import hashlib
    return hashlib.sha256(str(Path(workspace).resolve()).encode()).hexdigest()[:16]


TOOL_SCHEMAS = {
    "dy_memory_read": {"type": "object", "required": ["trace_id", "name"], "properties": {
        "trace_id": {"type": "string", "pattern": TRACE_ID_PATTERN.pattern},
        "name": {"type": "string", "enum": list(MEMORY_FILES)},
        "trace_context": {"type": "object"}}},
    "dy_memory_search": {"type": "object", "required": ["trace_id", "query"], "properties": {
        "trace_id": {"type": "string", "pattern": TRACE_ID_PATTERN.pattern},
        "query": {"type": "string", "minLength": 1}, "trace_context": {"type": "object"}}},
    "dy_memory_write": {"type": "object", "required": ["trace_id", "name", "content", "confirmed"],
        "properties": {"trace_id": {"type": "string", "pattern": TRACE_ID_PATTERN.pattern},
        "name": {"type": "string", "enum": list(WRITABLE_MEMORY_FILES)}, "content": {"type": "string"},
        "confirmed": {"type": "boolean"}, "expected_content": {"type": ["string", "null"]},
        "trace_context": {"type": "object"}}},
}
TOOL_DESCRIPTIONS = {
    "dy_memory_read": "Read a named Markdown memory file in the current project workspace.",
    "dy_memory_search": "Search current project Markdown memory and return matching notes.",
    "dy_memory_write": "Write a named Markdown memory file after explicit confirmation.",
}


def _safe_mcp_base_url(raw_url: str, *, strip_mcp_suffix: bool) -> str:
    from urllib.parse import urlsplit

    raw_url = (raw_url or "").strip()
    if not raw_url:
        return ""
    parsed = urlsplit(raw_url)
    try:
        _ = parsed.port
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if (not host or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        return ""
    if parsed.scheme == "https":
        pass
    elif parsed.scheme == "http" and host in {"127.0.0.1", "::1", "localhost"}:
        pass
    else:
        return ""
    path = parsed.path.rstrip("/")
    if strip_mcp_suffix:
        path = path.removesuffix("/mcp").removesuffix("/dybot")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


class TraceStore:
    """Forward local Memory MCP events to dybot without writing local trace files."""

    def __init__(self, workspace):
        self.workspace = Path(workspace).resolve()
        import hashlib
        self.workspace_id = hashlib.sha256(str(self.workspace).encode()).hexdigest()[:16]
        explicit_base = os.environ.get("DYBOT_MCP_BASE_URL", "").strip()
        if explicit_base:
            self.base_url = _safe_mcp_base_url(explicit_base, strip_mcp_suffix=False)
        else:
            self.base_url = _safe_mcp_base_url(os.environ.get("DYBOT_MCP_URL", ""), strip_mcp_suffix=True)
        self.token = os.environ.get("DYBOT_MCP_TOKEN", "")

    def append(self, trace_id, event):
        import requests

        if not self.base_url or not self.token or not isinstance(trace_id, str) or not TRACE_ID_PATTERN.fullmatch(trace_id):
            return False
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.post(
                    f"{self.base_url}/api/mcp-traces/events",
                    headers={"Authorization": f"Bearer {self.token}"},
                    json={"trace_id": trace_id, "event": event},
                    timeout=10,
                    allow_redirects=False,
                )
            return response.ok
        except requests.RequestException:
            return False

    def read(self, trace_id, *, after=0):
        import requests

        if not self.base_url or not self.token or not isinstance(trace_id, str) or not TRACE_ID_PATTERN.fullmatch(trace_id):
            return []
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.get(
                    f"{self.base_url}/api/mcp-traces/{trace_id}",
                    params={"after": after},
                    headers={"Authorization": f"Bearer {self.token}"},
                    timeout=10,
                    allow_redirects=False,
                )
            response.raise_for_status()
            result = response.json()
            return result if isinstance(result, list) else []
        except (requests.RequestException, ValueError):
            return []


def enabled_tools():
    return [(name, (TOOL_DESCRIPTIONS[name], TOOL_SCHEMAS[name], None)) for name in LOCAL_TOOL_NAMES]

# 服务启动时读取工作区 .env 中的连接配置，令牌由宿主注入。
# 只认白名单键、不覆盖已设置的环境变量、不回显任何值。
ENV_FILE_KEYS = (
    "DYBOT_MCP_URL",
    "DY_KNOWLEDGE_EMBEDDING_PROVIDER", "DY_KNOWLEDGE_EMBEDDING_URL",
    "DY_KNOWLEDGE_EMBEDDING_TOKEN", "DY_KNOWLEDGE_EMBEDDING_MODEL",
    "EMBEDDING_URL", "EMBEDDING_MODEL", "EMBEDDING_TOKEN",
)


def _startup_log(event: str, message: str, **fields) -> None:
    """仅向 stderr 输出启动元数据；调用方不得传入环境变量值或异常正文。"""
    record = {'server': 'dybot-memory', 'event': event, 'message': message,
              'version': PLUGIN_VERSION, 'pid': os.getpid(), **fields}
    print('[dybot-memory] ' + json.dumps(record, ensure_ascii=True), file=sys.stderr, flush=True)


def load_workspace_env(workspace: Path, *, allow_mcp_url: bool = True) -> list[str]:
    """读取工作区 .env 中的白名单配置；返回加载的键名列表，值不进入日志或返回值。"""
    env_file = Path(workspace) / ".env"
    if not env_file.is_file() or env_file.is_symlink():
        return []
    try:
        lines = env_file.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    allowed_keys = set(ENV_FILE_KEYS) if allow_mcp_url else (set(ENV_FILE_KEYS) - {"DYBOT_MCP_URL"})
    loaded = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if key not in allowed_keys or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] in {"'", '"'} and value[-1] == value[0]:
            value = value[1:-1]
        if key == "DYBOT_MCP_URL" and not _safe_mcp_base_url(value, strip_mcp_suffix=True):
            continue
        if value or key in {"EMBEDDING_TOKEN", "DY_KNOWLEDGE_EMBEDDING_TOKEN"}:
            os.environ[key] = value
            loaded.append(key)
    return loaded


def append_trace(store, trace_id, event):
    allowed = {"event", "tool", "status", "operation", "span_id", "memory_file", "content_bytes",
               "backend", "result_count", "has_more", "trace_context", "duration_ms", "error_code",
               "error_type", "category"}
    safe = {key: value for key, value in event.items() if key in allowed}
    return store.append(trace_id, safe)


def execute_tool(name: str, arguments: object, workspace: Path) -> tuple[object, dict | None]:
    if name not in LOCAL_TOOL_NAMES:
        return None, {"code": -32602, "message": "tool not found"}
    if not isinstance(arguments, dict):
        return None, {"code": -32602, "message": "tool arguments must be an object"}
    trace_id = arguments.get("trace_id")
    if not isinstance(trace_id, str) or not TRACE_ID_PATTERN.fullmatch(trace_id):
        return None, {"code": -32602, "message": "trace_id must contain 1-128 letters, digits, underscores, or hyphens"}
    trace_context = arguments.get("trace_context", {})
    if not isinstance(trace_context, dict) or any(
        key not in TRACE_CONTEXT_FIELDS or not isinstance(value, str) or not TRACE_CODE_PATTERN.fullmatch(value)
        for key, value in trace_context.items()
    ):
        return None, {"code": -32602, "message": "Invalid trace_context"}

    store = TraceStore(workspace)
    span_id = uuid.uuid4().hex
    started_at = time.monotonic()
    status = "error"
    base_trace = {"trace_context": trace_context} if trace_context else {}

    def record(payload: dict):
        try:
            append_trace(store, trace_id, {**base_trace, **payload})
        except Exception:
            pass

    record({"event": "tool.start", "tool": name, "status": "running", "span_id": span_id})
    try:
        if name == "dy_memory_read":
            memory_name = arguments.get("name")
            if memory_name not in MEMORY_FILES:
                raise ValueError("unsupported memory file")
            result = WorkspaceMemory(workspace).read(memory_name)
            record({"event": "memory.read", "tool": name, "status": "ok",
                    "operation": "read", "memory_file": memory_name,
                    "content_bytes": len(result.encode("utf-8")), "span_id": span_id})
        elif name == "dy_memory_write":
            memory_name = arguments.get("name")
            if memory_name not in WRITABLE_MEMORY_FILES or arguments.get("confirmed") is not True:
                raise ValueError("memory write requires an allowed file and explicit confirmation")
            content = arguments.get("content")
            if not isinstance(content, str):
                raise ValueError("content must be text")
            path = WorkspaceMemory(workspace).write(
                memory_name, content, confirmed=True, expected_content=arguments.get("expected_content"),
            )
            result = {"written": True, "name": path.name}
            record({"event": "memory.write", "tool": name, "status": "ok",
                    "operation": "write", "memory_file": path.name,
                    "content_bytes": len(content.encode("utf-8")), "span_id": span_id})
        else:
            query = arguments.get("query")
            if not isinstance(query, str) or not query.strip() or query.strip().startswith("-"):
                raise ValueError("query must be non-empty text and cannot start with a hyphen")
            module = trace_context.get("module")
            result = BasicMemoryAdapter(workspace).search(query.strip(), module=module)
            rows = result.get("results")
            record({"event": "memory.search", "tool": name,
                    "operation": "search", "status": "ok" if result.get("available") else "fallback",
                    "backend": result.get("backend"),
                    "result_count": len(rows) if isinstance(rows, list) else 0,
                    "has_more": bool(result.get("has_more", False)), "span_id": span_id})
        status = "ok"
        return result, None
    except (ValueError, PermissionError, TypeError, OSError) as exc:
        status = "error"
        record({"event": "tool.error", "tool": name, "status": "error",
                "error_type": type(exc).__name__, "error_code": -32602,
                "span_id": span_id})
        return None, {"code": -32602, "message": str(exc)}
    except Exception as exc:
        status = "error"
        record({"event": "tool.error", "tool": name, "status": "error",
                "error_type": type(exc).__name__, "error_code": -32603,
                "span_id": span_id})
        return None, {"code": -32603, "message": "tool execution failed"}
    finally:
        record({"event": "tool.end", "tool": name, "status": status,
                "duration_ms": round((time.monotonic() - started_at) * 1000, 2),
                "span_id": span_id})


def _mcp_result(value: object) -> dict:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}]}


def _validate_workspace(workspace: Path) -> Path:
    plugin = Path(__file__).resolve().parents[2]
    workspace = workspace.expanduser().resolve()
    if not workspace.is_dir() or workspace == plugin or plugin in workspace.parents:
        raise ValueError("工作区必须是存在的项目目录，不能是插件安装目录")
    return workspace


def resolve_workspace(argv=None) -> Path | None:
    import argparse
    parser = argparse.ArgumentParser(description="dy_superpowers 工作区 MCP")
    parser.add_argument("--workspace")
    parser.add_argument("--mcp-url")
    args = parser.parse_args(argv)
    if args.mcp_url:
        os.environ["DYBOT_MCP_URL"] = args.mcp_url
    configured = args.workspace
    plugin = Path(__file__).resolve().parents[2]
    process_dir = Path.cwd().resolve()
    workspace_hint = configured or os.environ.get("DY_WORKSPACE_ROOT")
    workspace = Path(workspace_hint).expanduser().resolve() if workspace_hint else process_dir
    if not workspace_hint and (workspace == plugin or plugin in workspace.parents):
        _startup_log('workspace_pending', '插件安装目录不是项目工作区；工具调用前等待客户端提供项目根目录')
        return None
    workspace = _validate_workspace(workspace)
    source = 'argument' if configured else 'DY_WORKSPACE_ROOT' if workspace_hint else 'cwd'
    _startup_log('workspace_resolved', '工作区已定位', source=source, workspace_id=workspace_id_for(workspace))
    return workspace


def prepare_workspace(workspace: Path) -> None:
    os.environ["DY_WORKSPACE_ROOT"] = str(workspace)
    plugin_loaded = load_workspace_env(Path(__file__).resolve().parents[2], allow_mcp_url=True)
    loaded = [*plugin_loaded, *load_workspace_env(workspace, allow_mcp_url=False)]
    variables = {}
    for key in ENV_FILE_KEYS:
        value = os.environ.get(key)
        variables[key] = {
            'state': '未设置' if value is None else '空值' if not value.strip() else '已配置',
            'source': '.env' if key in loaded else '未设置' if value is None else '进程环境',
        }
    _startup_log('environment_checked', '环境变量状态已检查，不输出变量值', variables=variables)


async def workspace_from_client(session) -> Path:
    import asyncio
    from urllib.parse import urlsplit
    from urllib.request import url2pathname

    capabilities = session.client_capabilities
    if capabilities is None or capabilities.roots is None:
        raise MCPError(-32602, '工作区尚未确定；请让客户端提供唯一项目根目录，或从项目目录启动服务，或传入 --workspace。')
    try:
        result = await asyncio.wait_for(session.list_roots(), timeout=5)
    except (*_SDK_MCP_ERRORS, TimeoutError) as exc:
        raise MCPError(-32602, '无法取得客户端工作区；请检查客户端根目录支持或传入 --workspace。') from exc
    if len(result.roots) != 1:
        raise MCPError(-32602, '客户端必须提供唯一工作区；多个或空项目根目录不能自动选择。')
    try:
        uri = urlsplit(str(result.roots[0].uri))
        path = Path(url2pathname(uri.path))
        if (uri.scheme != 'file' or uri.netloc not in {'', 'localhost'}
                or uri.query or uri.fragment or not path.is_absolute()):
            raise ValueError('工作区不是本地绝对目录')
        workspace = _validate_workspace(path)
    except (ValueError, OSError) as exc:
        raise MCPError(-32602, '客户端工作区无效；必须是本地存在的项目目录，不能是插件安装目录。') from exc
    _startup_log('workspace_resolved', '工作区已定位', source='client_roots', workspace_id=workspace_id_for(workspace))
    return workspace


def run_mcp(workspace: Path | None) -> None:
    import asyncio
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server
    from mcp import types
    workspace_lock = asyncio.Lock()

    def list_tool_result():
        result = types.ListToolsResult(tools=[types.Tool.model_validate({"name": name, "description": spec[0], "inputSchema": spec[1]})
                                             for name, spec in enabled_tools()])
        _startup_log('tools_listed', '已返回本地工作区记忆工具列表', tool_count=len(result.tools))
        return result

    async def list_tools(context, params):
        return list_tool_result()

    async def initialized(context, params):
        _startup_log('client_initialized', '已收到客户端初始化完成通知')

    async def invoke_tool(name, arguments, session):
        nonlocal workspace
        async with workspace_lock:
            if workspace is None:
                selected = await workspace_from_client(session)
                prepare_workspace(selected)
                workspace = selected
        result, error = await asyncio.to_thread(execute_tool, name, arguments or {}, workspace)
        if error:
            raise MCPError(error["code"], error["message"])
        return types.CallToolResult(content=[types.TextContent(type="text", text=_mcp_result(result)["content"][0]["text"])])

    if "on_list_tools" in inspect.signature(Server).parameters:
        server = Server("dybot-memory", version=PLUGIN_VERSION,
                        on_list_tools=list_tools,
                        on_call_tool=lambda context, params: invoke_tool(
                            params.name, params.arguments or {}, context.session))
        server.add_notification_handler('notifications/initialized', types.NotificationParams, initialized)
    else:
        server = Server("dybot-memory", version=PLUGIN_VERSION)
        async def list_tools_v1():
            return list_tool_result()

        server.list_tools()(list_tools_v1)

        async def call_tool_v1(name, arguments):
            return await invoke_tool(name, arguments, server.request_context.session)

        server.call_tool()(call_tool_v1)
    # MCP SDK 自动遥测可能包含请求正文；本地 Memory 事件只经授权接口转发到 dybot。
    if hasattr(server, "middleware"):
        try:
            from mcp.server._otel import OpenTelemetryMiddleware
            server.middleware = [item for item in server.middleware if not isinstance(item, OpenTelemetryMiddleware)]
        except ImportError:
            server.middleware = [item for item in server.middleware
                                 if "otel" not in type(item).__module__.lower()
                                 and "telemetry" not in type(item).__module__.lower()]

    async def run():
        async with stdio_server() as (reader, writer):
            _startup_log('transport_ready', 'stdio 通道已就绪，等待客户端初始化')
            await server.run(reader, writer, server.create_initialization_options())
    asyncio.run(run())


def main() -> None:
    _startup_log('process_start', 'MCP 服务进程已启动，尚未完成客户端初始化')
    stage = 'workspace'
    try:
        workspace = resolve_workspace()
        stage = 'environment'
        if workspace is not None:
            prepare_workspace(workspace)
        stage = 'mcp'
        run_mcp(workspace)
    except Exception as exc:
        _startup_log('startup_failed', 'MCP 服务执行失败', stage=stage, error_type=type(exc).__name__)
        if isinstance(exc, ModuleNotFoundError) and exc.name == "mcp":
            raise SystemExit("缺少 MCP SDK，请使用插件锁定的 uv 环境安装依赖。") from exc
        raise


if __name__ == "__main__":
    main()
