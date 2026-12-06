"""GL-012-N 标准用例定义。"""

CASE = {'id': 'GL-012-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n2、项目在所选界面开放该类凭证的外币录入\n前置条件/测试数据: 外币、汇率与本位币配置\n本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 外币与汇率\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 1）输入外币金额、汇率、本位币金额\n'
          '2）测试汇率缺失、零值、负值、日期取值及舍入差异\n'
          '建议证据: 汇率、原币/本位币金额\n'
          '验收依据: 财务凭证新版入口及项目外币与汇率规则',
 'expected': '1）外币金额按输入汇率正确换算并显示。\n2）汇率无效或缺失时，系统提示并阻止不符合规则的提交。',
 'assertions': [{'id': 'foreign_amount_converts_at_entered_rate', 'expected': True},
                {'id': 'nonpositive_exchange_rate_is_rejected', 'expected': True},
                {'id': 'test_voucher_is_cleaned_up', 'expected': True}]}
