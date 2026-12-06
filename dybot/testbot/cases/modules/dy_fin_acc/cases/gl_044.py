"""GL-044 标准用例定义。"""

CASE = {'id': 'GL-044',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目使用总账会计期间管理\n'
                  '2、多公司项目增加公司切换和数据归属验证\n'
                  '前置条件/测试数据: 跨月、跨年、闰日样本。多公司另备不同公司样本。\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 非功能/稳定性\n'
          '流程/功能: 多公司/期间边界\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 总账配置 > 会计日历 > 会计期间\n'
          '总账管理 > 账簿 > 财务会计账簿 > 财务科目余额表\n'
          '总账管理 > 账簿 > 预算会计账簿 > 预算科目余额表\n'
          '测试操作步骤: 在所选凭证入口验证月末、次月、跨年、闰日和时区日界线。多公司验证切换及跨公司关联，核对财务和预算的账簿归属。\n'
          '建议证据: 边界日期样本、账簿结果\n'
          '验收依据: 会计期间和公司归属规则',
 'expected': '1）所选公司、日期及期间信息正确显示在当前凭证或处理结果中。\n2）跨期或跨公司操作不符合规则时，系统阻止并提示。',
 'assertions': [{'id': 'period_start_and_end_dates_are_inclusive', 'expected': True},
                {'id': 'month_fiscal_year_and_leap_day_boundaries_resolve', 'expected': True},
                {'id': 'period_lookup_stays_with_selected_company', 'expected': True}]}
