# Odoo 标准用例库

本目录存放可复用的 Odoo 业务标准用例，按 addon 技术名称分组。

## 用例定义

- 用例按编号各自保存在 `modules/<addon>/cases/<case_id>.py`，文件名使用小写编号和下划线。
- 每个编号文件导出一个 `CASE` 字典，模块目录的 `cases/__init__.py` 汇总这些定义。
- 用例字段包括稳定 ID、addon、适用条件、前置数据、步骤、预期结果和 P0/P1/P2 优先级。
- 用例定义和 pytest 脚本的说明与注释使用中文。对界面分支、项目适用条件、写入与清理边界，以及断言证据来源，补充解释其业务原因的注释。
- 只有能够从需求和源码明确确定的预期值才写入结构化断言。断言尚未定义的用例保留空 `assertions`，其状态应为 `needs_expectations`。
- 不要使用默认 `e2e_passed` 代替业务断言。每个断言的实际值必须来自当前测试执行中的 Odoo 操作或读取。
- 不要为缺少项目选择、角色账号或目标环境数据的内容臆造配置。角色未确认时保留空值。

## pytest 执行脚本

- 独立脚本保存在 `modules/<addon>/scripts/`，每个脚本均可单独作为 Testbot 仓库脚本运行，不得导入同目录的其他脚本。
- 每条测试用例都要使用 `@pytest.mark.case("CASE-ID")` 绑定标准用例。参数化测试应为每个参数分别添加 marker。
- 普通脚本最多关联 10 条用例。并发、压测等长耗时场景单独放入脚本。
- 仅在测试确实使用某项能力时才注入相应 fixture。可选 addon 或功能通过 `feature_gate.require(capability_id, probe, reason)` 条件跳过，探针必须返回 `bool`。
- 新旧凭证界面按当前用户所属公司的 `res.company.is_new_acc` 判断，不根据用例编号直接推断环境状态。用例界面与项目配置不匹配时报告为跳过。
- 断言待补充的用例应显式跳过并说明 `needs_expectations`。结构化断言就绪后，脚本须读取实际业务状态并逐项调用 `record_assertion`。
- 用 `e2e_context.reference` 为测试数据生成唯一标识。测试允许时清理所创建的记录。
- 不要在此目录保存凭证、环境 URL 或固定数据库 ID。目标环境的角色账号和公司 ID 由 Testbot 环境注册。

## 浏览与同步

- 标准用例库浏览接口只读。用例和脚本的修改在本目录完成并作为代码变更审查。
- 每次同步一个 addon：`uv run --locked python -m dybot.testbot.cases.sync --environment ENV --module MODULE`。
- 设置 `DYBOT_MCP_URL` 和 `DYBOT_MCP_TOKEN`，令牌需有权编辑目标环境的用例。同步会比较用例和每个脚本的当前修订，更新用例前会询问确认。
- 同步完成后，每个 pytest 脚本关联其实际覆盖的用例修订。没有结构化断言的用例不会因脚本收集成功而报告为业务验证通过。
