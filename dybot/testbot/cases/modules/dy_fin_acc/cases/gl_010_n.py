"""GL-010-N 标准用例定义。"""

CASE = {'id': 'GL-010-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 项目采用新版凭证界面\n前置条件/测试数据: 多个凭证类型/期间\n本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 凭证编号与期间序列\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 1）跨日期、凭证类别、公司连续创建凭证\n'
          '2）验证编号唯一、连续规则及并发创建\n'
          '建议证据: 编号序列样本、并发结果\n'
          '验收依据: 财务凭证新版入口及项目凭证编号与期间序列规则',
 'expected': '1）生成的凭证编号符合当前编号规则且不重复。\n2）跨公司、期间及并发创建时，编号归属正确。',
 'assertions': [{'id': 'drafts_receive_numbers_in_selected_period', 'expected': True},
                {'id': 'numbers_are_unique_within_period_and_journal', 'expected': True},
                {'id': 'numbering_test_vouchers_are_cleaned', 'expected': True}]}
