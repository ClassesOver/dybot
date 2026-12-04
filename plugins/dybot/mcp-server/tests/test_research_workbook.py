"""当前答卷完整导出、候选回填、附件要求与并发下载边界。"""
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from pathlib import Path
import pytest
from openpyxl import Workbook,load_workbook
from dybot.superpowers.engine.qa_store import export_qa,parse_qa_workbook,read_qa
from dybot.superpowers.engine.qa_templates import load_template
from dybot.superpowers.engine import qa_workbook
from dybot.superpowers.engine.qa_workbook import answer_column, candidate_column, describe
from template_qa_helpers import save_answers


def test_style_snapshot_survives_openpyxl_round_trip(tmp_path):
    source = Workbook()
    source.active['A1'] = '答案'
    baseline = describe(source)
    path = tmp_path / 'snapshot.xlsx'
    source.save(path)
    loaded = load_workbook(path)
    assert describe(loaded) == baseline
    font = copy(loaded.active['A1'].font)
    font.bold = True
    loaded.active['A1'].font = font
    assert describe(loaded) != baseline


@pytest.mark.parametrize('module',['expense','general-ledger'])
def test_initial_workbook_preserves_catalog_layout_and_attachment_headers(tmp_path,module):
    result=export_qa(tmp_path,module,confirmed=True)
    template=load_template(module)
    assert result['question_count']==len(template['questions'])
    book=load_workbook(result['path'])
    try:
        sheet=book.active
        source=load_workbook(Path(__file__).parents[2]/'skills/module-research/references'/
            ('费用调研清单模板.xlsx' if module=='expense' else '总账调研清单模板.xlsx'))
        assert {str(r) for r in sheet.merged_cells.ranges}=={str(r) for r in source.worksheets[0].merged_cells.ranges}
        source.close()
        for q in template['questions']:
            assert sheet.cell(q['row'],8).value == (q['attachment_requirement'] or None)
            assert sheet.cell(q['row'],9).value is None
            assert sheet.cell(q['row'],4).value == q['question_id']
            confirmed_col=answer_column(template)
            assert sheet.cell(q['row'],confirmed_col).value is None
            assert sheet.cell(q['row'],candidate_column(template)).value is None
        for a in template['attachments']:
            assert any([c.value for c in row if c.value is not None]==a['headers']
                       for row in book[a['name']].iter_rows())
    finally:book.close()
    parsed=parse_qa_workbook(tmp_path,result['path'])
    assert not parsed['answers'] and parsed['can_write_confirmed'] is False


def test_export_repairs_stale_attachment_navigation_targets(tmp_path, monkeypatch):
    source = qa_workbook._source_workbook
    def stale(module):
        book = source(module)
        if module == 'general-ledger':
            book['011｜外币与各日期汇率清单']['A1'].hyperlink.location = "'总账调研清单'!G18"
        return book
    monkeypatch.setattr(qa_workbook, '_source_workbook', stale)
    result = export_qa(tmp_path, 'general-ledger', confirmed=True)
    book = load_workbook(result['path'])
    try:
        main = book['调研清单']
        attachment = book['011｜外币与各日期汇率清单']
        assert (main['G16'].hyperlink.location or main['G16'].hyperlink.target) == "'011｜外币与各日期汇率清单'!B1"
        assert (attachment['A1'].hyperlink.location or attachment['A1'].hyperlink.target) == "'调研清单'!G16"
    finally:
        book.close()


@pytest.mark.parametrize('module',['expense','general-ledger'])
def test_repeated_concurrent_downloads_do_not_overwrite(tmp_path,module):
    first=export_qa(tmp_path,module,confirmed=True)
    content=Path(first['path']).read_bytes()
    with ThreadPoolExecutor(max_workers=3) as pool:
        results=list(pool.map(lambda _:export_qa(tmp_path,module,confirmed=True),range(3)))
    assert len({r['path'] for r in results})==3
    assert Path(first['path']).read_bytes()==content


