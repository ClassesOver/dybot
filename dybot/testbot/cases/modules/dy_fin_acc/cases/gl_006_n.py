"""GL-006-N 标准用例定义。"""

CASE = {'id': 'GL-006-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n'
                  '2、按项目所用凭证来源的规则和角色权限验证取消操作\n'
                  '前置条件/测试数据: 存在待审核/待签字凭证\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 取消审核、取消签字与重新处理\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 从已签字逐步取消签字及审核。尝试越级操作和未经授权的撤回。对符合条件的凭证修改后重新处理。\n'
          '建议证据: 历史轨迹、意见、状态\n'
          '验收依据: 财务凭证新版入口及项目取消审核、取消签字与重新处理规则',
 'expected': '凭证按规则回到对应状态，违规样本受限，可重新处理的样本保留可追溯结果。',
 # 撤回后的状态和经办人回读自同一张凭证；无权岗位及历史轨迹另按项目确认。
 'assertions': [{'id': 'withdrawal_restores_prior_state', 'expected': True},
                {'id': 'invalid_withdrawal_preserves_state', 'expected': True},
                {'id': 'edited_voucher_can_be_reprocessed', 'expected': True},
                {'id': 'unauthorized_withdrawal_blocked', 'expected': True}]}
