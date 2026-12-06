"""GL-046-N 标准用例定义。"""

CASE = {'id': 'GL-046-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n'
                  '2、项目开放扩展日志或附件时，增加相应的权限验证\n'
                  '前置条件/测试数据: 不同权限用户及含敏感信息的脱敏样本\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 凭证审计轨迹及数据范围\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 核对创建、修改、审核、签字及登账的可见人员和时间，核对可查询的日志、导出、附件访问权限。\n'
          '建议证据: 审计事件和权限验证\n'
          '验收依据: 财务凭证新版入口及项目凭证审计轨迹及数据范围规则',
 'expected': '可见处理轨迹与事实相符，无权限人员无法读取受限记录，证据已脱敏。',
 'assertions': [{'id': 'posted_voucher_has_consistent_audit_trail', 'expected': True},
                {'id': 'interface_displays_recorded_audit_metadata', 'expected': True},
                {'id': 'unauthorized_role_cannot_read_voucher', 'expected': True}]}
