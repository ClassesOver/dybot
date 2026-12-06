"""GL-003-N 标准用例定义。"""

CASE = {'id': 'GL-003-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 项目采用新版凭证界面\n前置条件/测试数据: 已创建凭证可编辑\n本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 借贷平衡、零金额与精度\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 分别录入借贷平衡、不平衡、单边、零金额和精度边界样本，按保存、审核、登账顺序观察实际校验节点。\n'
          '建议证据: 各金额样本、状态变化、提示\n'
          '验收依据: 财务凭证新版入口及项目借贷平衡、零金额与精度规则',
 'expected': '金额按币种精度及已确认的零金额规则处理。违规样本在适用节点被拦截，无法错误登账。',
 'assertions': [{'id': 'balanced', 'expected': True},
                {'id': 'unbalanced', 'expected': True},
                {'id': 'one_sided', 'expected': True},
                {'id': 'zero', 'expected': True},
                {'id': 'precision_boundary', 'expected': True}]}
