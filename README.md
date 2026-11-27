# dybot

dybot 是面向多套 Odoo 12 环境的工作台。三个业务入口为「审批流程编排」「业务测试与验收」「插件研发与发布」。

当前开发版本提供本地登录、个人 MCP 令牌、环境授权和持久化只读连接检查。Web 与 Streamable HTTP MCP 共用运行记录。业务入口在导航中标为待接入。多环境业务联调和 A01 至 A16 的投产验收见[实施计划](docs/superpowers/plans/2026-11-27-dybot.md)。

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
