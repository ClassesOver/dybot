# dybot 投产验收记录

本机 UI 生产构建复验（2026-12-01）：`npm --prefix web run build` 中 TypeScript 检查和 Vite 构建零告警通过。通过 `web/vite.config.ts` 按严格无环拓扑分离底层依赖，并将参考 ThoroTest 交互重构的四视图 Testbot 工作台（质量总览、用例库与脚本、测试仓库与原生 CI 执行池、执行与追踪，含待处理项一键下钻及结构化文本制品纯文本预览）、审批画布（`wkfbot`）及插件研发工作台（`plugin-workbench`）均改为 `React.lazy` 按需加载后，首屏应用壳层 `index-*.js` 降至 14.07 kB（gzip 6.04 kB），`testbot-*.js` 独立 chunk 为 66.08 kB（gzip 19.80 kB），`wkfbot-*.js` 为 33.88 kB，`plugin-workbench-*.js` 为 34.14 kB，全部 vendor chunk 控制在 461 kB 以内且无循环分包或 500 kB 超限提示。

A01 本机启动烟测（2026-11-30）：在临时 SQLite 库升级到最新迁移后，启动 Uvicorn 应用并通过 HTTP 获取 OpenAPI 与 `/api/health`（`200 {"status": "ok"}`）；MCP Streamable HTTP `initialize` 返回 200 和协议版本 `2025-11-25`。使用同一数据库配置执行 `python -m dybot.runtime.runner --once` 正常退出。该烟测验证本机启动链路，不替代 PostgreSQL 正式部署和 Linux 服务管理验收。

A01 PostgreSQL 迁移复验（2026-12-01）：在本机 PostgreSQL 17.12 临时实例及容器化 PostgreSQL 16 创建空库，执行 Alembic 升级至 `head`（`0054_testbot_native_ci`）并运行 `alembic check`，均通过；并发 Runner 领取、批次幂等、制品回读、写槽互斥与工作流取消/对账全链路追踪回归均通过；测试库已删除，临时实例已停止。

全量回归复验（2026-12-01）：设置 `DYBOT_DOCKER_PYTEST_IMAGE=research-lab@sha256:59369a89263f3ce5a65c429823d35feae2cd2152c6f19bb43de222cc394bd646` 后执行 `uv run --locked --extra testbot python -m pytest -q`，结果为 **103 passed、0 skipped**（已移除 `github_push` 耦合，覆盖原生定时巡检防重叠、平台无关 `dyci_` 触发令牌与 `wait-batch` 部署门禁、一键同步脚本修订、Runner 执行池观测、真实 Linux 容器离线 pytest、独立 HTTPS Runner、CLI 写入失联 RPC 留痕、中心恢复核对仓库脚本摘要校验及插件候选包沙箱执行）。仅有 Starlette/httpx 对测试客户端的弃用提示。

Linux Docker 目标拓扑与故障注入复验（2026-11-30）：在 Docker Engine `29.9.3 (linux/amd64)` 隔离网络中拉起 `postgres:16`、真实 `odoo:12.0-apm2`（挂载 `code/dy-odoo` 零源码修改初始化 `base,web`）、TLS `nginx:1.27-alpine`、只读非 root `dybot-api`（`uid=10001`, `cap-drop=ALL`）与独立 `dybot-runner`，完成 Web/MCP 提交、真实 Odoo HTTPS JSON-RPC（`res.users:2`）、Nginx 日志 W3C `traceparent` 互链、HTML/JUnit 报告 SHA-256 核验、Runner 崩溃租约回收、断网与 `reconciling` 写槽保持、账号撤权拦截、Odoo 身份不符拦截；容器与网络已全部清理。该复验覆盖目标 Linux 容器拓扑与故障语义，不替代客户正式生产服务器现场签署。

**当前结论：现场环境尚未就绪，A01–A16 待现场验收。** 本页的开发验证使用临时 PostgreSQL、SQLite、Chromium 和模拟 Odoo 响应。正式验收的输入、步骤和放行依据见[实施计划](superpowers/plans/2026-11-27-dybot.md)。

