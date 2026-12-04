"""固定题号、J 列回写、原始样式和显式答卷版本回归。"""
import importlib.util
from pathlib import Path

import pytest
from openpyxl import load_workbook

from dybot.superpowers.engine.qa_templates import load_template
from dybot.superpowers.engine.qa_store import commit_qa, export_qa, parse_qa_workbook
from dybot.superpowers.engine.qa_workbook import _repair_navigation_links, _style_fingerprint

REFERENCES = Path(__file__).parents[2] / 'skills/module-research/references'
SOURCES = [('expense', '费用调研清单模板.xlsx', 1, 33),
           ('general-ledger', '总账调研清单模板.xlsx', 1, 42)]

def save(root, module, answers, batch):
    return commit_qa(root, module, scope='甲院/本期', template_revision=load_template(module)['revision'],
                     answers=answers, batch_id=batch, confirmed=True)

def answer(qid, text, revision=None):
    return dict(question_id=qid, answer=text, research_complete=False, expected_revision=revision)

@pytest.mark.parametrize('module,filename,header,total', SOURCES)
def test_fixed_question_ids_and_original_template_preserved(tmp_path, module, filename, header, total):
    template = load_template(module)
    source = load_workbook(REFERENCES / filename)
    _repair_navigation_links(source, template)
    sheet = source.worksheets[0]
    ids = [sheet.cell(row, 4).value for row in range(header + 1, sheet.max_row + 1) if sheet.cell(row, 4).value]
    assert len(template['questions']) == total
    assert [q['question_id'] for q in template['questions']] == ids
    qid = ids[0]
    result = save(tmp_path, module, [answer(qid, '本期需要')], '第一批')
    assert result['version_number'] == 1
    assert result['version_label'].startswith('V001_')
    book = load_workbook(result['path'])
    assert book.worksheets[0].max_column == 10
    for original in source:
        actual = book[original.title]
        assert str(actual.merged_cells) == str(original.merged_cells)
        assert actual.freeze_panes == original.freeze_panes
        assert str(actual.print_area) == str(original.print_area)
        for key, dim in original.column_dimensions.items():
            assert actual.column_dimensions[key].width == dim.width
        for row in original:
            for cell in row:
                got = actual[cell.coordinate]
                assert _style_fingerprint(source, cell) == _style_fingerprint(book, got)
                assert got.hyperlink == cell.hyperlink
                if original.title == sheet.title and cell.row == header + 1 and cell.column in (9,10):
                    continue
                assert got.value == cell.value
    assert book.worksheets[0].cell(header + 1, 10).value == '本期需要'
    assert book.worksheets[0].cell(header + 1, 9).value == '部分完成'
    assert book.worksheets[0].cell(header + 2, 10).value is None
    assert (REFERENCES / filename).read_bytes()

@pytest.mark.parametrize('module,filename,header,total', SOURCES)
def test_j_column_upload_and_live_answers_share_ids(tmp_path, module, filename, header, total):
    template = load_template(module)
    first, second = template['questions'][:2]
    saved = save(tmp_path, module, [answer(first['question_id'], '原确认')], '实时回答')
    exported = export_qa(tmp_path, module, confirmed=True)
    assert exported['version_number'] == 1
    assert '_V001_' not in Path(exported['path']).name
    book = load_workbook(exported['path'])
    book.worksheets[0].cell(second['row'], 10, '模板补充')
    book.save(exported['path'])
    candidates = parse_qa_workbook(tmp_path, exported['path'])
    assert candidates['answers'] == [answer(second['question_id'], '模板补充')]
    result = save(tmp_path, module, candidates['answers'], '模板回答')
    assert result['version_number'] == 2
    assert result['version_label'].startswith('V002_')
    assert [r['answer'] for r in result['records']] == ['原确认', '模板补充']
    assert load_workbook(saved['path']).worksheets[0].cell(second['row'], 10).value is None
    replay = save(tmp_path, module, candidates['answers'], '模板回答')
    assert replay['version_number'] == 2 and replay['idempotent']
    current = result['records'][1]
    same = save(tmp_path, module, [answer(second['question_id'], '模板补充', current['revision'])], '重复内容')
    assert same['version_number'] == 2 and not same['stored']

