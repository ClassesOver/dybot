"""GL-013-N 标准用例定义。"""

CASE = {'id': 'GL-013-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n'
                  '2、项目对该类凭证启用辅助核算或往来核算\n'
                  '前置条件/测试数据: 科目关联部门/项目/往来等维度\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 辅助核算及往来\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 1）在要求辅助项的科目行测试完整、缺失、停用、越权和多维组合\n'
          '2）查询辅助明细复核辅助分录弹窗及保存后的展示。\n'
          '建议证据: 凭证行、辅助账明细\n'
          '验收依据: 财务凭证新版入口及项目辅助核算及往来规则',
 'expected': '1）辅助核算信息可按凭证业务要求录入并保存。\n2）缺少必需辅助信息或选择无效项目时，系统提示并阻止继续处理。',
 'assertions': [{'id': 'missing_analytic_blocks_save_or_post', 'expected': True},
                {'id': 'configured_analytic_is_persisted', 'expected': True},
                {'id': 'test_vouchers_are_cleaned_up', 'expected': True}]}
