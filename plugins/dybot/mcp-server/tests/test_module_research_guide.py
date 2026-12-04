"""问题指引只投影调研问题；主 Skill 保留批次确认、安全与分流合同。"""
from pathlib import Path
import pytest
from dybot.superpowers.engine.qa_templates import load_template

ROOT = Path(__file__).parents[2]
SKILL = ROOT / 'skills/module-research/SKILL.md'


@pytest.mark.parametrize('module,groups,attachments', [('expense',22,21), ('general-ledger',35,35)])
def test_builtin_qa_projects_every_current_business_question(module, groups, attachments):
    guide = (SKILL.parent / f'references/{module}-research-question.md').read_text()
    template = load_template(module)
    assert len(set(q['check_order'] for q in template['questions'])) == groups
    assert len(template['attachments']) == attachments
    for q in template['questions']:
        assert f'#### {q["question_id"]}' not in guide
        if q['question'] == '/':
            assert q['question_id'] in guide
        else:
            assert q['question'].replace('\n', '<br>') in guide
    assert '来源定位' not in guide and '验收定位' not in guide
    assert '\n/\n' not in guide
    for label in ('结论参考：', '参考答案：', '附件：', '## 附件字段', '提问要素：', '#### '):
        assert not any(line.startswith(label) for line in guide.splitlines())
    expected_paths = groups
    assert guide.count('配置路径：') == expected_paths


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_inspection_uses_current_question_ids_and_dependency_blocks(module):
    text = (ROOT / f'skills/{module}-inspection/SKILL.md').read_text()
    assert 'question_id' in text and '当前模板的全部question_id' in text
    assert '分母取自prepare返回的expected_checks' in text
    assert '62' not in text
    assert '../../references/inspection-workflow.md' in text
    workflow = (ROOT / 'references/inspection-workflow.md').read_text()
    assert 'dy_odoo_environment_info' in workflow and '独立' in workflow
    assert 'requirements' in workflow and 'sha256' in workflow


@pytest.mark.parametrize('contract', [
    'dy_research_answers_save', 'dy_research_answers_import', 'template_revision',
    'expected_revision', 'batch_id', 'can_write_confirmed=false', '空白不删除',
    '同题冲突', '当前问题总数', '70%', '多范围分别导出', '不重复确认',
    '业务方明确确认完整', '确认前不发布正式版本', '省略attachments保留', '同步版本答卷不可原地改',
])
def test_module_research_exposes_versioned_batch_contract(contract):
    assert contract in SKILL.read_text()


def test_question_guides_remain_research_only_and_both_module_routes_resolve():
    text = SKILL.read_text()
    for module in ('expense', 'general-ledger'):
        relative = f'references/{module}-research-question.md'
        assert relative in text
        assert (SKILL.parent / relative).is_file()
    assert '问题文件仅投影模板中的调研问题' in text
    assert '按原调研编号顺序分轮收集' in text
    assert 'dy_inspection_' not in text


def test_knowledge_retrieval_context_includes_qa_and_attachment_content():
    retrieval = (ROOT / 'references/common/knowledge-retrieval.md').read_text()
    configuration = (ROOT / 'skills/configuration/SKILL.md').read_text()
    for text in (retrieval, configuration):
        assert '问题标题' in text
        assert '配置路径' in text
        assert '问题原文' in text
        assert '已确认答案' in text
        assert '附件清单内容' in text
    assert '分窗' in retrieval
    assert '未确认' in configuration
    workflow = (ROOT / 'references/inspection-workflow.md').read_text()
    assert '问题标题' in workflow and '附件清单内容' in workflow and '分窗检索' in workflow


def test_inspection_pass_requires_zero_open_gaps_and_reverification_after_fix():
    workflow = (ROOT / 'references/inspection-workflow.md').read_text()
    acceptance = (ROOT / 'skills/configuration/references/acceptance.md').read_text()
    for text in (workflow, acceptance):
        assert '验证通过' in text
        assert '无待确认、未检查、部分通过或未解决差异' in text
        assert '修复后重新验证' in text


