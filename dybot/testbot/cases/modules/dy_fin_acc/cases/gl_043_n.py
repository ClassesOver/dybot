"""GL-043-N 标准用例定义。"""

CASE = {'id': 'GL-043-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n2、项目具备隔离测试环境\n'
                 '前置条件/测试数据: 当前岗位有默认分类账、开放期间、凭证类别及两个无需辅助核算的明细科目。\n'
                 '本项目选择: 使用摘要缺失触发写入前业务校验，再补齐摘要重试；不执行登账。',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 凭证异常回滚与修正重试\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 1）用缺失分录摘要的请求触发新版保存校验，确认返回业务校验错误且未创建凭证。\n'
          '2）补齐摘要后重试一次，核对仅有一张平衡草稿、状态为已创建且借贷金额正确。\n'
          '3）按唯一测试摘要清理草稿，全程不执行登账。\n'
          '建议证据: 校验结果、失败后凭证计数、修正重试后的状态和数量\n'
          '验收依据: 财务凭证新版入口及项目凭证异常回滚与修正重试规则',
 'expected': '记录按实际处理结果留痕，失败记录不显示成功。修正重试不重复保存或登账。',
 'assertions': [{'id': 'invalid_save_rejected_without_creating_record', 'expected': True},
                {'id': 'corrected_retry_creates_one_balanced_draft', 'expected': True},
                {'id': 'test_voucher_is_cleaned_up', 'expected': True}]}