Testbot 仓库与原生 CI 本机复验（2026-12-01）。容器化 PostgreSQL 16 与 SQLite 升级至 `0054_testbot_native_ci` 并通过 `alembic check`。独立 Streamable HTTP MCP 客户端经 HTTPS 发现工具、写入并读取脚本。已移除公网 `github_push` 耦合，切换为原生定时巡检（在途防重叠）、平台无关 `dyci_` 触发令牌（仅存 SHA-256 摘要，并发重复触发幂等，错误令牌或撤权返回 401）、一键乐观锁同步最新脚本修订以及 `wait-batch` 同步部署门禁。浏览器在 Compose TLS 栈中完成仓库执行池、触发令牌状态、定时周期、CI 令牌来源标识、失败项一键下钻与回执纯文本预览校验。现场内网 Git 钩子、正式 TLS 和独立主机专用 Runner 仍待客户环境复验。 [架构评估](testbot-architecture-assessment.md#测试仓库外部-codex-与-ci)

外部 Codex 脚本管理复验（2026-11-30）。Codex CLI 0.172.0 通过本机 HTTPS MCP 发现测试仓库工具，在环境绑定内用个人令牌完成脚本创建、读取、更新、归档，核对源码和 SHA-256。只更新源码保留原用例修订和断言。验证旧修订仍可读，过期写入、只读账号归档、跨环境读取及令牌撤销后的请求被拒绝。同一客户端触发的批次 `9c9feef7c9d346a4a4b8ffe9ec2d2e7e` 由独立 Runner 在 Linux Docker 执行固定的 pytest 修订，客户端回读的报告与批次均通过。 [接入与操作](../README.md#测试仓库与工作流)

原生 CI 触发令牌与定时巡检复验（2026-12-01）。Compose TLS 栈签发 `dyci_` 令牌并触发固定脚本修订工作流，重复请求返回同一批次，不同元数据冲突返回 409，吊销令牌或撤销用例编辑权后返回 401；在途批次存在时定时巡检自动跳过重叠窗口；`wait-batch` 对通过批次退出码为 `0`、未通过批次退出码为 `2`。 [部署说明](../README.md#原生定时巡检ci-触发令牌与质量门禁)

仓库 pytest HTTPS Runner 复验。本机 Compose 未发布 PostgreSQL 或 API 端口，经 TLS 代理使用 MCP 提交批次 `f4bbccd8431f40038395a963d209ee24`。旧机器领取后撤权，旧令牌领取和回传均被拒绝。同环境备用 Runner 通过 HTTPS 接管并在 Linux Docker 运行 `8d8b9b5cbbda4226869d3b55c86a894d`，验证断网、非 root 和凭据隔离。另一环境仍排队。API 重启后，Web 与 MCP 报告一致，5 份制品摘要匹配原值。独立物理主机和正式证书仍待现场验证。 [部署说明](../README.md#独立主机的仓库-pytest-runner)

在途回执恢复复验。本机停止 HTTPS API 后，Linux Docker pytest 完成运行 `3d63908b23e248438e3e7ffd1c165ca3`。原 Runner 在 API 重启后成功重传同一回执，中心只记录一次领取、一次归档，5 份制品的 SHA-256 均匹配。补充回归验证 503、确认响应丢失、终止重试及持续 Runner 恢复领取。 [架构评估](testbot-architecture-assessment.md#验证清单)

A04/A05/A10 Linux 容器复验（2026-11-30）。在隔离的 PostgreSQL 16 与 Odoo 12 上以 Playwright 确认报价，由独立只读账号回读订单。预期 200 通过，预期 201 报实际 200，缺证据判为未验证。真实确认后退出的批次 `623efbd734d64d83b8a97fd05a19c09f` 进入待核对，同库另一环境无法领取写入。对账找到唯一已确认订单，归档 HTML/JUnit 并释放占用，旧代次补传重试只保留一份制品和一条归档事件。对照 Web/MCP 核对报告权限与摘要。现场业务库和正式 Runner 仍待验收。 [架构评估及批次明细](testbot-architecture-assessment.md#验证清单)

A01/A05 Compose 与仓库 CI 复验（2026-11-30）。从 `uv.lock` 构建镜像并启动 PostgreSQL 16、迁移、API 和中心 Runner。独立 MCP 客户端经 TLS 提交仓库脚本，宿主机专用 Runner 在 Linux 容器执行。运行 `6e5c6cc247a04e60b5a8a74bdf2a51f8` 的结果在 Web/MCP 一致。重启 API 和中心 Runner 后，重新下载 5 份制品并核对摘要，包含实际镜像、脚本摘要和退出码的 pytest 回执。现场 TLS、独立主机登记与撤权仍待验收。 [架构评估](testbot-architecture-assessment.md#验证清单)

A01/A05 独立只读 Runner 复验（2026-11-30）。通过独立 Docker 网络和 TLS 代理运行机器客户端，中心 PostgreSQL 未发布端口。`office-a` 领取获分配环境的 Testbot 检查，对 Odoo JSON-RPC 测试夹具认证并回传。Web 与 MCP 回读报告一致，归档文件摘要匹配。撤权后同一机器的下一次领取为 401。到期接管和旧租约拒绝由接口回归验证。覆盖 Testbot 内置只读检查，客户独立主机与 Odoo 环境仍待现场验收。 [架构评估](testbot-architecture-assessment.md#验证清单)

A01/A05/A10 真实 Odoo 独立 Runner 复验（2026-11-30）。隔离的真实 Odoo 12 双库、中心服务和 Runner 位于三个 Docker 网络。批次 `a6cfc4518b244586a158819c14df037a` 中 A 通过，B 登录失败。Playwright 在工作台核对「未全部通过」及 `authentication_failed`，下载 B 的 JUnit 并验证摘要 `b631948616c087870b4194f2a9395ef7a3d849bb68cc21119b186c39b6c28bd2`。在途运行 `be5c6ceb61d44f2881eb1b2bf41a3376` 撤权后拒绝旧机器领取和回传，由同环境备用机器接管。专项回归验证完成回执重传和在途绑定停用。 [作业及拓扑](testbot-architecture-assessment.md#验证清单)

| 验收项 | 已有开发证据 | 待交付与现场验证 |
| --- | --- | --- |
| A01 部署与框架 | SQLite 空库及含历史插件端点记录的数据库均可升级到唯一迁移头 `0054_testbot_native_ci`，`alembic check` 未发现 ORM 与迁移差异。SQLite、容器化 PostgreSQL 16 和临时 PostgreSQL 17.12 均执行了空库迁移及 MCP 端到端回归后的 `alembic check`。Web/MCP 同一运行、只读检查队列、缺凭据诊断均有回归。自动化接口回归验证备份和 Trace 的机器凭据按登记范围授权，撤权后的下一次请求被拒绝，并保留确认进度和已收历史。 | PostgreSQL 正式库迁移、现场 TLS、真实 Odoo RPC、独立主机的 Runner 登记与撤权演练。 |
| A02 身份与隔离 | 未获授权的环境、运行和运行制品被拒绝，撤销令牌及停用账号后访问失效。记忆 API 回归验证同一用户在同一 Odoo 环境访问两个项目范围时，即使使用相同文件名也各自读取独立版本，只有项目 A 权限的成员不能读取项目 B。答卷回归验证同一用户可访问两个项目但不能把 A 的附件引用写进 B 的答卷，只有 A 权限的另一个成员不能读 A 的答卷。数据工具 MCP 可通过 `/mcp?data_scope_id=...` 固定到已授权范围；未固定范围时数据工具调用被拒绝，答卷读取与保存、工作簿暂存和项目记忆工具也拒绝切换范围，未获授权的范围在连接时返回 404。 | 多个正式业务项目与原生插件会话固定范围的现场联调，跨环境数据及制品隔离。 |
| A03 多环境与 MCP | 目录按授权过滤，绑定拒绝跨环境读取和提交，停用后拒绝访问，另一环境绑定仍可用。回归验证内置连接检查和 Testbot 内置只读检查在提交时固定绑定修订。修订变更后，旧任务标记为未执行，Testbot 的 HTML 和 JUnit 报告保留冲突诊断，新修订下提交的任务可正常执行。分类移动与绑定 ID 保留已演练。回环上游实测端点及令牌引用轮换保留绑定 ID、递增修订、拒绝过期修订更新，并使旧会话失效、新会话路由到新端点。工具及资源采集回环已在 SQLite 和临时 PostgreSQL 17.12 验证，含项目撤权过滤、已发布插件 v1/v2 的对应工具及资源端点、制品字段筛选和旧队列冲突。撤销项目权限后，插件运行和对应工具、资源制品均不可读取。Playwright 实际打开 MCP 管理页并展开绑定，核对调用记录读取、修订/插件版本、工具名及耗时显示。延迟响应体的回环测试确认耗时覆盖完整响应流。当前账号只能查看自己的脱敏记录；网关对旧会话和停用绑定的本地拒绝也会留痕。注入审计数据库写入失败时，上游工具响应仍正常返回，服务端只记录不含请求内容的审计错误。 | 绑定工具契约变更后的正式环境联调、三个业务入口联调。 |
| A04 业务回归 | Chromium 验证工作台用例导入和行级冲突。MCP 可读取指定用例的环境上下文和匹配脚本，登记脚本时冻结指定修订断言。接口测试覆盖未授权环境、跨环境绑定与历史修订匹配。报价包可创建报价、录入明细、核验及确认。离线 pytest 入口已通过模拟验证。 2026-11-29 本机 Odoo 12/PostgreSQL 17.12 独立库安装 sale 后，录入两行无税商品并在页面确认；独立 SQL 回读 SO003 状态 sale、未税及总额 200.00、税额 0.00，两行各 1 件且单价 100.00。 真实 Odoo XML-RPC 再次读取订单及两行，用户、状态、税额、数量和金额均与页面及数据库回读一致。`code/` 下的 `dy_odoo` 与 `dy_base` 已核验与原始 `code.zip` 逐字节一致、零源码侵入。 本次页面验证使用 Python 3.10，因为此 Odoo 分支的 QWeb 实现调用 `ast.unparse`。 同一报价包已在本机隔离克隆运行并归档，详见下文。 | 正式环境 Runner 联调。Linux 报价业务包复验见上文。 |
| A05 调度与报告 | 环境检查队列双 Runner 抢领仅一个成功。授权批次、冻结脚本修订、幂等重试和绑定范围已验证。可信导入按环境归档 HTML/JUnit，归档故障回滚。可信 Playwright 脚本按运行加载登记的角色与公司。SQLite 和本机 PostgreSQL 17.12 验证同一物理库的两个环境别名并发领取时只有一个成功，重连后占用仍在，旧令牌无法释放新占用；持有写槽时无令牌或未启动的尝试不能完成归档。 | 业务脚本 Runner 接入预检与占用的现场验证、正式 PostgreSQL 环境复验、真实 Odoo 和浏览器取证。 |
| A07 审批边界 | 本地推演覆盖金额阈值、同意、驳回、缺字段、待决定和空审批组。`workflow_catalog` 与 `/api/environments/{environment_id}/workflow-catalog` 按环境授权返回已登记审批模型、字段映射、角色映射及发布账号配置状态（脱敏不含凭据）。发布采用零自定义 Odoo 模块、零源码侵入方案：中心库 `approval_publications` 管理版本与快照映射，经标准 `/jsonrpc` 写入原生 `hrp.base.wkf`、`hrp.base.wkf.condition.line` 等模型，回归覆盖静态角色复制、原生条件行生成、建图中途异常清理、激活后断连恢复、版本切换停启与非受管工作流拦截。 | 正式业务库的模型、授权、只读契约以及原生发布切换的现场验证。 |
| A08 画布与 AI | 工作台支持按稳定 ID 比较修订、同样例双版本试跑和历史恢复。Windows 已构建固定版本的上游画布与 draw.io v32.0.2。Chromium 拦截外网时验证拖动回读、画布选区交给 MCP、金额门槛更新后连线标签自动刷新，以及恢复历史后的画布回读。样例金额 9,999、10,000、20,000 的双版本试跑中，仅 10,000 改走默认出口。接口测试覆盖权限、连线完整性、旧修订冲突和请求重试。 | 现场环境复验及已发布快照关联验证。 |
| A09 多人协作 | 审批草稿按环境授予读写权限，两个编辑者并发保存时仅一人生成新修订，过期保存返回当前修订。该双编辑者争用回归已在临时 PostgreSQL 17.12 实际运行通过。旧修订可读取和试跑，MCP 绑定拦截跨环境访问。Web 环境检查验证甲、乙使用相同请求 ID 时分别取得自己的运行记录，重试各自返回原记录。发布状态和提交接口单独检查发布授权。Chromium 使用模拟响应验证发布确认与超时原请求重试。API 回归模拟 Odoo 已提交后响应丢失，按原请求重试及用另一请求编号再次发布同一修订都返回同一快照；不同的新修订使用过期生效版本仍冲突。 | Odoo 目标端事务和真实快照去重、用例协作与历史报告。 |
| A10 失败可判读 | 可信 Playwright 写入会话会自动续期，会话异常或续期失败时尝试标记待核对。心跳到期后，中心 Runner 自动标记待核对并保留占用。可信主机可按原库参考查单，并将迟到证据补传到原代次。模拟回归覆盖续期、异常、证据隔离以及对账归档后释放占用。报告核心覆盖零用例、缺证据和清理失败。HTML 和 JUnit 回归确认零收集与报告待归档均标记为未通过，JUnit 包含对应环境错误。Chrome 使用模拟批次响应核对工作台的待核对、报告待归档、未收集到用例和对应运行诊断，混合批次未显示「全部通过」。 | 在客户环境复验 Odoo 写入失联、迟到证据。 |
| A11 插件 HTTP MCP | dybot 可按账号和环境绑定私有上游。使用回环 Streamable HTTP 服务验证初始化、发现和调用 `dy_session_initialize`、保留上游 `-32602`、关闭会话、隔离令牌与隐藏其他账号的私有端点。回归还验证撤销令牌、撤销环境授权和停用绑定后，已有会话的后续调用均被拒绝。 | `dy_superpowers` 原仓 HTTP 迁移、真实工具和 Trace、Runner 专用工作区与授权调试、中心数据写入隔离。 |
| A12 调研模板 ORM | 中心模板服务可从结构化定义生成、预览和发布空白 Excel、运行 JSON 与指引。工作台可新建和编辑题目、附件页及字段顺序和必填规则，预览、发布修订并按独立项目和环境授权启用。SQLite 回归覆盖编辑、生成、修订冲突、越权和环境隔离。Chromium 实际操作覆盖创建、预览、发布、启用、改题、调列、必填规则、历史 Excel 读取，以及桌面编辑器缩至 390 像素视口时无页面横向溢出。Web 下载与 MCP 资源读取按环境授权。 | `code` 和 `code.zip` 中目前只有 Odoo 自带的两个测试 `.xlsx` 文件，未发现 `dy_superpowers` 源码及三份正式调研模板原件。逐字节复刻、插件兼容性、已有调研绑定及旧答卷回填仍待提供正式输入后验收。 扩展搜索桌面归档与 Codex skills 目录，发现的“第一类/第二类/第三类”工作簿均为单表驳回记录导出，不是计划列出的费用与总账基准模板。 |
| A13 答卷、记忆与恢复 | 同一答卷范围拒绝引用其他范围的附件。两个项目使用相同附件名时，各自授权的成员只能把本项目制品存入答卷，未获项目 A 权限的成员无法读其答卷。中心工作簿回填保留原题目及附件引用。工作台提供「调研答卷」「项目记忆」「同步与恢复」视图，支持按已授权范围查看答卷列表与逐题历史对比、记忆版本对比、备份序号进度及签名备份恢复预览确认。回归验证导出登记丢失后拒绝上传暂存，从签名备份恢复登记后原回填件可正常暂存和确认。Runner 可验签续传；答卷与记忆混合批量恢复测试在第二条备份入队时注入异常，确认业务修订和备份事件均整批回滚，成功重试新增两条事件，重复确认不再新增修订或备份。另有撤权、坏签名、附件损坏和并发修改覆盖。 | 插件原生工作区文件生成、独立主机传输、旧版原生工作簿回填及完整工作区恢复联调。 |
| A14 远程 Trace | Runner 可按登记来源和字节游标上报允许的 JSONL 元数据。工作台提供「插件 Trace」视图及 `/api/trace-sources` 按授权范围列出采集来源、游标与文件缺失警告，并检索事件时间线。回归覆盖确认丢失、相同 Trace ID 的项目隔离、正文排除以及 Web 和 MCP 查询一致。自动轮转模式用真实文件重命名验证旧代次续传、新代次独立游标和已知文件消失后的缺口标记。 | 真实插件日志和保留策略联调，无日期旧日志及 .1 在插件原生读取与清理中的验证。 |
| A15 编辑、测试与版控 | 可从 Git 提交或发布版创建草稿并比较差异，`plugin_list`、`plugin_version_list` 与 `/api/plugin-scopes/{scope_id}/versions` 按授权范围返回项目、Git 基准、草稿与发布记录。发布要求与候选摘要匹配的 pytest 报告及六项发布检查。回归覆盖失败、缺项、跳过和摘要不匹配时的发布拒绝。在本地 Chromium 的桌面及手机宽度验证草稿页的检查状态和 JUnit 下载。隔离 Runner 已做模拟回归。回环 MCP 验证新会话切换及回退、旧会话固定端点和撤权拒绝。Codex CLI 0.172.0 在临时市场实际安装测试插件并核验文件。 | Linux Docker 实测、在真实插件原仓执行六项检查、正式插件部署及受管宿主联调。 |
| A16 恢复与追溯 | 本机验证中心 PostgreSQL 自定义格式转储、清单指纹核对（含制品、记忆及仓库测试脚本源码 SHA-256 逐行复算，以及副本、写槽与在途/取消中测试租约列出）和二进制制品回读。已安装业务模块的 Odoo 12 样本库也完成自定义格式转储及恢复，关键模块状态与表行数匹配，恢复库成功加载 Odoo 注册表。 | 独立故障域、正式中心库和 Odoo 发布快照、现场制品与 filestore、在途作业核对及 RTO/RPO。 |

2026-11-27 本机中心库演练使用两个 PostgreSQL 14.25 临时实例、14.9 客户端工具及迁移 `0035_runner_revocation`。转储大小为 126,874 字节。源实例停止后，`pg_restore --exit-on-error` 用时 0.55 秒，从开始还原到清单核对和五项应用读取通过用时 0.98 秒。备份后未产生新的测试写入，本次计时覆盖本机样本恢复与回读。现场证据应记录发布版本、环境、执行人、结果及证据位置。开发验证入口见[启动与测试说明](../README.md)。

A03 回环上游验证私有绑定可以通过真实 MCP 握手、分页 `tools/list` 和 `resources/list` 固定工具与资源契约。工具参数类型改变或资源清单改变后，刷新递增修订并使旧会话失效。任务提交固定绑定修订和对应摘要，Runner 在同一上游会话重新发现契约。回归覆盖工具执行、精确资源 URI 的 `resources/read`、顶层标量字段筛选、非授权 URI、撤权、端点轮换、未刷新的实时 Schema 变化及执行租约过期。二进制、多段及非 JSON 资源被拒绝。制品在同环境内按提交账号隔离。已发布插件按版本端点登记契约和字段授权。回环测试使用相同 Schema 的 v1 和 v2 验证切换和回退均会拒绝旧队列项，新选择使用对应端点。撤销项目权限后，旧任务无法查询、重放或下载制品。正式环境联调待完成。

A05/A10 补充回归在 SQLite 和本机 PostgreSQL 17.12 覆盖写尝试启动后停用发起账号。正式归档被拒绝，运行仍等待结果且未生成报告。原写槽保留至心跳到期，过期处理将运行转入待核对，原尝试仍可补传证据。按需将 `DYBOT_WRITE_SLOT_TEST_DATABASE_URL` 指向空的 PostgreSQL 测试库，运行 `tests/test_testbot_browser.py::test_verified_run_page_uses_role_from_run_environment` 复验。

A04 业务包本机联调使用 Windows、Chromium 和 Odoo 12/PostgreSQL 17.12 临时克隆。克隆补齐 filestore 后，经回环 HTTPS 运行同一份固定摘要的报价包。执行器创建报价、录入数量 2 和单价 100 的无税明细并在页面确认。修订 r1 预期 200，运行 `dfed220c8de549fd8d070285ef0e2a6f` 通过。修订 r2 预期 201，运行 `73d9366622a6405787035511edbf8d6d` 判为 `business_failure`，独立 XML-RPC 证据显示实际金额 200，状态和单据引用断言通过。两次运行均已归档 HTML 与 JUnit。仅提交完成状态且缺少金额证据的运行 `76b60acf769c4e44bbce2ff5512faaa0` 归档为 `unverified`。中心报告保存在本机临时目录 `dybot-a04-evidence-h_8dyiib` 的 `center.sqlite` 中。Chromium 使用临时自签名证书并在该进程内忽略证书错误。临时服务已停机，克隆数据库与 filestore 待回收。后续 Linux Docker 复验见上文。正式环境 Runner 联调仍待验收。

A09 本机并发发布使用 Odoo 12/PostgreSQL 17.12 隔离副本和已安装的 `hrp.base.wkf.task` 模型。两个独立事务通过 Odoo 模型服务入口，以不同请求 ID 发布同一工作流的修订 1。Odoo 记录一次 `SERIALIZATION_FAILURE` 并自动重试，两次请求均返回快照 8。独立 SQL 回读确认工作流 `e4d4d10a2e67489b84258ed85984f72c` 仅有一条发布记录，且快照已生效。这次演练直接调用模型服务，正式 HTTP 发布链路和业务库仍待现场验证。

A16 本机 PostgreSQL 17.12 中心库自定义格式转储恢复后，清单核对的 78 个索引均匹配。在隔离恢复库删除 `ix_runs_status` 后，各表指纹保持一致，比较命令报告 `postgres_indexes` 差异。旧清单仍按原字段核对。

A05/A10 本机通过工作台 API 提交批次 `8bf03d54871641c0a3e14233a4b66c9c`，相同请求重试返回原批次。两个环境配置指向同一个隔离 Odoo 12 库，分别使用有效销售账号和不存在的测试账号。内置 Runner 经回环 HTTPS 执行真实 XML-RPC，A 的身份断言通过，B 归档为 `execution_error`，诊断为 `authentication_failed`。批次 API 保留两项结果且 `all_passed=false`。授权账号回读四份报告，B 的 HTML 和 JUnit 均保留诊断，JUnit 含错误条目。报告和批次响应保存在本机临时目录 `dybot-a05-mixed-ep32jlko`。两套正式环境和现场工作台复验仍待完成。

A05/A10 使用上述真实批次的中心库副本和重新构建的前端复验工作台。Chrome 通过本机应用登录并查询批次，A 显示「通过」，B 显示「执行失败」及 `authentication_failed`，批次显示「未全部通过」。从两条运行分别下载 HTML 和 JUnit，共四份文件，均与中心归档逐字节一致。截图和下载件保存在本机临时目录 `dybot-a05-browser-fmica3gl`。

A01/A04/A05 共用的 Odoo 客户端已切换到 HTTPS `/jsonrpc`。在本机隔离的 Odoo 12 上，销售账号通过身份检查并回读到 `SO003` 的 `sale` 状态和未税金额 200，错误账号返回 `authentication_failed`。传输层回归覆盖响应 ID 校验及关闭重试后的写请求单次提交。

A14 回归模拟中心已登记日志代次、确认响应丢失且文件在下次扫描前移出日志目录。Runner 复用原代次 ID 补取中心来源 ID，中心显示从字节 0 开始的缺口。文件重新出现后沿用同一来源开始上传并清除缺口，后续轮转保留已提交的字节游标。

补充验证：A14 使用临时 SQLite 中心库启动独立 Uvicorn 服务，由 HTTPX Runner 客户端读取 JSONL 并向真实本机 HTTP 端点回传。重复同步保持游标不变且不重复记录事件；接收事件保留错误码并排除日志正文。中心读取通过授权的数据服务完成，Runner 机器令牌不能访问用户查询端点。

A16 恢复核对输出增加审批流程的 Odoo 模型名，便于按环境回查目标库发布状态。SQLite 备份恢复回归验证新旧清单都能比较，目标模型变化会触发差异，旧清单的比较输出也会列出恢复库当前的模型名。

A13 本机签名备份回归验证带附件的答卷与项目记忆可批量恢复为新修订。恢复后可按原附件 ID 下载相同字节。重试恢复确认及重放恢复前已提交的答卷和记忆请求均返回各自的原回执，当前修订继续指向恢复后的版本，备份事件只增加本次恢复对应的两条记录。

A13 同一批量恢复回归已在空的 PostgreSQL 17.12 临时库复验通过。第二条备份事件入队时注入异常，答卷、记忆和备份事件均整批回滚。成功重试后原附件可读，恢复确认和历史提交的重放均返回原回执。复验时将 `DYBOT_WORKSPACE_RESTORE_TEST_DATABASE_URL` 指向空的 PostgreSQL 测试库，再执行 `uv run --locked python -m pytest -q tests/test_workspace_backups.py::test_batch_restore_is_atomic_and_confirmation_replays`。

补充验证：A13 备份 Runner 的 `/api/workspace-backups` 附件下载、签名校验、本地原子写入、确认重试及确认进度，已通过 PostgreSQL 17.12 临时库和 FastAPI HTTP 客户端闭环回归。执行 `tests/test_workspace_backups.py::test_backup_retries_after_local_commit_and_checks_runner_scope`，结果为 1 passed。另在临时 SQLite 数据库上启动独立 Uvicorn 服务，由独立 HTTPX 客户端运行 Runner 同步函数，核对签名条目、下载附件字节、本地文件和服务端 ack=1。前者验证 PostgreSQL HTTP 路由，后者验证真实本机网络往返；均不代表独立主机部署或现场网络验收。

A13 工作簿传输补充验证：独立 Uvicorn 服务上通过 HTTP 导出答卷工作簿、上传填写后的工作簿制品并下载回读，字节完全一致。随后将上传件暂存为草稿，答卷值从 10 更新为 42。此项验证中心 HTTP 文件端点和暂存服务，不覆盖插件原生工作区文件格式或旧版工作簿兼容性。

## Odoo 审批模型源码核对

本地 `code/dy-odoo/odoo/release.py` 的 `version_info` 为 12.0。审批实现位于 `code/dy-base-dev/dy_base/models/workflow.py`。

- `hrp.base.wkf` 通过 `model` 关联业务模型，活动通过 `wkf_id` 归属流程，连线通过 `from_activity_id` 和 `to_activity_id` 关联活动。活动可使用 `wkf_role_id` 引用审批角色。角色可引用员工，也支持执行动态规则，现场只读推演需明确可用的角色类型。
- `out_transition_next` 先按审批信号和连线 domain 筛选，再按 `sequence` 升序检查条件，取第一条满足的连线。适配时需核对默认出口的顺序和审批信号。
- `init_workflow` 创建实例时写入 `wkf_id`，并更新业务单据的提交信息。运行中的实例仍会读取活动及连线。发布需要为新修订建立独立的目标定义，并验证新实例选择该定义、旧实例仍沿用原来的活动和连线。
- `dy_base_data.xml` 为活动类型和审批信号登记稳定代码。活动包括 `wkf_activity_start`、`wkf_activity_approve`、`wkf_activity_done`，信号包括 `wkf_signal_approve` 和 `wkf_signal_refuse`。`hrp.base.wkf.role.value_type` 明确提供 `static`、`dynamic` 和 `python`，当前发布适配器限定到含员工的静态角色与上述代码。

A16 中心库自定义格式恢复补充（2026-11-29）。在 PostgreSQL 17.12 临时实例中，按 Alembic 最新迁移创建中心库，写入合成用户、环境授权和已完成运行记录，用 PostgreSQL 17.6 `pg_dump -Fc` 生成 134,038 字节归档并恢复到新数据库。恢复库通过 `audit-center-recovery --compare` 与恢复前清单比对，结果为 `matches: true`，差异为空。该项只验证本机中心库结构和样本数据，不覆盖独立故障域、现场制品或 RTO/RPO。
补充验证：在中心库加入 18 字节二进制运行制品后重新转储和恢复，`audit-center-recovery --compare` 仍返回 `matches: true` 且差异为空；恢复库经 ArtifactService 读取出的二进制内容、大小及 SHA-256 与上传值一致。
