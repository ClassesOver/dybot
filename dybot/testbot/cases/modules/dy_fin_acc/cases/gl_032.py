"""GL-032 标准用例定义。"""

CASE = {'id': 'GL-032',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 项目启用财务辅助核算\n前置条件/测试数据: 有辅助核算凭证\n本项目选择: 待确认',
 'steps': '业务域: 财务账簿\n'
          '流程/功能: 辅助余额/明细账\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 账簿 > 财务会计账簿 > 财务辅助核算余额表\n'
          '总账管理 > 账簿 > 财务会计账簿 > 财务辅助核算明细账\n'
          '总账管理 > 账簿 > 财务会计账簿 > 财务往来单位余额表\n'
          '总账管理 > 账簿 > 财务会计账簿 > 财务往来单位明细账\n'
          '测试操作步骤: 1）按辅助维度和组合查询余额、明细，并与总账科目余额核对\n'
          '建议证据: 辅助报表与对应总账\n'
          '验收依据: 财务辅助项及往来账口径',
 'expected': '1）辅助余额或明细账按所选辅助维度和查询条件显示对应结果。\n2）筛选条件变更后，查询结果随之更新。无数据时显示空结果或提示。',
 'assertions': [{'id': 'analytic_balance_report_respects_selected_dimensions', 'expected': True},
                {'id': 'analytic_detail_report_respects_selected_dimensions', 'expected': True},
                {'id': 'partner_balance_report_respects_selected_dimensions', 'expected': True},
                {'id': 'partner_detail_report_respects_selected_dimensions', 'expected': True}]}
