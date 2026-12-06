"""GL-036-N 标准用例定义。"""

CASE = {'id': 'GL-036-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n'
                  '2、项目启用该类凭证的打印功能\n'
                  '3、项目使用相应的凭证打印模板\n'
                  '前置条件/测试数据: 配置打印模板及打印权限\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 凭证打印\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 打印单张及多张样本，并在提供时分别验证明细、汇总打印。核对金额、签章、页码和打印权限。\n'
          '建议证据: 打印文件、页面截图\n'
          '验收依据: 财务凭证新版入口及项目凭证打印规则',
 'expected': '打印文件的范围、金额及状态符合套打口径，文件版式完整，越权打印受限。',
 'assertions': [{'id': 'voucher_print_document_contains_selected_move', 'expected': True},
                {'id': 'voucher_print_document_matches_source_amounts', 'expected': True},
                {'id': 'voucher_print_document_page_numbers_complete', 'expected': True},
                {'id': 'voucher_print_artifact_and_wizards_cleaned', 'expected': True}]}
