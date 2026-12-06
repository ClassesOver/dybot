"""GL-016-N 标准用例定义。"""

CASE = {'id': 'GL-016-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n2、项目在所选界面开放凭证模板操作\n前置条件/测试数据: 准备标准业务凭证\n本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 凭证模板保存与调用\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 1）保存模板后按模板创建凭证\n'
          '2）更改科目/辅助项配置后重用模板\n'
          '建议证据: 模板配置与新凭证\n'
          '验收依据: 财务凭证新版入口及项目凭证模板保存与调用规则',
 'expected': '1）模板保存成功，调用后按模板内容生成已创建状态的凭证。\n2）模板引用失效或内容不符合要求时，系统给出提示且不生成错误凭证。',
 'assertions': [{'id': 'template_is_saved_with_source_voucher_lines', 'expected': True},
                {'id': 'calling_template_creates_matching_balanced_draft', 'expected': True},
                {'id': 'source_generated_vouchers_and_template_are_cleaned', 'expected': True}]}
