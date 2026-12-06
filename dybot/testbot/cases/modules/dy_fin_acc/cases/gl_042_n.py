"""GL-042-N 标准用例定义。"""

CASE = {'id': 'GL-042-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n'
                  '2、项目具备隔离测试环境\n'
                  '3、项目开放批量处理时，增加批量场景验证\n'
                  '前置条件/测试数据: 并发脚本或并行用户\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 凭证并发与重复提交\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 并行执行同一凭证保存、编号和登账，增加重复点击及混合状态样本。核对结果与有效记录数。\n'
          '建议证据: 请求时间线、记录数与日志\n'
          '验收依据: 财务凭证新版入口及项目凭证并发与重复提交规则',
 'expected': '冲突与失败有可识别结果，凭证号唯一，无重复凭证或账簿重复入账。',
 'assertions': [{'id': 'parallel_post_has_one_success_and_one_rejection', 'expected': True},
                {'id': 'one_voucher_and_one_post_log_remain', 'expected': True},
                {'id': 'test_voucher_is_cancelled_and_cleaned', 'expected': True}]}
