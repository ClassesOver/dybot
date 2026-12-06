"""GL-029 标准用例定义。"""

CASE = {'id': 'GL-029',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 1、项目使用总账财务账簿\n'
                  '2、按项目实际使用的账套、会计期间和取数口径验证\n'
                  '前置条件/测试数据: 准备期初、发生额、余额及多级科目数据\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 财务账簿\n'
          '流程/功能: 科目余额表及试算平衡\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 账簿 > 财务会计账簿 > 财务科目余额表\n'
          '测试操作步骤: 1）按公司、期间、科目范围查询\n'
          '2）核对期初+借贷发生额=期末及借贷总额\n'
          '建议证据: 查询参数、导出、独立复算\n'
          '验收依据: 财务科目余额和试算平衡口径',
 'expected': '1）科目余额表按所选查询条件显示对应结果。\n'
             '2）选择“所有分录”或“已登账分录”时，结果分别符合对应查询口径。\n'
             '按科目方向复算期初、借贷发生额和期末余额，核对试算平衡。',
 # 已登账发生额从凭证明细核对，不直接拿报表使用的汇总底表充当发生额预期。
 'assertions': [{'id': 'report_respects_company_period_and_account', 'expected': True},
                {'id': 'posted_amounts_and_directed_balances_match', 'expected': True},
                {'id': 'unposted_adjustments_match', 'expected': True},
                {'id': 'trial_balance_and_totals_match', 'expected': True},
                {'id': 'parent_account_rollup_matches', 'expected': True}]}
