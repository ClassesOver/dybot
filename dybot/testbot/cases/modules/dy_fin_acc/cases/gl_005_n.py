"""GL-005-N 标准用例定义。"""

CASE = {'id': 'GL-005-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n'
                  '2、按项目所用凭证来源的规则验证审核、签字和登账\n'
                  '前置条件/测试数据: 配置审核/签字流程及对应角色\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 审核、签字与登账\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 按凭证来源规则完成审核、签字和登账。测试绕过必经步骤、重复操作、同人审核限制及批量混合状态样本（如开放批量）。通过统一界面的工具栏流转并核对操作反馈。\n'
          '建议证据: 各状态截图、操作日志\n'
          '验收依据: 财务凭证新版入口及项目审核、签字与登账规则',
 'expected': '状态、经办人及入账结果符合规则。必经环节无法跳过，违规记录受限，重复提交不重复记账。',
 'assertions': [{'id': 'required_steps_enforced_in_ui', 'expected': True},
                {'id': 'states_and_operators_match', 'expected': True},
                {'id': 'self_audit_respects_journal', 'expected': True},
                {'id': 'posting_log_matches_lines', 'expected': True},
                {'id': 'duplicate_actions_rejected', 'expected': True},
                {'id': 'mixed_batch_respects_status', 'expected': True}]}
