"""保留 V2.5 Word 模板表头、版式及目录，填充业务正文。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from .report_summary import total_statistics

TEMPLATE = Path(__file__).resolve().parents[3] / 'plugins' / 'dybot' / 'references' / '系统模块巡检报告模板_V2.5.docx'


def next_report_stem(directory, project, module_label, now=None):
    if not isinstance(project, str) or not project.strip():
        raise ValueError('必须提供项目名称')
    day = (now or datetime.now(ZoneInfo('Asia/Shanghai'))).astimezone(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')
    prefix = f'{project.strip()}_{module_label}巡检报告_{day}'
    root = Path(directory)
    existing = {path.stem for path in root.iterdir()} if root.exists() else set()
    if prefix not in existing:
        return prefix
    number = 2
    while f'{prefix}_{number:03d}' in existing:
        number += 1
    return f'{prefix}_{number:03d}'


def _text(paragraph, value):
    """保留原首个文本 run 的字体与段落样式。"""
    if paragraph.runs:
        paragraph.runs[0].text = str(value)
        for run in paragraph.runs[1:]:
            run.text = ''
    else:
        paragraph.add_run(str(value))


def _rows(table, values, headers=1):
    sample = deepcopy(table.rows[headers]._tr)
    for merge in sample.xpath('.//w:vMerge'):
        merge.getparent().remove(merge)
    while len(table.rows) > headers:
        table._tbl.remove(table.rows[headers]._tr)
    for fields in values:
        if len(fields) != len(table.columns):
            raise ValueError('V2.5 表格数据列数与模板不符')
        table._tbl.append(deepcopy(sample))
        for cell, value in zip(table.rows[-1].cells, fields):
            _text(cell.paragraphs[0], value)
            for paragraph in cell.paragraphs[1:]:
                cell._tc.remove(paragraph._p)


_HEADERS = [
    ['项目', '内容'],
    ['模块', '调研回答确认率', '配置巡检覆盖率', '当前配置完成率'],
    ['模块', '调研项总数', '已完成', '部分完成', '未确认', '完成率'],
    ['模块', '总结类型', '事项归纳', '影响及下一步'],
    ['模块', '配置项\n总数', '已配置', '已配置', '已配置', '未配置', '未配置', '未配置', '完成率\n（%）'],
    ['模块', '问题类型', '主要问题归纳', '业务影响与处置方向'],
    ['模块', '负责人', '待办类型', '未完成数', '主要待办及依赖', '下一动作／关闭条件'],
    ['风险主题／关联待办', '未完成现状', '主要影响', '优先处置建议'],
]


def _validate_template(doc):
    if len(doc.tables) != 8:
        raise ValueError('V2.5 模板结构错误：必须包含八张表')
    for number, (table, headers) in enumerate(zip(doc.tables, _HEADERS), 1):
        if len(table.columns) != len(headers) or len(table.rows) < (3 if number == 5 else 2):
            raise ValueError(f'V2.5 模板结构错误：第{number}张表列数不符')
        if number == 5:
            expected = [[(1, 'restart'), (1, 'restart'), (3, None), (3, None), (1, 'restart')],
                        [(1, 'continue'), (1, 'continue'), *[(1, None)] * 6, (1, 'continue')]]
            for i in range(2):
                actual = [(c.grid_span, c.vMerge) for c in table.rows[i]._tr.tc_lst]
                if actual != expected[i]:
                    raise ValueError('V2.5 模板结构错误：第五表两层表头合并关系不符')
            second = ['模块', '配置项\n总数', '通过', '不通过', '待调研', '通过', '不通过', '待调研', '完成率\n（%）']
            actual_second = [''.join(cell.text.split()) for cell in table.rows[1].cells]
            expected_second = [''.join(header.split()) for header in second]
            if actual_second != expected_second:
                raise ValueError('V2.5 模板结构错误：第五表第二层表头不符')
        actual_headers = [c.text.strip() for c in table.rows[0].cells]
        expected_headers = headers
        if number == 5:
            actual_headers = [''.join(header.split()) for header in actual_headers]
            expected_headers = [''.join(header.split()) for header in headers]
        if actual_headers != expected_headers:
            raise ValueError(f'V2.5 模板结构错误：第{number}张表表头不符')
        for row_index, row in enumerate(table.rows):
            if number == 5 and row_index < 2:
                continue
            if len(row._tr.tc_lst) != len(headers) or any(c.grid_span != 1 for c in row._tr.tc_lst):
                raise ValueError(f'V2.5 模板结构错误：第{number}张表单元格缺失或合并不符')
    if [r.cells[0].text for r in doc.tables[0].rows[1:]] != [
            '报告编号', '项目名称', '巡检时间', '巡检环境', '数据库', '模块', '模块负责人']:
        raise ValueError('V2.5 模板结构错误：项目基本信息字段不符')

def _merge_modules(table):
    start = 1
    while start < len(table.rows):
        label = table.rows[start].cells[0].text
        stop = start + 1
        while stop < len(table.rows) and table.rows[stop].cells[0].text == label:
            stop += 1
        if stop - start > 1:
            cell = table.cell(start, 0).merge(table.cell(stop - 1, 0))
            _text(cell.paragraphs[0], label)
            for paragraph in cell.paragraphs[1:]:
                cell._tc.remove(paragraph._p)
        start = stop


def _fonts(properties):
    fonts = properties.find(qn('w:rFonts'))
    if fonts is None:
        fonts = OxmlElement('w:rFonts')
        properties.insert(0, fonts)
    for attribute in list(fonts.attrib):
        if 'theme' in attribute.lower():
            del fonts.attrib[attribute]
    for key in ('ascii', 'hAnsi', 'cs'):
        fonts.set(qn('w:' + key), 'Microsoft YaHei')
    fonts.set(qn('w:eastAsia'), '微软雅黑')


def normalize_word_format(doc):
    """覆盖样式和直接格式，保留模板字号、页边距、列宽及页眉页脚。"""
    roots = [doc.element, doc.styles.element]
    for section in doc.sections:
        roots.extend((section.header._element, section.footer._element,
                      section.first_page_header._element, section.first_page_footer._element,
                      section.even_page_header._element, section.even_page_footer._element))
    for root in roots:
        for properties in root.xpath('.//w:rPr'):
            _fonts(properties)
        for run in root.xpath('.//w:r'):
            properties = run.find(qn('w:rPr'))
            if properties is None:
                properties = OxmlElement('w:rPr')
                run.insert(0, properties)
            _fonts(properties)
        for style in root.xpath('.//w:style'):
            _fonts(style.get_or_add_rPr())
        for node in root.xpath('.//w:p') + root.xpath('.//w:style'):
            properties = node.get_or_add_pPr()
            spacing = properties.find(qn('w:spacing'))
            if spacing is None:
                spacing = OxmlElement('w:spacing')
                properties.append(spacing)
            spacing.set(qn('w:line'), '360')
            spacing.set(qn('w:lineRule'), 'auto')
    for node in doc.element.xpath('//w:p'):
        if ''.join(node.xpath('.//w:t/text()')).strip() == '目录':
            properties = node.find(qn('w:pPr'))
            for name, values in [('jc', {'val': 'center'}),
                                 ('ind', {'left': '0', 'right': '0', 'firstLine': '0'}),
                                 ('keepNext', {'val': '1'})]:
                element = properties.find(qn('w:' + name))
                if element is None:
                    element = OxmlElement('w:' + name)
                    properties.append(element)
                for key, value in values.items():
                    element.set(qn('w:' + key), value)


def _validate_content(entries):
    from .report_summary import _narrative
    for entry in entries:
        values = {key: entry[key] for key in ('summary', 'progress', 'research_summary',
                  'inspection_summary', 'risk_summary', 'research_topics', 'configuration_issues', 'risks',
                  'research_todo_action', 'configuration_todo_action')}
        values.update({key: entry[key]['summary'] for key in ('research_todo', 'configuration_todo')})
        _narrative({'narrative': values})


def _body(paragraph, value):
    from docx.shared import Pt, RGBColor
    _text(paragraph, value)
    for run in paragraph.runs:
        run.font.size = Pt(10)
        run.font.color.rgb = RGBColor.from_string('333333')
        run.bold = False


def _section_text(paragraph, title, value):
    from docx.text.paragraph import Paragraph
    _text(paragraph, title)
    paragraph.paragraph_format.keep_with_next = True
    for run in paragraph.runs:
        run.bold = True
    node = OxmlElement('w:p')
    paragraph._p.addnext(node)
    following = Paragraph(node, paragraph._parent)
    _body(following, value)
    following.paragraph_format.keep_together = True


def _module_conclusions(paragraph, entries):
    """每个模块独立标题和正文，保留模型总结的全部段落。"""
    for entry in entries:
        title = paragraph.insert_paragraph_before()
        _body(title, entry['label'] + '模块')
        title.paragraph_format.keep_with_next = True
        for run in title.runs:
            run.bold = True
        for value in entry['summary'].split('\n'):
            body = paragraph.insert_paragraph_before()
            _body(body, value)
    paragraph._p.getparent().remove(paragraph._p)


def _statistics_format(doc):
    from docx.shared import Pt, RGBColor
    style = doc.styles['统计说明']
    style.font.size, style.font.bold = Pt(9), False
    style.font.color.rgb = RGBColor.from_string('666666')
    style.paragraph_format.line_spacing = 1.5
    for paragraph in doc.paragraphs:
        if paragraph.style.name == '统计说明' or paragraph.text.startswith('统计说明：'):
            paragraph.style = style
            for run in paragraph.runs:
                run.font.size, run.bold = Pt(9), False
                run.font.color.rgb = RGBColor.from_string('666666')


def render_word(path, *, project, report_id, entries, generated_at, document_narrative=None):
    from .report_summary import document_narrative as validate_document_narrative
    generated_at = generated_at.removesuffix('（北京时间）').rstrip()
    doc = Document(TEMPLATE)
    _validate_template(doc)
    totals = total_statistics(entries)
    _validate_content(entries)
    narrative = validate_document_narrative(entries, document_narrative)
    section_fields = {'当前主要进展：': 'progress', '调研现状小结：': 'research_summary',
                      '配置现状小结：': 'inspection_summary', '风险小结：': 'risk_summary'}
    paragraphs = list(doc.paragraphs)
    cover = {p._p for p in paragraphs[:8]}
    for paragraph in paragraphs:
        text = paragraph.text.strip()
        if paragraph._p in cover:
            if '【项目名称】' in text:
                _text(paragraph, paragraph.text.replace('【项目名称】', project))
            elif '【巡检时间】' in text:
                _text(paragraph, paragraph.text.replace('【巡检时间】', generated_at))
            continue
        title = next((title for title in section_fields if text.startswith(title)), None)
        if title:
            _section_text(paragraph, title, narrative[section_fields[title]])
        elif text.startswith('当前总体判断：'):
            _body(paragraph, '当前总体判断：' + '；'.join(e['label'] + e['overall'] for e in entries))
        elif text.startswith('【模块名称】调研记忆'):
            _module_conclusions(paragraph, entries)
        elif text.startswith('待办汇总：'):
            research = sum(e['research_todo']['count'] for e in entries)
            configuration = sum(e['configuration_todo']['count'] for e in entries)
            _body(paragraph, f'待办汇总：调研待办未完成{research}题；配置待办未完成{configuration}项。' + narrative['priority_actions'])
        elif paragraph.style.name == '统计说明':
            if text.startswith('统计说明：按模块和配置项编号去重'):
                differences = '；'.join(
                    e['label'] + str(sum(bool(item['differences']) for item in e['configuration_groups'])) + '项'
                    for e in entries)
                _text(paragraph, f"{text}已证实差异：{differences}；合计{totals['proven_difference_count']}项。")
            if text.startswith('统计说明：本表统计模块调研问题'):
                scope_note = ' 本轮范围与正式版本：' + '；'.join(e['label'] + '／' + str(e['scope']) + '／' + e['version'] for e in entries)
                _text(paragraph, paragraph.text + scope_note + '；统计截止：' + generated_at + '。')
        elif '【' in text or text.startswith(('正式报告保留模板正文：', '正式报告删除所有', '全文统一使用 1.5 倍行距', '输出前检查：')):
            if paragraph._p.xpath('./w:pPr/w:sectPr'):
                _text(paragraph, '')
            else:
                paragraph._p.getparent().remove(paragraph._p)
        elif paragraph.style.name == 'Normal' and text:
            _body(paragraph, text)
        if paragraph.style.name.startswith('Heading'):
            paragraph.paragraph_format.keep_with_next = True
        if text == '项目模块基本信息':
            paragraph.paragraph_format.page_break_before = False
    tables = doc.tables
    owner_values = []
    for entry in entries:
        owner = entry.get('module_owner', '').strip()
        if owner:
            owner_values.append(owner if len(entries) == 1 else entry['label'] + '：' + owner)
    metadata = {'报告编号': report_id, '项目名称': project, '巡检时间': generated_at,
                '巡检环境': '；'.join(dict.fromkeys(e.get('report_environment', '') for e in entries if e.get('report_environment'))),
                '数据库': '；'.join(dict.fromkeys(e.get('database', '') for e in entries if e.get('database'))),
                '模块': '、'.join(e['label'] for e in entries), '模块负责人': '；'.join(owner_values)}
    for row in tables[0].rows[1:]:
        _text(row.cells[1].paragraphs[0], metadata[row.cells[0].text.strip()])
    multi = len(entries) > 1
    _rows(tables[1], [[e['label'], e['statistics']['confirmed_rate'], e['statistics']['coverage_rate'], e['statistics']['completion_rate']] for e in entries] + ([totals['overview']] if multi else []))
    _rows(tables[2], [[e['label'], *e['statistics']['research']] for e in entries] + ([['合计', *totals['research']]] if multi else []))
    _rows(tables[3], [[e['label'], t['type'], t['summary'], t['action']] for e in entries for t in e['research_topics']])
    _rows(tables[4], [[e['label'], *e['statistics']['configuration_row']] for e in entries] + ([['合计', *totals['configuration_row']]] if multi else []), headers=2)
    _rows(tables[5], [[e['label'], t['type'], t['summary'], t['action']] for e in entries for t in e['configuration_issues']])
    _rows(tables[6], [[e['label'], '', label, str(e[key]['count']) + e[key]['unit'], e[key]['summary'], e[key]['action']] for e in entries for key,label in [('research_todo','调研待办'),('configuration_todo','配置待办')]])
    _rows(tables[7], [[e['label'] + '：' + r['theme'], r['fact'], r['impact'], r['action']] for e in entries for r in e['risks']])
    for table in tables:
        for row in table.rows:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    for run in paragraph.runs:
                        from docx.shared import Pt
                        run.font.size = Pt(10)
    for table in (tables[3], tables[5]):
        _merge_modules(table)
    for field in doc.element.xpath('//w:instrText'):
        if field.text and field.text.strip().startswith('TOC '):
            field.text = r' TOC \o "2-2" \h \u '
    update = OxmlElement('w:updateFields')
    update.set(qn('w:val'), 'true')
    doc.settings.element.append(update)
    normalize_word_format(doc)
    _statistics_format(doc)
    doc.core_properties.title = f'{project}巡检报告'
    doc.core_properties.subject = 'V2.5 系统模块巡检报告'
    doc.core_properties.comments = ''
    doc.save(path)
    return Path(path)

def _check_yahei_font():
    """fc-match 即使发生替换也返回成功，因此必须核对实际字体族。"""
    try:
        result = subprocess.run(['fc-match', '--format=%{family}\n', 'Microsoft YaHei'],
                                capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        print('PDF 字体检查：无法确认微软雅黑字体，继续使用转换环境可用字体；Word 保留微软雅黑设置。', file=sys.stderr)
        return
    families = {name.strip().casefold() for name in result.stdout.strip().split(',')}
    if result.returncode or not families.intersection({'microsoft yahei', '微软雅黑'}):
        actual = result.stdout.strip() or '无法确认'
        print(f'PDF 字体检查：当前环境缺少微软雅黑，使用替代字体族：{actual}；Word 保留微软雅黑设置。', file=sys.stderr)


def _libreoffice_executable():
    configured = os.environ.get('DY_REPORT_LIBREOFFICE')
    discovered = configured or shutil.which('libreoffice') or shutil.which('soffice')
    if not discovered:
        raise RuntimeError('未找到 LibreOffice，请安装 libreoffice 或通过 DY_REPORT_LIBREOFFICE 指定可执行文件绝对路径')
    executable = Path(discovered) if configured else Path(discovered).absolute()
    if not executable.is_absolute() or not executable.is_file() or not os.access(executable, os.X_OK):
        raise RuntimeError('DY_REPORT_LIBREOFFICE 必须指向可执行的 LibreOffice 绝对路径')
    return str(executable)


def _uno_python():
    """uv Python 可与系统 UNO 不兼容，逐个解释器实际验证绑定。"""
    configured = os.environ.get('DY_REPORT_UNO_PYTHON')
    candidates = [configured] if configured else [sys.executable, '/usr/bin/python3',
                                                 shutil.which('python3'), shutil.which('python')]
    for python in dict.fromkeys(filter(None, candidates)):
        try:
            result = subprocess.run([python, '-c', 'import uno; from com.sun.star.beans import PropertyValue'],
                                    capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            return python
    raise RuntimeError(('DY_REPORT_UNO_PYTHON 指定的解释器不可用；' if configured else '')
                       + '未找到能导入 UNO 的 Python，请安装 python3-uno，或通过 DY_REPORT_UNO_PYTHON 指定支持 UNO 的解释器')


_OFFICE_ENV_KEYS = (
    'PATH', 'HOME', 'USERPROFILE', 'LANG', 'LC_ALL', 'LC_CTYPE',
    'TMPDIR', 'TEMP', 'TMP', 'SYSTEMROOT', 'WINDIR', 'COMSPEC',
    'FONTCONFIG_FILE', 'FONTCONFIG_PATH', 'LD_LIBRARY_PATH',
    'UNO_PATH', 'URE_BOOTSTRAP', 'PYTHONPATH',
    'XDG_CACHE_HOME', 'XDG_CONFIG_HOME', 'XDG_RUNTIME_DIR',
)


def _sanitized_office_env():
    return {key: os.environ[key] for key in _OFFICE_ENV_KEYS if key in os.environ}


def convert_word(path, directory):
    """隔离 LibreOffice 实例刷新目录、页码，保存 Word 并由该 Word 导出 PDF。"""
    executable, python = _libreoffice_executable(), _uno_python()
    _check_yahei_font()
    source, output_dir = Path(path).resolve(), Path(directory).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    pdf = output_dir / source.with_suffix('.pdf').name
    child_env = _sanitized_office_env()
    with tempfile.TemporaryDirectory(prefix='dy-report-lo-') as temporary:
        profile = Path(temporary) / 'profile'
        pipe = 'dy_report_' + uuid.uuid4().hex
        command = [str(executable), '-env:UserInstallation=' + profile.as_uri(), '--headless', '--norestore',
                   '--nodefault', '--nofirststartwizard', f'--accept=pipe,name={pipe};urp;StarOffice.ServiceManager']
        process = subprocess.Popen(command, env=child_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            try:
                result = subprocess.run([python, str(Path(__file__).with_name('report_uno.py')), pipe, str(source), str(pdf)],
                                        env=child_env, capture_output=True, text=True, timeout=120, check=False)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError('LibreOffice 目录刷新或 PDF 转换超时') from exc
            if result.returncode or not pdf.is_file() or pdf.read_bytes()[:5] != b'%PDF-':
                raise RuntimeError('LibreOffice 目录刷新或 PDF 转换失败，请检查 DY_REPORT_UNO_PYTHON 与 python3-uno：'
                                   + result.stderr.strip()[-1500:])
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
    return pdf
