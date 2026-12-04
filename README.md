# dybot

dybot 是面向多套 Odoo 12 环境的工作台。三个业务入口为「审批流程编排」「测试中心」「插件研发与发布」。

当前开发版本提供本地登录、个人 MCP 令牌、环境授权和持久化只读连接检查。Web 与 Streamable HTTP MCP 共用运行记录。业务测试入口支持提交与查询批次，并下载已归档的报告。审批入口支持 JSON 草稿的编辑和样例试跑。插件工作台可从已登记的 Git 提交创建草稿、编辑文件并查看差异。多环境业务联调和 A01 至 A16 的投产验收见[实施计划](docs/superpowers/plans/2026-11-27-dybot.md)。

## 启动开发环境

Testbot 和 WKF 共用 dybot 的 FastAPI、登录会话、环境授权、数据库及 MCP 入口。业务源码分别位于 `dybot/testbot/` 和 `dybot/wkf/`。启动后访问 `/testbot` 进入测试中心，或访问 `/wkf` 进入审批流程编排。两个入口可通过顶部导航切换，使用同一个账号和会话。

在仓库根目录执行。使用 Python 3.12、uv、Node.js 22 或以上版本及 PostgreSQL 16。

```sh
uv sync --locked
npm --prefix web ci
npm --prefix web run build
export DYBOT_DATABASE_URL='postgresql+psycopg://USER:PASSWORD@HOST/DATABASE'
export DYBOT_ENCRYPTION_KEY='replace-with-a-random-secret'
uv run --locked alembic upgrade head
uv run --locked python -m dybot.admin add-user alice
uv run --locked python -m dybot.admin add-environment acceptance-a '验收 A' \
  https://odoo.example.internal acceptance readonly-user
uv run --locked python -m dybot.admin grant-environment alice acceptance-a
uv run --locked uvicorn dybot.api:create_app --factory --host 127.0.0.1 --port 8000
```

???????????????? Runner???????????? Odoo ???????????????API ? Runner ????? `DYBOT_ENCRYPTION_KEY`?

```sh
uv run --locked python -m dybot.runtime.runner
```

浏览器打开 `http://localhost:8000`。远程部署使用 HTTPS 反向代理，工作台会话 Cookie 启用 Secure。登录后在「环境管理 → MCP 授权码」选择 HRP 环境，即可签发、查看有效授权码和撤销。MCP 客户端用授权码作为 Bearer 令牌连接同一服务的 `/mcp`，服务端按授权码确定环境。请求 ID 按账号去重。

### Compose 部署

在仓库根目录构建前端。设置 `DYBOT_DB_PASSWORD` 后启动 Compose，数据库迁移成功后 API 和中心 Runner 才会启动；`api` 容器内置 `GET /api/health` 数据库就绪探针（返回 `200 {"status": "ok"}`，数据库不可达时返回 `503` 且不暴露连接串），可供 `docker compose up -d --build --wait` 与现场 HTTPS 反向代理探活。镜像从 `uv.lock` 安装 Python 运行依赖。将现场 HTTPS 反向代理指向默认的 `127.0.0.1:8000`。

```sh
npm --prefix web ci
npm --prefix web run build
docker compose up -d --build
docker compose exec api python -m alembic check
```

仓库 pytest 由本机 Runner 领取，并在本机 Docker 中执行。

## 验证

```sh
uv run --locked python -m pytest -q
npm --prefix web run build
```

测试默认使用临时 SQLite 数据库和模拟 Odoo 响应。设置 `DYBOT_TEST_DATABASE_URL` 可在一个空的 PostgreSQL 测试库中运行相同的迁移与接口用例。

Odoo E2E 的 Playwright 浏览器默认使用 Chromium。需要本机 Google Chrome 时，可将 `DYBOT_E2E_BROWSER_CHANNEL` 设为 `chrome`。

## MCP 分类目录与绑定

本地函数和外部 Streamable HTTP MCP 工具可通过同一基础包注册和调用，选定的函数可发布到现有的 `/mcp`。[Tools 接入说明](docs/tools.md)

工作台 MCP 管理页位于 `/mcp/manage`，按服务展示连接地址。客户端使用目标环境的 MCP 授权码连接，Testbot 使用 `/mcp`，外部服务使用 `/mcp?service_id=<服务编号>`。服务端根据授权码确定账号和环境，并查找该账号在该环境可用的外部服务部署。展开服务可查看工具或部署记录。已有客户端仍可使用旧的绑定地址，运维人员可通过 `dybot://mcp/catalog` 查看部署绑定。

```sh
uv run --locked python -m dybot.admin bind-mcp check-a environment-check acceptance-a
uv run --locked python -m dybot.admin set-mcp-binding check-a disabled 1
```

绑定建立后，可用 `/mcp?binding_id=check-a` 将该连接限定到验收 A。答卷、工作簿回填和项目调研工具通过 `/dybot/mcp` 接入，使用环境授权码连接该环境的唯一项目。设置绑定状态时传入当前修订，避免覆盖并发变更。第三方 MCP 服务转发与完整业务模块的状态见[验收记录](docs/acceptance.md)。

## dybot Superpowers 插件

插件位于 plugins/dybot，非 MCP 内容沿用原插件。普通工具和 Trace 通过 dybot HTTP MCP 提供，本地 MCP 保留 Memory；首期 dy_research_answers_import 暂留本地以兼容客户端路径。

环境管理页可以下载包含 Wkf、Testbot 和 Dybot MCP 连接的通用插件包。宿主使用绑定 Odoo 环境的 Bearer 授权码接入 `/dybot/mcp`，每个环境只绑定一个项目。Compose 使用 dybot-answers 持久卷保存正式答卷，API 在首次授权访问时建立项目目录。Superpowers 写工具使用 grant-plugin-scope 的 write 权限。

Superpowers 工具分组见 GET /api/mcp/superpowers/tools。插件配置 DYBOT_MCP_URL 和 DYBOT_MCP_TOKEN。详细连接说明见 plugins/dybot/docs/http-mcp.md。


## 运行制品

中心运维进程可将一个文件附加到已有运行。命令输出该制品的 MCP URI。

```sh
uv run --locked python -m dybot.admin publish-run-artifact RUN_ID ./report.xml
```

运行结果页提供制品清单。MCP 客户端可调用 `run_artifact_list` 获取条目，再用 `resources/read` 读取返回的 `dybot://artifacts/<id>`。两种入口都检查运行所属环境的当前权限。绑定连接还检查制品所属环境是否与绑定一致。

需要把完整日志、JUnit 或其他二进制制品保存到文件时，使用 `run_artifact_list` 返回的 `download_path`。在同一 HTTPS 服务上用个人 MCP 令牌发起 GET，即可下载原始字节。若路径自带 `binding_id`，保留该参数，服务端会复核绑定是否仍有效及制品所属环境。下载后可用条目的 `size` 和 `sha256` 核对文件。

