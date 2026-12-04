# 总账源码与只读查询

技术映射的完整依据见 [HRP 源码索引](../../../references/hrp-source-index.md)。实际模块版本、字段及授权范围仍须通过当前账套核验；定制 addon 可能变更字段，以下 domain 只是形状参考。

| 业务能力 | 技术模块 | 关键配置模型 |
| --- | --- | --- |
| 财务会计基础 | `dy_fin_mdm` | `dy.fin.account.structure`、`dy.fin.account.period`、`dy.fin.account.analytic.plan`、`dy.fin.cash.flow.mapping`、`dy.account.permissions.settings` |
| 财务凭证管理 | `dy_fin_acc` | `account.move`、`dy.fin.acc.account.periodicity.voucher`（经常性凭证）、`dy.fin.acc.carry.forward.project.definition`（结转项目与顺序）、`dy.fin.acc.carry.forward.template`（结转模板）、`dy.fin.acc.account.move.discrete.number` |
| 预算会计 | `dy_fin_gaap` | `account.mapping`、`budget.account.move`；两个预算向导见下文 |
| 财务会计平台基础 | `dy_fin_pf` | `dy.fin.pf.account.class.define`、`dy.fin.pf.account.move.generation.rule`、`dy.fin.pf.influence.factor.setting` |

`dy_fin_pf` 是业务凭证生成规则共同入口，按最新确认答卷的本期适用范围核对，不能因问题未直接命名而推断必装或不适用。

- 期间与开关账：持久模型 `dy.fin.account.period` 按 `company_id/date_from/date_to/account_structure_id` 筛选，读取 `state/state_show/cashier_period_state`。`dy.fin.account.period.open.and.done` 是 `TransientModel` 操作向导，只有开关选项，没有公司或期间状态字段；仅可读元数据，不能查向导行判断开账，更不能执行向导。开关顺序及权限反例须有既有日志、授权操作证据或人工验证。
- 科目与辅助：查 `account.account`、`dy.fin.account.structure` / `dy.fin.account.structure.line`；公司适用结构由结构行 `dy.fin.account.structure.line.company_id` 关联其结构头 `head_id` 推导。辅助核算查 `dy.fin.account.analytic.plan` 及实例。辅助方案、现金流映射 `dy.fin.cash.flow.mapping` 和财务预算映射 `account.mapping` 的记录归属用 `company_id`；它们的 `company_ids` 是不可直接搜索的界面候选计算字段，不能作归属 domain。
- 分类账：查 `account.journal`，先限定确认的 `account_structure_id`，再取 `journal_company_ids` 为空或包含目标公司的记录；读取这两个字段及 `active`。只按可空 `company_id` 会漏共享分类账。真实范围字段缺失时停止该配方，不能退回通用公司过滤。
- 财务/预算映射与平行记账：查 `account.mapping`，核对方向、公司和适用范围；结果证据查 `budget.account.move` 与 `account.move` 的关联。现金流量表项 `dy.fin.account.cash.flow.statement.entry` 按 `account_structure_id` 限定结构，同时保留 `account_structure_id=False` 的共享预置记录。`budget.move.paralleled.wizard` 和 `budget.statement.of.income.and.expenditure` 为临时向导，仅可读字段元数据，不查向导行作配置或结果证据，不调用执行方法。
- 凭证状态与平衡：查 `account.move`，domain 如 `[["company_id","=",<公司>],["state","!=","draft"],["date",">=","<期间起>"],["date","<=","<期间止>"]]`；字段核实后取 `id/company_id/journal_id/date/state`，不取 `ref/narration` 等正文。借贷平衡按选定凭证查 `account.move.line` 的 `move_id/debit/credit`，逐页取全后按凭证勾稽。
- 期末结转：查 `dy.fin.acc.carry.forward.project.definition` 的 `carry_forward_order` 和 `dy.fin.acc.carry.forward.template` / `dy.fin.acc.carry.forward.template.line` 核验项目、模板与顺序；对应模型按已确认公司、科目结构、月末/年末类型及期间限定，字段先查元数据，不给不存在的公司/期间字段套通用过滤。执行头查 `dy.fin.acc.carry.forward.entry` 的 `template_id/line_ids`；执行行查 `dy.fin.acc.carry.forward.entry.line` 的 `head_id/carry_forward_period_id/carry_forward_project_id/carry_forward_order`，财务结转通过 `carry_forward_account_move_id` 回链生成的 `account.move`，预算结转通过 `carry_forward_budget_move_id` 回链生成的 `budget.account.move`。两类凭证分别核验，不以周期凭证模板替代结转结果；不创建记录或执行结转。
- 经常性凭证：`dy.fin.acc.account.periodicity.voucher` 用于经常性凭证模板，不能作期末结转证据。
- 汇率：沿币种菜单表单实际关系定位。基础资料扩展的 `res.currency.rates_ids` 指向 `dy.currency.line`，包含所属币种 `head_id`、兑换币种 `line_currency_id`、日期 `date`、汇率 `rate` 和类型 `rate_type`；标准 `res.currency.rate` 为空不能证明该菜单无汇率配置。核实线上元数据及报价方向，不把任一报价币种直接等同公司本位币；无公司字段不强加公司过滤。

