#!/usr/bin/env bash
# 从脚本位置定位插件，保留宿主传入的项目工作目录。
set -euo pipefail
printf '[dybot-memory] {"server":"dybot-memory","event":"launcher_start","message":"启动脚本已执行"}\n' >&2
if ! command -v uv >/dev/null 2>&1; then
    printf '[dybot-memory] {"server":"dybot-memory","event":"launcher_failed","reason":"uv_not_found","message":"找不到 uv，请检查 MCP 进程 PATH"}\n' >&2
    exit 127
fi
dy_mcp_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec uv run --frozen --project "$dy_mcp_root" python "$dy_mcp_root/src/server.py" "$@"
