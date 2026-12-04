# 费用源码与只读查询

技术映射的完整依据见 [HRP 源码索引](../../../references/hrp-source-index.md)。实际模块版本、字段及授权范围仍须通过当前账套核验；定制 addon 可能变更字段，以下 domain 只是形状参考。

| 业务能力 | 技术模块 | 关键配置模型 |
| --- | --- | --- |
| 费用管理 | `dy_expense` | `dy.expense.document.type`、`dy.expense.item`、`dy.expense.city.season`、`dy.expense.permission.configuration` |
| 会计平台-费用 | `dy_fin_expense_pf` | `dy.fin.expense.pf`；生成规则复用 `dy_fin_pf` 的 `dy.fin.pf.account.move.generation.rule` |
| 预算会计平台-基础（按制度适用） | `dy_fin_budget_pf` | 扩展预算凭证通道；基础安装不替代费用预算集成及双分录样例核验 |
| 预算控制与费用集成 | `dy_budget_control_expense` | `dy.budget.control.rule.expense.item.line`、`dy.budget.control.exp.app.line`；主规则为 `dy_budget_control` 的 `dy.budget.control.execution.rule` |
| 专项经费与费用集成 | `dy_hrfm_expense`，依赖 `dy_hrfm`、`dy_expense` | 主规则为 `dy_hrfm` 的 `dy.hrfm.expense.execute.rule` |

- 单据类型与编号：`dy.expense.document.type` 的公司范围是多对多 `company_ids`，为空表示共享类型；启用字段为 `is_active`。核对字段后，在 `dy_odoo_record_search_read` 中使用 `args=[[["is_active","=",true],"|",["company_ids","in",[公司ID]],["company_ids","=",false]]]`，`kwargs={"fields":["id","name","company_ids","is_active","document_type"],"limit":100,"offset":0}`，替换实际公司 ID 并分页。此筛选用于比较目标公司当前可用的启用类型。附录 B 另按模板现状范围核实停用与归档语义，读取目标公司分配及空分配记录，并展示实际启用状态。岗位权限须单独核验；其他模型的空公司语义不能照搬。编号规则查 `dy.expense.document.type.sequence` 的 `company_id/doc_type_id/doc_sequence_id`，不能套用类型本身不存在的 `company_id/active/code` 或用空编号查询误判缺失。
- 城市淡旺季：查 `dy.expense.city.season` 的 `name/code/low_season_ids/peak_season_ids/active`；没有独立公司及生效日期字段。月份/日期定义按字段元数据返回的关联模型继续核验。
- 单据权限：查 `dy.expense.permission.configuration` 的 `company_id/document_type/is_active/effective_date/expiration_date/line_ids`，再读 `dy.expense.permission.configuration.line` 的部门、员工、提交及查询权限。`is_active` 按服务器今天计算，不是独立启用开关；目标业务日期按完整起止日期推算，缺失/异常日期另列待核实，不能当作历史快照。
- 费用单据样例：申请用 `dy.expense.requisition`、借款用 `dy.expense.payment.requisition`、还款用 `dy.expense.repayment.requisition`；按实际 `state/company_id` 过滤，读取最小字段，按公司分组核验隔离。
- 费用与总账期间：查 `dy.fin.account.period` 的 `expense_period_status` 与总账 `state`，按公司、账套和确认业务日期筛选。总账开放不代表费用开放，状态快照不证明关账检查、开关顺序或岗位权限已验证。
- 政策头与明细：先核对 `dy.expense.policy` 的公司分配字段、实际菜单与记录规则；公司适用关系使用 `company_ids`，不能用可空的单值 `company_id` 代替。附录现状的主查询按下节的公司分配规则执行。比较目标公司的正式要求时，空分配政策须先核实共享适用性，再按来源明确的政策与费用项目比较，再用 `dy.expense.policy.line.expense_policy` 关联全部已核实范围的头 ID。子行继承头范围，不额外按行上可空的 `company_id` 过滤共享政策。按目标业务日期以 `effective_date <= as_of` 且 `expiry_date >= as_of` 统计有效明细，空起始/截止日分别视为无边界；同时保留全部明细数，核验城市、职称、淡旺季及 `control_level`。`warning` 与 `prohibit` 不等同，数量相符不能替代边界算例。
- 预算规则：科室预算查 `dy.budget.control.execution.rule` 的 `is_active_flag/date_from/date_to/source_doc/effective_node`；专项费用规则查 `dy.hrfm.expense.execute.rule` 的 `active_flag/date_from/date_to/source_doc/execute_node/effective_node`，并按当前费用检查适用的 `source_doc` 白名单限定，排除合同等其他业务来源规则。来源明确不启用、不续期的历史规则不要求补建；按申请/报销、节点和业务日期分别判断，子行数量或单个启用开关不足以证明主规则有效。
- OCR 席别映射：如本期交付席别识别，先核对 `ocr_expense` 实际版本及 `dy.seat.classification.mapping` 的字段元数据，再分页读取公司、票种、承运人、座位文本和席别。依据运行时匹配键重建每张票的全部候选，检查跨公司同键冲突，以及空承运人与精确承运人同时命中的重叠；不能仅按公司内重复统计判定唯一。还需用目标公司正例、跨公司反例和精确/通用承运人边界例验证实际命中，源码中的 `LIMIT 1` 且无排序不能当作唯一性保证。

