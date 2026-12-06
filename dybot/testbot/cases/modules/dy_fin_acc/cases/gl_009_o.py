"""GL-009-O 标准用例定义。"""

CASE = {'id': 'GL-009-O',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 项目采用旧版凭证界面\n前置条件/测试数据: 可编辑和不同处理状态的财务凭证。\n本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 旧版凭证界面操作\n'
          '适用界面: 旧版\n'
          '系统操作路径: 总账管理 > 财务凭证 > 财务凭证创建\n'
          '测试操作步骤: 从独立菜单创建并流转凭证。验证旧版分录表格增删行、列表筛选、勾选批处理（如开放），并返回查询菜单重新打开同一凭证。\n'
          '建议证据: 界面操作、凭证号和分录截图\n'
          '验收依据: 财务凭证旧版入口及项目旧版凭证界面操作规则',
 'expected': '列表和表单展示一致，分录准确保存，筛选和批量处理仅作用于所选范围。',
 'assertions': [{'id': 'old_interface_rows_can_be_added_and_deleted', 'expected': True},
                {'id': 'cancelled_old_interface_edits_preserve_saved_voucher', 'expected': True},
                {'id': 'old_interface_test_voucher_is_cleaned', 'expected': True},
                {'id': 'old_interface_list_filter_reopens_same_voucher', 'expected': True}]}
