# 运行架构

插件由 Codex 插件清单（manifest）、技能入口、插件内 MCP 服务端、版本化参考资料和当前工作区记忆组成。MCP 服务集成在插件目录内，由 `.codex-plugin/plugin.json` 引用 `.mcp.json` 启动。插件不使用外部遥测服务。

一个工作区只对应一个项目。`.dy_superpowers/` 保存该项目的 `preferences.md`、`profile.md`、`delivery-register.md`、`decisions.md`、`skill-candidates.md`，以及按 `modules/<module>/qa/` 隔离的模块调研答卷和按 `reports/<module>/<YYYY-MM-DD>/<UTC时间戳-唯一后缀>.md` 保存的巡检报告。报告时间戳和唯一后缀由保存工具生成，避免模型猜编号和同日覆盖。这些文件不修改既有项目 Markdown。

MCP 工具由 dybot 统一 HTTP 服务提供，包含调研、检查、Odoo、Knowledge、Trace 等能力。本地 MCP 只提供 Memory 及首期暂留的本地文件导入工具。项目文件仍位于对应工作区的 .dy_superpowers/.

本地 Memory MCP 通过插件内相对入口 ./mcp-server/start.sh 启动，使用插件 uv.lock 固定依赖。dybot HTTP MCP 使用绑定环境的 Bearer 授权码，服务端根据该环境的唯一项目定位工作区。

Codex SessionStart 通过 dybot-http MCP hook 调用 dy_session_initialize，按需返回项目状态和 Memory 读取指引；Memory 文件仍由本地 Memory MCP 读取。

调用 Trace 集中写入 dybot 数据库并按用户、环境和项目范围隔离。HTTP 工具调用由 MCP 网关记录，Memory 本地调用只转发脱敏事件；客户端不保存 JSONL Trace，也不上传工具正文。