```sh
curl --fail --output pytest.log --header "Authorization: Bearer $DYBOT_MCP_TOKEN" \
  'https://dybot.example.internal/api/artifacts/ARTIFACT_ID?binding_id=check-a'
```

当前制品按 SHA-256 在数据库内去重，元数据和内容一起提交和备份。单件上限为 8 MiB。同一运行下，以相同文件名和内容重试可返回原条目。文件名相同且内容变更时，发布返回冲突。

## 审批草稿与样例试跑

已有环境授权的账号可独立授予审批权限。授权级别为 `read`、`edit` 或 `none`。读取权限包含样例试跑。

```sh
uv run --locked python -m dybot.admin grant-approval alice acceptance-a edit
```

通过 MCP 调用 `workflow_create_draft`，传入 `environment_id` 和含 `request_id`、`name`、`model_name`、`graph` 的 `data`。打开返回的 `edit_path`，可在工作台编辑审批定义。MCP 更新需传入 `expected_revision`。Web 与 MCP 均按用户和请求 ID 去重，并保留每次保存的修订。

保存草稿后，可在工作台选择节点和连线，点击「交给 AI」复制选区参数。使用同一账号的 MCP 令牌调用 `workflow_get`，传入 `workflow_id` 和 `selection_id` 查看选区。调用 `workflow_update_draft` 时，在 `data` 中传入 `selection_id`、`expected_revision`、`request_id` 和 `changes`。操作支持 `put_node`、`put_edge`、`remove_node` 和 `remove_edge`。已有对象须纳入选区才能修改或移除，整批修改须通过图校验才能保存。

试跑指定已保存的修订。样例 JSON 可包含 `values`、`groups`、`decisions`。例如 `{"values":{"amount":"10000"},"groups":{"finance":["user-7"]},"decisions":{"finance-step":"approve"}}`。试跑在中心内存中执行。

使用 Odoo 单据试跑时，运维先按环境和业务模型登记字段及审批角色映射。映射示例为 `{"fields":{"amount":"amount_total","effective_date":"date_order","supplier":"partner_id"},"field_types":{"amount":"number","effective_date":"date","supplier":"many2one"},"roles":{"finance":7}}`，其中 `7` 是目标库的静态审批角色 ID。many2one 条件可判断关联记录 ID 相等、不等或字段为空。

```sh
uv run --locked python -m dybot.admin register-approval-read acceptance-a purchase.order approval-read.json
```

已获审批权限的账号可通过 `GET /api/environments/{environment_id}/workflow-catalog` 或 MCP `workflow_catalog(environment_id, model_name)` 查询该环境已登记的业务模型、字段映射、角色映射及发布账号是否已配置。

在工作台试跑输入或 MCP `workflow_dry_run` 的 `data` 中传入 `{"record_id":42}`，可附加 `decisions`。业务模型取自草稿。Web/MCP 服务进程需要环境登记的只读账号密码引用。可查询的单据范围取决于该账号的 Odoo ACL 与记录规则，审批权限在 dybot 按环境分配。当前支持静态角色，候选人以 `hr.employee:<id>` 表示。

发布预检可通过 `GET /api/workflows/{workflow_id}/publication-check?revision=1` 或 MCP `workflow_validate` 的 `target: true` 执行。预检按登记映射生成目标活动和连线，保留每条目标连线对应的草稿连线 ID。Odoo 的直接拒绝必须来自人工审批决定。预检在 dybot 内执行，目标字段类型、审批角色和实例路径须在实际 Odoo 环境核验。

发布 API 为 `POST /api/workflows/{workflow_id}/publish`，请求包含 `revision`、`expected_active_revision` 和 `request_id`。运维可通过 `set-approval-publish USER ENV enabled` 单独授予发布权限，并在该模型的映射中配置 `publisher`，包含独立 Odoo 账号的 `login` 和 `password_ref`。

在工作台打开已保存的草稿，点击「发布修订」。确认框显示目标环境、当前生效修订和待发布修订。响应超时时可在确认框中重试原请求。遇到版本冲突时，关闭确认框并重新核对目标版本。发布成功后，工作台显示目标快照编号。

发布采用零自定义 Odoo 模块、零源码侵入方案：无需在目标 Odoo 12 安装额外 addon，也无需修改 `dy_odoo` 或 `dy_base` 源码。`dybot` 在中心库 `approval_publications` 记录发布版本、快照 ID 与状态，并通过标准 `/jsonrpc`（`execute_kw`）操作 `dy_base` 原生工作流模型（`hrp.base.wkf`、`hrp.base.wkf.role`、`hrp.base.wkf.activity`、`hrp.base.wkf.signal`、`hrp.base.wkf.condition`、`hrp.base.wkf.condition.line`、`hrp.base.wkf.transition`）。首次发布使用 `expected_active_revision: 0`，目标业务模型须继承 `hrp.base.wkf.interface`，且该模型的现有生效流程须由现场运维先核对；若目标模型存在非当前发布流管理的 `is_active=True` 工作流，发布与状态查询将拒绝覆盖。发布时先以 `is_active=False` 构建完整快照与静态角色副本，再停用上一受管快照并启用新快照（切换时不考虑旧版在途实例）。

在审批工作台打开「修订历史」可选择对照版本，查看节点和连线属性变化，并用同一份样例试跑两个修订。具有编辑权限的账号可将选中的历史版本恢复为新草稿修订。

审批 JSON 的节点可带 `position: {"x": 80, "y": 120}`。坐标随草稿修订保存，可在修订比较中查看。MCP 选区操作更新已有节点时，省略 `position` 会保留坐标，显式传 `null` 会清除坐标。

### 构建审批画布资源

在 dybot 仓库根目录执行以下命令。输出目录须为新目录。

```sh
git clone https://github.com/DayuanJiang/next-ai-draw-io.git ../next-ai-draw-io
git -C ../next-ai-draw-io checkout --detach 9534a668e3bd53f9c08aa5b8d2d77f409ccd09d4
npm --prefix ../next-ai-draw-io ci
node web/build-approval-canvas.mjs ../next-ai-draw-io ./web/canvas-build
```

构建调用上游的 shell 和 draw.io 资源脚本。可用上游的 `DRAWIO_WAR` 环境变量指定已下载的 WAR 文件，构建时仍校验上游固定的摘要。输出包含 `shell/`、`drawio/`、许可证和逐文件 SHA-256 清单。

服务启动时默认从 `web/canvas-build` 加载画布资源，也可通过 `DYBOT_APPROVAL_CANVAS` 指定产物目录。在 WKF 打开审批草稿后进入「流程画布」。编辑、预览和试跑路径均使用 draw.io。

具有审批编辑权限的用户可以进入「编辑画布」，拖动节点或双击修改节点名称。改动自动保存为新修订，点击「完成编辑」时工作台确认画布同步完成并读取当前修订。选中节点或连线后，使用「将画布选区交给 AI」生成 MCP 所需的选区参数。同步确认和选区读取需要清单中带有 `approval_adapter` 的画布包。

