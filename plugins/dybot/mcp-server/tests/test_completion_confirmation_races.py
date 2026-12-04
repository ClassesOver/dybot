"""草稿确认仅使用本次候选，并在发布锁内核验所依赖的已确认范围。"""
import pytest

from dybot.superpowers.engine import qa_drafts, qa_store
from dybot.superpowers.engine.qa_templates import load_template


def answer(qid, text, revision=None):
    return dict(question_id=qid, answer=text, research_complete=True, expected_revision=revision)


def submit(root, card):
    return qa_drafts.commit_draft(root, 'general-ledger', draft_id=card['draft_id'],
        draft_revision=card['draft_revision'], confirmation_digest=card['confirmation_digest'],
        batch_id='确认编号', question_ids=card['question_ids'], confirmed=True)


def collect(root, answers):
    state = qa_drafts.draft_action(root, 'general-ledger', action='start')
    state = qa_drafts.draft_action(root, 'general-ledger', action='choose_method',
        draft_id=state['draft_id'], expected_revision=state['draft_revision'], mode='interactive')
    return qa_drafts.draft_action(root, 'general-ledger', action='save',
        draft_id=state['draft_id'], expected_revision=state['draft_revision'], answers=answers)


def test_company_change_before_publication_rejects_old_complete_card(tmp_path, monkeypatch):
    template = load_template('general-ledger')
    first = qa_store.commit_qa(tmp_path, 'general-ledger', scope='甲院', template_revision=template['revision'],
        answers=[answer('GL-1-002-1', '单公司')], batch_id='确认单公司', confirmed=True)
    draft = collect(tmp_path, [answer('GL-6-015-1', '统一按月编号')])
    card = qa_drafts.draft_action(tmp_path, 'general-ledger', action='prepare_confirmation',
        draft_id=draft['draft_id'], expected_revision=draft['draft_revision'])
    assert card['answers'][0]['research_complete'] is True
    commit = qa_store.commit_qa

    def interleave(*args, **kwargs):
        commit(tmp_path, 'general-ledger', scope='甲院', template_revision=template['revision'],
            answers=[answer('GL-1-002-1', '多公司', first['records'][0]['revision'])],
            batch_id='并发变更多公司', confirmed=True)
        return commit(*args, **kwargs)

    monkeypatch.setattr(qa_store, 'commit_qa', interleave)
    with pytest.raises(ValueError, match='确认|范围|依据|变化'):
        submit(tmp_path, card)
    state = qa_store.read_qa(tmp_path, 'general-ledger')
    assert [record['question_id'] for record in state['records']] == ['GL-1-002-1']
    remaining = qa_drafts.draft_action(tmp_path, 'general-ledger', action='read', draft_id=card['draft_id'])
    assert remaining['answers'][0]['question_id'] == 'GL-6-015-1'
    assert remaining['answers'][0]['answer'] == '统一按月编号'


@pytest.mark.parametrize('selected', [['GL-6-015-1'], ['GL-1-002-1', 'GL-6-015-1']])
def test_confirmation_requires_all_candidates_for_company_scope(tmp_path, selected):
    draft = collect(tmp_path, [answer('GL-1-002-1', '单公司'), answer('GL-6-015-1', '统一按月编号')])
    args = dict(action='prepare_confirmation', draft_id=draft['draft_id'],
                expected_revision=draft['draft_revision'], question_ids=selected)
    if 'GL-1-002-1' not in selected:
        with pytest.raises(ValueError, match='全部未保存候选'):
            qa_drafts.draft_action(tmp_path, 'general-ledger', **args)
        assert qa_store.read_qa(tmp_path, 'general-ledger')['confirmed_count'] == 0
        return
    card = qa_drafts.draft_action(tmp_path, 'general-ledger', **args)
    numbering = next(record for record in card['answers'] if record['question_id'] == 'GL-6-015-1')
    assert numbering['research_complete'] is True
    saved = submit(tmp_path, card)
    actual = next(record for record in saved['records'] if record['question_id'] == 'GL-6-015-1')
    assert actual['research_complete'] is numbering['research_complete']


def test_identical_upload_replacement_keeps_version_time_and_pointer(tmp_path):
    from openpyxl import Workbook
    from dybot.superpowers.engine import qa_imports

    path = tmp_path / '补充材料.xlsx'
    book = Workbook()
    book.active.title = '补充证据'
    book.active.append(['应用名称'])
    book.active.append(['实际移动应用'])
    book.save(path)
    book.close()
    source_bytes = path.read_bytes()
    template = load_template('expense')
    previous = None
    for serial in (1, 2):
        uploaded = qa_imports.import_upload(tmp_path, path, module='expense', mode='attachment_only')
        values = [answer('DY-EXP-01-1', '需要', previous['records'][0]['revision'] if previous else None)]
        bindings = [dict(attachment_id=uploaded['attachments'][0]['attachment_id'],
                         question_ids=['DY-EXP-01-1'], action='replace')]
        args = dict(scope='甲院', scope_id=previous['scope_id'] if previous else None, answers=values)
        card = qa_imports.prepare_confirmation(tmp_path, uploaded['import_id'], bindings, **args)
        if previous:
            pointer = next(tmp_path.glob('.dy_superpowers/modules/expense/qa/scopes/*/*/current.json'))
            pointer_bytes = pointer.read_bytes()
        saved = qa_store.commit_qa(tmp_path, 'expense', **args, template_revision=template['revision'],
            batch_id=f'重复上传{serial}', confirmed=True, import_id=uploaded['import_id'],
            attachment_bindings=bindings, confirmation_digest=card['confirmation_digest'])
        assert path.read_bytes() == source_bytes
        if previous:
            assert saved['stored'] is False
            assert pointer.read_bytes() == pointer_bytes
            for field in ('answer_version', 'version_number', 'version_created_at', 'version_label'):
                assert saved[field] == previous[field]
        previous = saved
