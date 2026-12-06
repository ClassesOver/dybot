"""GL-028 标准用例定义。"""

CASE = {'id': 'GL-028',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 项目启用银行余额调节表\n前置条件/测试数据: 存在已匹配/未匹配流水\n本项目选择: 待确认',
 'steps': '业务域: 对账\n'
          '流程/功能: 银行余额调节表\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 出纳管理 > 银行对账\n'
          '测试操作步骤: 1）生成余额调节表并核对账面余额、银行余额、未达项及期间筛选\n'
          '建议证据: 调节表导出、勾稽计算\n'
          '验收依据: 调节表和银行未达项口径',
 'expected': '1）输入查询条件后，调节表显示符合条件的结果。\n2）无符合条件的数据时显示空结果或明确提示。筛选条件生效。',
 # 金额取自原始对账流水独立复算，与 Odoo 实际渲染的调节表比对。
 'assertions': [{'id': 'report_matches_selected_period', 'expected': True},
                {'id': 'unmatched_flows_and_adjusted_balances_match', 'expected': True},
                {'id': 'empty_period_selection_has_no_report_rows', 'expected': True}]}