「画布操作」提供新增节点和连线、改接、在线上插入审批及删除选区。在画布选中审批节点或条件连线后，可用「属性」修改角色和条件。保存后画布加载新修订，历史修订可在「修订历史」中查看和恢复。

## 业务测试批次

### 调研模板

模板定义为 UTF-8 JSON，包含 `title`、`questions` 和可选的 `attachments`。题目使用独立的 `id` 和 `number`，附件页与附件列各有稳定的 `key`。按数组顺序排列行与列。题目可用 `attachment` 引用附件页，并用 `attachment_required` 标记附件必填。附件列支持 `text`、`integer`、`decimal`、`date` 和 `required`。

```sh
uv run --locked python -m dybot.admin preview-research-template definition.json preview-output
uv run --locked python -m dybot.admin publish-research-template expenses research expense 0 definition.json
uv run --locked python -m dybot.admin activate-research-template ENVIRONMENT_ID expenses 1 0
uv run --locked python -m dybot.admin set-research-template-editor alice research enabled
uv run --locked python -m dybot.admin set-research-template-activator alice ENVIRONMENT_ID enabled
```

预览输出空白 Excel、运行 JSON 和文本指引。发布使用同一生成器，回读校验后在数据库中保存不可变修订和制品。首次发布和首次环境启用的预期版本填 `0`。后续发布传入最新发布修订，环境切换传入该环境当前的启用序号。

已授权的环境成员可调用 MCP `research_template_get(environment_id, template_id, revision)` 查询定义和制品资源，省略 `revision` 时读取该环境当前版本。Web API 使用 `/api/environments/{environment_id}/research-templates/{template_id}` 查询定义，通过追加 `/{revision}/{kind}` 下载指定的 `xlsx`、`json` 或 `txt`。显式读取历史版本须使用该环境曾启用的修订。

工作台位于「插件研发与发布 → 调研模板」。管理员用 `set-research-template-editor` 按项目授予模板编辑和发布权，用 `set-research-template-activator` 按环境单独授予启用权。该工作台编辑题文、附件页与列顺序及必填规则，预览由中心生成器产生的 Excel、JSON 和指引，再按目标环境的预期启用序号切换修订。CLI 发布和启用仍可用于部署管理。

### 调研答卷与附件

管理员登记项目数据范围，再为已有对应环境授权的成员授予读或写权限。范围的项目标识与模板发布时的项目标识一致。

```sh
uv run --locked python -m dybot.admin register-plugin-scope SCOPE_ID PROJECT ENVIRONMENT_ID
uv run --locked python -m dybot.admin grant-plugin-scope SCOPE_ID USERNAME write
```

客户端用 MCP Bearer 令牌向 `POST /api/plugin-scopes/{scope_id}/artifacts?name=claims.xlsx` 上传文件字节，取得附件 `id` 和 SHA-256。通过 `GET /api/plugin-scopes/{scope_id}/artifacts/{artifact_id}` 下载。服务器校验附件所属范围与摘要。

MCP `research_answer_save` 接收 `scope_id`、`answer_id` 和 `change`。草稿的 `change` 含 `request_id`、`expected_revision`、`template_id` 和按题目 ID 索引的 `items`。每项含 `value` 和可选的附件 ID 数组 `attachments`。首次保存用 `expected_revision=0`。确认时传 `confirm=true`、当前草稿修订和新的请求 ID，省略 `items`。相同请求重传返回原修订。用 `research_answer_get` 读取当前或指定历史修订。浏览器会话可通过「插件研发与发布 → 调研答卷」或 `/api/plugin-scopes/{scope_id}/answers`、`/api/plugin-scopes/{scope_id}/answers/{answer_id}` 查看列表、逐题历史和提交定义，写入要求 CSRF 令牌。

已有答卷可通过 `POST /api/plugin-scopes/{scope_id}/answers/{answer_id}/workbook` 导出带登记的 Excel，响应头 `X-Workbook-Export-Id` 提供导出 ID。只填写 `Answer (JSON)` 和 `Attachment IDs (JSON)` 列。文本答案使用 JSON 字符串，附件列使用同一范围内的附件 ID 数组。文件名可更改。

将回填后的文件按上文上传，再调用 MCP `research_workbook_stage(scope_id, export_id, artifact_id, request_id)` 生成待确认草稿。导出登记固定答卷与模板修订。导出后若答卷已更新，需从当前修订重新导出。确认仍使用 `research_answer_save`。

### 项目调研

管理员通过 `uv run --locked python -m dybot.admin register-project-memory-file SCOPE_ID FILENAME.md` 为范围登记原生记忆文件名。成员权限沿用项目数据范围授权。

MCP `project_memory_save` 的 `change` 包含 `request_id`、`expected_revision`、`expected_content`、`content` 和 `confirmed`。首次保存使用版本 `0` 和原文 `null`，后续写入需同时匹配当前版本和原文。相同请求重传返回原修订。使用 `project_memory_get` 读取当前或历史修订，使用 `project_memory_changes` 从上次保存的 `cursor` 继续读取记忆变更。浏览器会话可通过「插件研发与发布 → 项目调研」或 `/api/plugin-scopes/{scope_id}/memory`、`/api/plugin-scopes/{scope_id}/memory/{filename}` 查看列表、历史和读写，写入要求 CSRF 令牌。

### 中心库恢复核对

暂停中心写入后，使用同一个静止窗口生成 PostgreSQL 转储和核对清单。把清单和转储保存在可信备份位置。在恢复库完成还原后、迁移或重新开放写入前，用恢复库的连接核对原清单。

```sh
uv run --locked python -m dybot.admin audit-center-recovery --capture center-inventory.json
uv run --locked python -m dybot.admin audit-center-recovery --compare center-inventory.json
```

审批核对列表包含工作流 ID、环境 ID、Odoo 模型名和中心草稿的当前修订。按环境使用工作台的发布状态查询核对 Odoo 生效修订，再与现场记录比较。

核对命令重新计算制品、项目调研和仓库测试脚本源码的内容摘要，对比审批与答卷修订、模板生效记录及插件指针。新采集的 PostgreSQL 清单同时核对索引定义及有效、就绪状态。已有清单的核对范围以采集时记录的字段为准。差异会使比较命令以非零状态退出。输出同时列出需核对的审批流程、插件生效版本、未结束的历史副本作业、写入占用和在途/取消中的测试 Runner 租约。恢复人员据此核对实际 Odoo 发布状态和历史作业，再确认开放写入。

### 工作区增量备份

答卷、记忆和附件写入时会在同一事务追加备份事件。为每个项目数据范围登记 Runner，中心通过 `DYBOT_BACKUP_SIGNING_KEY` 读取十六进制编码的 Ed25519 私钥。Runner 使用对应公钥验签，并用该范围专用的环境变量读取 Bearer 凭据。

