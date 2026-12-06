"""GL-021 标准用例定义。"""

CASE = {'id': 'GL-021',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 1、项目使用总账结转模板\n2、按项目采用的模板和取数规则验证\n前置条件/测试数据: 配置结转项目、模板、参数及借贷方向\n本项目选择: 待确认',
 'steps': '业务域: 期末处理\n'
          '流程/功能: 结转模板运行效果\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 总账配置 > 期末 > 结转模板定义\n'
          '总账管理 > 期末 > 期末结转\n'
          '测试操作步骤: 使用已确认的结转模板，运行正常、无取数和规则不完整的样本，核对各适用类型的结转科目、维度和金额。\n'
          '建议证据: 模板与参数快照\n'
          '验收依据: 经确认的项目结转方案',
 'expected': '模板取数、计算及范围符合方案。缺少必要条件时提示或阻止生成不合规凭证。',
 'assertions': [{'id': 'carry_forward_templates_match_company_and_period_type', 'expected': True},
                {'id': 'carry_forward_template_ranges_use_valid_company_accounts', 'expected': True},
                {'id': 'carry_forward_projects_have_defined_execution_order', 'expected': True},
                {'id': 'carry_forward_operation_ratios_total_one_hundred_percent', 'expected': True},
                {'id': 'carry_forward_template_run_generates_balanced_vouchers', 'expected': True},
                {'id': 'carry_forward_template_run_is_cancelled_and_cleaned', 'expected': True}]}