def test_candidate_batches_require_business_confirmation_save_authorization_and_readback():
    text = SKILL.read_text()
    for boundary in ('业务确认和保存授权分别满足', '整张卡片统一确认', '部分完成答案也可同批保存',
                     '本批次已明确确认并保存时不重复问', '同范围dy_module_memory_read回读核对'):
        assert boundary in text


def test_followup_reuses_facts_and_keeps_question_rounds_small():
    text = SKILL.read_text()
    assert '复用已明确事实' in text
    assert '按原调研编号顺序' in text
    assert '每轮只提出一个 D 列独立调研问题编号' in text
    assert '问题卡片只原样呈现该题完整问题原文' in text
    assert '同一题原文包含多个要点时完整保留' in text
    assert '回答暂存成功后即可提出下一题，不等待正式保存' in text
    assert '同组全部子题及对应附件要求在同一轮一并提出' not in text
    assert '不设公司、项目、期间固定开场问卷' in text
    assert '不能因低进度丢弃' in text and '不循环索要' in text


def test_research_accepts_template_or_live_answers_with_matching_attachment_details():
    text = SKILL.read_text()
    for phrase in ('用户可填写模板，也可实时回答并提供附件', '两种方式可交替续答',
                   '当前问题关联的附件清单', '按上传绑定流程确认附件快照', '不把附件摘要代替应填明细',
                   '与文字答案一起展示并确认后保存', '回读答卷核对'):
        assert phrase in text


def test_internal_identifiers_are_only_for_tools_and_not_user_replies():
    text = SKILL.read_text()
    assert '内部标识仅用于工具调用和状态关联，不向用户展示' in text
    assert '不得出现在回复、问答卡片或结果说明中' in text
    assert '将内部状态转述为自然业务语言' in text


def test_research_preserves_workspace_memory_and_trace_privacy_boundaries():
    text = SKILL.read_text()
    assert '隐私、账号、密钥、生产原始明细不写记忆' in text
    assert '记忆仅当前工作区' in text
    assert 'trace正文脱敏且不展开附件明细' in text


def test_research_does_not_route_new_qa_to_legacy_write():
    text = SKILL.read_text()
    assert 'dy_research_record_write(' not in text
    assert '自动迁移到当前最新模板' in text and '续答读取当前版本，不自动回滚' in text
    assert 'legacy=true' not in text


def test_expense_attachment_catalog_preserves_actual_headers_and_no_samples():
    template = load_template('expense')
    text = (SKILL.parent / 'references/expense-research-question.md').read_text()
    assert len(template['attachments']) == 21
    assert '1022' not in text and 'XXX第一医院' not in text
    assert all(a['headers'] for a in template['attachments'])


def test_attachment_branches_have_one_business_question():
    points = [q for q in load_template('general-ledger')['questions'] if '016｜凭证来源清单' in q['attachment_names']]
    assert len(points) >= 2
    assert len({q['question_id'] for q in points}) == len(points)


def test_workflow_uses_projected_questions_and_reuses_shared_basis_after_confirmation():
    text = SKILL.read_text()
    assert '问题投影是实际调研问题清单' in text
    assert 'A 列检查编号用于组内排序' in text
    assert '不把“/”作为问题展示' in text
    assert '共用依据仍须本轮确认后保存' in text
    assert '43/62' not in text and '44/62' not in text


def test_research_confirmations_use_one_fixed_card_for_all_session_stages():
    text = SKILL.read_text()
    for field in ('问题：', '整理后的回答：',
                  '待补内容：', '完成情况：', '请选择：'):
        assert field in text
    for choice in ('确认保存并继续', '修改内容', '继续问答',
                   '确认保存并结束', '放弃未保存内容并结束'):
        assert choice in text
    assert '字段顺序固定' in text
    assert '多题在卡片内重复问题区块' in text
    assert '草稿发生任何内容变化后，旧卡片不能用于新内容' in text


def test_research_end_and_pause_states_are_resumable_without_reasking():
    text = SKILL.read_text()
    assert '结束调研' in text
    assert '暂缓集合' in text
    assert '只将当前独立题号加入草稿暂缓集合' in text
    assert '同组其他题仍按顺序继续' in text
    assert '没有剩余可问题时报告待办并停止' in text
    assert '结束确认阶段' in text
    assert '明确恢复时可处理上次暂缓项' in text
    assert '70% 仅用于进度统计，不再决定启动方式' in text


