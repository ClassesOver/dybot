"""GL-011 标准用例定义。"""

CASE = {'id': 'GL-011',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目启用凭证断号整理或编号重置\n2、仅在测试账套执行\n前置条件/测试数据: 备份测试数据。选定可控编号段\n本项目选择: 待确认',
 'steps': '业务域: 凭证生命周期\n'
          '流程/功能: 编号重置/断号整理\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 期末 > 凭证编号处理 > 凭证断号表查看\n'
          '总账管理 > 期末 > 凭证编号处理 > 凭证编号整理\n'
          '测试操作步骤: 预览范围后按规则整理财务和已启用的预算凭证编号。核对同号关联、已打印、已登账和跨期样本。\n'
          '建议证据: 执行前后清单、审计日志\n'
          '验收依据: 项目凭证编号与断号规则',
 'expected': '仅处理选定范围。编号无冲突，配对关系正确，未选凭证无变更。',
 'assertions': [{'id': 'closed_period_voucher_number_change_is_rejected', 'expected': True},
                {'id': 'closed_period_voucher_number_and_lines_are_unchanged', 'expected': True},
                {'id': 'number_change_test_wizard_is_cleaned', 'expected': True},
                {'id': 'isolated_number_reset_has_detectable_gap', 'expected': True},
                {'id': 'number_reset_resequences_moves_and_lines', 'expected': True},
                {'id': 'number_reset_preserves_outside_period_sample', 'expected': True},
                {'id': 'number_reset_updates_number_counter', 'expected': True},
                {'id': 'number_reset_writes_success_audit_log', 'expected': True},
                {'id': 'number_reset_wizard_is_cleaned', 'expected': True},
                {'id': 'enabled_budget_numbers_match_resequenced_budget_vouchers', 'expected': True},
                {'id': 'budget_number_reset_writes_audit_and_cleans_wizard', 'expected': True}]}
