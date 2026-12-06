"""GL-034 标准用例定义。"""

CASE = {'id': 'GL-034',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目启用资产负债表或利润表\n2、相应报表的科目映射已完成\n前置条件/测试数据: 配置报表项目与科目映射\n本项目选择: 待确认',
 'steps': '业务域: 报表查询\n'
          '流程/功能: 资产负债表/利润表\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 报表 > 资产负债表\n'
          '总账管理 > 报表 > 利润表\n'
          '测试操作步骤: 1）按期间/公司运行报表\n'
          '2）比较科目余额映射、报表项目合计、上期/本期和零余额显示\n'
          '建议证据: 报表参数与导出\n'
          '验收依据: 财务报表取数与勾稽口径',
 'expected': '1）资产负债表或利润表按所选期间、公司等条件显示对应结果。\n2）查询条件变更后报表结果相应更新。无数据时显示空结果或提示。',
 'assertions': [{'id': 'balance_sheet_uses_selected_company_and_period', 'expected': True},
                {'id': 'profit_statement_uses_selected_company_and_period', 'expected': True}]}