```sh
uv run --locked python -m dybot.admin register-workspace-backup-runner SCOPE_ID RUNNER_ID BACKUP_RUNNER_TOKEN
uv run --locked python -m dybot.plugin_management.workspace.backup_runner HTTPS_ENDPOINT SCOPE_ID RUNNER_ID WORKSPACE BACKUP_RUNNER_TOKEN PUBLIC_KEY_HEX
```

接收端按序号保存已验签的清单，按摘要复用已下载的附件。清单和附件写入后才确认进度。中断后执行同一命令继续处理，已确认的序号不会回退。更换 Runner ID 会为该范围从首条记录重新同步。

用 `uv run --locked python -m dybot.admin revoke-workspace-backup-runner SCOPE_ID RUNNER_ID` 停止该登记的领取、下载与确认权限。同一 Runner 重新登记新凭据后可从原确认位置继续。

已有范围可运行 `uv run --locked python -m dybot.admin backfill-workspace-backups SCOPE_ID`，将尚未备份的附件、答卷、记忆和工作簿导出登记追加到备份队列。命令可重试，现有序号和确认进度保持有效。历史补录也会保留各记录自己的业务修订号。

工作簿导出登记丢失时，可运行 `uv run --locked python -m dybot.admin recover-workbook-export SCOPE_ID SIGNED_ENTRY.json`。命令使用 `DYBOT_BACKUP_VERIFY_KEY` 验签，并核对中心备份索引及原答卷、模板修订。恢复后，原工作簿仍可通过现有回填入口暂存或查回原请求结果。

中心索引丢失时，先从可信备份恢复数据范围、Runner 登记及中心附件。在重新开放业务写入前运行 `uv run --locked python -m dybot.admin rebuild-workspace-backup-index SCOPE_ID WORKSPACE`，其中 `WORKSPACE` 指向登记 Runner 使用的备份根目录。命令使用 `DYBOT_BACKUP_VERIFY_KEY` 验签，核对范围、Runner、连续序号以及工作区和中心的附件字节，并保留现有确认进度。重建后可继续使用下方的预览与确认流程。

恢复已登记的单条答卷或记忆时，中心使用 `DYBOT_BACKUP_VERIFY_KEY` 读取 Ed25519 公钥。管理员可用 `grant-plugin-scope SCOPE_ID USERNAME restore` 授予恢复权限。用带 CSRF 令牌的浏览器会话，将 Runner 保存的签名条目提交到 `POST /api/plugin-scopes/{scope_id}/restore/preview` 比较当前版本与备份内容。确认时把同一条目提交到 `POST /api/plugin-scopes/{scope_id}/restore/{preview_id}/confirm`。中心重验权限、签名、预览基准和依赖。成功后创建带来源备份序号的新修订，同一个预览重复确认会返回原结果。

可将同一范围内最多 100 条答卷或记忆的签名条目放在 `entries` 数组中，提交到 `POST /api/plugin-scopes/{scope_id}/restore/batch/preview`，再将相同条目提交到 `POST /api/plugin-scopes/{scope_id}/restore/batch/{preview_id}/confirm`。每份答卷或记忆文件只能选一个备份修订。中心会重验所有条目及其依赖，在同一事务中创建修订并登记备份事件。

### 插件草稿

管理员从可信本地 Git 仓库导入指定提交及包目录。使用完整提交 ID，包目录为仓库根目录时填 `.`。导入读取提交内的 UTF-8 文本文件，工作区未提交改动不会进入基线。

```sh
uv run --locked python -m dybot.admin import-plugin-baseline SCOPE_ID LOCAL_REPOSITORY COMMIT PACKAGE_DIRECTORY
```

有写权限的范围成员可在「插件研发与发布 → 插件草稿」填写数据范围 ID，查看已登记的 Git 基准和发布版本（也可通过 `/api/plugin-scopes`、`/api/plugin-scopes/{scope_id}/versions` 或 MCP `plugin_list`、`plugin_version_list` 查询），再用 Git 提交 ID 或已发布版本新建草稿。已有草稿可按 ID 打开。工作台支持编辑、新增、删除文件并查看与创建基准的差异。保存使用当前修订号，发生冲突时编辑区保留待提交修改。范围成员也可从草稿 API 指定 `revision` 读取历史快照。

管理员导出指定草稿修订的候选 ZIP。可信 Runner 在独立测试环境中解包运行测试，保留候选的 SHA-256、测试进程退出码和 JUnit XML。通过以下命令登记结果和发布制品。

```sh
uv run --locked python -m dybot.admin export-plugin-candidate SCOPE_ID DRAFT_ID REVISION candidate.zip
uv run --locked python -m dybot.admin record-plugin-test SCOPE_ID DRAFT_ID REVISION CANDIDATE_SHA256 EXIT_CODE report.xml
uv run --locked python -m dybot.admin publish-plugin-release SCOPE_ID DRAFT_ID REVISION VERSION
```

新版本发布需要同一修订、同一候选 ZIP 摘要的 pytest 通过报告，以及六项通过的发布检查。可信 Runner 用挂载或检出的同一候选执行检查，并提交各自的 JUnit 与进程退出码。对命令类检查，由可信执行流程将实际退出结果记录为 JUnit 测试项。

项目成员可在草稿页点击「查看发布检查」，查看当前修订的候选 SHA-256、各项状态并下载已提交的 JUnit。刷新检查可读取 Runner 新提交的结果。

```sh
uv run --locked python -m dybot.admin record-plugin-release-check SCOPE_ID DRAFT_ID REVISION CHECK CANDIDATE_SHA256 EXIT_CODE report.xml
```

`CHECK` 依次使用 `git_diff`（Git 差异检查）、`marketplace_pytest`（市场根目录测试）、`mcp_pytest`（MCP 服务测试）、`marketplace_install`（市场校验和 Codex 实装）、`native_http`（原生 HTTP 协议验证）和 `authorized_odoo`（授权 Odoo 联调）。缺少、失败或跳过任一项都会阻止新版本发布。既有发布仍可按原版本读取。范围成员可通过 `/api/plugin-scopes/{scope_id}/drafts/{draft_id}/{revision}/test-report` 下载 pytest 报告，通过 `/api/plugin-scopes/{scope_id}/releases/{version}` 下载已发布 ZIP。

可信 Runner 也可直接用 `uv run --locked python -m dybot.admin run-plugin-test SCOPE_ID DRAFT_ID REVISION IMAGE@sha256:DIGEST` 执行并登记报告。执行主机需预先准备包含 Python、pytest 及候选所需依赖的 Linux amd64 镜像。命令从中心读取冻结的候选 ZIP，在无网络容器中运行 pytest，并以候选摘要登记 JUnit。其输出包含 pytest 退出码和报告是否通过。

