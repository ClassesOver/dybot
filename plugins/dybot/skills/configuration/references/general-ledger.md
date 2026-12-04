# 总账配置定位

按需求选取入口，关联事实不自动形成配置顺序。

| 需求叫法 | 首轮检索词/技术线索 | 实时核对重点 |
| --- | --- | --- |
| 科目、结构、辅助核算 | dy_fin_mdm、dy.fin.account.structure、dy.fin.account.analytic.plan | 公司、必填字段、结构关联、已有记录唯一性 |
| 科目分配 | dy.fin.account.distribution、company_distribute_ids、account.account | 核对真实关联模型；分配头及公司行递归验收，生成实际科目另行读取公司、分配来源与相关字段 |
| 期间、期间模板 | dy.fin.account.period、dy.fin.account.period.template | 业务日期、公司、期间状态；临时向导不是状态事实源 |
| 预算科目映射 | account.mapping、dy_fin_gaap | 财务与预算科目关系及实际安装模块 |
| 凭证生成规则 | dy_fin_pf、dy.fin.pf.account.move.generation.rule | 条件与影响因素、源码约束、账套已有规则 |

通用 create/write 的原生覆盖方法可能产生额外业务效果，须展示确认并另行验收；不通过配置入口调用过账、开关账、结转、反过账等独立业务按钮；权限或字段不支持时转为明确的人工事项。模型出现于 Knowledge 不代表允许写入。

### 核验科目分配生成的实际科目

1. 先核对分配头的真实 ID 和已分配的目标医院。逐家在 `account.account` 上用 `dy_odoo_record_search` 按 `company_id` 和 `distribution_id` 同时筛选，取第一页（`offset=0, limit=2`）。分配头、医院分配行和实际科目的 ID 不通用；不能仅凭科目编码匹配。
2. 唯一命中后，用 `dy_odoo_record_read` 回读该实际科目的编码、名称、公司、科目结构、分配来源及有效状态，与本次确认目标逐项比对。字段名以当前账套元数据为准，只有回读相符才确认该医院的科目已生成。
3. `search_read` 为空不能判定未生成。原生 `search` 零条或回读不可用时记“未核实”；命中两条即记“候选冲突”；回读值不符则列明差异。保留已成功的分配写入状态，不据此重复创建。
