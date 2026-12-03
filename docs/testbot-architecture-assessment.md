# Testbot 现代架构评估

**评估日期**：2026-11-30
**读者**：dybot 工程与产品团队
**范围**：测试中心（Testbot）及其依赖的工作台、FastAPI、MCP、PostgreSQL、Runner 和 Odoo 12 环境。

## 结论摘要

dybot 当前已经采用适合 Testbot 的现代基础组合：Python 3.12、FastAPI、SQLAlchemy、Alembic、PostgreSQL、React、TypeScript、pytest、Playwright，以及官方 Python MCP SDK。Testbot 已有用例版本、批次调度、执行租约、环境隔离、证据归档和 HTML/JUnit 报告等能力。现阶段的主要风险在真实部署和端到端验收覆盖，不是缺少一套新的 QA 技术栈。

建议将现有系统演进为**模块化单体控制面 + 本机 Runner 执行面**。Web 和 MCP 继续复用同一应用服务及授权规则。Odoo 12 RPC 与页面会话作为边缘适配器；测试脚本只在受限 Runner 中执行。围绕真实部署验收、模块边界、接口契约和可观测性增量完善，不以重写或引入另一套完整测试管理平台为目标。

## 当前架构与状态

### 已有实现

- **工作台**：React 18、TypeScript、Vite 7、Ant Design 5 与 Pro Components。业务测试入口支持选择环境、维护用例、提交批次、查询运行和下载归档报告。
- **平台 API 与 MCP**：FastAPI 提供本地 Web API 和 Streamable HTTP `/mcp`。MCP 工具调用 Testbot 应用逻辑，按操作者、环境及资源授权，不另建一套测试业务服务。
- **领域与持久化**：`dybot/testbot/` 承载用例、批次、报告和页面会话等业务逻辑。SQLAlchemy/Alembic 管理持久化结构，PostgreSQL 保存任务及运行记录。用例和脚本采用修订/摘要，批次固定目标及脚本版本。
- **执行**：中心 Runner 领取登记类型的任务，按能力和授权执行。关联规范化业务用例的仓库 `.py` 脚本由通用 `odoo-e2e-pytest` 自动执行（隔离 `pytest` 子进程注入受控 `odoo_page` / `odoo_rpc` Fixture，按物理库写槽互斥并以 JUnit XML 结果为准判定），不关联用例的 `.py` 脚本进入断网沙箱 `repository-pytest`。
- **证据与报告**：运行结果和制品按环境与运行授权归档，生成 HTML/JUnit 报告。失败、未执行、未验证和清理问题能阻止批次被误报为全部通过。
- **制品下载**：外部 Codex 可通过 MCP 列出制品，再用同一 MCP Bearer 令牌请求 `download_path`，下载完整字节。服务端按当前运行访问规则和路径中的环境绑定核验下载，并校验存储内容的长度和 SHA-256。 [制品接口](../README.md#运行制品)
- **测试仓库与原生轻量 CI**：工作台和 MCP 共享环境级规范化用例库与测试仓库。外部 Codex 可通过 `test_case_save` 写入结构化规范用例，再按相对路径读取源码和历史修订、创建关联用例的通用 Odoo E2E `pytest` + Playwright 脚本（`odoo-e2e-pytest`）或离线 `pytest` 脚本、提交新修订和归档。工作流保存已冻结的任务清单（支持一键乐观锁同步至最新活动修订），可由 Web/MCP 手动触发、定时巡检（含在途防重叠保护）或平台无关的可吊销 `dyci_` Bearer 触发令牌（适配内网 Git 钩子与发布门禁脚本）驱动，无需依赖公网 GitHub Webhook。运行详情沿用批次追踪、构建耗时、本机队列状态、事件时间线和制品授权。
- **安全和恢复**：当前实现包含执行租约及代次、心跳、幂等提交、测试写入槽、身份预检、脚本进程隔离、凭据分离及超时后的待核对处理。
- **运行时间线与批次追踪**：追加式 Testbot 运行事件按运行 ID、序号和尝试 ID 记录批次入队、Runner 领取（含稳定 Runner 标识）/租约回收、逐次 Odoo JSON-RPC 耗时与错误阶段（携带 W3C `traceparent`）、写入占用、核对、证据归档及最终报告摘要。Web API 与 MCP 通过同一领域服务读取单运行时间线、报告与批次级聚合追踪（`GET /api/test-batches/{batch_id}/trace` / `test_batch_trace_get`），工作台支持从批次汇总筛选待处理项并一键下钻到运行、用例、断言与归档制品。

具体入口可从 [dybot/api.py](../dybot/api.py)、[dybot/testbot/routes.py](../dybot/testbot/routes.py)、[dybot/testbot](../dybot/testbot)、[web/src/main.tsx](../web/src/main.tsx)、[web/src/testbot.tsx](../web/src/testbot.tsx)、[web/src/test-repositories.tsx](../web/src/test-repositories.tsx)、[迁移目录](../migrations/versions) 和 [实施计划中的 Testbot 设计](superpowers/plans/2026-11-27-dybot.md#testbot) 查看。

### 已验证与待验收事项

本机回归记录显示，SQLite 与本机 PostgreSQL 临时库已覆盖批次重试、跨环境授权、身份校验、报告字节回读、失败归档、用例收集和写入槽冲突等场景。Odoo 12 隔离样本上已演练部分真实页面与 XML-RPC 流程。当前验收记录明确写明现场环境尚未就绪，A01–A16 待现场验收；本机成功项属于开发证据。

这些结果不等同于正式部署验收。待办包括 PostgreSQL 正式库迁移、现场 TLS、Linux Docker、正式环境 Runner及多业务入口现场联调。应先把现有执行链路在目标部署形态中验收完整，再据真实运维反馈决定是否扩展平台层。

来源：[验收记录](acceptance.md) · [Testbot 实施计划](superpowers/plans/2026-11-27-dybot.md#testbot)

## 目标架构

```mermaid
flowchart LR
    U["业务验收人员"] --> WEB["React 工作台"]
    AI["AI 客户端"] -->|"Streamable HTTP /mcp"| MCP["MCP 适配层"]
    WEB --> API["FastAPI 应用入口"]
    MCP --> API
    API --> AUTH["身份、环境授权与审计"]
    API --> APP["Testbot 应用服务"]
    APP --> DB[("PostgreSQL：用例、批次、任务、运行与审计")]
    APP --> Q["持久化任务队列 / 领取接口"]
    Q --> RUNNER["中心 Runner（受限执行进程）"]
    RUNNER --> ODOO["Odoo 12 页面与 RPC"]
    RUNNER --> ART["私有制品存储（日志、证据与报告）"]
    ART --> API
    API --> WEB
    API --> MCP
```

### 架构边界

1. **模块化单体控制面**：账号、授权、MCP、Testbot 领域服务和管理 API 在同一服务中部署，但业务逻辑按模块边界组织。Web 与 MCP 都调用 Testbot 应用服务，不在路由处理器里复制校验、授权和状态转换。
2. **独立执行面**：Runner 与 Web/API 进程分开运行。控制面负责授权、冻结任务输入、调度和读取结果；Runner 仅领取分配给自身的运行，按租约代次回报状态和证据。测试包在低权限、限时、受网络与文件访问约束的进程内运行。
3. **Odoo 适配器边界**：对 Odoo 的 JSON-RPC/XML-RPC、浏览器登录、会话身份核对通过明确的适配接口完成。Testbot 领域逻辑不直接依赖特定 Odoo 数据库实现细节。每次运行记录解析后的实际环境与数据库身份。
4. **持久化与制品分离**：PostgreSQL 保存业务对象、修订、任务状态、审计和制品元数据；大文件保存于企业私有制品存储。报告通过运行及环境授权读取，快照和摘要可用于核对归档完整性。
5. **MCP 是适配面**：MCP 工具与 Web API 共用应用服务。工具参数需显式携带业务目标及请求去重标识，响应返回可查询的批次/运行标识。资源读取继续执行当前用户与环境的授权检查，不能把工具 Schema 当成安全边界。

### 关键数据流

1. 用户导入或编辑用例，保存新的用例修订；可执行脚本以摘要和兼容目标登记。
2. Web 或 MCP 提交批次。服务端一次性核验所有环境授权，冻结环境、用例修订、脚本修订和目标策略，再原子创建批次及运行。
3. Runner 领取带租约的运行，核验权限与当前绑定，执行前检查 Odoo 环境身份；测试结果、步骤证据和清理状态逐项回传。
4. 控制面核对必验项及归档制品，计算批次结论并生成报告。报告下载仍按环境权限控制。
5. 执行中断时按运行 ID、尝试代次及幂等请求恢复或补传证据。无法确认远端写入结果时进入待核对状态并保持目标写入占用，不能通过重试静默重复业务操作。

### 运行事件与批次追踪接口

- `GET /api/test-runs/{run_id}/events` 和 MCP `test_run_events_get(run_id)` 返回相同的、有序的事件时间线；`GET /api/test-runs/{run_id}`、`GET /api/test-runs/{run_id}/report` 分别与 MCP `test_run_get(run_id)`、`test_report_get(run_id)` 共享同一领域方法。所有读取均校验当前账号的环境权限，MCP 绑定的环境范围也必须匹配。
- 事件包含服务端毫秒时间、运行内单调序号、事件类型、可选的执行尝试 ID 和白名单业务摘要。Web 工作台在任意运行（含在途与 `reconciling` 待核对状态）展开区查询时间线；没有权限时不暴露运行详情。
- 执行尝试 ID 基于租约令牌派生，不保存或返回原始令牌。`odoo_rpc` 为每次 JSON-RPC 生成 16 位十六进制 `span_id` 并以批次 ID 作为 `trace_id` 发送 W3C `traceparent` 请求头，在完成租约校验的同一事务中追加 `odoo_rpc_call` 事件（仅含 `service`/`method`/`model`/`operation`、耗时、HTTP 状态码、错误阶段 `transport`/`http`/`protocol`/`remote` 及重试标记），不记录密码、API token、浏览器内容或 Odoo RPC 请求/响应正文。报告事件保存制品 ID 与 SHA-256，用于核对归档完整性。
- `GET /api/test-batches?limit=20` 与 MCP `test_batch_list(limit)` 按完整环境授权范围返回近期批次、执行器类型及通过/失败/缺证据/待核对分段计数；`GET /api/environments/{environment_id}/test-scripts` 与 MCP `test_script_list(environment_id)` 返回当前环境可用的冻结脚本修订目录；`GET /api/environments/{environment_id}/test-cases/{case_id}/{revision}/context` 与 MCP `test_context_get` 共用用例修订、角色登记与脚本匹配查询。
- `GET /api/test-batches/{batch_id}/trace` 和 MCP `test_batch_trace_get(batch_id)` 按批次全部目标环境授权汇总每次运行的逻辑库与物理库、绑定修订、Runner 与写入尝试耗时（含在途取消状态 `cancelling` 与可取消判定 `cancellable`）、工作流与重跑血缘（`workflow_revision`、`source`、`rerun_of`、`rerun_scope`）、Odoo RPC 统计与错误明细、当前写入占用、归档报告及缺失项（未验证断言、pytest 失败/跳过/错误项、未确认清理、缺失或摘要不一致的报告），供工作台和运维直接从批次 ID 定位问题。

### 测试仓库、外部 Codex 与 CI

一次工作流执行对应一个批次，一个任务对应一条环境运行。测试仓库归属一个环境。具有该环境用例编辑权限的账号可登记和停用仓库、修改脚本以及保存工作流；具有环境读取权限的账号可触发工作流和查看结果。MCP 若绑定到某一环境，仓库及工作流操作也遵守该范围。

- 仓库保存 UTF-8 脚本源码与 SHA-256。更新通过 `expected_revision` 检查并发，每次成功更新生成一个不可变修订。外部 Codex 只更新源码时，保留原执行方式、用例修订和断言。归档脚本会阻止新运行，原批次仍可回读冻结的源码、结果与报告。
- 工作流固定脚本修订，不绑定外部 GitHub 专有服务。用户可通过 Web 或 MCP 按当前修订编辑任务清单及定时巡检周期（`schedule_interval_seconds`），或调用 `sync-targets` 一键追新至最新活动脚本修订，工作流 ID 与触发令牌状态保持不变。新批次固定当时的工作流及脚本修订。除 Web 与 MCP 手动触发外，调度器按周期执行在途防重叠的定时巡检（`trigger: "schedule"`），内网 Git `post-receive` 钩子或发布流水线可持仅存 SHA-256 摘要的 `dyci_` 触发令牌调用 `POST /api/test-workflows/{id}/trigger`（`trigger: "token"`）并配合 `wait-batch` 作为部署质量门禁。相同请求 ID 重试幂等返回原批次；主动重跑创建新批次并关联原批次，保留原工作流修订、原脚本摘要与来源。Git ref 与 commit SHA 用于追踪触发来源，Runner 始终执行 Testbot 冻结的源码。 [操作说明](../README.md#原生定时巡检ci-触发令牌与质量门禁)
- 专用 Runner 按租约领取离线 pytest，核对源码摘要，在断网、只读、非 root 的 Linux 容器执行。退出码和原生 JUnit 共同决定结果。退出码为 0 且收集的用例全部通过时，任务才显示通过。跳过会标为未验证，零收集会单独报告。完成后在同一事务保存逐项结果、限长日志、原生 JUnit 及平台 HTML/JUnit。工作台和 MCP 都能按用例定位失败、跳过或错误。 [操作说明](../README.md#测试仓库与工作流)
- 纯离线 pytest 工作流支持从 Web 或 MCP 取消。排队任务原子归档为 `cancelled`。在途任务进入 `test_cancelling`，Runner 停止并清理容器后按原租约回传。租约过期且清理未获确认时，报告记录 `execution_error/pytest_cancellation_unconfirmed`。取消请求、发起账号和结束结果可查运行时间线。
- 工作流重跑可选择全部任务或仅选择未通过任务。重跑批次记录 `rerun_of`、`rerun_scope`、原工作流修订和 Git 来源，Runner 领取原批次指定的脚本修订。工作台历史和 MCP 追踪显示相同的重跑范围。 [操作说明](../README.md#测试仓库与工作流)
- 脚本历史按修订号分页，显示源码摘要与执行方式。用例编辑者可将历史快照发布为新的活动修订，恢复所选版本的源码、执行方式和冻结业务断言，既有工作流与批次仍引用原修订。工作台和 MCP 共用当前修订号校验。 [操作说明](../README.md#测试仓库与工作流)

## 现代实现评估与演进重点

| 领域 | 当前判断 | 演进重点 |
| --- | --- | --- |
| 技术栈 | 当前版本、依赖边界和工具链现代，适合内部平台与 Odoo 12 集成 | 保持 Python/TypeScript 单体仓库和现有依赖，不为追求新框架迁移；升级依赖时维持锁文件、回归及运行时兼容性 |
| 模块边界 | 控制面 Web 路由、原生 CI 令牌触发器与 MCP 工具已按业务域收敛至 `dybot/testbot/routes.py`、`dybot/wkfbot/routes.py` 与 `dybot/plugin_management/routes.py`（已移除专有 `github_push` 耦合），`dybot/api.py` 仅保留纯装配根、认证鉴权与 `/api/health` 数据库就绪探针 | 维持传输层只负责身份注入、流控与异常映射；新增能力继续先沉淀在各业务域应用服务，保持 Web/MCP/CLI 同契约复用 |
| 任务执行 | 持久化任务、Runner 租约、心跳、代次和写入互斥已针对重试和远端不确定性设计 | 优先在 Linux 部署与断连现场验证领取、续租、重启恢复、取消、补传，再据观察数据调并发和超时 |
| MCP/API 契约 | Web 与 MCP 共用 `Cases`/`Batches`/`Repositories` 服务，具备同契约的批次、仓库、工作流、单运行、报告、运行事件与批次追踪读写接口 | 维护工具 Schema 与领域能力的一致性；后续在现场联调中核对多绑定环境的端到端表现 |
| 可观测性 | 运行时间线与批次追踪覆盖本机 Runner 标识、管理端 CLI 报价包与对账入口（含写入中途失联转 `reconciling` 前已发生的逐次 Odoo RPC `span_id` 与错误阶段）、W3C `traceparent` 传播、写入租约与制品/单测缺失检测 | 在目标 Linux/正式环境验证跨主机 Odoo 反向代理日志与 `traceparent` 互链、租约恢复及时钟行为 |
| 安全 | 实现关注了环境隔离、最小权限、写入后果管理及中心备份恢复完整性（`audit-center-recovery` 复算仓库脚本源码 SHA-256 并列出在途/取消中 Runner 租约） | 通过生产形态部署测试确认进程隔离、网络约束、凭据注入、访问撤权、备份恢复和制品授权，不能只依赖单元测试证明边界有效 |
| UI 交互 | 工作台支持质量总览、用例与脚本、测试仓库（含原生定时巡检、CI 触发令牌管理、一键同步脚本修订、本机执行队列统计、构建耗时及连续失败提示）、执行与追踪（含待处理项一键下钻与结构化文本制品纯文本预览）四视图联动。应用壳层 `index-*.js` 已降至 14.07 kB（gzip 6.04 kB），按需加载 `testbot-*.js`（66.08 kB）、`wkfbot-*.js`（33.88 kB）与 `plugin-workbench-*.js`（34.14 kB），底层 vendor 全部控制在 461 kB 以内 | 在目标部署网络条件下观测首屏及按需视图加载耗时，维持严格无环拓扑分包、零循环依赖与零 500 kB 超限告警 |

API 装配入口 [dybot/api.py](../dybot/api.py) 通过 [dybot/testbot/routes.py](../dybot/testbot/routes.py)、[dybot/wkfbot/routes.py](../dybot/wkfbot/routes.py) 与 [dybot/plugin_management/routes.py](../dybot/plugin_management/routes.py) 按业务边界注册 Web 路由与 MCP 工具，底层复用 `cases`、`batches`、`repositories`、`reports`、`drafts` 等独立服务；前端请求客户端抽至 [web/src/client.ts](../web/src/client.ts)，共用制品组件位于 [web/src/run-artifacts.tsx](../web/src/run-artifacts.tsx)，业务测试工作台位于 [web/src/testbot.tsx](../web/src/testbot.tsx)、[web/src/test-repositories.tsx](../web/src/test-repositories.tsx) 与 [web/src/testbot.css](../web/src/testbot.css)，审批画布与插件研发视图按需拆分为 [web/src/wkfbot.tsx](../web/src/wkfbot.tsx) 与 [web/src/plugin-workbench.tsx](../web/src/plugin-workbench.tsx)，无环分包策略定义在 [web/vite.config.ts](../web/vite.config.ts)；目标容器化部署拓扑（非 root、只读根文件系统、`cap_drop: ALL`、`/api/health` 就绪探针、控制面 `api` 与独立执行面 `runner` 分离）已固化于 [Dockerfile](../Dockerfile) 与 [compose.yaml](../compose.yaml)。重构全程保持既有接口契约与行为测试不变，不引入微服务拆分。

## 开源项目参考

这些项目用来比较设计和组件，不代表 Testbot 应迁移到其数据模型或执行栈。

| 项目 | 可借鉴内容 | 与当前 Testbot 的关系及限制 |
| --- | --- | --- |
| [Suitest](https://github.com/suiflex/suitest) | 用例管理、MCP 插件执行、运行证据和自托管的组合 | 更偏软件自动化 QA；Testbot 已有面向 Odoo 12 多环境的 Runner、环境授权和不确定写入恢复逻辑。Apache-2.0，许可证较适合评估代码复用，但仍需检查依赖许可证及上游实现 |
| [TestLink](https://github.com/TestLinkOpenSourceTRMS/testlink-code) | 需求、测试规格、计划、执行和覆盖报告的业务对象关系 | 业务验收追溯概念直观，但其技术与 UI 较旧。GPL-2.0，若复用代码需评估相应分发义务 |
| [Kiwi TCMS](https://github.com/kiwitcms/kiwitcms) | 成熟的测试计划、用例和执行管理流程 | 可参考管理体验与权限设计。仓库采用 GPL-2.0，API 以 JSON-RPC/XML-RPC 为主，和 dybot 现有契约不同 |
| [ThoroTest](https://github.com/ecamuto/thorotest) | Dashboard 通过率与分段状态覆盖条、模块目录树 + Tests-as-Code 检视、自动化与人工记录统一时间线及实时执行视图 | 交互结构已作为当前工作台重构重点参考，由 dybot 基于 Ant Design 独立洁净实现；因原仓库采用 MIT 加 Commons Clause（限制商业销售），零复用其源码或静态资源 |

当前 dybot 已有自己的平台边界和 Odoo 专用执行机制。开源项目优先用于评估交互和数据模型，只有在逐文件、逐依赖核对许可证并证明能减少维护成本时，才考虑引入代码。

## 演进顺序与完成条件

### 1. 固化架构与契约

以本文档和现有实施计划为基线，保持 Web/MCP 共用服务的约束，标明各模块责任和状态来源。新增能力先确认 API、MCP、Runner 三种入口是否复用同一领域逻辑。

**完成条件**：批次与运行的状态、修订、授权、幂等和报告来源均能在代码和文档中对应；没有依赖某个入口的隐式状态转换。

### 2. 完成真实部署验收

在目标 Linux Docker/Runner 部署形态完成登录、领任务、真实 Odoo 页面/RPC、证据回传、报告下载和重启恢复的端到端测试；按验收记录完成正式环境 Runner 和多入口联调。

**完成条件**：保留部署版本、环境、执行身份、用例/脚本修订和报告摘要；断连、权限撤销、身份不符及清理失败均有可检查结果，不把待核对项汇总成通过。

### 3. 收敛模块与观测能力

按真实现场反馈将路由中的业务判断逐步移入 Testbot 应用服务，统一 Web 与 MCP 的输入校验和结果读取。补全批次、运行、尝试、RPC、Trace、制品间的关联指标与可检索上下文。

**完成条件**：同一操作通过 Web 与 MCP 得到一致的授权和业务结果；运维能从批次 ID 定位到运行、Runner、目标环境及缺失的证据。

### 4. 改善验收工作台链路

基于现有入口增强批次详情，清晰呈现各环境运行、用例级状态、待核对/未验证原因、证据和可下载报告。将所有统计下钻到其来源记录。

**完成条件**：业务人员可从批次结论定位到失败用例、预期与实际、证据及环境；未完成或未验证结果不会被呈现成通过。

### 本轮执行进度（2026-12-01）

| 阶段 | 状态 | 当前证据与剩余事项 |
| --- | --- | --- |
| 固化架构与契约 | 本机已验证 | 已移除 `github_push` 专有耦合，Web、MCP、原生定时巡检与平台无关 `dyci_` 触发令牌共用测试仓库工作流调度，并提供通用 Odoo E2E Runner 与角色会话、JSON-RPC 取证。迁移头为 `0054_testbot_native_ci`。 |
| 完成真实部署验收 | 本机 Linux 容器已验证只读检查、通用业务 E2E，客户现场待验收 | 本地拓扑验证了 `/api/health` 就绪探针、真实 Odoo JSON-RPC、浏览器报价、报告摘要、租约回收和撤权。客户仍需提供现场 TLS。 |
| 收敛模块与观测能力 | 已在 Linux 容器链路闭环验证 | `odoo_rpc` 记录逐次 JSON-RPC 的 `span_id`、耗时、重试与错误阶段（`transport`/`http`/`protocol`/`remote`），并以批次 ID 发送 W3C `traceparent`；已在 Nginx 反向代理日志实测核对跨容器 `00-{batch_id}-{span_id}-01` 互链。`GET /api/test-batches/{batch_id}/trace`、`test_runner_list` 和事件接口支持从批次与环境维度定位运行、执行队列、写入占用、报告及缺失证据。 |
| 改善验收工作台链路 | 本机已验证 | 已核对统计到批次与用例的下钻、待处理项标签一键定位对应检视页签、运行脚本摘要与 MCP 绑定展示，以及仓库登记、源码查看、工作流定时/令牌配置、一键同步修订、归档日志/回执/JUnit 纯文本安全预览与重跑。 |
| 测试仓库与原生 CI | 本机已验证 | Compose API 与迁移容器从 `uv.lock` 安装运行依赖。外部 Codex 经 HTTPS 管理测试脚本。Web、MCP、中心定时巡检和 `dyci_` 令牌均可触发工作流，配合 `wait-batch` 构成内网发布质量门禁。本机 Runner 领取冻结的 pytest 修订，在 Linux Docker 执行并归档制品。 |

## 验证清单

- 设置 `DYBOT_QUNIT_TEST_BROWSER_CHANNEL=chrome` 和 `DYBOT_DOCKER_PYTEST_IMAGE=research-lab@sha256:59369a89263f3ce5a65c429823d35feae2cd2152c6f19bb43de222cc394bd646` 后，`uv run --locked --extra testbot python -m pytest -q` 结果为 **103 passed、0 skipped**。Compose PostgreSQL 16 与 SQLite 的 `alembic check` 均确认迁移头 `0054_testbot_native_ci` 与 ORM 一致。
- 独立 Runner、中心服务和真实 Odoo 12 分属三个 Docker 网络。两台 Runner 经 TLS 领取批次 `a6cfc4518b244586a158819c14df037a` 的两个目标。`office-a` 验证 `fixture_a` 的 `res.users:6`，`office-b` 在 `fixture_b` 使用错误凭据得到 `execution_error/authentication_failed`。B 先执行时 A 仍处于排队状态。中心库和 Odoo PostgreSQL 均未发布端口。Web、MCP 和浏览器工作台均查到混合结果，批次未全部通过。已核对报告下载 SHA-256，以及 Odoo 代理日志中三条 `traceparent` 与批次事件的对应关系。
- 对运行 `be5c6ceb61d44f2881eb1b2bf41a3376` 撤销 `office-a` 后，领取和原租约回传都返回 401，`office-next` 在同环境接管并通过。接口专项另注入回执提交成功后响应丢失，确认原回执重传只生成一次归档且不重复访问 Odoo；在途绑定停用后回传产生 `not_executed/binding_revision_conflict`。客户部署的证书、实体主机和业务数据库仍需现场验收。 [验收记录](acceptance.md)
- 本机 Compose 创建 PostgreSQL 16 空库并启动迁移、API 和中心 Runner。API 与中心 Runner 均以 UID 10001、只读根文件系统、清空 Linux capabilities 运行。通过本机 TLS 代理使用独立 Streamable HTTP 客户端提交批次 `a7f23f289aa64c518ee3374ce0b8e1df`。宿主机上的独立 Runner 进程 `ci-dedicated-smoke` 只领取仓库 pytest，运行 `6e5c6cc247a04e60b5a8a74bdf2a51f8` 在 Linux Docker 中通过。Web/MCP 回读一致。重启 API 与中心 Runner 后，5 份制品的字节与原 SHA-256 一致，包括包含执行镜像与脚本摘要的 `pytest.receipt.json`。演练通过临时 Compose 覆盖文件将数据库端口仅发布到回环地址，以便本机独立进程连接。 [部署步骤](../README.md#compose-部署)
- `npm --prefix web run build` 的类型检查和生产构建通过。应用壳层入口 `index-*.js` 降至 14.07 kB（gzip 6.04 kB），按需加载的 `testbot-*.js` 为 66.08 kB（gzip 19.80 kB，样式 3.71 kB）、`wkfbot-*.js` 为 33.88 kB（gzip 12.16 kB）、`plugin-workbench-*.js` 为 34.14 kB（gzip 10.36 kB）；全部 vendor chunk 按无环拓扑拆分至 460.32 kB 以内，构建零循环依赖告警、零超过 500 kB 告警。
- 空 SQLite 库与 PostgreSQL 16 已分别执行迁移和 `alembic check`。PostgreSQL 16 另外验证了已有历史数据升级到 `0054_testbot_native_ci`。隔离 HTTPS 上，独立 MCP SDK 客户端通过 `tools/list` 发现脚本与原生 CI 工具并上传、回读源码。Playwright 验证仓库登记、原生定时与 CI 令牌触发、重跑，以及从未通过批次定位到失败/跳过用例、诊断和回执预览。独立 Docker 专项实际执行通过、失败和跳过三种脚本，并核对 Web 与 MCP 的报告结果。 [验收记录](acceptance.md)
- 独立 Codex CLI 0.172.0 进程经本机 HTTPS 和环境绑定访问 `/mcp`。使用个人令牌创建脚本 `r1`，回读含中文的 UTF-8 源码及 SHA-256，只更新源码生成 `r2` 并保留 `r1` 的用例修订和断言。已验证过期修订写入、只读账号归档、跨环境读取和凭据撤销后的请求均被拒绝。归档后默认列表隐藏脚本，仍可按修订读取源码。同一客户端触发 pytest 批次 `9c9feef7c9d346a4a4b8ffe9ec2d2e7e`，独立 Runner 在 Linux Docker 执行工作流固定的 `r1`，报告与批次均通过。 [接入与操作](../README.md#测试仓库与工作流)
- 已移除对公网 `github_push` 的依赖并切换至迁移头 `0054_testbot_native_ci`。Compose 生产形态下签发 `dyci_` 触发令牌并经 TLS Nginx 触发工作流，并发重复投递返回同一批次、不同元数据冲突返回 409、错误或已吊销令牌返回 401、撤销编辑权限后立即拒绝触发；在途批次存在时定时巡检自动跳过重叠窗口；`sync-targets` 按乐观锁将工作流从 `r1` 升级至 `r2`，`wait-batch` 对通过批次返回 `0`、未通过批次返回 `2`。 [原生 CI 配置](../README.md#原生定时巡检ci-触发令牌与质量门禁)
- 工作流修订与脚本追新演练验证并发版本冲突、授权、原批次重跑和提交去重。编辑工作流或执行 `sync-targets` 后，历史批次重跑仍严格沿用原工作流修订与原冻结脚本摘要。 [操作说明](../README.md#测试仓库与工作流)
- 本机 Compose 的 API 和 PostgreSQL 均未发布端口，宿主机上的专用 pytest Runner 通过 TLS 代理处理 MCP 提交的批次 `f4bbccd8431f40038395a963d209ee24`。`ci-old` 领取后被撤销，旧令牌领取和回传均返回 401，`ci-next` 在同一环境接管，另一环境的任务仍排队。容器用例核对了运行 UID、断网和凭据隔离。Web 与 MCP 报告一致，API 重启后 5 份制品的 SHA-256 保持一致。 [验收记录](acceptance.md)
- 浏览器取消正在运行的离线 pytest 批次 `39ad686d6dcf49539391250a0f74cae5`。HTTPS Runner 取得停止请求并移除 Linux 容器，约 3.7 秒后工作台显示「已取消」，MCP 回读 `cancelled` 和 `cleanup_ok: true`。回归还覆盖排队直接取消、仅获读权限的其他账号被拒绝、重复取消及租约到期未获清理确认。PostgreSQL 16 和 SQLite 均通过专项验证。 [操作说明](../README.md#测试仓库与工作流)
- 浏览器从一项通过、一项失败的批次 `a78e34a8585e4ef9a24a1bea6142b55a` 发起「仅重跑未通过任务」。新批次 `07328abbe264427b885885d431abc0fb` 只执行原失败任务，由 Linux Docker Runner 运行。工作台可打开原批次，MCP 追踪核对重跑范围和原脚本 SHA-256，原批次记录保持一致。SQLite 与 PostgreSQL 16 升级检查通过。 [操作说明](../README.md#测试仓库与工作流)
- 外部 Codex CLI 0.172.0 通过绑定的 HTTPS MCP 连接列出运行 `7cc35e2eb3864ba0b54d42a1cf2184f5` 的制品。使用同一令牌按返回的路径下载 5 份真实 pytest 制品和一份 8 MiB 验证文件，所有字节长度和 SHA-256 一致。换用另一环境的绑定返回 404，撤销令牌后返回 401。SQLite 和 PostgreSQL 16 回归还验证制品损坏返回 409。 [下载说明](../README.md#运行制品)
- 浏览器打开已归档脚本的历史，将 `r1` 恢复为活动修订 `r3`。通过绑定的 HTTPS MCP 连接回读 `r3`、`r2`、`r1`，核对恢复版摘要和 `r2` 原源码。SQLite 与 PostgreSQL 16 回归覆盖历史分页、业务断言恢复、过期更新、环境隔离及只读权限。完整回归 103 项通过。 [脚本操作](../README.md#测试仓库与工作流)
- Linux 报价业务包使用同一脚本摘要 `0da43ef9fb29a08f94a8399c1d28fac7bcf16ac7f2ea5bf415f73869cd76c805`，经 HTTPS 访问 Odoo 12。修订 r1 的批次 `09d8a444efd547129e47170ee116af7c` 通过，独立回读 `sale.order:3` 的状态为 `sale`、未税金额为 200。修订 r2 的批次 `57b1600aa0184b689989deb2c4b67ae9` 报告预期 201、实际 200。自报完成且缺证据的批次 `c85ea3e01cea4b0084155dbc80ac25c3` 判为 `unverified`。三个批次均核对 HTML/JUnit 摘要和无权限账号拒绝。复验将 Odoo 源码复制到 Linux 卷，保留原始源码，预热网页资源并为合成销售账号配置测试发件地址。
- 确认后退出演练批次 `623efbd734d64d83b8a97fd05a19c09f`。Playwright 确认真实订单后让执行进程退出。中心 Runner 过期处理将原运行转入 `reconciling`，期间同一物理库的另一环境无法取得写槽。可信执行端按原客户参考回读到唯一的 `sale.order:7`，状态 `sale`、未税 200、税额 0，单据明细为数量 2、单价 100、无折扣。归档和释放写槽同事务完成。迟到证据重复提交只保留原尝试的一份制品和一条归档事件。复验比对 Web 与 MCP 报告、时间线，并核验下载摘要与越权拒绝。 [验收记录](acceptance.md)
- 已在本机临时 PostgreSQL 17.12 实例及容器化 `postgres:16` 验证空库 `alembic upgrade head`、`alembic check`、批次幂等、双线程并发 `claim_odoo_check`、写槽互斥、报告完整性回读及 `test_batch_trace_get`。
- 已在隔离 Linux Docker 网络（`postgres:16` + 真实 `odoo:12.0-apm2` + TLS `nginx:1.27-alpine` + 只读非 root `dybot-api` + 独立 `dybot-runner`）完成全套故障注入演练：正常通路批次 `9c00a71d83854131879363c9deb9cde7`（`linux-runner-01` 验证 `res.users:2`，Nginx 日志命中 `traceparent` span `21e59b6d532ebecf`/`7cb3d9001bd6d880`，`report.html` SHA-256 `ab01d81ef1393554...`、`report.junit.xml` SHA-256 `d1e3059d50d33cd8...`）；Runner 崩溃与执行租约过期回收批次 `de28689620fb41f3a927cde13fbca1d0`（`linux-runner-crashed` 过期后由 `linux-runner-02` 接管通过）；断网与写槽不确定性批次 `f8309fd355a04691bd7aa3eaf5f439de`（只读检查归档 `execution_error/transport`，写包转入 `reconciling` 并保留 `SO-NETCUT-001` 占用，`all_passed=false`）；权限撤销运行 `50a9ab51a8f24b2baebe6d81c3dc535d`（归档 `not_executed/authorization_revoked`）；Odoo 身份不匹配归档 `execution_error/authentication_failed`演练容器与网络均已回收。客户正式服务器现场验收仍按 [验收记录](acceptance.md) 单独签署。
- 已核验本文档全部内部相对链接（含 `#testbot` 锚点及 `Dockerfile`/`compose.yaml`）可达，并确认 Mermaid 架构图语法与渲染有效。

## 依据与假设

- 代码事实以当前仓库 `dybot/api.py`、`dybot/testbot/`、`web/src/main.tsx`、`migrations/versions/` 和 `pyproject.toml` 为准。
- 已完成与待验收状态以 [验收记录](acceptance.md) 为准；本地 PostgreSQL 或 Odoo 克隆验证不表述为正式环境验收。
- 本文定位为内部架构评估和演进基线，不新增 Testbot 的验收签署、验收标准实体或独立 QA 产品范围。
- 开源项目许可证及仓库活跃状态以各自仓库当前 LICENSE 与公开页面为准，正式复用前需重新核查。



