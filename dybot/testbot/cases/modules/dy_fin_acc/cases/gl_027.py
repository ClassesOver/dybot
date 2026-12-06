"""GL-027 标准用例定义。"""

CASE = {'id': 'GL-027',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 项目启用银行对账\n前置条件/测试数据: 账簿现金银行明细与流水样本\n本项目选择: 待确认',
 'steps': '业务域: 对账\n'
          '流程/功能: 银行流水匹配/差异处理\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 出纳管理 > 银行对账\n'
          '测试操作步骤: 1）执行自动/手工匹配\n'
          '2）测试一对一、多对一、金额/日期差异、未达项与取消匹配\n'
          '建议证据: 匹配关系、差异列表\n'
          '验收依据: 银行流水与账簿匹配规则',
 'expected': '1）符合条件的银行流水可完成匹配，匹配关系及金额显示正确。\n2）差异或取消匹配操作后，当前流水状态按操作结果更新。',
 'assertions': [{'id': 'manual_many_to_one_match_shares_one_mark', 'expected': True},
                {'id': 'unequal_manual_match_is_rejected', 'expected': True},
                {'id': 'cancel_reconciliation_clears_test_match', 'expected': True},
                {'id': 'test_reconciliation_rows_are_cleaned', 'expected': True}]}
