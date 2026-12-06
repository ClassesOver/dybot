"""GL-014-N 标准用例定义。"""

CASE = {'id': 'GL-014-N',
 'expected_revision': 0,
 'module': 'dy_fin_acc',
 'role': None,
 'priority': 'P1',
 'preconditions': '适用条件: 1、项目采用新版凭证界面\n'
                  '2、项目在所选界面为该类凭证开放现金流标记或分录扩展信息\n'
                  '前置条件/测试数据: 现金流项目映射有效\n'
                  '本项目选择: 待确认',
 'steps': '业务域: 财务凭证\n'
          '流程/功能: 现金流标记及分录扩展信息\n'
          '适用界面: 新版\n'
          '系统操作路径: 总账管理 > 新凭证界面 > 财务新凭证界面\n'
          '测试操作步骤: 录入、清空或修改现金流项目或扩展信息，保存后重开并用异常数据复测。属于项目现金流采集范围的样本继续核对报表。\n'
          '建议证据: 凭证行和现金流报表\n'
          '验收依据: 财务凭证新版入口及项目现金流标记及分录扩展信息规则',
 'expected': '信息随当前分录保存，缺失或错误数据按规则提示。按项目实际取数范围核对采集结果。',
 'assertions': [{'id': 'cash_flow_item_is_required_for_configured_account', 'expected': True},
                {'id': 'cash_flow_item_and_extra_info_are_persisted', 'expected': True},
                {'id': 'test_voucher_and_extra_info_are_cleaned', 'expected': True}]}