发布后，管理员可为现有 MCP 私有绑定登记每个账号的版本端点，再选择该环境使用的制品。发布范围和端点访问范围须属于同一项目，访问范围须匹配绑定环境。登记时核对部署方提供的制品摘要。

```sh
uv run --locked python -m dybot.admin register-plugin-endpoint BINDING_ID USERNAME VERSION RELEASE_SCOPE ACCESS_SCOPE ENDPOINT TOKEN_ENV PACKAGE_SHA256
uv run --locked python -m dybot.admin select-plugin-release BINDING_ID RELEASE_SCOPE VERSION EXPECTED_SEQUENCE
```

首次启用时预期序号填 `0`。回退时选择已登记的旧版本并传入当前序号。新 MCP 会话使用生效端点，已有会话继续使用原端点，并在每次请求时复核授权和绑定状态。MCP 管理目录显示生效制品和宿主核验状态。

在受管 Codex 宿主完成安装后，管理员可核验实际安装目录。路径指向包含 `.codex-plugin/plugin.json` 的已安装插件根目录，序号使用该环境当前启用序号。

```sh
uv run --locked python -m dybot.admin verify-plugin-host BINDING_ID USERNAME EXPECTED_SEQUENCE INSTALLED_DIRECTORY
```

命令核对发布 ZIP 的 SHA-256、安装文件字节和额外的 skills、hooks 文件。核验结果按账号和启用序号登记。切换或回退后、以及当次复核失败后，目录显示「宿主版本未核验」。

### 远程 Trace

管理员为每个 JSONL 文件代次登记独立的来源 ID，并固定项目范围、工作区、操作者和插件修订。可通过 `--run-id` 绑定同一环境和操作者的运行。

```sh
uv run --locked python -m dybot.admin register-trace-source SOURCE_ID SCOPE_ID WORKSPACE_ID USERNAME PLUGIN_REVISION TRACE_TOKEN
uv run --locked python -m dybot.plugin_management.tracing.runner HTTPS_ENDPOINT SOURCE_ID TRACE_FILE TRACE_TOKEN
```

采集端从中心确认的字节游标继续读取完整行，只发送允许的事件元数据。给采集命令追加 `--rotation-state STATE_FILE`，即可扫描同目录中的原文件、数字后缀文件（如 `.1`）和日期变体（如 `trace-2026-11-27.jsonl`）。每个来源使用独立的状态文件，重启时继续使用它。Runner 跟踪同一文件的重命名，为新文件登记代次。已知文件消失时，中心在旧代次显示可能缺失的起始字节位置。改绑项目时使用新的来源登记和状态文件。确认后源文件仍由插件保留规则管理。

项目成员可在「插件研发与发布 → 插件 Trace」查看已授权的来源和游标状态，并通过 `GET /api/trace-sources/{source_id}/events?trace_id=TRACE_ID` 查询，或在 MCP 读取 `dybot://trace/SOURCE_ID/TRACE_ID/0`。后续页使用响应中的 `cursor`。两种查询均使用中心已保存的事件。

用 `uv run --locked python -m dybot.admin revoke-trace-source SOURCE_ID` 撤销来源及其轮转代次的上报权限。项目成员仍可查询已保存的事件。

### 私有 MCP 上游

管理员可为已获环境授权的账号登记专用 Streamable HTTP 端点。每个绑定可登记多个账号，各用自己的端点及上游令牌环境变量。登记后，账号可在 MCP 目录发现绑定，并通过 `/mcp?binding_id=BINDING_ID` 连接。

```sh
uv run --locked python -m dybot.admin bind-mcp-upstream BINDING_ID SERVICE_ID ENVIRONMENT_ID USERNAME UPSTREAM_URL UPSTREAM_TOKEN_ENV
uv run --locked python -m dybot.admin update-mcp-upstream BINDING_ID USERNAME EXPECTED_REVISION NEW_UPSTREAM_URL NEW_TOKEN_ENV
uv run --locked python -m dybot.admin refresh-mcp-upstream-contract BINDING_ID USERNAME EXPECTED_REVISION
```

轮换已有账号的上游端点或令牌引用时使用 `update-mcp-upstream` 并传入当前绑定修订。成功后保留 `binding_id`、递增修订并使旧 MCP 会话失效；修订不匹配时不修改绑定。

`refresh-mcp-upstream-contract` 使用该账号登记的端点和令牌引用完成 MCP 握手，读取全部工具页，按工具名和输入、输出 Schema 计算摘要。首次登记或摘要变化会递增绑定修订，旧 MCP 会话随之失效。轮换端点或令牌引用会清除旧摘要，可用新修订重新发现。

契约刷新也会读取完整的 `resources/list` 清单并固定资源元数据摘要。更新后的摘要会清除原工具及资源字段授权。

需要把查询结果归档时，部署管理员在已发现契约的私有绑定上登记只读查询工具和准许归档的顶层标量字段。使用当前修订，省略字段可撤销该工具的归档授权。重新发现不同的 Schema 或轮换端点、令牌引用后，需要重新登记字段。

```bash
uv run --locked python -m dybot.admin set-mcp-tool-collection BINDING_ID USERNAME EXPECTED_REVISION TOOL FIELD [FIELD ...]
uv run --locked python -m dybot.admin set-mcp-resource-collection BINDING_ID USERNAME EXPECTED_REVISION RESOURCE_URI FIELD [FIELD ...]
```

在平台 `/mcp` 上调用 `mcp_tool_collection_start`，传入 `data`，包含 `binding_id`、`expected_revision`、`tool`、`arguments` 和 `request_id`。Runner 在同一上游会话发现契约并调用工具。绑定修订或实时 Schema 变化时，运行以 `binding_revision_conflict` 结束。成功后通过 `run_get` 和 `run_artifact_list` 读取状态和制品。制品只保留批准字段、绑定修订、工具名、Schema 摘要及读取时间，归提交账号访问。执行中断后失去领取记录的任务会标记为执行结果未知。

外部资源在 `data` 中用 `resource_uri` 代替 `tool`。仅接受清单中已登记的精确 URI。上游资源须返回单个 JSON 对象，Runner 只归档管理员批准的顶层标量字段，记录资源 URI、MIME 类型、资源摘要和读取时间。二进制资源、多段内容和非 JSON 文本不会归档。

采集已发布插件时，契约刷新、工具字段授权和资源字段授权命令均须带上 `--expected-selection SEQUENCE`，MCP 提交也须带上 `expected_selection`。契约和字段授权保存在对应版本的端点记录中。切换生效版本或回退会生成新的选择序号，旧队列项报告修订冲突。制品记录插件版本和选择序号，查询状态、重复提交和下载制品均检查当前项目权限。

已登录用户可通过 `GET /api/mcp/bindings/{binding_id}/calls?limit=50` 查看自己在有权环境中对绑定的最近调用。记录包含绑定修订、插件版本、JSON-RPC 方法或工具名、HTTP 状态和完整响应流耗时，不包含请求正文或凭据。上游响应及网关拒绝（例如旧会话或停用绑定）都会记入记录。

