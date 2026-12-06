"""GL-045 标准用例定义。"""

CASE = {'id': 'GL-045',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 按项目部署规模和约定的响应阈值验证\n'
                 '前置条件/测试数据: 准备脱敏大数据量或压测副本，并配置 DYBOT_GL045_MIN_ROWS（最小分录数）、'
                 'DYBOT_GL045_MAX_SECONDS（单次账簿、余额表或导出耗时）和 DYBOT_GL045_PAGE_SIZE（分页条数）\n'
                 '本项目选择: 待确认',
 'steps': '业务域: 非功能/稳定性\n'
          '流程/功能: 查询性能与大数据量\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 账簿 > 财务会计账簿 > 财务科目余额表\n'
          '总账管理 > 账簿 > 财务会计账簿 > 财务科目明细账\n'
          '总账管理 > 账簿 > 预算会计账簿 > 预算科目余额表\n'
          '总账管理 > 账簿 > 预算会计账簿 > 预算科目明细账\n'
          '测试操作步骤: 对项目选定的凭证入口及财务和已启用的预算账簿执行峰值查询，抽查分页、穿透、汇总和批量导出。\n'
          '建议证据: 压测规模、耗时、资源指标\n'
          '验收依据: 项目响应时限与数据完整性验收标准',
 'expected': '1）在约定数据量下，当前查询或操作在项目约定时限内完成。\n2）查询结果完整显示，无重复记录或分页缺失。',
 'assertions': [{'id': 'ledger_query_within_project_response_threshold', 'expected': True},
                {'id': 'ledger_query_pages_are_complete', 'expected': True},
                {'id': 'financial_balance_query_meets_project_response_threshold', 'expected': True},
                {'id': 'financial_batch_export_meets_project_response_threshold', 'expected': True},
                {'id': 'financial_batch_export_matches_selected_source_rows', 'expected': True},
                {'id': 'budget_ledger_query_when_enabled_meets_project_threshold', 'expected': True},
                {'id': 'budget_ledger_pages_when_enabled_are_complete', 'expected': True},
                {'id': 'budget_balance_query_when_enabled_meets_project_threshold', 'expected': True},
                {'id': 'budget_batch_export_when_enabled_meets_project_threshold', 'expected': True},
                {'id': 'budget_batch_export_when_enabled_matches_source_rows', 'expected': True}]}
