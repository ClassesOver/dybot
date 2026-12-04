# dybot 插件约定

- 插件清单：`.codex-plugin/plugin.json`。
- MCP 注册：.mcp.json；服务端 HTTP 工具注册于 dybot，插件本地 MCP 仅负责 Memory 和首期暂留导入工具。
- 技能目录：`skills/`；每个 skill 必须有中文 `SKILL.md`，并明确触发条件、输入、输出、记忆和证据边界。
- 工作区记忆只能写入当前项目的 `.dy_superpowers/`，不能写入插件包参考目录。
- 模块调研使用 `dy_research_answers_save` 批次写入、`dy_module_memory_read` 读取；按模块、模板问题和稳定 `scope_id` 保存；修订必须传入当前 `expected_revision`；巡检可核验当前确认答案中已明确且独立的要求，未决范围单独保留；配置写入仍须确认且完整的依据。
- 巡检报告须完整覆盖当前模板的全部问题；形成报告前使用 `dy_inspection_validate` 校验覆盖、调研版本和验收依据，再用 `dy_inspection_report_save` 保存到工作区固定报告目录。所有模块及多模块汇总巡检直接交付保存，不另询问保存确认；用户明确只查看、不保存时不调用保存工具。
- Odoo 证据引用须能关联同一工作区 trace 中成功的同模型读取事件；证据引用存在不等于证据内容真实，门禁不授予业务写入权限。
- 巡检以当前确认答卷为业务依据；答卷缺口在报告中标待确认或未检查，不得猜测通过。
- Odoo 12 查询保持只读；配置写入默认启用，可通过 MCP 进程环境 `DY_ODOO_CONFIG_WRITE_ENABLED=0` 关闭，实际写入仍须精确预览与用户确认。不要引入任意 RPC、SQL 或 Docker 写操作。
- Trace 由 dybot HTTP MCP 集中管理；记忆正文、Odoo domain 和业务返回行不进入集中 Trace。
- 新增测试使用 pytest，不使用 unittest。现有 `mcp-server/tests/test_runtime.py` 为迁移前的既有测试，不作为新测试模板。
- 修改插件 manifest 后运行插件布局和 MCP 协议测试，并检查 dybot HTTP MCP 工具归属、Hook 和本地 Memory 配置。
