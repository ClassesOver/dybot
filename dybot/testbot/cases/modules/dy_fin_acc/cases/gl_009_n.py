"""GL-009-N 标准用例定义。"""

CASE = {'id': 'GL-009-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P0',
 'preconditions': '适用条件: 项目采用新版凭证界面\n前置条件/测试数据: 可编辑和不同处理状态的财务凭证。\n本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 新版凭证界面操作\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 在统一界面创建和编辑，测试增删分录、复制行、保存和取消，核对工具栏按钮随状态变化，验证前后翻页及凭证行跳转。\n'
          '建议证据: 界面操作、凭证号和分录截图\n'
          '验收依据: 财务凭证新版入口及项目新版凭证界面操作规则',
 'expected': '工具栏按状态和权限显示。取消编辑不写入修改，翻页及跳转定位正确，分录一致。',
 'assertions': [{'id': 'new_interface_rows_can_be_added_copied_and_deleted', 'expected': True},
                {'id': 'cancelled_new_interface_edits_preserve_saved_voucher', 'expected': True},
                {'id': 'new_interface_test_voucher_is_cleaned', 'expected': True},
                {'id': 'new_interface_previous_next_navigates_between_vouchers', 'expected': True},
                {'id': 'new_interface_toolbar_tracks_edit_state', 'expected': True}]}
