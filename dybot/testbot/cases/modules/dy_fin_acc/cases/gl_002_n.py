"""GL-002-N 标准用例定义。"""

CASE = {'id': 'GL-002-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 项目采用新版凭证界面\n前置条件/测试数据: 开放期间。制单角色\n本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 手工制单与保存凭证\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 1）创建多行借贷平衡凭证，分别保存凭证并确认状态为“已创建”、取消编辑、重新打开\n'
          '2）验证默认日期、公司、类别\n'
          '建议证据: 凭证编号、已创建状态、字段截图\n'
          '验收依据: 财务凭证新版入口及项目手工制单与保存凭证规则',
 'expected': '1）已创建凭证保存成功，状态保持为“已创建”。\n2）取消编辑后重新打开，凭证内容与保存时一致。\n3）必填项及默认值符合当前业务要求。',
 'assertions': [{'id': 'draft_state', 'expected': 'created'},
                {'id': 'saved_header_matches', 'expected': True},
                {'id': 'saved_lines_match', 'expected': True},
                {'id': 'discard_preserves_draft', 'expected': True}]}
