"""GL-004-N 标准用例定义。"""

CASE = {'id': 'GL-004-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 项目采用新版凭证界面\n前置条件/测试数据: 准备停用/父级/不允许记账科目\n本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 必填与科目有效性\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 1）遗漏必填字段\n'
          '2）使用无效科目、父级科目、跨公司科目，执行保存、审核及登账\n'
          '建议证据: 字段错误及状态证据\n'
          '验收依据: 财务凭证新版入口及项目必填与科目有效性规则',
 'expected': '1）缺少必填内容或使用不可用科目时，系统阻止保存或提交。\n2）错误提示能指出需修正的内容。',
 'assertions': [{'id': 'required_field_rejected', 'expected': True},
                {'id': 'valid_account_selectable', 'expected': True},
                {'id': 'inactive_account_excluded', 'expected': True},
                {'id': 'parent_account_excluded', 'expected': True},
                {'id': 'other_company_account_excluded', 'expected': True},
                {'id': 'invalid_account_submission_blocked', 'expected': True}]}
