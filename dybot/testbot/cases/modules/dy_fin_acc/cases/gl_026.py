"""GL-026 标准用例定义。"""

CASE = {'id': 'GL-026',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 项目启用银行对账\n前置条件/测试数据: 测试银行对账单模板/数据\n本项目选择: 待确认',
 'steps': '业务域: 对账\n'
          '流程/功能: 银行对账单导入\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 出纳管理 > 银行对账\n'
          '测试操作步骤: 1）导入格式正确、列缺失、重复行、日期/金额异常数据\n'
          '2）核对导入映射和重复检测\n'
          '建议证据: 导入文件结构、对账单记录\n'
          '验收依据: 银行对账单模板及导入规则',
 'expected': '1）符合模板格式的银行对账单成功导入，页面显示的记录与文件一致。\n2）格式错误或重复数据被识别并给出提示。',
 'assertions': [{'id': 'valid_statement_row_matches_template_mapping', 'expected': True},
                {'id': 'missing_column_is_rejected_without_changes', 'expected': True},
                {'id': 'invalid_date_is_rejected_without_changes', 'expected': True},
                {'id': 'missing_amount_is_rejected_without_changes', 'expected': True},
                {'id': 'duplicate_statement_rows_are_rejected_without_changes', 'expected': True},
                {'id': 'statement_import_test_rows_are_cleaned', 'expected': True}]}
