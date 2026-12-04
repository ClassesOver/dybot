# dybot HTTP MCP 接入

除 Memory 工具外，插件工具通过 dybot Streamable HTTP MCP 调用。Trace 工具 `dy_trace_event`、`dy_trace_read` 也由 HTTP 服务提供。客户端本地 MCP 仅运行 Memory 工具。

环境管理页的「打包 dybot 插件」生成同一个通用 ZIP，内含 Wkf、Testbot 和 Dybot 的 HTTP MCP 地址。地址优先使用 `DYBOT_PUBLIC_HOST`，否则使用页面的请求地址。宿主安装并启用插件后，提供工作目录或 `DY_WORKSPACE_ROOT`，并注入目标环境的 `DYBOT_MCP_TOKEN`。切换环境时使用对应环境签发的授权码。

Dybot 的 HTTP MCP 地址为 `https://<dybot-host>/dybot/mcp`。每个环境只绑定一个项目，服务端使用 Bearer 授权码定位环境并检查项目成员资格。新增环境时自动创建项目。尚未绑定项目的历史环境可在「环境管理 → 更多 → 环境项目」初始化，已有环境访问权限的操作账号会获得新项目的读写权限。

Compose 将服务端持久卷 `dybot-answers` 挂载到 API 的 `/var/lib/dybot/workspaces`。项目首次授权访问时，API 会按内部项目 ID 建立子目录。客户端工作区和服务端持久卷独立。

浏览器登录后可从「项目调研 → 文件浏览」选择获授权的项目，预览文本或下载 Excel、Word、PDF。工具返回的答卷和报告路径指向该项目的服务端目录。

Superpowers 读工具要求授权码和项目范围均有效。写入工具还要求用户已有该范围的 `write` 成员权限。Odoo 配置写入和模块操作继续遵守 MCP 服务端写入开关、工具预览及用户确认合同。

HTTP Trace 按 dybot 用户、环境和项目范围存入 dybot 数据库，只保留调用工具名、Trace ID、状态、耗时及经筛选的事件元数据。Trace 不保存在客户端本地。Memory 继续由本地 MCP 读写原工作区，其脱敏调用事件通过授权 HTTP 接口进入同一 Trace 存储。

从源码直接安装时，宿主通过 `DYBOT_MCP_URL` 和 `DYBOT_MCP_TOKEN` 提供连接配置。本地 Memory MCP 使用同一授权码转发脱敏 Trace，服务端从授权码识别环境及项目。

客户端调用 `POST /api/superpowers/uploads?name=<文件名>`，使用环境绑定的 MCP Bearer 授权码和项目写权限。请求体直接发送文件字节，文件名用 URL 查询参数编码。支持单个 XLSX 或 CSV，最大 8 MiB。成功返回 HTTP 201 和 `path`、`sha256`、`size`（字节数）。同名同内容重传返回相同路径，同名不同内容分别保存。

例如，在 PowerShell 中上传当前目录的 CSV 文件：

```powershell
$result = curl.exe --fail-with-body -X POST "http://127.0.0.1:8127/api/superpowers/uploads?name=answers.csv" -H "Authorization: Bearer $env:DYBOT_MCP_TOKEN" -H "Content-Type: application/octet-stream" --data-binary "@answers.csv" | ConvertFrom-Json
$result.path
```

连接同一项目的 HTTP MCP，将返回的 `path` 原样传入 `dy_research_answers_import`。完整答卷使用 `mode=full_workbook`（XLSX），独立附件使用 `mode=attachment_only`（XLSX 或 CSV）。导入返回候选和 `import_id`，正式答卷沿用后续确认保存流程。