def test_raw_template_parser_uses_question_id_not_row_order(tmp_path):
    script = REFERENCES.parent / 'scripts/research_sources.py'
    spec = importlib.util.spec_from_file_location('numbered_sources', script)
    sources = importlib.util.module_from_spec(spec); spec.loader.exec_module(sources)
    book = load_workbook(REFERENCES / SOURCES[0][1])
    sheet = book.worksheets[0]
    for col in range(4, 11):
        a, b = sheet.cell(3,col).value, sheet.cell(4,col).value
        sheet.cell(3,col).value, sheet.cell(4,col).value = b, a
    sheet['J3'] = '费用制证需要'
    sheet['J4'] = 'OCR不需要'
    path = tmp_path / '上传.xlsx'; book.save(path)
    result = sources.parse_source(path, 'expense')
    assert {r['question_id']: r['conclusion'] for r in result['records']} == {
        'DY-EXP-01-3': '费用制证需要', 'DY-EXP-01-2': 'OCR不需要'}
    sheet['D4'] = sheet['D3'].value; book.save(path)
    with pytest.raises(ValueError, match='重复|模板'):
        sources.parse_xlsx(path, 'expense')

def test_registered_upload_reorders_by_question_id(tmp_path):
    export = export_qa(tmp_path, 'expense', confirmed=True)
    book = load_workbook(export['path']); sheet = book.worksheets[0]
    for col in range(4, 11):
        first, second = sheet.cell(3,col).value, sheet.cell(4,col).value
        sheet.cell(3,col).value, sheet.cell(4,col).value = second, first
    sheet['J3'] = '费用制证需要'
    book.save(export['path'])
    result = parse_qa_workbook(tmp_path, export['path'])
    assert result['answers'] == [answer('DY-EXP-01-3', '费用制证需要')]
    saved = save(tmp_path, 'expense', result['answers'], '对号入座')
    canonical = load_workbook(saved['path']).worksheets[0]
    assert canonical['D4'].value == 'DY-EXP-01-3' and canonical['J4'].value == '费用制证需要'
    assert canonical['J3'].value is None

def test_unpublished_snapshot_does_not_consume_version_number(tmp_path):
    template = load_template('expense')
    first = save(tmp_path, 'expense', [answer(template['questions'][0]['question_id'], '首版')], 'V1')
    scope = tmp_path / '.dy_superpowers/modules/expense/qa/scopes' / first['scope_id'] / template['revision']
    orphan = scope / 'versions' / ('f' * 32)
    orphan.mkdir(parents=True)
    memory = __import__('json').loads((scope / 'versions' / first['answer_version'] / 'memory.json').read_text())
    memory['answer_version'] = 'f' * 32
    memory['version_number'] = 99
    (orphan / 'memory.json').write_text(__import__('json').dumps(memory))
    revised = save(tmp_path, 'expense', [answer(template['questions'][0]['question_id'], '修订版', first['records'][0]['revision'])], 'V2')
    assert revised['version_number'] == 2

@pytest.mark.parametrize('qid', ['未知编号', None, 'DY-EXP-01-1'])
def test_numbered_upload_rejects_invalid_identifiers(tmp_path, qid):
    export = export_qa(tmp_path, 'expense', confirmed=True)
    book = load_workbook(export['path']); book.worksheets[0]['D3'] = qid
    book.worksheets[0]['J3'] = '不能错位保存'
    book.save(export['path'])
    with pytest.raises(ValueError, match='编号'):
        parse_qa_workbook(tmp_path, export['path'])


