# dybot

dybot 是面向多套 Odoo 12 环境的工作台。三个业务入口为「审批流程编排」「业务测试与验收」「插件研发与发布」。

当前开发版本提供本地登录、个人 MCP 令牌、环境授权和持久化只读连接检查。Web 与 Streamable HTTP MCP 共用运行记录。业务测试入口支持提交与查询批次，并下载已归档的报告。审批流程编排和插件研发与发布在导航中标为待接入。多环境业务联调和 A01 至 A16 的投产验收见[实施计划](docs/superpowers/plans/2026-11-27-dybot.md)。

## 启动开发环境

在仓库根目录执行。使用 Python 3.12、uv、Node.js 22 或以上版本及 PostgreSQL 16。

```sh
uv sync --locked
npm --prefix web ci
npm --prefix web run build
export DYBOT_DATABASE_URL='postgresql+psycopg://USER:PASSWORD@HOST/DATABASE'
uv run --locked alembic upgrade head
uv run --locked python -m dybot.admin add-user alice
uv run --locked python -m dybot.admin add-environment acceptance-a '验收 A' \
  https://odoo.example.internal acceptance readonly-user ODOO_A_PASSWORD
uv run --locked python -m dybot.admin grant-environment alice acceptance-a
uv run --locked uvicorn dybot.api:create_app --factory --host 127.0.0.1 --port 8000
```

在另一个终端用同一数据库连接启动 Runner。通过本机密钥管理方式把只读 Odoo 账号密码注入 Runner 的 `ODOO_A_PASSWORD` 环境变量。

```sh
uv run --locked python -m dybot.runner
```

浏览器打开 `http://localhost:8000`。远程部署使用 HTTPS 反向代理，工作台会话 Cookie 启用 Secure。登录后在「环境管理」提交检查，在「个人访问令牌」签发令牌。MCP 客户端连接同一服务的 `/mcp`，通过 Bearer 令牌调用 `environment_list`、`environment_check_start` 或 `run_get`。请求 ID 按账号去重。

## 验证

```sh
uv run --locked python -m pytest -q
npm --prefix web run build
```

测试默认使用临时 SQLite 数据库和模拟 Odoo 响应。设置 `DYBOT_TEST_DATABASE_URL` 可在一个空的 PostgreSQL 测试库中运行相同的迁移与接口用例。

## MCP 分类目录与绑定

工作台的「设置 → MCP 管理」展示当前账号可查看的环境绑定。MCP 客户端可读取 `dybot://mcp/catalog`。内置的 Odoo 环境检查服务可由部署运维人员登记绑定。

```sh
uv run --locked python -m dybot.admin bind-mcp check-a environment-check acceptance-a
uv run --locked python -m dybot.admin set-mcp-binding check-a disabled 1
```

绑定建立后，可用 `/mcp?binding_id=check-a` 将该连接限定到验收 A。设置绑定状态时传入当前修订，避免覆盖并发变更。第三方 MCP 服务转发与完整业务模块的状态见[验收记录](docs/acceptance.md)。

## 运行制品

中心运维进程可将一个文件附加到已有运行。命令输出该制品的 MCP URI。

```sh
uv run --locked python -m dybot.admin publish-run-artifact RUN_ID ./report.xml
```

运行结果页提供制品清单。MCP 客户端可调用 `run_artifact_list` 获取条目，再用 `resources/read` 读取返回的 `dybot://artifacts/<id>`。两种入口都检查运行所属环境的当前权限。绑定连接还检查制品所属环境是否与绑定一致。

当前制品按 SHA-256 在数据库内去重，元数据和内容一起提交和备份。单件上限为 8 MiB。同一运行下，以相同文件名和内容重试可返回原条目。文件名相同且内容变更时，发布返回冲突。

## 业务测试批次

运维先在可信主机上登记脚本编号、修订、脚本 SHA-256 和冻结的用例计划。计划 JSON 是用例数组，例如 `[{"id":"quote","revision":1,"assertions":[{"id":"total","expected":200}]}]`。

```sh
uv run --locked python -m dybot.testbot.admin register sale r1 SCRIPT_SHA256 cases.json
```

在工作台的「业务测试与验收」选择目标环境并填写脚本编号和修订，也可以通过 MCP 调用 `test_batch_start`。同一账号用相同请求 ID 和目标重试会得到原批次。查询批次需要拥有其涉及的全部环境权限。单次运行报告沿用该环境的访问权限。

当前由可信执行主机导入结果。结果 JSON 可包含 `outcome`、`cleanup_ok`、`diagnostic` 和 `evidence`。例如 `{"outcome":"completed","cleanup_ok":true,"evidence":[{"case_id":"quote","assertion_id":"total","actual":200,"source":"verified_rpc","reference":"order-1"}]}`。

```sh
uv run --locked python -m dybot.testbot.admin complete RUN_ID outcome.json
```

导入时用冻结的预期与独立取证结果比对，HTML、JUnit 和终态在同一事务提交。自动执行 Runner、脚本隔离和跨环境现场验证见[验收记录](docs/acceptance.md)。

### 由 Runner 执行只读 Odoo 检查

在部署端登记内置修订后，在「业务测试与验收」里选择获授权的环境，提交脚本 `odoo-readonly-check`、修订 `r1`。

```sh
uv run --locked python -m dybot.testbot.admin register-odoo-check
uv run --locked python -m dybot.runner
```

Runner 使用该环境配置的 HTTPS Odoo RPC 入口及只读账号。检查仅验证登录身份可以读到自己的用户记录，结果自动归档为 HTML 和 JUnit。已有脚本修订继续使用可信导入流程。只有显式登记的内置修订进入自动执行队列。
