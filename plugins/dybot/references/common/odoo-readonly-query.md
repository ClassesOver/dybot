# Odoo 只读查询规则


每轮 Odoo 检查开始前，调用 `dy_trace_start` 创建服务端 Trace ID，并在本轮所有 Odoo 工具调用中复用返回的 `trace_id`。业务描述填写模块和检查目的，不手工构造 ID。
只通过插件 MCP 的 `dy_odoo_*` 只读工具核对当前账套。不得通过脚本、浏览器、直连 RPC、SQL 或数据库旁路读取或修改 Odoo。

## 环境连接

- MCP 服务从当前环境变量 `APP_URL`、`DB_NAME`、`APP_USER`、`APP_PASSWORD` 取得连接，不要求用户重复提供。
- 先调用 `dy_odoo_environment_info` 核对配置是否可用；返回的 `url` 是实际 MCP 连接配置 `APP_URL`，配置预览中的 URL 和数据库须直接使用该工具的 `url`、`database`，不从 `ir.config_parameter.web.base.url` 推断，不要求用户重复提供。`web.base.url` 仅是系统登记的网站基础地址，可能过期或与连接地址不同；不得将其称作实际连接目标。环境信息仅读取本地配置，不证明连接或认证成功；环境标识使用 `DY_ODOO_ENVIRONMENT`，未设置时使用工具返回的数据库身份。
- 不运行 `env`、不打印连接配置、不回显账号或凭据；缺配置或认证失败时说明缺失项或失败类别，不猜环境、不索要密码。
- 公司、业务日期等范围信息优先复用已有确认内容；缺失只阻塞依赖它的分支。巡检期间将缺口写入结果，不发起问答；其他任务按对应技能处理缺口。

## 核对顺序

1. `dy_odoo_module_info` 或 `dy_odoo_module_list_installed` 核对模块安装状态与版本。
2. `dy_odoo_model_fields` 核对真实字段、类型与关联。
3. `dy_odoo_record_search_read` 直接查询字段；需要按条件定位 ID 时，用 `dy_odoo_record_search` 传顶层 `model`、`domain` 和可选的 `limit`、`offset`，再用 `dy_odoo_record_read` 回读字段。

## 记录查询参数

| 工具 | 参数与结果 |
| --- | --- |
| `dy_odoo_record_search` | `trace_id`、`model` 必填；`domain`、`limit`、`offset` 放在顶层。仅返回 ID，不接收字段或 Odoo context。 |
| `dy_odoo_record_search_read` | `trace_id`、`model` 必填；筛选用 `args=[domain]`，字段和分页用 `kwargs={fields,limit,offset,context}`。返回字段行；可选顶层 `comparison` 用于精确比较。context 支持布尔值 `active_test`，仅 `res.company` 另支持布尔值 `view_company`。 |
| `dy_odoo_record_read` | 按顶层 `model` 和 `ids` 回读，用 `fields` 指定核验字段，同时传 `trace_id`。 |

以下为同一筛选条件的两种调用，示例中的公司 ID 须替换为当前已核实的 ID。查 ID：

```json
{"trace_id":"query-ids","model":"dy.fin.account.period","domain":[["company_id","=",7]],"limit":100,"offset":0}
```

直接查字段：

```json
{
  "trace_id": "query-1",
  "model": "dy.fin.account.period",
  "args": [[["company_id", "=", 7]]],
  "kwargs": {"fields": ["id", "company_id"], "limit": 100, "offset": 0}
}
```

- 单页最多 100 条。成功满页才继续 `offset` 取下一页；失败请求不推进 `offset`。接口不提供排序参数，数据变化或分页稳定性无法确认时如实说明，不凭分页数量宣称查全。
- 查询按真实公司、期间及关联关系限定，读取最小字段。共享记录、停用记录和空值语义依据知识及实际字段判断，不照搬其他模型。

## 结果边界

- 查询报错、权限不足或分页未完成，不能当作“未配置”或“不存在”。
- 工具成功只证明读取完成，仍须核对实际筛选范围及证据关联；空结果或记录存在都不等于业务对齐。
- Odoo 返回行不写入项目调研或 trace 正文。
