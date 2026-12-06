"""GL-015-N 标准用例定义。"""

CASE = {'id': 'GL-015-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n'
                  '2、项目开放文件附件或扩展字段时，按角色权限增加相应验证\n'
                  '前置条件/测试数据: 附件及扩展字段功能已开放\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 附件张数及附件权限\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 验证凭证附件张数的录入、必填控制及打印。存在文件附件或扩展字段时，增加保存、查阅和权限验证。\n'
          '建议证据: 附件关联与打印件\n'
          '验收依据: 财务凭证新版入口及项目附件张数及附件权限规则',
 'expected': '附件信息归属当前凭证，张数及打印口径正确。查看及下载权限按授权范围控制。',
 'assertions': [{'id': 'required_attachment_number_is_enforced_when_configured', 'expected': True},
                {'id': 'attachment_number_is_saved_on_test_voucher', 'expected': True},
                {'id': 'test_voucher_is_cleaned_up', 'expected': True}]}
