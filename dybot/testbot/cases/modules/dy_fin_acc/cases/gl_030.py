"""GL-030 标准用例定义。"""

CASE = {'id': 'GL-030',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 1、项目使用总账财务账簿\n'
                  '2、按项目开放的总账、明细账和凭证穿透入口验证\n'
                  '前置条件/测试数据: 已登账凭证，含多科目/辅助维度\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 财务账簿\n'
          '流程/功能: 总账/明细账与凭证穿透\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 账簿 > 财务会计账簿 > 财务科目总账\n'
          '总账管理 > 账簿 > 财务会计账簿 > 财务科目明细账\n'
          '测试操作步骤: 1）按科目、期间、日期过滤总账与明细账\n'
          '2）从余额穿透凭证并核对排序、借贷累计、期初余额\n'
          '建议证据: 总账、明细账、凭证号\n'
          '验收依据: 财务账簿及凭证穿透口径',
 'expected': '1）总账或明细账按所选科目、期间等查询条件显示对应结果。\n2）分页、排序及凭证穿透操作返回与当前选中记录对应的信息。',
 # 从原始分录复算借贷额，使用报表返回的真实窗口动作和记录 ID 验证穿透。
 'assertions': [{'id': 'ledger_scope_and_amounts_match', 'expected': True},
                {'id': 'detail_rows_sorted_and_balances_match', 'expected': True},
                {'id': 'drilldown_list_filters_and_pages_match', 'expected': True},
                {'id': 'detail_drilldown_opens_source_voucher', 'expected': True}]}
