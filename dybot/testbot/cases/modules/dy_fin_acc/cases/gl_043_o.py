"""GL-043-O 标准用例定义。"""

CASE = {'id': 'GL-043-O',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目采用旧版凭证界面\n2、项目具备隔离测试环境\n'
                 '前置条件/测试数据: 当前岗位具有关联员工、默认分类账、两个无需辅助核算的明细科目；'
                 '当前公司同时存在常规关账期间和开放期间。\n'
                 '本项目选择: 用临时序列触发关账期校验失败，再改用开放期间重试；不执行登账。',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 凭证异常回滚与修正重试\n'
          '适用界面: 旧版\n'
          '系统操作路径: 总账管理 > 财务凭证 > 财务凭证创建\n'
          '总账管理 > 财务凭证 > 财务凭证登账\n'
          '测试操作步骤: 1）提交关账期间凭证请求，确认服务端返回期间校验错误且未创建凭证。\n'
          '2）修正为开放期间后重试一次，核对仅有一张平衡草稿、状态为已创建且借贷金额正确。\n'
          '3）按唯一测试摘要清理草稿，全程不执行登账。\n'
          '建议证据: 校验结果、失败后凭证计数、修正重试后的状态和数量\n'
          '验收依据: 财务凭证旧版入口及项目凭证异常回滚与修正重试规则',
 'expected': '记录按实际处理结果留痕，失败记录不显示成功。修正重试不重复保存或登账。',
 'assertions': [{'id': 'invalid_save_rejected_without_creating_record', 'expected': True},
                {'id': 'corrected_retry_creates_one_balanced_draft', 'expected': True},
                {'id': 'test_voucher_is_cleaned_up', 'expected': True}]}
