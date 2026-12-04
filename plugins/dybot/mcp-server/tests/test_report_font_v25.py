from pathlib import Path
import pytest
from docx import Document
from docx.oxml.ns import qn
from dybot.superpowers.engine import report_word

@pytest.mark.parametrize('saved', [False, True])
def test_font_normalization_removes_lowercase_complex_script_theme(tmp_path, saved):
    from docx.oxml import OxmlElement
    from dybot.superpowers.engine.report_uno import normalize_saved_word
    doc = Document()
    run = doc.add_paragraph().add_run('保留原正文')
    fonts = OxmlElement('w:rFonts')
    for name in ['asciiTheme', 'eastAsiaTheme', 'cstheme']:
        fonts.set(qn('w:' + name), 'minorBidi')
    run._r.get_or_add_rPr().append(fonts)
    if saved:
        path = tmp_path / '刷新后字体.docx'
        doc.save(path)
        normalize_saved_word(path)
        doc = Document(path)
    else:
        report_word.normalize_word_format(doc)
    assert doc.paragraphs[0].text == '保留原正文'
    for font in doc.element.xpath('//w:rFonts'):
        assert not any('theme' in name.lower() for name in font.attrib)
        assert font.get(qn('w:eastAsia')) == '微软雅黑'


def test_v25_font_probe_reports_substitution_and_continues(monkeypatch, capsys):
    from types import SimpleNamespace
    monkeypatch.setattr(report_word.subprocess, 'run', lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout='Noto Sans CJK SC\n'))
    report_word._check_yahei_font()
    warning = capsys.readouterr().err
    assert '微软雅黑' in warning and 'Noto Sans CJK SC' in warning
    assert '替代' in warning


def test_v25_font_probe_reports_unavailable_fontconfig_and_continues(monkeypatch, capsys):
    def unavailable(*args, **kwargs):
        raise FileNotFoundError('fc-match')
    monkeypatch.setattr(report_word.subprocess, 'run', unavailable)
    report_word._check_yahei_font()
    assert '无法确认微软雅黑' in capsys.readouterr().err


def test_v25_font_probe_accepts_real_family(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(report_word.subprocess, 'run', lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout='Microsoft YaHei,微软雅黑\n'))
    report_word._check_yahei_font()


def test_fonts_and_spacing_are_restored_after_directory_refresh(tmp_path):
    from dybot.superpowers.engine.report_uno import normalize_saved_word
    doc = Document()
    doc.add_paragraph('目录刷新测试')
    path = tmp_path / '目录刷新.docx'
    doc.save(path)
    doc = Document(path)
    run = doc.paragraphs[0].runs[0]
    run.font.name = 'Calibri'
    run._element.get_or_add_rPr().rFonts.set(qn('w:eastAsiaTheme'), 'minorEastAsia')
    doc.paragraphs[0].paragraph_format.line_spacing = 1
    doc.save(path)
    normalize_saved_word(path)
    refreshed = Document(path)
    fonts = refreshed.paragraphs[0].runs[0]._element.rPr.rFonts
    assert fonts.get(qn('w:eastAsia')) == '微软雅黑'
    assert fonts.get(qn('w:ascii')) == 'Microsoft YaHei'
    assert fonts.get(qn('w:eastAsiaTheme')) is None
    assert refreshed.paragraphs[0].paragraph_format.line_spacing == 1.5
