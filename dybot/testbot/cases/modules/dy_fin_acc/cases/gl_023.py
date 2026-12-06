"""GL-023 标准用例定义。"""

CASE = {'id': 'GL-023',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 项目启用批量结转\n前置条件/测试数据: 多项结转任务含一项异常\n本项目选择: 待确认',
 'steps': '业务域: 期末处理\n'
          '流程/功能: 批量结转与失败恢复\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 通用转账 > 通用转账结果\n'
          '测试操作步骤: 批量生成适用的财务及预算结转凭证，加入失败样本，核对逐项状态、提交结果及修正后的重试。\n'
          '建议证据: 任务明细、失败项、凭证计数\n'
          '验收依据: 通用转账和批量处理规则',
 'expected': '1）批量结转逐项显示成功或失败结果。\n2）失败项提示原因。重新处理失败项不会重复生成已成功凭证。',
 'assertions': [{'id': 'empty_batch_selection_is_rejected', 'expected': True},
                {'id': 'empty_selection_submits_no_background_request', 'expected': True},
                {'id': 'empty_selection_wizard_is_cleaned', 'expected': True},
                {'id': 'batch_failure_keeps_prior_success_and_exposes_reason', 'expected': True},
                {'id': 'retry_processes_corrected_item_without_duplicate_success', 'expected': True},
                {'id': 'batch_test_templates_results_and_wizard_are_cleaned', 'expected': True}]}
