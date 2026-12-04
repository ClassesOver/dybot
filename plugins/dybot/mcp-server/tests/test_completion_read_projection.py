"""旧完成规则的只读投影：复用正式附件，保留业务缺口与不可变版本。"""
from pathlib import Path
from datetime import datetime, timezone
import hashlib

import pytest
from openpyxl import Workbook

from dybot.superpowers.engine import qa_completion, qa_imports, qa_store
from dybot.superpowers.engine.inspection_prepare import prepare_inspection
from dybot.superpowers.engine.inspection import validate_inspection
from dybot.superpowers.engine.qa_templates import load_template


def old_snapshot(root, monkeypatch, *, pending=(), answer_complete=True, enabled=False):
    template = load_template('expense')
    qid, name = 'DY-EXP-08-1', '007｜专项预算清单'
    attachment = next(a for a in template['attachments'] if a['name'] == name)
    book = Workbook()
    sheet = book.active
    sheet.title = name
    sheet.append(attachment['headers'])
    sheet.append([None if header == '返回调研清单' else
                  '需要启用' if header == '启用要求' else
                  '本期正式配置' if '*' in header else None
                  for header in attachment['headers']] if enabled else
                 [None] * len(attachment['headers']))
    source = root / '用户材料.xlsx'
    book.save(source)
    book.close()
    imported = qa_imports.import_upload(root, source, module='expense', mode='attachment_only')
    bindings = [dict(attachment_id=imported['attachments'][0]['attachment_id'],
                     question_ids=[qid], action='replace')]
    answers = [dict(question_id=qid, answer='本期不需要专项预算控制。',
                    research_complete=answer_complete, expected_revision=None,
                    completion_review=dict(condition=False, condition_basis='不需要专项预算控制'),
                    pending=list(pending))]
    evaluate = qa_completion.evaluate

    def old_evaluate(template, records, pages=()):
        results = evaluate(template, records, pages)
        for result in results:
            result['complete'] = False
            result['gaps'] = [*result['gaps'], name + '：清单为空', name + '：未覆盖公司 甲公司']
        return results

    # 生成经过正式发布和摘要校验的旧规则快照，读取阶段恢复真实判定器。
    with monkeypatch.context() as patch:
        patch.setattr(qa_completion, 'evaluate', old_evaluate)
        card = qa_imports.prepare_confirmation(root, imported['import_id'], bindings,
            scope='测试范围', scope_id=None, answers=answers)
        saved = qa_store.commit_qa(root, 'expense', scope='测试范围',
            template_revision=template['revision'], answers=answers, batch_id='旧规则快照',
            confirmed=True, import_id=imported['import_id'], attachment_bindings=bindings,
            confirmation_digest=card['confirmation_digest'])
    return saved


def test_read_recomputes_old_completion_without_republishing(tmp_path, monkeypatch):
    saved = old_snapshot(tmp_path, monkeypatch)
    version_dir = Path(saved['path']).parent
    before = {p: p.read_bytes() for p in version_dir.iterdir() if p.is_file()}
    current_file = version_dir.parent.parent / 'current.json'
    pointer = current_file.read_bytes()
    state = qa_store.read_qa(tmp_path, 'expense', saved['scope_id'])
    record = state['records'][0]
    assert record['research_complete'] is True
    assert record['completion']['complete'] is True
    assert record['completion']['gaps'] == []
    assert record['completion']['attachment_required'] is False
    assert state['answered'] == state['scopes'][0]['answered'] == 1
    assert state['partial_count'] == state['scopes'][0]['partial_count'] == 0
    assert state['answer_version'] == saved['answer_version']
    assert {k: v for k, v in record.items() if k not in ('research_complete', 'completion')} == {
        k: v for k, v in saved['records'][0].items() if k not in ('research_complete', 'completion')}
    assert all(path.read_bytes() == data for path, data in before.items())
    assert current_file.read_bytes() == pointer


