"""GL-017-N 标准用例定义。"""

CASE = {'id': 'GL-017-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n2、项目在所选凭证列表开放凭证导入\n前置条件/测试数据: 准备合法/非法导入文件\n本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 凭证模板批量导入\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 1）导入全合法、空文件、重复编号、缺科目、错误格式、借贷不平数据\n'
          '2）检查事务回滚与错误行定位\n'
          '建议证据: 文件摘要、导入报告、记录数\n'
          '验收依据: 财务凭证新版入口及项目凭证模板批量导入规则',
 'expected': '1）符合格式的数据成功导入，导入结果及数量显示正确。\n2）异常数据被识别并提示对应原因。处理结果符合系统的整体或逐行导入规则。',
 'assertions': [{'id': 'missing_upload_is_rejected', 'expected': True},
                {'id': 'empty_template_upload_is_rejected', 'expected': True},
                {'id': 'unreadable_upload_is_rejected', 'expected': True},
                {'id': 'rejected_upload_creates_no_voucher', 'expected': True}]}
