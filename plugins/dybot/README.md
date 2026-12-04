# dybot 插件

dybot 是面向 HRP 项目交付的 Codex 插件，首期兼容基线为 Odoo 12。

当前实现提供：

- 插件清单、本地 Memory MCP 与 dybot HTTP MCP 注册；
- 当前工作区单项目 Markdown 记忆读写工具；
- 按检查键保存、读取并保留历史版本的模块调研记忆工具；
- 计划结构校验，以及声明范围内巡检覆盖、调研版本和验收依据校验工具；
- 插件运行追踪的结构化记录、脱敏和查询工具；
- MCP 工具调用前后生命周期 hook；
- Codex `SessionStart` 工作区记忆恢复 hook；

所有 MCP 工具调用继续使用 trace_id。dybot HTTP MCP 集中记录工具名、状态、耗时和错误码，并按用户、环境及项目范围隔离；Memory 的本地调用事件也脱敏后转发到 dybot，不再在客户端保存 JSONL Trace。记忆正文、查询词、Odoo domain 及返回记录行不进入集中 Trace。

跨轮任务按 workflow_id 关联。可用 trace_context 将调用标记到模块、检查项、范围和调研版本；dy_session_initialize 通过 HTTP MCP 初始化会话。dy_trace_read 查询 dybot 保存的事件。

当前通过受限的 Odoo 12 JSON-RPC 只读工具连接真实 Odoo，不执行远程写操作、SQL 或附加模块代码生成。已加入模块多轮调研技能 `module-research`，以及两个 Odoo 12 HRP 交付巡检技能：`expense-inspection` 和 `general-ledger-inspection`；后续技能继续通过 `skills/<name>/SKILL.md` 加入，确定性的 Odoo 能力通过 MCP 工具加入。

Odoo 只读工具包括 `dy_odoo_record_search`、`dy_odoo_record_search_read`、`dy_odoo_record_read`、`dy_odoo_model_fields`、`dy_odoo_module_list_installed` 和 `dy_odoo_module_info`。`dy_knowledge_module_info` 与 `dy_knowledge_search` 只提供本地模块解释，不替代实时账套事实或项目调研结论。

`issue_platform_search_read` 是项目问题管理平台的独立只读入口，通过 `model_name` 指定模型，支持 domain、fields 和分页；只执行 `search_read`，不提供写操作。连接配置使用 `ISSUE_TRACKING_URL`、`ISSUE_TRACKING_DB_NAME`、`ISSUE_TRACKING_USER`、`ISSUE_TRACKING_PASSWORD`，支持 MCP 进程环境或当前项目 `.env`；进程环境优先。该工具不回退使用 HRP 的 `APP_*`/`DB_NAME`，domain trace 会隐藏筛选值，返回记录不写入 trace，也不能作为 HRP 巡检 Odoo 证据。缺失配置时工具保持可发现，调用返回明确错误。

Odoo 连接使用 `APP_URL`、`DB_NAME`、`APP_USER` 和 `APP_PASSWORD`。`APP_URL` 同时作为连接地址和受信任来源，必须是精确的 HTTP(S) origin，不能使用通配符或 URL 路径。`DB_HOST`、`DB_PORT`、`DB_USER` 和 `DB_PASSWORD` 可由工作区 `.env` 提供给其他组件；当前插件只通过 Odoo JSON-RPC 工作，不直接连接数据库。`dy_odoo_record_search` 按顶层 `domain` 查询 ID；`dy_odoo_record_search_read` 按条件读取字段。

HTTP MCP Trace 存储在 dybot 数据库，按 dybot 用户、环境和项目范围授权读取。完整出站策略及边界见 [运行边界](docs/runtime-boundaries.md)。

Hook 边界见 [docs/hooks.md](docs/hooks.md)。

## 启动插件

宿主可通过任务环境提供上述 Odoo/数据库配置；MCP 仅透传这些明确列出的业务键、工作区和发送人标识，不透传模型密钥或飞书应用密钥。任务环境优先于当前工作区 .env；隔离档案任务由宿主决定允许的业务环境，插件不跨工作区寻找 .env。

