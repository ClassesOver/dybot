"""跨模板草稿迁移只转换可证明的基线，不替用户确认候选。"""
import copy

import pytest

from dybot.superpowers.engine import qa_drafts, qa_store, qa_templates


def old_draft(root, monkeypatch, *, answers=None, phase='ending', baseline=None, changed=False):
    current = qa_templates.load_template('expense')
    old = copy.deepcopy(current)
    old['revision'] = 'history-test-revision'
    if changed:
        old['questions'][0]['question'] = '历史题意，与当前不同'
    monkeypatch.setattr(qa_templates, 'load_template_revision', lambda module, revision: copy.deepcopy(old), raising=False)
    initial = qa_drafts.draft_action(root, 'expense', action='start')
    path = qa_drafts._file(root, 'expense', initial['draft_id'])
    state = qa_drafts._load(root, 'expense', initial['draft_id'])
    state.update(template_revision=old['revision'], phase=phase, mode='interactive',
        confirmation_requested=True, cards={'old-digest': []}, baseline=baseline or {},
        answers=answers or [dict(question_id=current['questions'][0]['question_id'],
            answer='历史未确认回答', research_complete=False, answer_complete=False,
            expected_revision=None, details=[], pending=[], completion_basis='', attachments=[])])
    qa_drafts._write(path, state)
    return state, path, path.read_bytes(), old


def migrate(root):
    assert hasattr(qa_drafts, 'migrate_drafts'), '需要入口层跨模板迁移草稿'
    return qa_drafts.migrate_drafts(root, 'expense')


def test_migration_preserves_identity_end_intent_and_backup_and_invalidates_cards(tmp_path, monkeypatch):
    state, path, content, old = old_draft(tmp_path, monkeypatch)
    report = migrate(tmp_path)
    migrated = qa_drafts._load(tmp_path, 'expense', state['draft_id'])
    assert migrated['template_revision'] == qa_templates.load_template('expense')['revision']
    assert migrated['draft_id'] == state['draft_id']
    assert migrated['answers'] == state['answers']
    assert migrated['phase'] == 'ending' and migrated['mode'] is None
    assert migrated['draft_revision'] != state['draft_revision'] and migrated['cards'] == {}
    assert report['migrated_drafts'] == [state['draft_id']]
    backups = list((path.parent / 'migration-backups').glob('*.json'))
    assert len(backups) == 1 and backups[0].read_bytes() == content
    assert qa_drafts.draft_action(tmp_path, 'expense', action='read', draft_id=state['draft_id'])['next_action'] == 'choose_method'
    again = migrate(tmp_path)
    assert again['migrated_drafts'] == [] and len(list((path.parent / 'migration-backups').glob('*.json'))) == 1


def test_changed_or_removed_questions_keep_original_candidates(tmp_path, monkeypatch):
    state, path, content, old = old_draft(tmp_path, monkeypatch, changed=True)
    removed = copy.deepcopy(state['answers'][0])
    removed['question_id'] = 'removed-history-question'
    old_question = copy.deepcopy(old['questions'][0])
    old_question['question_id'] = removed['question_id']
    old['questions'].append(old_question)
    state['answers'].append(removed)
    qa_drafts._write(path, state)
    report = migrate(tmp_path)
    migrated = qa_drafts._load(tmp_path, 'expense', state['draft_id'])
    assert report['pending_count'] == 2
    assert migrated['answers'] == []
    assert [item['answer'] for item in migrated['migration_candidates']] == state['answers']
    assert migrated['migration_candidates'][0]['question']['question'] == '历史题意，与当前不同'
    assert migrated['phase'] == 'ending'


