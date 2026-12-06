"""GL-008-N 标准用例定义。"""

CASE = {'id': 'GL-008-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n2、项目开放凭证复制\n前置条件/测试数据: 存在已创建及已登账凭证\n本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 复制凭证\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 1）分别复制凭证\n'
          '2）修改日期、编号、说明、金额后保存\n'
          '3）检查关联附件/辅助信息是否按规则复制\n'
          '建议证据: 源/目标差异、编号\n'
          '验收依据: 财务凭证新版入口及项目复制凭证规则',
 'expected': '1）复制后生成新的凭证，原凭证内容不被改变。\n2）新凭证编号及状态符合系统规则，复制内容与选择项一致。',
 'assertions': [{'id': 'copy_creates_new_balanced_draft', 'expected': True},
                {'id': 'copied_entries_match_source_voucher', 'expected': True},
                {'id': 'source_voucher_is_unchanged', 'expected': True},
                {'id': 'copied_draft_is_cleaned', 'expected': True}]}