本地 Memory MCP 使用插件锁定的 uv.lock 环境，首次启动需要访问 Python 包源。其他 Superpowers 工具使用 dybot 部署的 HTTP MCP，不启动本地业务 MCP 服务。

```bash
uv sync --frozen --project plugins/dybot/mcp-server
uv run --frozen --project plugins/dybot/mcp-server python plugins/dybot/mcp-server/src/server.py
```

Playwright 是插件的必需 Python 依赖，随上述命令安装；它不会自动安装 Chromium 或提供浏览器 MCP 工具。配置 skill 可直接使用 Playwright Python API 完成界面验收，不依赖 `agent-browser` 或 `app-browser-operator`。优先复用环境已有的 Playwright 解释器和 Chrome/Chromium；未提供配套环境时，可用 `uv run --frozen --project <插件目录>/mcp-server python <临时脚本> <浏览器绝对路径>` 执行。外部浏览器技能仅作为可选入口，MCP 仍使用插件锁定环境。

浏览器启动报“运行文件不存在”时，先核对所用 Python/Playwright 版本、`PLAYWRIGHT_BROWSERS_PATH` 和镜像已有浏览器的实际路径。镜像安装的 Chrome for Testing 不一定在 Playwright 默认缓存中；即使位于 `~/.agent-browser/browsers/chrome-*/chrome`，也可由 Playwright 通过 `executable_path` 直接启动，无需 `agent-browser`。已有技能脚本不支持指定路径时，直接使用 Playwright 临时脚本，不伪造缓存目录或软链接冒充匹配版本。发现步骤与最小启动检查见[验收指引](skills/configuration/references/acceptance.md#浏览器检查)。只有确认镜像没有可用浏览器后，才在部署或镜像构建阶段准备浏览器与系统依赖（Linux）：

```bash
uv run --frozen --project plugins/dybot/mcp-server python -m playwright install --with-deps chromium
```

系统依赖安装可能需要管理员权限，不在 MCP 启动时自动下载浏览器。离线部署须提前准备所选运行环境配套的 Python 包、浏览器及系统依赖，并保证验收进程可以访问。配置 skill 的只读界面验收与凭据保护边界仍然适用。

插件同时连接 dybot HTTP MCP 与本地 Memory MCP。HTTP 服务地址、环境绑定授权码和 data_scope_id 由宿主配置。Memory 进程从客户端 workspace roots 或 DY_WORKSPACE_ROOT 定位本地记忆目录。HTTP 工具通过 data_scope_id 访问服务端独立保存的正式答卷，客户端通过协议提交和读取数据。

本地 MCP 启动诊断通过 stderr 输出带 [dy-superpowers-mcp] 前缀的 JSON 行。Memory 调用事件经授权接口写入 dybot 集中 Trace，客户端不落地 Trace 文件。

## 工作区记忆

单个工作区只对应一个项目。项目调研必须位于工作区的 `.dy_superpowers/`，不得读取或写入其他工作区的记忆。

插件注册两个 MCP Server。dybot-http 提供全部业务工具及集中 Trace，dybot-memory 本地只提供 Memory。Basic Memory 0.23.2 是本地 Memory 搜索的必需依赖，由插件启动时通过 uv.lock 安装。工具归属和工作区接入见 [HTTP MCP 接入](docs/http-mcp.md)。

调研修订与范围停用使用 `expected_revision` 和稳定 `scope_id`；普通记忆更新使用 `expected_content` 防止覆盖其他会话的新内容。巡检结果使用 `dy_inspection_validate` 检查声明范围内的覆盖与证据链，详见 [巡检校验合同](docs/inspection-validation.md)。校验不验证证据真实性，不授予业务或记忆写入权限。

## 巡检报告

正式巡检输出 V2.3 Word、由 Word 转换的 PDF 及按模块一一对应的调研清单 A 和配置检查清单 B。项目名称默认取 `FEISHU_CODEX_BOT_NAME`，无需传入 `project_name`；显式传入优先，两者均缺失时需提供名称。支持单模块和多模块汇总；path 指向 Word。部署需安装 LibreOffice、UNO 与中文字体（推荐微软雅黑），自动探测可用程序和解释器，环境变量可选覆盖，详见 [报告部署](docs/report-deployment.md)。