def test_draft_baseline_updates_only_for_proven_inherited_record(tmp_path, monkeypatch):
    state, path, content, old = old_draft(tmp_path, monkeypatch)
    qid = state['answers'][0]['question_id']
    state['answers'][0]['expected_revision'] = 'old-answer-revision'
    state['baseline'] = {qid: {'revision': 'old-answer-revision', 'attachments': []}}
    qa_drafts._write(path, state)
    monkeypatch.setattr(qa_store, 'read_qa', lambda *a, **k: dict(records=[dict(question_id=qid,
        revision='new-answer-revision', attachments=[], migration={'source_revision': 'old-answer-revision',
        'source_template_revision': old['revision']})], scope_id=None, scope=None, answer_version='new'))
    migrate(tmp_path)
    migrated = qa_drafts._load(tmp_path, 'expense', state['draft_id'])
    assert migrated['answers'][0]['expected_revision'] == 'new-answer-revision'
    assert migrated['baseline'][qid]['revision'] == 'new-answer-revision'
    assert migrated['migration_conflicts'] == []


def test_newer_formal_answer_is_never_silently_rebased(tmp_path, monkeypatch):
    state, path, content, old = old_draft(tmp_path, monkeypatch)
    qid = state['answers'][0]['question_id']
    monkeypatch.setattr(qa_store, 'read_qa', lambda *a, **k: dict(records=[dict(question_id=qid,
        revision='newer-user-answer', attachments=[])], scope_id=None, scope=None, answer_version='new'))
    report = migrate(tmp_path)
    migrated = qa_drafts._load(tmp_path, 'expense', state['draft_id'])
    assert migrated['answers'][0]['expected_revision'] is None
    assert report['pending_count'] == 1
    assert migrated['migration_conflicts'][0]['question_id'] == qid


def test_unknown_history_keeps_original_draft(tmp_path, monkeypatch):
    state, path, content, old = old_draft(tmp_path, monkeypatch)
    def unknown(*args):
        raise ValueError('未知模板修订')
    monkeypatch.setattr(qa_templates, 'load_template_revision', unknown)
    with pytest.raises(ValueError, match='未知模板'):
        migrate(tmp_path)
    assert path.read_bytes() == content


def test_empty_workspace_does_not_create_migration_data(tmp_path):
    report = migrate(tmp_path)
    assert report['migrated_drafts'] == []
    assert list(tmp_path.iterdir()) == []


def test_failure_before_replacing_draft_retains_original_and_retry_is_safe(tmp_path, monkeypatch):
    state, path, content, old = old_draft(tmp_path, monkeypatch)
    original_write = qa_drafts._write
    def interrupted(target, value):
        if value['template_revision'] != old['revision']:
            raise OSError('模拟迁移中断')
        return original_write(target, value)
    monkeypatch.setattr(qa_drafts, '_write', interrupted)
    with pytest.raises(OSError, match='模拟迁移中断'):
        migrate(tmp_path)
    assert path.read_bytes() == content
    monkeypatch.setattr(qa_drafts, '_write', original_write)
    migrate(tmp_path)
    assert qa_drafts._load(tmp_path, 'expense', state['draft_id'])['template_revision'] != old['revision']
    assert len(list((path.parent / 'migration-backups').glob('*.json'))) == 1