def test_research_drafts_are_separate_from_searchable_confirmed_memory():
    text = SKILL.read_text()
    assert '自动单独保存在当前工作区 JSON' in text
    assert 'JSON' in text and '不作为普通记忆' in text
    assert '草稿不出现在普通记忆搜索结果' in text
    assert '暂存失败须明确告知' in text
    assert '工具已成功暂存的内容' in text


def test_uploaded_attachment_snapshots_require_selection_confirmation_and_readonly_details():
    text = SKILL.read_text()
    for contract in ('附件清单须由用户上传',
                     '历史草稿 details 可读取但不能提交为新附件', '旧答卷按已登记历史模板定义解析和验真',
                     '不能创建、修改或用空列表清空明细', 'import_id 对应上传快照复制',
                     'mode=full_workbook', 'mode=attachment_only', '.dy_superpowers/research-imports/',
                     '多个候选必须让用户选择', 'attachment_bindings',
                     'action=prepare_confirmation 汇总所有上传',
                     '使用同一草稿 card、confirmation_digest 和答案批次确认',
                     '不得修改卡片后沿用旧摘要', '不写正式 store、不生成正式答卷',
                     '显式必填字段缺失', '不能标记完整', '草稿清理不能删除正式版本引用的材料'):
        assert contract in text


def test_chat_answers_do_not_instruct_writing_formal_attachment_cells():
    text = SKILL.read_text()
    assert '文字回答整理为答案文本' in text
    assert '更新附件清单的单元格' not in text
    assert '将相关明细、适用范围及例外整理到答卷对应附件页' not in text


def test_save_cancellation_status_and_publication_are_serialized():
    text = SKILL.read_text()
    assert 'dy_research_save_control' in text
    assert '请求取消' in text and '已取消' in text
    assert '最后一次取消检查与 `current.json` 原子发布使用同一短控制锁串行化' in text
    assert '依据正式版本及批次收据核实' in text
    assert '不盲目重试' in text
    assert '真实宿主' in text


def test_latest_workbook_columns_and_completion_decisions_are_explicit():
    text = SKILL.read_text()
    for contract in ('H 列是附件必填说明，I 列是状态', 'I 列状态、J 列答案',
                     '导入不信任 I 列手填状态', 'research_complete=true 均不能跳过附件校验',
                     '公司名须出现在公司题答案中', '重复表头按物理列分别核对',
                     '共享清单变化后重新判定受影响题'):
        assert contract in text
    expected = {
        '必填': '回答“不需要”不能免交',
        '非必填': '存在缺项或冲突则部分完成',
        '需要时必填': '条件未知则部分完成',
        '多公司情况下必填': '范围未知或矛盾则部分完成',
        '单独设置时必填': '未明确则部分完成',
    }
    for policy, result in expected.items():
        row = next(line for line in text.splitlines() if line.startswith('| ' + policy + ' |'))
        assert result in row


def test_cross_revision_migration_contract_preserves_confirmation_and_scope_boundaries():
    text = SKILL.read_text()
    for boundary in ('可跨多个版本号', '兼容的已确认答案自动继承', '保留原确认人和确认时间',
                     '当前新版答案优先', '题意、填写指引、配置含义或附件适用要求变化',
                     '草稿迁移保留原标识', '旧确认摘要全部失效', '无登记的旧 Markdown',
                     '旧答卷按已登记历史模板定义解析和验真', '不能按最新列号读取旧表',
                     '未知模板或格式歧义', '迁移前副本', '原始文件、历史版本和旧下载全部保留'):
        assert boundary in text
    shared = (ROOT / 'references/common/qa-answer-read.md').read_text()
    for boundary in ('migration_status', 'blocking_reasons', 'migration_candidates',
                     '不计入正式进度', '分别展示各范围进度和答卷编号',
                     '不能把汇总零值解释为历史答案全部丢失'):
        assert boundary in shared