## 附件现状与要求核验

申请项目、费用项目及其他有公司分配关系的配置页：先用字段元数据确认真实归属字段及类型，附录现状分别采集目标公司分配与空分配两部分，不只查 `company_ids in [公司ID]`。空分配是否共享未确认时保留这些记录并披露适用性缺口，不据此判定目标公司配置存在或符合。没有公司字段的配置不附加公司筛选。费用政策头也按此规则采集。

费用政策的 control_level（模板列“超标控制”）必须导出已核实的中文 selection 标签及原始键；若字段元数据未返回标签，按确切模型字段查中文翻译并核验每个实际键。不能直接把 warning、prohibit 等英文键当中文展示，也不能将二者解释成相同控制方式。

附录页行粒度：费用政策以 dy.expense.policy.line 为主行，权限配置以 dy.expense.permission.configuration.line 为主行；各自按真实父 ID 回查头字段并重复到每条明细。头记录引用的明细 ID 与明细模型分页结果必须完整对齐。单据类型中的全员、角色、用户权限分配应分别读取真实关联，保留分配种类；多个互不关联数组不按位置拼接。个税配置先从菜单和模板原文确认真实主/明细模型，再按每条规则或范围明细输出，保留父记录 ID 与区间、公式的对应关系。

单据页面：读取 `dy.expense.page.configuration` 的 `document_type/page_type/column_number` 中文 Selection 元数据并填入 `labels`，输出“中文（原值）”，不能在中文标签已返回时仍填空映射。只读 RPC 固定使用 `lang=zh_CN`，关联显示名也读取系统中文；字段清单的 `dy.expense.page.header.fields.field` 关联 `dy.base.lookup.value`，按真实 ID 读取名称，不能将同一英文在不同快码记录间全局替换。若中文仍缺失，再按共享流程核实 `ir.translation` 的模型、字段、原文及记录 ID，实际不存在翻译时才保留原值并注明待核实。 快码中文按真实 res_id 和匹配的 src 核对 ir.translation 中 lang=zh_CN、type=model、name=dy.base.lookup.value,name 的记录。枚举翻译按模型、字段和原始标签核实。

004｜单据页面清单的“适用单据类型”：主查询从 `dy.expense.page.configuration` 读取 `id/page_type`，核对主查询证据中的模型后再使用这些 ID。按原值分组，针对 `edit` 页 ID 用 `module in [...]`、针对 `review` 页 ID 用 `review_page_id in [...]` 分别以 `active_test=false` 完整分页反查 `dy.expense.document.type`，读取 ID、名称及对应外键。该列沿用组合映射，例如 `{"fields":{"编辑页":{"query":"editTypes","reverse_field":"module","target_field":"name"},"审核页":{"query":"reviewTypes","reverse_field":"review_page_id","target_field":"name"}},"separator":"、"}`。每行只取对应反查的全部名称并去重，完整查询无匹配显示“未设置”。页面的 `document_type` 仅用于“单据类型*”。