def test_concurrent_migrations_create_one_backup_and_one_revision(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    state, path, content, old = old_draft(tmp_path, monkeypatch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(lambda unused: migrate(tmp_path), range(2)))
    assert sum(len(report['migrated_drafts']) for report in reports) == 1
    assert len(list((path.parent / 'migration-backups').glob('*.json'))) == 1
    migrated = qa_drafts._load(tmp_path, 'expense', state['draft_id'])
    assert migrated['draft_revision'] != state['draft_revision']
    assert migrated['answers'] == state['answers']


def test_reading_legacy_draft_is_pure_until_entry_migration(tmp_path, monkeypatch):
    state, path, content, old = old_draft(tmp_path, monkeypatch)
    loaded = qa_drafts._load(tmp_path, 'expense', state['draft_id'])
    assert loaded['template_revision'] == old['revision']
    assert path.read_bytes() == content
    assert not (path.parent / 'migration-backups').exists()


def test_changed_ending_draft_keeps_unmapped_candidate_when_number_is_reused(tmp_path, monkeypatch):
    state, path, content, old = old_draft(tmp_path, monkeypatch, changed=True)
    migrate(tmp_path)
    restored = qa_drafts.draft_action(tmp_path, 'expense', action='read', draft_id=state['draft_id'])
    chosen = qa_drafts.draft_action(tmp_path, 'expense', action='choose_method', draft_id=state['draft_id'],
        expected_revision=restored['draft_revision'], mode='interactive')
    assert chosen['phase'] == 'ending'
    assert chosen['next_action'] == 'resolve_migration_candidates'
    new_answer = {key: value for key, value in state['answers'][0].items()
        if key in ('question_id', 'answer', 'research_complete', 'expected_revision')}
    new_answer['answer'] = '用户按新题意修改的回答'
    changed = qa_drafts.draft_action(tmp_path, 'expense', action='save', draft_id=state['draft_id'],
        expected_revision=chosen['draft_revision'], answers=[new_answer])
    assert len(changed['migration_candidates']) == 1
    assert changed['next_action'] == 'resolve_migration_candidates'


def test_real_historical_multi_uploads_keep_source_bytes_and_binding_policies(tmp_path, monkeypatch):
    from dybot.superpowers.engine import qa_imports
    template = qa_templates.load_template('expense')
    qid = template['questions'][0]['question_id']
    old = next(qa_templates.load_template_revision('expense', revision)
        for revision in qa_templates.template_revisions('expense')
        if revision != template['revision'] and qa_templates.question_compatible(
            qa_templates.load_template_revision('expense', revision), template, qid))
    initial = qa_drafts.draft_action(tmp_path, 'expense', action='start')
    path = qa_drafts._file(tmp_path, 'expense', initial['draft_id'])
    state = qa_drafts._load(tmp_path, 'expense', initial['draft_id'])
    uploads, originals = [], {}
    for name, action in [('第一份.csv', 'replace'), ('第二份.csv', 'new_sheet')]:
        source = tmp_path / name
        source.write_text('名称,启用\n角色,0\n', encoding='utf-8')
        with monkeypatch.context() as historical_runtime:
            historical_runtime.setattr(qa_imports, 'load_template', lambda module: copy.deepcopy(old))
            imported = qa_imports.import_upload(tmp_path, source, module='expense', mode='attachment_only')
        uploads.append(dict(import_id=imported['import_id'], attachment_bindings=[dict(
            attachment_id=imported['attachments'][0]['attachment_id'], question_ids=[qid], action=action)]))
        loaded = qa_imports.load_import(tmp_path, imported['import_id'])
        originals[loaded['source_path']] = loaded['source_path'].read_bytes()
    state.update(template_revision=old['revision'], phase='ending', mode='template', uploads=uploads,
        answers=[dict(question_id=qid, answer='未确认答案', research_complete=False, answer_complete=False,
            expected_revision=None, details=[], pending=[], completion_basis='', attachments=[])])
    qa_drafts._write(path, state)
    migrate(tmp_path)
    migrated = qa_drafts._load(tmp_path, 'expense', initial['draft_id'])
    assert migrated['migration_upload_candidates'] == []
    assert [entry['attachment_bindings'][0]['action'] for entry in migrated['uploads']] == ['replace', 'new_sheet']
    assert {entry['import_id'] for entry in migrated['uploads']}.isdisjoint(entry['import_id'] for entry in uploads)
    for file, content in originals.items():
        assert file.read_bytes() == content
    assert migrated['phase'] == 'ending' and migrated['mode'] is None


def test_discard_clears_active_migration_candidates_but_keeps_backup(tmp_path, monkeypatch):
    state, path, content, old = old_draft(tmp_path, monkeypatch, changed=True)
    state['submissions'] = {'old-unpublished': {'candidates': copy.deepcopy(state['answers'])}}
    qa_drafts._write(path, state)
    content = path.read_bytes()
    migrate(tmp_path)
    restored = qa_drafts.draft_action(tmp_path, 'expense', action='read', draft_id=state['draft_id'])
    qa_drafts.draft_action(tmp_path, 'expense', action='discard', draft_id=state['draft_id'],
        expected_revision=restored['draft_revision'])
    closed = qa_drafts._load(tmp_path, 'expense', state['draft_id'])
    assert closed['phase'] == 'closed'
    assert closed['migration_candidates'] == [] and closed['migration_upload_candidates'] == []
    assert closed['migration_conflicts'] == []
    assert closed['migration_submissions'] == {}
    assert next((path.parent / 'migration-backups').glob('*.json')).read_bytes() == content


def test_unregistered_material_json_is_not_treated_as_a_draft(tmp_path):
    source = tmp_path / '.dy_superpowers/research-drafts/expense/source.json'
    source.parent.mkdir(parents=True)
    source.write_text('未确认附件材料', encoding='utf-8')
    assert migrate(tmp_path)['migrated_drafts'] == []
    assert source.read_text(encoding='utf-8') == '未确认附件材料'


def test_renumbered_draft_uses_semantic_target_and_preserves_unconfirmed_state(tmp_path, monkeypatch):
    state, path, content, old = old_draft(tmp_path, monkeypatch)
    source_id = old['questions'][0]['question_id']
    target_id = old['questions'][1]['question_id']
    old['questions'][0]['question_id'], old['questions'][1]['question_id'] = target_id, source_id
    state['answers'][0]['question_id'] = target_id
    qa_drafts._write(path, state)
    migrate(tmp_path)
    migrated = qa_drafts._load(tmp_path, 'expense', state['draft_id'])
    assert migrated['answers'][0]['question_id'] == source_id
    assert migrated['answers'][0]['expected_revision'] is None
    assert migrated['cards'] == {} and migrated['mode'] is None
    assert migrated['migration']['question_id_map'][target_id] == source_id


def test_explicit_candidate_resolution_preserves_answers_audit_and_revision_lock(tmp_path, monkeypatch):
    state, path, _, old = old_draft(tmp_path, monkeypatch, changed=True)
    migrate(tmp_path)
    current = qa_drafts.draft_action(tmp_path, 'expense', action='read', draft_id=state['draft_id'])
    current = qa_drafts.draft_action(tmp_path, 'expense', action='choose_method', draft_id=state['draft_id'],
        expected_revision=current['draft_revision'], mode='interactive')
    key = dict(source_revision=old['revision'], source_question_id=old['questions'][0]['question_id'])
    with pytest.raises(ValueError, match='修订冲突'):
        qa_drafts.draft_action(tmp_path, 'expense', action='save', draft_id=state['draft_id'],
            expected_revision='stale', resolved_migration_candidates=[key])
    before = path.read_bytes()
    with pytest.raises(ValueError, match='候选'):
        qa_drafts.draft_action(tmp_path, 'expense', action='save', draft_id=state['draft_id'],
            expected_revision=current['draft_revision'], resolved_migration_candidates=[{**key, 'source_question_id': 'missing'}])
    assert path.read_bytes() == before
    answer = dict(question_id=old['questions'][0]['question_id'], answer='新题已核对',
                  research_complete=False, expected_revision=None)
    current = qa_drafts.draft_action(tmp_path, 'expense', action='save', draft_id=state['draft_id'],
        expected_revision=current['draft_revision'], answers=[answer], resolved_migration_candidates=[key])
    assert current['migration_candidates'] == []
    assert current['next_action'] == 'confirm_batch'
    assert current['answers'][0]['answer'] == answer['answer']
    saved = qa_drafts._load(tmp_path, 'expense', state['draft_id'])
    assert saved['migration_resolutions'][0]['candidate']['answer']['answer'] == state['answers'][0]['answer']
    assert saved['migration_resolutions'][0]['resolved_at']
    committed = qa_drafts.commit_draft(tmp_path, 'expense', draft_id=state['draft_id'],
        draft_revision=current['draft_revision'], confirmation_digest=current['confirmation_digest'],
        batch_id='显式处置后确认', question_ids=[answer['question_id']], confirmed=True)
    assert committed['records'][0]['answer'] == answer['answer']
