"""GL-007-O 标准用例定义。"""

CASE = {'id': 'GL-007-O',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 1、项目采用旧版凭证界面\n2、项目开放并授权取消登账或冲销时，增加对应操作验证\n前置条件/测试数据: 已登账凭证\n本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 登账保护、取消登账与冲销\n'
          '适用界面: 旧版\n'
          '系统操作路径: 总账管理 > 财务凭证 > 财务凭证登账\n'
          '总账管理 > 财务凭证 > 财务凭证查询\n'
          '测试操作步骤: 尝试直接改动或删除已登账凭证。另测授权取消登账、冲销及关闭期、无权限和重复操作。\n'
          '建议证据: 拒绝提示、冲销凭证链\n'
          '验收依据: 财务凭证旧版入口及项目登账保护、取消登账与冲销规则',
 'expected': '已登账凭证受保护。授权反向处理遵循状态及期间规则，原凭证与冲销凭证可追溯，金额、方向及账簿净影响正确。',
 'assertions': [{'id': 'repeat_post_is_rejected', 'expected': True},
                {'id': 'posted_voucher_and_post_log_are_unchanged', 'expected': True}]}
