"""GL-036-C 标准用例定义。"""

CASE = {'id': 'GL-036-C',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 项目开放财务账簿打印\n前置条件/测试数据: 多科目、多页账簿及不同权限角色。\n本项目选择: 待确认',
 'steps': '业务域: 财务账簿\n'
          '流程/功能: 三栏账打印\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 期末 > 账簿打印 > 财务三栏账打印\n'
          '测试操作步骤: 选取期间和科目打印，对照账簿金额、范围、页码及角色权限。\n'
          '建议证据: 打印及账簿结果\n'
          '验收依据: 三栏账模板和账簿口径',
 'expected': '打印与取数口径一致，输出完整，越权受限。',
 'assertions': [{'id': 'ledger_export_matches_voucher_entries', 'expected': True},
                {'id': 'ledger_export_respects_company_period_account', 'expected': True}]}
