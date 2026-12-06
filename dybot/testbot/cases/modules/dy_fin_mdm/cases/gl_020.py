"""GL-020 标准用例定义。"""

CASE = {'id': 'GL-020',
 'expected_revision': 0,
 'module': 'dy_fin_mdm',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 1、项目使用总账会计期间管理\n'
                  '2、按项目流程验证开期和关账\n'
                  '3、项目授权重启期间时，增加重启验证\n'
                  '前置条件/测试数据: 隔离账套中准备一个无凭证的未来期间；验证未完成凭证阻止关账时，需存在开放期间和未完成凭证\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 期末处理\n'
          '流程/功能: 期间打开/关闭/结账\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 总账配置 > 会计日历 > 会计期间\n'
          '测试操作步骤: 在隔离账套打开一个无凭证的未来期间并关账，核对状态后恢复原状态。选择存在未完成凭证的开放期间尝试关账，确认系统阻止且期间状态不变。项目确认授权重启岗位后，再补充已结账期间重启及关闭期间凭证操作验证。\n'
          '建议证据: 期间状态、阻断提示、审计\n'
          '验收依据: 会计期间和关账规则',
 'expected': '1）期间打开、关闭或结账操作成功后，期间状态正确更新。\n2）对已关闭期间执行不允许的凭证操作时，系统阻止并提示。',
 'assertions': [{'id': 'future_period_open_updates_state', 'expected': True},
                {'id': 'empty_open_period_close_updates_state', 'expected': True},
                {'id': 'temporary_period_state_is_restored', 'expected': True},
                {'id': 'unposted_voucher_blocks_period_close', 'expected': True},
                {'id': 'period_remains_open_after_close_is_rejected', 'expected': True}]}