单据页面的空 `company_ids` 不影响该行及其关联列导出。公司名称按真实 ID 关联；空分配显示“未设置”，适用性单独说明。不能仅导出页面头而将可查询的字段列表统一列为未映射：沿头记录的 `page_header_fields` 读取显示、必输、只读及排序；沿 `page_fields`、`page_transfer_fields` 保留单据行与转账字段属性；沿 `expense_tree_fields` 和 `requisition_tree_fields` 读取明细概览，按 `is_visible` 及 `sequence` 展示。字段名称优先用该配置行真实非空的 `string`，否则取 `field/field_id` 关联快码的中文名称；不得从页面名称、英文词形或其他页面推测。逐个核对头记录引用 ID 与实际子行，汇总字符串必须包含全部符合条件的子行，不能只读首个查询分页；现有模板列承载不了的独立汇总属性须明确具体字段及缺口，不把“明细概览”“金额合计”“单据头列表”混为同一含义。

关联 ID 较多时，优先核实子表的父关联字段，用页面 ID 筛选后完整分页，并核对返回子行 ID 集合与主表引用集合完全一致；也可使用不重叠的小批 ID 查询。必须检查真实追踪中的 `domain_truncated`，筛选条件被截断时重新取证，不能将截断证据提交为完整关联查询。

- Word 模板：`dy.base.word.report.config` 本身没有适用单据外键。用模板 ID 反查 `dy.expense.document.type.print_template_id`，读取 `name/company_ids/print_template_id`，核对公司范围后使用 `reverse_field=print_template_id` 填“单据类型”。有跨范围引用而无法安全拆分时披露范围缺口；引用关系不代替打印样张。
- 费用打印沿单据的实际按钮核对模板、单据状态及输出格式。当前 `dy_expense` 实现取 `expense_document_type_id.print_template_id`，核对关联模板的 `report_file` 是否已上传，以及单据类型的 `word2pdf`。在所验医院和确认的单据类型内找候选。报销单 `dy.expense.report`、借款单 `dy.expense.payment.requisition` 的打印条件为批准、复核或付款，申请单 `dy.expense.requisition` 为批准、部分报销、已报销或关闭，且均需有效模板绑定。单笔与批量分别核验，批量中任一符合打印条件的单据启用 `word2pdf` 时，整批使用 PDF 预览。部署分支不一致时按已核实的入口和状态取证。Word 预览与 PDF 输出分别验收，核对输出所含单据标识、医院及验收范围。单据下无已保存 PDF 只能说明未取得该类附件。费用巡检仅核对临时向导的元数据和源码，实际样张作为独立业务证据获取。
- 审批流：按 `hrp.base.wkf.activities` 回读 `hrp.base.wkf.activity` 的 `wkf_id/name/approver_type/approver_source/related_person/wkf_role_id/condition_id`，按真实节点 ID 反查 `hrp.base.wkf.transition.from_activity_id`，读取与核对 `to_activity_id/domain_final/condition_description`。按流转起点归组，核对起讫节点是否同属该流程；条件说明为空不等于无条件。导出节点对应的审批来源、角色和流转条件，不用这份配置推断具体单据的最终审批人。

上述配方中的需求名称、期间及业务分支用于要求级核验；生成配置附件时，除员工和角色名单外，不用需求列举项限制当前项目及适用共享配置的现状清单。启用和归档记录按模型真实语义披露，不把未启用等同不存在。员工与角色先沿当前模板配置路径核对实际菜单、动作和持久模型，再读取编号、名称及真实关系字段；关联用户、公司、权限组和授权日期须分别取得真实只读证据并按记录 ID 连接，不按名称拼接。无法确定关联或字段含义的列留空并说明原因，不能将 ID 数组冒充业务名称。
