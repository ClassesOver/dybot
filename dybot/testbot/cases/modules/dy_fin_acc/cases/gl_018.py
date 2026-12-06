"""GL-018 标准用例定义。"""

CASE = {'id': 'GL-018',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目启用总账定期凭证生成\n2、按项目实际使用的财务或预算模板验证\n前置条件/测试数据: 设定频率、有效期及模板\n本项目选择: 待确认',
 'steps': '业务域: 总账内生成\n'
          '流程/功能: 定期凭证生成\n'
          '适用界面: 共用\n'
          '系统操作路径: 总账管理 > 总账配置 > 凭证 > 凭证模板\n'
          '测试操作步骤: 使用适用的财务及预算模板生成当期和跨期凭证，验证重复执行、停用模板、校验失败及修正重试。\n'
          '建议证据: 计划定义、凭证清单\n'
          '验收依据: 总账凭证模板和生成口径',
 'expected': '生成结果符合模板类别、日期及分录。按规则处理重复或错误，成功生成的凭证可追溯。',
 'assertions': [{'id': 'periodic_template_saves_balanced_entries', 'expected': True},
                {'id': 'selected_date_generates_draft_in_open_period', 'expected': True},
                {'id': 'generated_draft_matches_template_entries', 'expected': True},
                {'id': 'periodic_template_and_generated_draft_are_cleaned', 'expected': True}]}
