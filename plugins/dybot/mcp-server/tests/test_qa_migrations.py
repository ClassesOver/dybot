"""升级只写测试工作区：已确认答案继承、候选与原子发布。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

import pytest

from dybot.superpowers.engine import qa_store as qa
from dybot.superpowers.engine.qa_templates import load_template
from template_qa_helpers import save_answers
from migration_helpers import historical_workbook


def historical_state(tmp_path, monkeypatch, *, module='expense', scope='甲院/一期', answer='需要', changed=False):
    old = deepcopy(load_template(module))
    old['revision'] = 'a' * 64
    if changed:
        old['questions'][0]['extraction_guide'] = '旧业务填写要求'
    with monkeypatch.context() as patch:
        patch.setattr(qa, 'load_template', lambda name: deepcopy(old))
        patch.setattr(qa.qa_workbook, '_source_workbook', lambda _: historical_workbook(old))
        state = qa.commit_qa(tmp_path, module, scope=scope, template_revision=old['revision'],
            answers=[dict(question_id=old['questions'][0]['question_id'], answer=answer,
                research_complete=False, expected_revision=None)],
            batch_id='历史测试' + scope, confirmed=True, confirmed_by='测试')
    return old, state


def migration_api(monkeypatch, old):
    from dybot.superpowers.engine import qa_migrations as migrations
    original = migrations.load_template_revision
    monkeypatch.setattr(migrations, 'load_template_revision',
        lambda module, revision: deepcopy(old) if revision == old['revision'] else original(module, revision))
    return migrations


def frozen_files(state):
    directory = Path(state['path']).parent
    return {path: path.read_bytes() for path in directory.rglob('*') if path.is_file()}


def test_compatible_confirmed_answer_migrates_to_latest_once(tmp_path, monkeypatch):
    old, state = historical_state(tmp_path, monkeypatch)
    originals = frozen_files(state)
    migrations = migration_api(monkeypatch, old)
    summary = migrations.ensure_migrated(tmp_path, 'expense')
    current = qa.read_qa(tmp_path, 'expense')
    assert summary['migration_status'] == 'migrated'
    assert current['confirmed_count'] == state['confirmed_count'] == 1
    assert current['template_revision'] == load_template('expense')['revision']
    assert current['version_number'] == state['version_number'] + 1
    for key in ('answer', 'confirmed_at', 'confirmed_by'):
        assert current['records'][0][key] == state['records'][0][key]
    assert current['records'][0]['migration']['source_revision'] == state['records'][0]['revision']
    assert all(path.read_bytes() == content for path, content in originals.items())
    assert migrations.ensure_migrated(tmp_path, 'expense')['migration_status'] == 'current'
    assert qa.read_qa(tmp_path, 'expense')['answer_version'] == current['answer_version']


def test_changed_question_preserves_original_as_pending(tmp_path, monkeypatch):
    old, state = historical_state(tmp_path, monkeypatch, changed=True)
    migrations = migration_api(monkeypatch, old)
    summary = migrations.ensure_migrated(tmp_path, 'expense')
    current = qa.read_qa(tmp_path, 'expense')
    assert summary['migration_status'] == 'pending_confirmation'
    assert current['confirmed_count'] == 0
    candidate = current['migration_candidates'][0]
    assert candidate['record'] == state['records'][0]
    assert candidate['question'] == old['questions'][0]
    assert candidate['reason'] == '题意或业务要求变化，需重新确认'


def test_existing_latest_answer_wins_and_history_becomes_candidate(tmp_path, monkeypatch):
    old, state = historical_state(tmp_path, monkeypatch, answer='旧答案')
    latest = save_answers(tmp_path, answer='新版答案', complete=False)
    migrations = migration_api(monkeypatch, old)
    migrations.ensure_migrated(tmp_path, 'expense')
    current = qa.read_qa(tmp_path, 'expense')
    assert current['records'][0]['answer'] == '新版答案'
    assert current['records'][0]['confirmed_at'] == latest['records'][0]['confirmed_at']
    assert current['migration_candidates'][0]['record']['answer'] == '旧答案'


def test_unknown_revision_is_diagnostic_and_does_not_publish(tmp_path, monkeypatch):
    old, state = historical_state(tmp_path, monkeypatch)
    from dybot.superpowers.engine.qa_migrations import ensure_migrated
    summary = ensure_migrated(tmp_path, 'expense')
    assert summary['migration_status'] == 'blocked'
    assert summary['blocking_reasons']
    assert old['revision'] in str(summary)
    assert not qa._scope_dir(tmp_path, 'expense', state['scope_id'], load_template('expense')['revision']).exists()


def test_concurrent_migration_publishes_one_version(tmp_path, monkeypatch):
    old, state = historical_state(tmp_path, monkeypatch)
    migrations = migration_api(monkeypatch, old)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: migrations.ensure_migrated(tmp_path, 'expense'), range(3)))
    assert all(result['migration_status'] != 'blocked' for result in results)
    current = qa.read_qa(tmp_path, 'expense')
    versions = Path(current['path']).parent.parent
    assert len(list(versions.iterdir())) == 1
    assert current['version_number'] == state['version_number'] + 1


def test_failed_migration_leaves_old_current_and_retries(tmp_path, monkeypatch):
    old, state = historical_state(tmp_path, monkeypatch)
    migrations = migration_api(monkeypatch, old)
    build = qa.qa_workbook.build_workbook
    def fail(*args, **kwargs):
        raise OSError('模拟写入中断')
    monkeypatch.setattr(qa.qa_workbook, 'build_workbook', fail)
    assert migrations.ensure_migrated(tmp_path, 'expense')['migration_status'] == 'blocked'
    assert not qa._scope_dir(tmp_path, 'expense', state['scope_id'], load_template('expense')['revision']).joinpath('current.json').exists()
    monkeypatch.setattr(qa.qa_workbook, 'build_workbook', build)
    assert migrations.ensure_migrated(tmp_path, 'expense')['migration_status'] == 'migrated'


def test_empty_workspace_does_not_create_migration_data(tmp_path):
    from dybot.superpowers.engine.qa_migrations import ensure_migrated
    assert ensure_migrated(tmp_path)['migration_status'] == 'current'
    assert not list(tmp_path.iterdir())


def test_progress_entry_migrates_before_reading_and_reports_scope(tmp_path, monkeypatch):
    from dybot.superpowers.engine.tools import dispatch_tool
    from dybot.superpowers.engine.trace import TraceStore
    old, saved = historical_state(tmp_path, monkeypatch)
    migration_api(monkeypatch, old)
    result = dispatch_tool('dy_research_progress', dict(trace_id='migration-progress', module='expense', intent='progress'),
        tmp_path, TraceStore(tmp_path), '迁移测试')
    assert result['migration_status'] == 'migrated'
    assert result['confirmed_count'] == 1
    assert saved['scope'] in result['progress_summary']
    assert result['version_label'] in result['progress_summary']


def test_unknown_history_entry_returns_blocked_instead_of_zero(tmp_path, monkeypatch):
    from dybot.superpowers.engine.tools import dispatch_tool
    from dybot.superpowers.engine.trace import TraceStore
    historical_state(tmp_path, monkeypatch)
    result = dispatch_tool('dy_research_progress', dict(trace_id='migration-blocked', module='expense'),
        tmp_path, TraceStore(tmp_path), '迁移测试')
    assert result['migration_status'] == 'blocked'
    assert 'confirmed_count' not in result
    assert result['read_status'] == 'error'


def test_multiple_scopes_remain_separate(tmp_path, monkeypatch):
    old, first = historical_state(tmp_path, monkeypatch, scope='甲院')
    _, second = historical_state(tmp_path, monkeypatch, scope='乙院')
    migration_api(monkeypatch, old).ensure_migrated(tmp_path, 'expense')
    state = qa.read_qa(tmp_path, 'expense')
    assert state['scope_mode'] == 'multiple'
    assert len(state['scopes']) == 2
    assert all(scope['confirmed_count'] == 1 for scope in state['scopes'])
    assert '分别统计' in state['progress_summary']
    assert '未回答' not in state['progress_summary']


def test_session_initialization_migrates_known_history(tmp_path, monkeypatch):
    from dybot.superpowers.engine.tools.session import _handle_session_initialize
    from dybot.superpowers.engine.trace import TraceStore
    old, saved = historical_state(tmp_path, monkeypatch)
    migration_api(monkeypatch, old)
    context = _handle_session_initialize('dy_session_initialize', dict(source='startup', trace_id='migration-session'),
        tmp_path, TraceStore(tmp_path), '迁移测试')
    assert qa.read_qa(tmp_path, 'expense')['confirmed_count'] == 1
    assert 'migration_status' in context


def test_pending_migration_is_visible_on_subsequent_entries(tmp_path, monkeypatch):
    old, _ = historical_state(tmp_path, monkeypatch, changed=True)
    migrations = migration_api(monkeypatch, old)
    migrations.ensure_migrated(tmp_path, 'expense')
    summary = migrations.ensure_migrated(tmp_path, 'expense')
    assert summary['migration_status'] == 'pending_confirmation'
    assert summary['migration_summary'][0]['pending_count'] == 1


@pytest.mark.parametrize('module,revision', [
    ('expense', '69d483f0b1bd91fa2649927bb676402050455cb93cc4a8dcf648feb42de0b51d'),
    ('general-ledger', '9b9f5571209758ce2b2be7aab693e76c067ae44883c101e029c82f3565728c07'),
])
def test_real_previous_release_preserves_answers_and_flags_changed_fields(tmp_path, monkeypatch, module, revision):
    from dybot.superpowers.engine.qa_templates import load_template_revision
    from dybot.superpowers.engine.qa_migrations import ensure_migrated
    old = load_template_revision(module, revision)
    with monkeypatch.context() as patch:
        patch.setattr(qa, 'load_template', lambda name: deepcopy(old))
        patch.setattr(qa.qa_workbook, '_source_workbook', lambda _: historical_workbook(old))
        state = qa.commit_qa(tmp_path, module, scope='甲院', template_revision=revision,
            answers=[dict(question_id=q['question_id'], answer='需要', research_complete=True,
                          expected_revision=None) for q in old['questions']],
            batch_id='真实旧版', confirmed=True, confirmed_by='原确认人')
    original = frozen_files(state)
    summary = ensure_migrated(tmp_path, module)
    from dybot.superpowers.engine.qa_templates import question_mapping
    mapping = question_mapping(old, load_template(module))
    assert summary['migration_status'] == ('pending_confirmation' if len(mapping) < len(old['questions']) else 'migrated')
    current = qa.read_qa(tmp_path, module)
    assert current['confirmed_count'] == len(mapping)
    assert current['confirmed_count'] + len(current['migration_candidates']) == state['confirmed_count']
    assert current['answered'] <= current['confirmed_count']
    assert all(path.read_bytes() == content for path, content in original.items())
    assert all(record['confirmed_by'] == '原确认人' for record in current['records'])


def test_corrupt_historical_registration_is_not_empty_progress(tmp_path, monkeypatch):
    old, state = historical_state(tmp_path, monkeypatch)
    migrations = migration_api(monkeypatch, old)
    manifest = Path(state['path']).with_name('manifest.json')
    manifest.write_text('{}', encoding='utf-8')
    summary = migrations.ensure_migrated(tmp_path, 'expense')
    assert summary['migration_status'] == 'blocked'
    assert '摘要' in str(summary['blocking_reasons'])
    assert qa.read_qa(tmp_path, 'expense')['answer_version'] is None


def test_unfinished_upload_without_draft_is_rebuilt_on_entry(tmp_path, monkeypatch):
    from dybot.superpowers.engine import qa_imports
    from dybot.superpowers.engine.qa_templates import load_template_revision
    from dybot.superpowers.engine.qa_migrations import ensure_migrated
    revision = '69d483f0b1bd91fa2649927bb676402050455cb93cc4a8dcf648feb42de0b51d'
    old = load_template_revision('expense', revision)
    source = tmp_path / '未保存清单.csv'
    source.write_text('名称,值\n甲,0\n乙,false\n', encoding='utf-8')
    with monkeypatch.context() as patch:
        patch.setattr(qa_imports, 'load_template', lambda module: deepcopy(old))
        patch.setattr(qa, 'load_template', lambda module: deepcopy(old))
        uploaded = qa_imports.import_upload(tmp_path, source, module='expense', mode='attachment_only')
    frozen = qa_imports.load_import(tmp_path, uploaded['import_id'])['source_path'].read_bytes()
    summary = ensure_migrated(tmp_path, 'expense')
    rebuilt = summary['import_migrations'][0]
    assert rebuilt['source_import_id'] == uploaded['import_id']
    assert rebuilt['import_id'] != uploaded['import_id']
    loaded = qa_imports.load_import(tmp_path, rebuilt['import_id'])
    assert loaded['manifest']['template_revision'] == load_template('expense')['revision']
    assert loaded['source_path'].read_bytes() == frozen
    assert loaded['candidates']['can_write_confirmed'] is False
    again = ensure_migrated(tmp_path, 'expense')
    assert again['import_migrations'][0]['import_id'] == rebuilt['import_id']


def test_empty_answer_in_other_question_batch_keeps_migration_candidate(tmp_path, monkeypatch):
    old, _ = historical_state(tmp_path, monkeypatch, changed=True)
    migrations = migration_api(monkeypatch, old)
    migrations.ensure_migrated(tmp_path, 'expense')
    state = qa.read_qa(tmp_path, 'expense')
    questions = state['questions']
    qa.commit_qa(tmp_path, 'expense', scope=state['scope'], scope_id=state['scope_id'],
        template_revision=state['template_revision'], batch_id='空白不丢候选', confirmed=True,
        answers=[dict(question_id=questions[0]['question_id'], answer='', research_complete=False, expected_revision=None),
                 dict(question_id=questions[1]['question_id'], answer='另题新回答', research_complete=False, expected_revision=None)])
    assert len(qa.read_qa(tmp_path, 'expense')['migration_candidates']) == 1
    assert migrations.ensure_migrated(tmp_path, 'expense')['migration_status'] == 'pending_confirmation'


def test_ambiguous_history_with_same_answer_and_different_materials_keeps_candidates(tmp_path, monkeypatch):
    import uuid
    from openpyxl import Workbook
    from dybot.superpowers.engine import qa_migrations as migrations

    current = load_template('expense')
    histories = []
    for letter in 'ab':
        old = deepcopy(current)
        old['revision'] = letter * 64
        with monkeypatch.context() as patch:
            patch.setattr(qa, 'load_template', lambda _: deepcopy(old))
            state = qa.commit_qa(tmp_path, 'expense', scope='甲院', template_revision=old['revision'],
                answers=[dict(question_id=old['questions'][0]['question_id'], answer='已确认',
                              research_complete=False, expected_revision=None)],
                batch_id='历史' + letter, confirmed=True)
        memory = qa._read_json(Path(state['path']).parent / 'memory.json')
        memory['version_number'] = 1
        memory['answer_version'] = uuid.uuid4().hex
        source = tmp_path / (letter + '.xlsx')
        book = Workbook()
        book.active.title = '清单'
        book.active.append(['名称'])
        book.active.append(['值' + letter])
        book.save(source)
        upload = dict(attachment_id=letter * 32, question_ids=[old['questions'][0]['question_id']],
            sheet='清单', data_region='A2:A2', source_sha256=qa._file_digest(source),
            import_id=letter * 32, workbook_path=str(source), source_sheet='清单')
        qa._publish_version(tmp_path, old, memory, [upload], {})
        histories.append(old)
    monkeypatch.setattr(migrations, 'load_template_revision',
        lambda _, revision: next(template for template in histories if template['revision'] == revision))

    result = migrations.ensure_migrated(tmp_path, 'expense')
    state = qa.read_qa(tmp_path, 'expense')
    assert result['migration_status'] == 'pending_confirmation'
    assert state['confirmed_count'] == 0
    assert len(state['migration_candidates']) == 2
    assert {candidate['attachment_bindings'][0]['source_sha256']
            for candidate in state['migration_candidates']} == {
                qa._file_digest(tmp_path / (letter + '.xlsx')) for letter in 'ab'}


def test_multiple_published_revisions_use_proven_latest_not_abandoned_versions(tmp_path, monkeypatch):
    from dybot.superpowers.engine.qa_templates import load_template_revision
    from dybot.superpowers.engine.qa_migrations import ensure_migrated
    template = load_template_revision('expense', '69d483f0b1bd91fa2649927bb676402050455cb93cc4a8dcf648feb42de0b51d')
    for revision, answer in [(template['revision'], '首版'), (template['revision'], '旧修订最新回答')]:
        with monkeypatch.context() as patch:
            patch.setattr(qa, 'load_template', lambda name: deepcopy(template))
            patch.setattr(qa.qa_workbook, '_source_workbook', lambda _: historical_workbook(template))
            state = qa.read_qa(tmp_path, 'expense')
            qa.commit_qa(tmp_path, 'expense', scope='甲院', template_revision=revision,
                answers=[dict(question_id=template['questions'][0]['question_id'], answer=answer,
                    research_complete=False, expected_revision=state['records'][0]['revision'] if state['records'] else None)],
                batch_id=answer, confirmed=True)
    # 第一份正式历史的废弃版本依然存在，但只读已发布 current。
    summary = ensure_migrated(tmp_path, 'expense')
    latest = qa.read_qa(tmp_path, 'expense')
    assert summary['migration_summary'][0]['inherited_count'] == 1
    assert latest['records'][0]['answer'] == '旧修订最新回答'
    assert latest['version_number'] == 3
    assert not latest['migration_candidates']


def test_conflicting_migrated_sheet_is_pending_without_generated_alias(tmp_path, monkeypatch):
    import uuid
    from openpyxl import Workbook, load_workbook

    old, historical = historical_state(tmp_path, monkeypatch)
    template = load_template('expense')
    latest = qa.commit_qa(tmp_path, 'expense', scope=historical['scope'], template_revision=template['revision'],
        answers=[dict(question_id=template['questions'][1]['question_id'], answer='新版已确认',
                      research_complete=False, expected_revision=None)],
        batch_id='新版附件重名', confirmed=True)
    for source_template, state, sheet_values in (
            (old, historical, [('清单', '历史数据')]),
            (template, latest, [('清单', '新版数据甲'), ('清单_迁移3', '新版数据乙')])):
        memory = qa._read_json(Path(state['path']).parent / 'memory.json')
        memory['answer_version'] = uuid.uuid4().hex
        uploads = []
        for sheet, value in sheet_values:
            source = tmp_path / (value + '.xlsx')
            book = Workbook()
            book.active.title = sheet
            book.active.append(['名称'])
            book.active.append([value])
            book.save(source)
            uploads.append(dict(attachment_id=uuid.uuid4().hex,
                question_ids=[memory['records'][0]['question_id']], sheet=sheet, data_region='A2:A2',
                source_sha256=qa._file_digest(source), import_id=uuid.uuid4().hex,
                workbook_path=str(source), source_sheet=sheet))
        qa._publish_version(tmp_path, source_template, memory, uploads, {})

    result = migration_api(monkeypatch, old).ensure_migrated(tmp_path, 'expense')
    migrated = qa.read_qa(tmp_path, 'expense')
    assert result['migration_status'] == 'pending_confirmation'
    assert len(migrated['migration_candidates']) == 1
    bindings = migrated['attachment_bindings']
    assert len(bindings) == len({entry['sheet'] for entry in bindings}) == 2
    book = load_workbook(migrated['path'])
    try:
        assert {book[entry['sheet']]['A2'].value for entry in bindings} == {'新版数据甲', '新版数据乙'}
    finally:
        book.close()


def test_unmapped_old_upload_reports_pending_even_without_current_question(tmp_path, monkeypatch):
    from dybot.superpowers.engine import qa_imports
    from dybot.superpowers.engine.qa_templates import load_template_revision
    from dybot.superpowers.engine.qa_migrations import ensure_migrated
    from openpyxl import Workbook
    old = load_template_revision('expense', 'dec6c4cdd436b37386a972088067f1c21f2f20c4b61804e73464874674652c9e')
    book = Workbook()
    for row in old['layout']['rows']:
        book.active.append(row)
    for col, header in enumerate(old['layout']['headers'], 1):
        book.active.cell(old['layout']['header_row'], col, header)
    book.active.cell(old['questions'][0]['row'], qa.qa_workbook.answer_column(old), '不能猜测拆分的旧回答')
    source = tmp_path / '旧归并题.xlsx'
    book.save(source)
    book.close()
    with monkeypatch.context() as patch:
        patch.setattr(qa_imports, 'load_template', lambda module: deepcopy(old))
        uploaded = qa_imports.import_upload(tmp_path, source, module='expense')
    summary = ensure_migrated(tmp_path, 'expense')
    assert summary['migration_status'] == 'pending_confirmation'
    report = next(item for item in summary['import_migrations'] if item['source_import_id'] == uploaded['import_id'])
    assert report['pending_count'] == 1


def test_renumbered_confirmed_answer_follows_business_not_reused_number(tmp_path, monkeypatch):
    old, saved = historical_state(tmp_path, monkeypatch)
    current_template = deepcopy(old)
    current_template['revision'] = 'b' * 64
    first, second = current_template['questions'][:2]
    source_id, target_id = first['question_id'], second['question_id']
    first['question_id'], second['question_id'] = target_id, source_id
    from dybot.superpowers.engine import qa_migrations
    monkeypatch.setattr(qa_migrations, 'load_template', lambda _: deepcopy(current_template))
    monkeypatch.setattr(qa, 'load_template', lambda _: deepcopy(current_template))
    monkeypatch.setattr(qa.qa_workbook, '_source_workbook', lambda _: historical_workbook(current_template))
    migration_api(monkeypatch, old).ensure_migrated(tmp_path, 'expense')
    current = qa.read_qa(tmp_path, 'expense')
    assert current['confirmed_count'] == 1
    record = current['records'][0]
    assert record['question_id'] == target_id
    assert record['migration']['source_question_id'] == source_id
    assert record['migration']['target_question_id'] == target_id
    assert record['answer'] == saved['records'][0]['answer']


def test_renamed_attachment_projects_current_page_and_binding_without_touching_history(tmp_path, monkeypatch):
    import uuid
    from openpyxl import Workbook, load_workbook
    from dybot.superpowers.engine import qa_migrations
    current = load_template('expense')
    question = next(q for q in current['questions'] if q['attachment_names'])
    target_page = question['attachment_names'][0]
    old = deepcopy(current)
    old['revision'] = 'c' * 64
    source_page = '历史公司清单'
    for page in old['attachments']:
        if page['name'] == target_page:
            page['name'] = source_page
    for item in old['questions']:
        item['attachment_names'] = [source_page if name == target_page else name for name in item['attachment_names']]
        for field in ('question', 'extraction_guide', 'attachment_requirement', 'attachment_instruction'):
            item[field] = item[field].replace(target_page, source_page)
    with monkeypatch.context() as patch:
        patch.setattr(qa, 'load_template', lambda _: deepcopy(old))
        patch.setattr(qa.qa_workbook, '_source_workbook', lambda _: historical_workbook(old))
        state = qa.commit_qa(tmp_path, 'expense', scope='附件迁移', template_revision=old['revision'],
            answers=[dict(question_id=question['question_id'], answer='已确认清单', research_complete=False,
                          expected_revision=None)], batch_id='旧清单', confirmed=True)
        memory = qa._read_json(Path(state['path']).parent / 'memory.json')
        memory['answer_version'] = uuid.uuid4().hex
        source = tmp_path / '材料.xlsx'
        book = Workbook()
        book.active.title = source_page
        headers = next(page['headers'] for page in old['attachments'] if page['name'] == source_page)
        book.active.append(headers)
        book.active.append([None, '医院甲'])
        book.save(source)
        upload = dict(attachment_id='d' * 32, import_id='e' * 32, question_ids=[question['question_id']],
            sheet=source_page, template_sheet=source_page, data_region='A2:B2',
            source_sha256=qa._file_digest(source), workbook_path=str(source), source_sheet=source_page)
        _, version_dir, _ = qa._publish_version(tmp_path, old, memory, [upload], {})
    frozen = {path: path.read_bytes() for path in version_dir.iterdir() if path.is_file()}
    result = migration_api(monkeypatch, old).ensure_migrated(tmp_path, 'expense')
    assert result['migration_status'] == 'migrated', result
    state = qa.read_qa(tmp_path, 'expense')
    binding = state['attachment_bindings'][0]
    assert binding['sheet'] == binding['template_sheet'] == target_page
    book = load_workbook(state['path'])
    assert book[target_page]['B2'].value == '医院甲'
    assert source_page not in book.sheetnames
    book.close()
    assert all(path.read_bytes() == value for path, value in frozen.items())


def test_answering_reused_number_does_not_discard_unmapped_history(tmp_path, monkeypatch):
    old, _ = historical_state(tmp_path, monkeypatch, changed=True)
    migration_api(monkeypatch, old).ensure_migrated(tmp_path, 'expense')
    state = qa.read_qa(tmp_path, 'expense')
    qa.commit_qa(tmp_path, 'expense', scope=state['scope'], template_revision=state['template_revision'],
        answers=[dict(question_id=old['questions'][0]['question_id'], answer='新题确认回答',
                      research_complete=False, expected_revision=None)], batch_id='新题确认', confirmed=True)
    current = qa.read_qa(tmp_path, 'expense')
    assert len(current['migration_candidates']) == 1
    assert current['migration_candidates'][0]['record']['answer'] == '需要'
