"""GL-024 标准用例定义。"""

CASE = {'id': 'GL-024',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 项目启用现金或银行月结\n前置条件/测试数据: 具备银行现金日记账数据\n本项目选择: 待确认',
 'steps': '业务域: 期末处理\n'
          '流程/功能: 出纳月末结转\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 出纳管理 > 出纳月结\n'
          '测试操作步骤: 1）执行月末结转，核对余额带入新期间、日期和重复运行限制\n'
          '建议证据: 月结前后余额\n'
          '验收依据: 出纳余额与月结规则',
 'expected': '1）月末结转处理成功，结转结果及目标期间信息显示正确。\n2）重复执行时按系统规则阻止或提示，避免重复结转。',
 'assertions': [{'id': 'unconfirmed_cash_register_blocks_month_close', 'expected': True},
                {'id': 'rejected_month_close_preserves_period_state', 'expected': True},
                {'id': 'confirmed_cash_register_allows_month_close', 'expected': True},
                {'id': 'repeated_month_close_does_not_change_closed_state', 'expected': True},
                {'id': 'reversed_test_month_close_restores_original_state', 'expected': True}]}