@pytest.mark.parametrize('extra,expected_gap', [
    ({'pending': ['适用范围待确认']}, '适用范围待确认'),
    ({'answer_complete': False}, '答案业务要素尚未完整确认'),
    ({'enabled': True}, '启用要求与答案不一致'),
])
def test_recomputed_completion_preserves_real_gaps(tmp_path, monkeypatch, extra, expected_gap):
    saved = old_snapshot(tmp_path, monkeypatch, **extra)
    record = qa_store.read_qa(tmp_path, 'expense', saved['scope_id'])['records'][0]
    assert record['research_complete'] is False
    assert record['completion']['complete'] is False
    assert any(expected_gap in gap for gap in record['completion']['gaps'])
    assert not any('清单为空' in gap or '未覆盖公司' in gap for gap in record['completion']['gaps'])


def test_inspection_preparation_uses_recomputed_completion(tmp_path, monkeypatch):
    monkeypatch.delenv('DB_NAME', raising=False)
    monkeypatch.delenv('DY_ODOO_ENVIRONMENT', raising=False)
    saved = old_snapshot(tmp_path, monkeypatch)
    result = prepare_inspection(tmp_path, 'expense', saved['scope_id'], 'UAT')
    item = next(i for i in result['items'] if i['question_id'] == 'DY-EXP-08-1')
    assert item['readiness'] == 'research_ready'
    assert result['research_storage']['answered'] == 1
    assert result['research_storage']['partial_count'] == 0


def test_inspection_validation_uses_current_rule_without_changing_answer_revision(tmp_path, monkeypatch):
    monkeypatch.delenv('DB_NAME', raising=False)
    monkeypatch.delenv('DY_ODOO_ENVIRONMENT', raising=False)
    saved = old_snapshot(tmp_path, monkeypatch)
    state = qa_store.read_qa(tmp_path, 'expense', saved['scope_id'])
    prepared = prepare_inspection(tmp_path, 'expense', saved['scope_id'], 'UAT')
    answer = state['records'][0]
    attachment = state['uploaded_attachments'][answer['question_id']][0]
    proof = tmp_path / '独立核验材料.txt'
    proof.write_text('本轮核验确认本期专项预算控制不适用。', encoding='utf-8')
    evidence = dict(kind='document', reference=proof.name,
        sha256=hashlib.sha256(proof.read_bytes()).hexdigest(),
        observed_at=datetime.now(timezone.utc).isoformat())
    records = [dict(question_id=q['question_id'], result='待调研确认', answer_revision=None,
        verification_method='独立检查待执行', reason='尚无正式答案', requirements=[],
        configuration_requirement=dict(required=None, reason='尚无正式答案', source_refs=[]),
        evidence_refs=[], verified_at=datetime.now(timezone.utc).isoformat()) for q in state['questions']]
    record = next(r for r in records if r['question_id'] == answer['question_id'])
    record.update(result='无需配置', answer_revision=answer['revision'],
        verification_method='核对本期独立确认材料', reason='本期明确不适用', evidence_refs=[evidence],
        configuration_requirement=dict(required=False, reason='本期明确不需要', source_refs=[
            dict(kind='answer', question_id=answer['question_id'], revision=answer['revision'])]),
        requirements=[dict(requirement_id='适用条件', text=attachment['requirements'][0],
            result='不适用', verification_target='document', evidence_refs=[evidence], source_refs=[
                dict(kind='answer', question_id=answer['question_id'], revision=answer['revision']),
                dict(kind='attachment', reference=attachment['reference'], sha256=attachment['sha256'])])])
    report = dict(basis=prepared['basis'], expected_checks=prepared['expected_checks'], records=records)
    with monkeypatch.context() as patch:
        patch.setattr(qa_store, '_completion_view', lambda template, memory, directory: memory)
        legacy = validate_inspection(tmp_path, report)
        assert not legacy['valid']
        assert any('整题通过或无需配置需要完整确认依据' in error['message'] for error in legacy['errors'])
    result = validate_inspection(tmp_path, report)
    assert result['valid'], result['errors']
