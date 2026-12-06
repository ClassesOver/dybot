"""GL-033 标准用例定义。"""

CASE = {'id': 'GL-033',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 项目启用现金或银行日记账\n前置条件/测试数据: 现金银行科目及日记账配置\n本项目选择: 待确认',
 'steps': '业务域: 报表查询\n'
          '流程/功能: 现金/银行日记账\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 出纳管理 > 现金日记账\n'
          '总账管理 > 出纳管理 > 银行存款日记账\n'
          '总账管理 > 出纳管理 > 现金银行余额表\n'
          '测试操作步骤: 1）查询/打印日记账及余额表\n'
          '2）核对期初、收入、支出、期末和银行/现金维度\n'
          '建议证据: 日记账与余额表\n'
          '验收依据: 现金、银行账簿口径',
 'expected': '1）现金或银行日记账按所选账户、期间及日期条件显示对应记录。\n2）查询结果中的余额及记录顺序按当前页面展示规则呈现。',
 'assertions': [{'id': 'cash_bank_journal_matches_source_entries', 'expected': True},
                {'id': 'cash_bank_balance_report_matches_register_totals', 'expected': True}]}
