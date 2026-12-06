"""GL-031-N 标准用例定义。"""

CASE = {'id': 'GL-031-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n'
                  '2、项目开放凭证导出时，增加导出验证\n'
                  '3、项目开放序时账时，增加序时账验证\n'
                  '前置条件/测试数据: 包含多个类别、日期及状态凭证\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 凭证查询、凭证行查询及导出\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '总账管理 > 新凭证界面 > 财务凭证行查询\n'
          '测试操作步骤: 按日期、凭证号、来源、状态及关键字查询。查看凭证和分录，核对汇总、排序、分页及可用的导出。项目提供序时账时对照同条件结果。\n'
          '建议证据: 查询条件与结果样本\n'
          '验收依据: 财务凭证新版入口及项目凭证查询、凭证行查询及导出规则',
 'expected': '凭证和分录归属、金额及查询范围一致。分页完整，可用的导出与筛选结果相符。',
 # 查询结果来自凭证模型，行级借贷汇总独立读取 account.move.line。
 'assertions': [{'id': 'voucher_number_filter_matches', 'expected': True},
                {'id': 'date_source_state_and_keyword_filters_match', 'expected': True},
                {'id': 'voucher_search_sorting_matches', 'expected': True},
                {'id': 'voucher_pagination_has_no_duplicates_or_gaps', 'expected': True},
                {'id': 'voucher_rows_reconcile_to_header_totals', 'expected': True}]}
