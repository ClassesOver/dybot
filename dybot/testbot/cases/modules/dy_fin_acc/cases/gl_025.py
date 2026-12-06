"""GL-025 标准用例定义。"""

CASE = {'id': 'GL-025',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目启用外币期末重估\n'
                  '2、所用重估规则生成预算分录时，增加预算分录验证\n'
                  '前置条件/测试数据: 准备外币余额及期末汇率\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 期末处理\n'
          '流程/功能: 外币期末重估\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 期末 > 重估凭证生成\n'
          '测试操作步骤: 1）运行重估规则，验证汇率选取、重估差额、生成凭证\n'
          '2）重复运行和冲回测试\n'
          '建议证据: 重估规则、差额计算、凭证\n'
          '验收依据: 总账外币重估与汇率口径',
 'expected': '1）重估处理生成的金额及方向符合本次汇率和业务输入。\n2）同一条件重复运行不会重复生成重估凭证。冲回操作结果正确。',
 'assertions': [{'id': 'rate_date_outside_period_is_rejected', 'expected': True},
                {'id': 'effective_date_outside_period_is_rejected', 'expected': True},
                {'id': 'preview_matches_selected_rate_and_balance', 'expected': True},
                {'id': 'preview_is_balanced_and_creates_no_voucher', 'expected': True},
                {'id': 'revaluation_generation_creates_balanced_draft_once', 'expected': True},
                {'id': 'repeated_revaluation_does_not_create_duplicate', 'expected': True},
                {'id': 'posted_revaluation_has_balanced_opposite_reversal', 'expected': True},
                {'id': 'revaluation_reversal_draft_is_cleaned_and_source_retained', 'expected': True},
                {'id': 'revaluation_validation_wizards_are_cleaned', 'expected': True}]}