上游使用 HTTPS，本地联调可用回环 HTTP。网关每次请求核验平台令牌、环境授权和绑定状态，向上游发送该端点的专用凭据。网关签发的会话 ID 仅供当前平台令牌与绑定修订使用。会话保存在网关进程内，有状态上游的后续请求须由同一进程接收。进程重启后客户端重新初始化。

MCP 可通过 `test_run_start(environment_id, script_id, script_revision, request_id)` 提交单目标批次，返回 `run_id` 和 `batch_id`。`test_run_get(run_id)` 与 `GET /api/test-runs/{run_id}` 返回运行状态及绑定的脚本修订，`test_run_events_get(run_id)` 与 `GET /api/test-runs/{run_id}/events` 按运行环境权限返回追加式生命周期时间线（含 Runner 领取标识、Odoo RPC 脱敏耗时与阶段、写入租约与核对、完成结果和报告摘要）。`test_batch_trace_get(batch_id)` 与 `GET /api/test-batches/{batch_id}/trace` 从批次 ID 汇总各环境运行、尝试、RPC 统计、写入占用、归档报告及证据/清理缺口。归档后，`test_report_get(run_id)` 与 `GET /api/test-runs/{run_id}/report` 提供业务判定及 HTML、JUnit 制品的资源地址；归档前返回当前状态和空报告列表。

准备脚本时可调用 `test_context_get(environment_id, case_id, revision)`。它返回不可变的用例修订、角色与公司登记状态、物理库登记状态，以及该环境中包含这份冻结断言的脚本修订和摘要。

在「测试中心」的「业务用例」区选择环境，下载并填写 Excel 模板后导入。首次导入时，`expected_revision` 填 `0`，修改已有用例时填列表显示的修订号。每行填写用例编号、模块、角色、前置条件、步骤和预期。可在 `assertions` 列填写 JSON 数组，例如 `[{"id":"subtotal","expected":200}]`。没有断言的用例标为「待补充」。导入失败时，工作台显示对应行和字段，整份表格回滚。

现有环境成员可查看用例。运维通过以下命令在指定环境授予编辑权限。MCP 可用 `test_case_list` 查询当前修订、`test_case_get` 获取指定历史修订，或用 `test_case_save(environment_id, items)` 直接写入结构化规范用例（省略 `assertions` 时自动生成标准 E2E 通过断言 `[{"id":"e2e_passed","expected":true}]`）。

```sh
uv run --locked python -m dybot.admin set-test-case-edit alice acceptance-a enabled
```

获得用例编辑权限后，可通过 MCP `test_script_submit` 在 `data` 中提交 `environment_id`、`script_id`、`revision`、脚本包的 `sha256` 和 `cases`。例如 `"cases":[{"case_id":"quote","revision":1}]`。平台从已保存的用例修订冻结断言。更改用例预期后须登记新的脚本修订，可以继续使用同一脚本包摘要。每条此类脚本修订限于其用例所属环境，多环境批次可引用各环境分别登记的修订。执行结果仍由可信主机导入。

运维先在可信主机上登记脚本编号、修订、脚本 SHA-256 和冻结的用例计划。计划 JSON 是用例数组，例如 `[{"id":"quote","revision":1,"assertions":[{"id":"total","expected":200}]}]`。

```sh
uv run --locked python -m dybot.testbot.admin register sale r1 SCRIPT_SHA256 cases.json
```

在工作台的「测试中心」可通过「质量总览」「用例库与脚本」「测试仓库」「执行与追踪」四视图查看近期批次分段覆盖条、按模块目录检视冻结断言与兼容脚本并一键加入待提交队列、维护测试仓库与工作流，也可以直接填写脚本编号和修订或通过 MCP 调用 `test_batch_start`（近期批次与脚本目录可经 `GET /api/test-batches` / `test_batch_list`、`GET /api/environments/{environment_id}/test-scripts` / `test_script_list` 读取）。同一账号用相同请求 ID 和目标重试会得到原批次。查询批次需要拥有其涉及的全部环境权限。单次运行报告沿用该环境的访问权限。

当前也可由可信执行主机为手动脚本导入结果。未领取物理库写槽的运行可用 `complete` 归档，持有写槽的运行须传入 `--token`。结果 JSON 可包含 `outcome`、`cleanup_ok`、`diagnostic` 和 `evidence`。例如 `{"outcome":"completed","cleanup_ok":true,"evidence":[{"case_id":"PO-001","assertion_id":"e2e_passed","actual":true,"source":"verified_pytest","reference":"pytest:test_po"}]}`。

```sh
uv run --locked python -m dybot.testbot.admin complete RUN_ID outcome.json
```

对于通用的 Odoo 业务 E2E 回归（任意模块：采购、销售、库存、财务、审批及自定义 addon），推荐直接通过测试仓库保存关联了规范化用例的 Python 脚本（`executor="odoo-e2e-pytest"`），由 `dybot.runtime.runner` 自动领取、自动加物理库写槽锁并运行隔离的 `pytest` + Playwright 子进程：
- 在测试函数上使用 `@pytest.mark.case("CASE-ID")` 绑定规范化用例；
- 用例通过 `e2e_case` fixture 以对象形式注入，直接读取 `e2e_case.id`、`e2e_case.module`、`e2e_case.preconditions`、`e2e_case.steps`、`e2e_case.expected` 和 `e2e_case.assertions`，不要调用 `e2e_case()`；
- 对每条业务断言调用 `record_assertion(assertion_id, actual)` 上报实际值。断言 ID 必须存在于该用例冻结修订中，未上报的断言会显示为未验证；pytest 测试通过本身不会再被当作所有业务断言通过；
- 直接注入受控 Fixture `odoo_page()`（完成 RPC 与 `/web/session` 双重身份及 `company_id` 核验的 Playwright 页面）、`odoo_rpc()`（自动携带 W3C `traceparent` 与脱敏耗时采集的 JSON-RPC 会话）和 `e2e_context`（含唯一测试引用号 `reference`）；
- 运行结束后直接根据 `pytest --junitxml` 结果判定各业务用例状态并归档 `pytest.log`、`pytest.junit.xml`、`report.html` 与 `report.junit.xml`。

离线 pytest 检查接受一个已登记 SHA-256 的 Python 测试文件，以及 Linux 执行主机上已准备好的、包含 pytest 的镜像摘要。容器断网执行，只读挂载测试文件。退出码和镜像摘要归档为运行制品，正式业务报告仍由独立取证生成。

```sh
uv run --locked python -m dybot.testbot.admin run-offline-pytest RUN_ID test_package.py IMAGE_AT_SHA256_DIGEST
```

运维可按环境登记 Testbot 角色、Odoo 登录名、密码环境变量名和公司 ID。

```sh
uv run --locked python -m dybot.testbot.admin register-role acceptance-a sales sale-test ODOO_SALES_PASSWORD 4
```