## 附件现状与要求核验

上述配方中的需求名称、期间及业务分支用于要求级核验；生成配置附件时，除员工和角色名单外，不用需求列举项限制当前项目及适用共享配置的现状清单。启用和归档记录按模型真实语义披露，不把未启用等同不存在。员工与角色先沿当前模板配置路径核对实际菜单、动作和持久模型，再读取编号、名称及真实关系字段；关联用户、公司、权限组和授权日期须分别取得真实只读证据并按记录 ID 连接，不按名称拼接。无法确定关联或字段含义的列留空并说明原因，不能将 ID 数组冒充业务名称。

配置明细不能固定使用历史父记录 ID。辅助方案、经常性凭证模板、银行对账模板及结转模板先读取当前范围全部父配置，再沿真实外键采集子行；父配置无子行时单独披露。外币重估的起止科目、说明和有效状态须沿规则明细读取，凭证来源的审核人、签字人等多值字段须读取真实关联名称；授权科目、银行科目及结转起止科目按指引取得真实编码，不拆解显示名。科目关联 ID 已存在但查询未返回目标记录时，核对当前账号及模型读取规则，保留其他已核实列并披露对应列缺口，不加入绕过权限的上下文。

外币重估页用 `dy.fin.acc.foreign.currency.rule.define` 核对目标医院及未分配医院的规则头；以 `dy.fin.acc.foreign.currency.rule.define.line.rule_head_id` 查询其全部明细。用共享流程的 `parent_only` 在页签另列已核实没有明细的规则头，区别本院与未分配医院的配置；共享规则的科目行不能配给本院规则头。

报表清单沿实际报表配置模型及医院分配关系读取，包含适用性尚待核实的空分配现状；不能因目标医院未显式分配就整页留空，也不能把全部可见报表认定为本院总账适用。中文上下文仍返回英文选择标签时，核对该字段的源码及对应翻译条目后声明中文映射；同一英文词在不同字段中的译义不能混用。

- 凭证打印先区分财务、预算的表单按钮和列表动作。只读核对当前版本的 `ir.ui.view`、`ir.actions.server`、相关模块与模型元数据，再对照源码入口。按实际分支分别收集 UReport 配置及 `report_file` 对应的 `dy.ureport.files.name`、QWeb 动作及纸型、Word 向导及其持久模板。动作、模板登记和实际输出分别记录，不按名称拼接。入口存在但目标模型或配置查不到时，记录部署版本或当前账号可见性缺口，不用另一条打印链路替代。
- 当前有 Word 打印实现的源码中，`dy.fin.account.move.new.form.print` 调用 `dy.fin.report.print`，后者按凭证所属公司定位科目结构。核对真实结构的 `paper_selection/print_rel_flag`，并沿所验入口核对实际传入的关联打印选项。安装预算会计且使用该分支时，纵向选 `dy_account_move_acc_print_tmp`，横向选 `dy_account_move_gaap_print_tmp`。纸型为空时仍需披露配置缺口，模板选择可能来自默认分支。以实际模板编码查询 `dy.base.word.report.config` 的 `id/code/name/file_name` 及 `report_file` 是否已上传，保留查询范围与可见性。源码中的预置 DOCX 只能证明存在可交付的模板资产。
- 只有核对实际输出与凭证标识、所属医院、期间相符后，才填“样张文件名或业务链接”。Word 向导可即时生成预览，凭证模型下未查到 PDF 附件只能说明本次未取得已保存样张。联合打印要用具有关联的财务及预算凭证，核对实际版式、联次、关联展示及纸质归档签认。


公司定位先读取正式编码、名称与科目结构分配关系。res.company 的标准查询可能按业务上下文排除视图公司；仅在源码和实际菜单证明需要包含视图公司时使用已允许的 view_company:true，并重新核对记录规则与当前用户公司授权。该上下文不替代权限，也不得通过更换账号或任意 RPC 绕过权限。名称为空时继续查正式编码及 dy.fin.account.structure.line 的 head_id/company_id；没有正式关联证据时不能将另一家公司或结构替换为目标。空查询须结合上述证据区分无记录与受限。