@pytest.mark.parametrize(('instant', 'stamp'), [
    ('2026-11-06T06:30:25+00:00', '20261106_143025'),
    ('2026-12-31T16:00:01+00:00', '20270101_000001'),
])
def test_version_timestamp_is_first_save_in_shanghai_across_all_outputs(tmp_path, monkeypatch, instant, stamp):
    import json
    from datetime import datetime
    from dybot.superpowers.engine import qa_store, qa_workbook
    class Clock(datetime):
        value = datetime.fromisoformat(instant)
        @classmethod
        def now(cls, tz=None):
            return cls.value.astimezone(tz)
    monkeypatch.setattr(qa_store, 'datetime', Clock)
    qid = load_template('expense')['questions'][0]['question_id']
    first = save(tmp_path, 'expense', [answer(qid, '首版')], '首次保存')
    label = 'V001_' + stamp
    assert first['version_label'] == label
    assert first['version_created_at'] == instant
    version_dir = Path(first['path']).parent
    assert json.loads((version_dir / 'memory.json').read_text())['version_created_at'] == instant
    assert label in (version_dir / 'memory.md').read_text()
    book, metadata = qa_workbook.metadata_from(first['path'])
    assert metadata['version_label'] == label and metadata['version_created_at'] == instant
    book.close()
    Clock.value = datetime.fromisoformat('2027-02-01T00:00:00+00:00')
    read = qa_store.read_qa(tmp_path, 'expense')
    assert read['version_label'] == read['scopes'][0]['version_label'] == label
    assert read['scopes'][0]['version_created_at'] == instant
    replay = save(tmp_path, 'expense', [answer(qid, '首版')], '首次保存')
    same = save(tmp_path, 'expense', [answer(qid, '首版', first['records'][0]['revision'])], '相同内容')
    assert replay['idempotent'] and not same['stored']
    for value in (replay, same):
        assert value['version_label'] == label and value['version_created_at'] == instant
    for serial in ('001', '002'):
        exported = export_qa(tmp_path, 'expense', confirmed=True)
        assert Path(exported['path']).name == f"费用调研清单_20270201_{serial}.xlsx"
        assert exported['version_created_at'] == instant
        assert Path(exported['path']).read_bytes() == Path(first['path']).read_bytes()
        assert parse_qa_workbook(tmp_path, exported['path'])['answers'] == []
    second = save(tmp_path, 'expense', [answer(qid, '新版本', first['records'][0]['revision'])], '实际修改')
    assert second['version_label'] == 'V002_20270201_080000'
    assert second['version_created_at'] == '2027-02-01T00:00:00+00:00'


def test_blank_export_has_shanghai_download_time_without_version_save_time(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from dybot.superpowers.engine import qa_store, qa_workbook
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 6, 16, 0, 1, tzinfo=timezone.utc).astimezone(tz)
    monkeypatch.setattr(qa_store, 'datetime', Clock)
    exported = export_qa(tmp_path, 'expense', confirmed=True)
    assert Path(exported['path']).name == '费用调研清单_20261107_001.xlsx'
    assert exported['version_label'] == 'V000' and exported['version_created_at'] is None
    book, metadata = qa_workbook.metadata_from(exported['path'])
    assert metadata['version_label'] == 'V000' and 'version_created_at' not in metadata
    book.close()
    assert parse_qa_workbook(tmp_path, exported['path'])['answers'] == []



def test_previous_template_revision_is_rejected(tmp_path):
    from dybot.superpowers.engine import qa_workbook
    exported = export_qa(tmp_path, 'expense', confirmed=True)
    book = load_workbook(exported['path'])
    metadata = __import__('json').loads(book[qa_workbook.META_SHEET]['A1'].value)
    metadata['template_revision'] = '旧模板修订'
    book[qa_workbook.META_SHEET]['A1'] = __import__('json').dumps(metadata)
    book.save(exported['path'])
    book.close()
    with pytest.raises(ValueError, match='模板|旧格式'):
        parse_qa_workbook(tmp_path, exported['path'])