可信 Playwright 脚本通过 `dybot.testbot.browser.verified_run_page(browser, batches, run_id, "sales")` 获取角色会话。该入口复核运行授权，从绑定环境加载角色配置，再核对 RPC 和浏览器会话中的身份。预检通过后才交出页面。换角色时重新调用即可获得独立会话。

允许业务写入的环境须登记实际物理库标识。指向同一个库的所有环境别名登记同一标识。

```sh
uv run --locked python -m dybot.testbot.admin register-write-database acceptance-a site-a/acceptance
uv run --locked python -m dybot.testbot.admin claim-write RUN_ID TEST-ORDER-42
uv run --locked python -m dybot.testbot.admin release-write RUN_ID CLAIM_TOKEN
```

可信执行器领取后，将返回的令牌通过 `write_token` 传给 `verified_run_page`，切换角色时继续使用该令牌。写入占用持久化保存，执行器退出或归档报告后仍保留。可信主机确认原执行已经结束、单据已核清且不再需要写入后，才释放该令牌对应的占用。

领取后的心跳有效期为 90 秒。带 `write_token` 的 `verified_run_page` 会在会话期间每 30 秒自动续期。请在会话退出后归档正式结果，再确认清理并释放占用。会话错误或续期失败时，执行入口尝试将运行标为「待核对」。会话之外的执行阶段可调用 `batches.heartbeat_write(run_id, token)` 或 `python -m dybot.testbot.admin heartbeat-write RUN_ID CLAIM_TOKEN`。中心 Runner 会将过期运行标为「待核对」，并保留物理库占用。

业务写入或 E2E 执行中途失联后，运行进入「待核对」并继续锁住物理库占用。确认原执行已停止且业务单据与清理要求已核清后，运维使用通用 `reconcile-run` 在同一事务中归档报告并释放占用：

```sh
uv run --locked python -m dybot.testbot.admin mark-write-unknown RUN_ID CLAIM_TOKEN
uv run --locked python -m dybot.testbot.admin reconcile-run RUN_ID CLAIM_TOKEN outcome.json --execution-stopped
```

对于迁移后领取的写入代次，可信主机可用原令牌补传已经采集的结果。补传接受与 `complete` 相同的结果 JSON，并为该代次归档一个独立的运行制品。相同内容重传返回原制品。用户可在运行报告的制品列表中按环境权限读取，批次判定仍以正式归档结果为准。

```sh
uv run --locked python -m dybot.testbot.admin archive-attempt RUN_ID CLAIM_TOKEN outcome.json
```

导入时用冻结的预期与独立取证结果比对，HTML、JUnit 和终态在同一事务提交。自动执行 Runner、脚本隔离和跨环境现场验证见[验收记录](docs/acceptance.md)。

### 测试仓库与工作流

在 Testbot 的「测试仓库」中登记仓库并选择所属环境。登记或修改仓库与脚本需要该环境的用例编辑权限。使用 `python -m dybot.admin set-test-case-edit USER ENVIRONMENT enabled` 授权。环境授权账号可以读取仓库、启动已登记的工作流并查看运行历史。

外部 Codex 使用「环境管理」签发的 HRP 环境授权码连接 Streamable HTTP MCP。将授权码设为当前进程的 `DYBOT_MCP_TOKEN` 环境变量，并替换中心服务地址。接入多个 HRP 环境时，为每个环境配置独立的授权码和 MCP 连接。

```sh
codex mcp add dybot-testbot --url https://dybot.example.internal/mcp --bearer-token-env-var DYBOT_MCP_TOKEN
```

重新启动 Codex 后，先调用 `test_repository_list`，按仓库名确认 `repository_id`。授权码已限定 HRP 环境，附加 `binding_id` 时须使用该环境的绑定。外部 Codex 写入的是平台登记的 Testbot 仓库，工作台会显示同一份脚本和修订。

| 操作 | MCP 工具 |
| --- | --- |
| 读写规范化业务用例 | `test_case_save(environment_id, items)`、`test_case_list(environment_id)`、`test_case_get(environment_id, case_id, revision)`、`test_context_get` |
| 登记、查询、编辑和停用仓库 | `test_repository_create`、`test_repository_list`、`test_repository_get`、`test_repository_update` |
| 列出与读取脚本 | `test_repository_script_list(repository_id)`、`test_repository_script_get(repository_id, path, revision?)`。省略 `revision` 读取最新源码 |
| 查询历史与恢复脚本 | `test_repository_script_history(repository_id, path, before?, limit?)`、`test_repository_script_restore(repository_id, path, data)` |
| 创建或更新脚本 | `test_repository_script_save(repository_id, data)`。传入 `path`、`content`、`expected_revision`。创建填 `0`，更新填工具返回的 `current_revision` |
| 归档脚本 | `test_repository_script_archive(repository_id, path, data)`。传入 `expected_revision`。历史内容按修订读取，同路径保存新修订可恢复使用 |
| 保存、编辑、追新、触发、取消和重跑工作流 | `test_workflow_create`、`test_workflow_list`、`test_workflow_update`、`test_workflow_sync_targets`、`test_workflow_dispatch`、`test_workflow_runs`、`test_workflow_cancel`、`test_workflow_rerun` |
| 管理 CI 触发令牌与查询本机执行队列 | `test_workflow_trigger_token_rotate`、`test_workflow_trigger_token_revoke`、`test_runner_list(environment_id)` |

以下是创建可自动执行的 Python 脚本时传给 `test_repository_script_save` 的参数。

```json
{"repository_id":"<仓库 ID>","data":{"path":"tests/test_amount.py","expected_revision":0,"content":"def test_amount():
    assert 2 * 100 == 200
"}}
```

更新前先读取源码和 `current_revision`，再用相同 `path`、完整新源码和该修订号调用 `test_repository_script_save`。若收到修订冲突，重新读取并合并修改。只改源码时省略 `cases`，原用例修订和断言会保留。需要更换关联时，传入 `cases`，每项包含 `case_id` 和 `revision`。对 `.py` 显式传入 `"cases": []` 会切换到离线 pytest，`.json` 至少需要一个用例修订。

删除脚本时调用 `test_repository_script_archive`，传入 `repository_id`、`path` 和 `data.expected_revision`。默认列表隐藏已归档脚本。需要核对时可用 `include_archived=true` 列出，或按 `revision` 读取归档前的源码。

在工作台点击脚本路径，可按修订查看源码。外部 Codex 用 `test_repository_script_history` 读取修订号、摘要和执行方式。还有更早的记录时，将返回的 `next_before` 传给下一次查询的 `before`。用例编辑者可选择「恢复为新修订」，或在 MCP 恢复工具中传入 `data.revision` 和 `data.expected_revision`。前者是要恢复的历史修订，后者是已看到的 `current_revision`。恢复会发布新修订并重新启用脚本，继承该历史版本的源码、执行方式和业务用例断言。要运行恢复后的脚本，在工作流中选用这次发布的修订。

