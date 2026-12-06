"""GL-022 标准用例定义。"""

CASE = {'id': 'GL-022',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 1、项目使用总账期末结转或通用转账\n'
                  '2、按项目启用的结转场景和凭证类型选择样本\n'
                  '前置条件/测试数据: 模拟有余额、无余额、借贷双方余额及多辅助维度\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 期末处理\n'
          '流程/功能: 结转计算与生成凭证\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 期末 > 期末结转\n'
          '总账管理 > 通用转账 > 通用转账结果\n'
          '测试操作步骤: 从项目采用的入口计算、预览并生成适用的财务及预算结转凭证。核对期末余额、借贷方向、辅助项、期间及重复生成结果。\n'
          '建议证据: 试算表、结转结果、凭证\n'
          '验收依据: 期末结转和通用转账取数规则',
 'expected': '1）结转计算结果符合本次选择的期间、科目和业务范围。\n2）生成的结转凭证金额及借贷方向符合计算结果，重复执行不重复生成。',
 'assertions': [{'id': 'completed_monthly_carry_forward_rejects_duplicate_run', 'expected': True},
                {'id': 'duplicate_run_preserves_completed_result', 'expected': True},
                {'id': 'linked_carry_forward_vouchers_are_balanced_in_selected_period', 'expected': True},
                {'id': 'first_monthly_carry_forward_run_creates_balanced_vouchers', 'expected': True},
                {'id': 'first_run_carry_forward_results_are_cancelled_and_cleaned', 'expected': True}]}
