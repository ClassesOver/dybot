"""GL-035 标准用例定义。"""

CASE = {'id': 'GL-035',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 项目启用现金流量表及数据采集\n前置条件/测试数据: 有现金流映射、凭证及采集数据\n本项目选择: 待确认',
 'steps': '业务域: 报表查询\n'
          '流程/功能: 现金流量表与数据采集\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 期末 > 报表数据收集 > 现金流量明细收集\n'
          '总账管理 > 报表 > 现金流量表\n'
          '测试操作步骤: 1）运行数据采集及现金流量表\n'
          '2）核对经营/投资/筹资分类、现金净增加额及期初期末衔接\n'
          '建议证据: 采集记录、现金流报表\n'
          '验收依据: 现金流标记、采集及报表口径',
 'expected': '1）现金流量表按所选期间及查询条件显示对应结果。\n2）数据采集操作完成后，页面显示本次处理结果及异常提示（如有）。',
 'assertions': [{'id': 'cash_flow_detail_records_trace_to_vouchers', 'expected': True},
                {'id': 'cash_flow_report_uses_selected_company_and_period', 'expected': True}]}