保存返回 `script_id`、`script_revision` 和 SHA-256。创建工作流时，`targets` 中每条任务填写仓库所属 `environment_id`、返回的 `script_id` 和 `script_revision`（字段名 `revision`），另传 `name` 和 `request_id`。手动启动时使用新的 `request_id`，可附 `ref` 和 `commit_sha`。重跑继承冻结的脚本修订和 Git 来源并记录原批次 ID。仓库由平台持久化脚本内容。

在工作台点击「编辑工作流」，可以保留已选修订或改用脚本的最新修订。外部 Codex 可调用 `test_workflow_update(workflow_id, data)`，传入 `name`、完整的 `targets` 和 `test_workflow_list` 返回的当前修订号 `expected_revision`。保存后工作流 ID 保持一致，新触发批次使用新定义，历史批次和重跑使用原工作流修订与原脚本。工作流历史显示每个批次的 `workflow_revision`。

原批次结束后，可以在工作流历史选择「重跑全部」或「仅重跑未通过任务」。外部 Codex 可调用 `test_workflow_rerun(workflow_id, batch_id, data)`，传入新的 `request_id`，并用 `scope: "unsuccessful"` 只选择未通过任务。省略 `scope` 时重跑全部。重跑生成独立批次，返回 `rerun_of` 和 `rerun_scope`，结论按该批次实际执行的任务计算。

纯离线 pytest 工作流可由批次发起人或环境用例编辑者点击「取消运行」，也可调用 `test_workflow_cancel(workflow_id, batch_id)`。排队任务立即归档为「已取消」，在途任务先显示「取消中」，待 Runner 停止执行并确认清理后归档。租约到期仍无回执时，报告记录 `pytest_cancellation_unconfirmed`。已完成任务保留原结果。

不关联 Odoo 用例的 `.py` 脚本进入离线 pytest 队列。在能运行 Linux Docker 容器的主机上启动专用 pytest Runner，为它配置中心 `DYBOT_DATABASE_URL` 和 `DYBOT_REPOSITORY_PYTEST_IMAGE`。后者为预装 pytest 且已拉取到本机的 Linux 镜像摘要（`IMAGE@sha256:...`）。用 `DYBOT_RUNNER_ID` 登记运行时间线所显示的主机标识。

通过 Compose 部署中心服务时，加载 `compose.pytest.yaml`，为同一台主机上的专用 Runner 开放本机数据库端口。把 Runner 的 `DYBOT_DATABASE_URL` 指向 `postgresql+psycopg://dybot:<数据库密码>@127.0.0.1:15432/dybot`，密码取自 Compose 的 `DYBOT_DB_PASSWORD`。可用 `DYBOT_PYTEST_DB_PORT` 覆盖端口，并同步修改连接串。将镜像摘要填入 `.env` 的 `DYBOT_REPOSITORY_PYTEST_IMAGE`。专用 Runner 会从 `.env` 读取内网 Webhook 白名单。

```sh
docker compose -f compose.yaml -f compose.pytest.yaml up -d --build
uv run --locked --env-file .env python -m dybot.runtime.runner --repository-pytest
```

Runner 核对源码摘要，在断网、低权限、只读的容器内执行。工作台「用例与单测」和 MCP `test_report_get` 的 `result.pytest_tests` 展示具体用例与判定。运行制品提供日志、原生 `pytest.junit.xml` 和包含镜像及脚本摘要、退出码的 `pytest.receipt.json`。跳过的用例会使批次保持未通过。带 `cases` 的业务脚本沿用可信执行与独立取证流程。 [架构评估](docs/testbot-architecture-assessment.md)

#### 原生定时巡检、CI 触发令牌与质量门禁

Testbot 内置面向 Odoo 的无公网依赖轻量 CI 内核，无需绑定外部 GitHub：

1. **原生定时巡检（防重叠调度）**：在工作台「新建 / 编辑工作流」或 MCP `test_workflow_create` / `test_workflow_update` 中设置 `schedule_interval_seconds`（300–604800 秒，仅允许绑定自动化的只读检查或离线 pytest 脚本）。默认由 API 调度器每 30 秒检查并派发到期任务，Runner 负责执行。通过 Compose 启动时，将 `DYBOT_TESTBOT_SCHEDULER_INTERVAL` 设为 `0` 可让 Runner 接管派发。单独启动普通 Runner 时，可为该进程设置 `0` 来启用派发。使用 `run-scheduler` 独立调度时，为 API 进程设置 `0`，Runner 采用默认值。若该工作流仍有在途或待核对批次，调度器自动跳过本次窗口并推进 `next_run_at`，避免慢任务堆积重叠。
2. **一键同步最新脚本修订**：仓库脚本推进到新修订后，可在工作台点击「同步最新脚本修订」或调用 MCP `test_workflow_sync_targets(workflow_id, {expected_revision})`，按乐观锁原子升级工作流目标版本。
3. **平台无关的 CI 触发令牌（适配内网 Git `post-receive` / Gitea / GitLab / 发布脚本）**：环境用例编辑者可在工作台签发/轮换令牌，或通过 CLI 管理：

```sh
uv run --locked python -m dybot.testbot.admin rotate-workflow-token alice WORKFLOW_ID
uv run --locked python -m dybot.testbot.admin trigger-workflow \
  https://dybot.example.internal WORKFLOW_ID DYBOT_CI_TOKEN \
  --request-id deploy-20261201 --ref refs/heads/main --commit-sha 0123456789abcdef0123456789abcdef01234567 --reason deploy-gate
uv run --locked python -m dybot.testbot.admin revoke-workflow-token alice WORKFLOW_ID
```

服务端仅存储 `dyci_...` 令牌的 SHA-256 摘要，触发时复核仓库启用状态与工作流所有者的编辑权限；同一 `request_id` 重试幂等返回原批次。

4. **同步部署质量门禁（`wait-batch`）**：发布脚本可在触发后阻塞等待批次结束。仅当全部任务通过且无待处理证据缺口时返回退出码 `0`，未通过、已取消或超时返回退出码 `2`：

```sh
uv run --locked python -m dybot.testbot.admin wait-batch alice BATCH_ID --timeout 300
```

### 由 Runner 执行只读 Odoo 检查

在部署端登记内置修订后，在「测试中心」里选择获授权的环境，提交脚本 `odoo-readonly-check`、修订 `r1`。

```sh
uv run --locked python -m dybot.testbot.admin register-odoo-check
uv run --locked python -m dybot.runtime.runner
```

Runner 使用该环境配置的 Odoo HTTPS 基础地址，通过 `/jsonrpc` 认证并调用模型方法。检查验证只读账号可以读到自己的用户记录，结果自动归档为 HTML 和 JUnit。只读 Odoo 队列领取显式登记的内置修订。其余业务脚本可通过可信执行入口导入结果。