@pytest.mark.parametrize('module',['expense','general-ledger'])
def test_current_confirmed_cells_are_baselines_and_only_new_column_is_candidate(tmp_path,module):
    state=save_answers(tmp_path,module,count=2,complete=False)
    export=export_qa(tmp_path,module,confirmed=True)
    template=load_template(module);col=candidate_column(template)
    book=load_workbook(export['path'])
    book.active.cell(template['questions'][1]['row'],col,'新确认候选')
    book.save(export['path']);book.close()
    parsed=parse_qa_workbook(tmp_path,export['path'])
    assert len(parsed['answers'])==1 and parsed['can_write_confirmed'] is False
    assert parsed['answers'][0]['question_id']==template['questions'][1]['question_id']
    assert parsed['answers'][0]['expected_revision']==state['records'][1]['revision']
    assert parsed['answers'][0]['research_complete'] is False
    assert read_qa(tmp_path,module)['answer_version']==state['answer_version']


def test_different_scopes_with_same_label_cannot_mix_downloads(tmp_path):
    one=save_answers(tmp_path,scope='甲院',answer='第一条\n第二条')
    two=save_answers(tmp_path,scope='乙院',answer='另一范围')
    result=export_qa(tmp_path,'expense',confirmed=True)
    assert len(result['files'])==2
    for item in result['files']:
        parsed=parse_qa_workbook(tmp_path,item['path'])
        assert parsed['scope_id'] in {one['scope_id'],two['scope_id']}
        assert not parsed['answers']


def test_attachment_requirements_are_exported_but_editing_is_only_candidate(tmp_path):
    state=save_answers(tmp_path)
    result=export_qa(tmp_path,'expense',confirmed=True)
    book=load_workbook(result['path'])
    sheet=book['已确认材料']
    question=state['questions'][0]
    assert sheet['A2'].value==question['config_item']
    assert sheet['B2'].value==question['question']
    sheet['D2']='新材料要求，待确认'
    book.save(result['path']);book.close()
    parsed=parse_qa_workbook(tmp_path,result['path'])
    assert parsed['attachment_changes'] and parsed['can_write_confirmed'] is False
    assert read_qa(tmp_path,'expense')['answer_version']==state['answer_version']


@pytest.mark.parametrize('change',['guide','metadata','question'])
def test_immutable_baseline_or_identity_edits_are_rejected(tmp_path,change):
    save_answers(tmp_path)
    result=export_qa(tmp_path,'expense',confirmed=True)
    book=load_workbook(result['path'])
    q=load_template('expense')['questions'][0]
    if change=='guide':book.active.cell(q['row'],6,'伪造填写指引')
    elif change=='question':book.active.cell(q['row'],4,'伪造题目')
    else:
        hidden=next(s for s in book if s.sheet_state=='veryHidden' or s.sheet_state=='hidden')
        hidden['A1']='伪造元数据'
    book.save(result['path']);book.close()
    with pytest.raises(ValueError):parse_qa_workbook(tmp_path,result['path'])


def test_old_layout_is_rejected_by_new_import_without_changing_memory(tmp_path):
    book=Workbook();book.active.append(['模块','检查顺序','调研子项','答案'])
    book.active.append(['expense','1','01','旧答案'])
    path=tmp_path/'旧格式.xlsx';book.save(path);book.close()
    with pytest.raises(ValueError):parse_qa_workbook(tmp_path,path)
    assert not (tmp_path/'.dy_superpowers').exists()


def test_export_requires_confirmation_and_refuses_memory_symlink(tmp_path):
    with pytest.raises(ValueError):export_qa(tmp_path,'expense',confirmed=False)
    other=tmp_path/'other';other.mkdir()
    (tmp_path/'.dy_superpowers').symlink_to(other,target_is_directory=True)
    with pytest.raises(ValueError):export_qa(tmp_path,'expense',confirmed=True)
