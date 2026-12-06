"""调研来源统一解析：xlsx/docx/pdf/md/txt → 候选结论 JSON（含来源坐标与语义分类）。

读取纪律迁移自本环境成熟文件处理技能（spreadsheets/documents/pdf）：合并单元格按左上角
展开、公式结论核对引用与缓存、隐藏行列清点、无法解析的区域显式列入 issues 而非跳过。
仅做只读提取与候选分类；业务确认、矩阵映射与记忆写入由 module-research 流程决定。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import zipfile
from datetime import timedelta
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit

MCP_SRC = Path(__file__).parents[3] / "mcp-server" / "src"
sys.path.insert(0, str(MCP_SRC))

from dybot.superpowers.engine.source_archive import archive_source

SUBITEM = re.compile(r"^\s*(\d{1,3})\s*[｜|．.、]\s*(.+)$", re.DOTALL)
PENDING = re.compile(r"待确认|需确认|尚未确认|未签认|待补充|请确认")
REQUIREMENT = re.compile(r"需存在|需配置|需完成|需维护|需要安装|需要启用|必须安装|需按|必须")
OBSERVATION = re.compile(r"已配置|已建|存在\d|配置\d|系统有|当前|未配置|未发现|条记录|均已过期")
DECISION = re.compile(r"不适用|不交付|不需要|不迁移|不对历史|本期不启用|不续期|无外币业务|无外币核算")
QUESTION = re.compile(r"^\s*(?:问|Q|问题|提问)\s*[:：]\s*(.+)$", re.IGNORECASE)
ANSWER = re.compile(r"^\s*(?:答|A|回答|答案)\s*[:：]\s*(.*)$", re.IGNORECASE)
ATTACHMENT = re.compile(r"^\s*(?:附件|链接|材料|attachment)\s*[:：]\s*(.+)$", re.IGNORECASE)


def _text(value) -> str:
    if value is None:
        return ""
    return str(value).replace("\r\n", "\n").strip()


def _unicode_text(path: Path) -> str:
    raw = path.read_bytes()
    encoding = "utf-8-sig"
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        encoding = "utf-32"
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    return raw.decode(encoding)


def _semantics(text: str) -> dict:
    kinds = [name for name, flag in
             (("requirement", REQUIREMENT.search(text)), ("observation", OBSERVATION.search(text)),
              ("decision", DECISION.search(text))) if flag]
    return {"statement_kinds": kinds or ["source_statement"],
            "contains_pending_questions": bool(PENDING.search(text)),
            "can_write_confirmed": False}


def _row(order, item, conclusion, locator, applicability="", evidence="", detail_refs=None, hidden=False):
    numbered = SUBITEM.match(conclusion)
    return {"check_order": _text(order), "config_item": _text(item),
            "research_id": numbered.group(1) if numbered else "",
            "conclusion": conclusion, "locator": locator,
            "applicability": _text(applicability), "suggested_evidence": _text(evidence),
            "detail_refs": detail_refs or [], "hidden": hidden, **_semantics(conclusion)}


def _registered_sheet(ws, module):
    """按已登记表头及完整题意识别版本；示例指纹差异不制造业务歧义。"""
    from dybot.superpowers.engine.qa_templates import load_template_revision, template_revisions
    from dybot.superpowers.engine.qa_workbook import attachment_columns, question_rows

    matches = {}
    for revision in template_revisions(module):
        template = load_template_revision(module, revision)
        headers = template['layout']['headers']
        for cells in ws:
            if [cell.value for cell in cells[:len(headers)]] != headers:
                continue
            header_row = cells[0].row
            try:
                rows = question_rows(ws, header_row, template)
                for question in template['questions']:
                    source_rows = question['rows']
                    actual_rows = ([rows[question['question_id']]] if '调研问题编号' in headers else source_rows)
                    for source_row, actual_row in zip(source_rows, actual_rows, strict=True):
                        expected = template['layout']['rows'][source_row - 1]
                        for column, name in enumerate(headers, 1):
                            if name in ('答案', '状态') or name.startswith('备用字段'):
                                continue
                            if _text(ws.cell(actual_row, column).value) != _text(expected[column - 1]):
                                raise ValueError('题意与登记模板不符')
                for attachment in template['attachments']:
                    attachment_columns(ws.parent[attachment['name']], attachment['headers'])
            except (ValueError, KeyError):
                continue
            signature = json.dumps({
                'questions': [{key: value for key, value in q.items()
                               if key not in ('row', 'rows', 'ordinal')} for q in template['questions']],
                'attachments': [{'name': page['name'], 'headers': page['headers']}
                                for page in template['attachments']],
            }, ensure_ascii=False, sort_keys=True)
            matches.setdefault(signature, (template, rows, header_row))
    if len(matches) != 1:
        raise ValueError('答卷表头或业务定义不能唯一匹配已登记模板')
    return next(iter(matches.values()))


def _attachment_source_header(ws, definition, module):
    from dybot.superpowers.engine.qa_workbook import attachment_columns
    if definition:
        return attachment_columns(ws, definition['headers'])[0]
    if module:
        from dybot.superpowers.engine.qa_templates import load_template_revision, template_revisions
        matches = set()
        for revision in template_revisions(module):
            for page in load_template_revision(module, revision)['attachments']:
                if page['name'] != ws.title:
                    continue
                try:
                    matches.add(attachment_columns(ws, page['headers'])[0])
                except ValueError:
                    continue
        if len(matches) > 1:
            raise ValueError(f'附件表头不能唯一识别：{ws.title}')
        if matches:
            return matches.pop()
    if any(_text(row[0].value) == '返回调研清单' for row in ws):
        raise ValueError(f'附件缺少可唯一识别的登记表头：{ws.title}')
    return 1


MAX_XLSX_ZIP_ENTRIES = 200
MAX_XLSX_UNPACKED_BYTES = 32 * 1024 * 1024
MAX_ATTACHMENT_DEPTH = 3


def _validate_xlsx_zip(path: Path) -> None:
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        if len(infos) > MAX_XLSX_ZIP_ENTRIES:
            raise ValueError("工作簿压缩包条目数超出上限")
        if sum(info.file_size for info in infos) > MAX_XLSX_UNPACKED_BYTES:
            raise ValueError("工作簿解压体积超过 32 MiB 上限")


def parse_xlsx(path: Path, module: str | None = None) -> dict:
    from openpyxl import load_workbook

    _validate_xlsx_zip(path)
    workbook = load_workbook(path, data_only=False)
    cached = load_workbook(path, data_only=True)
    worksheets, issues, tables = [], [], []  # tables: (表头标签, 行集合)
    unanswered, pending_locations, attachment_sheets = [], [], {}
    placeholder_questions, question_groups = [], 0
    registered_attachments = {}
    for ws in workbook:
        for cells in ws:
            for cell in cells:
                if cell.data_type != 'f' and PENDING.search(_text(cell.value)):
                    pending_locations.append({'sheet': ws.title, 'cell': cell.coordinate,
                                              'hidden': ws.sheet_state != 'visible' or bool(ws.row_dimensions[cell.row].hidden)})
        merges = [(a.min_row, a.max_row, a.min_col, a.max_col) for a in ws.merged_cells.ranges]
        worksheets.append({"sheet": ws.title, "visibility": ws.sheet_state, "rows": ws.max_row,
                           "columns": ws.max_column, "merged_ranges": len(merges),
                           "formula_cells": sum(c.data_type == "f" for r in ws for c in r),
                           "hidden_rows": sum(bool(v.hidden) for v in ws.row_dimensions.values())})
        if ws.sheet_state != "visible":
            issues.append({"code": "hidden_sheet", "sheet": ws.title})
        template_header = next((row[0].row for row in ws
                                if any(cell.value in ('调研问题编号', '调研问题（按配置项归并）')
                                       for cell in row)), None)
        if template_header:
            from dybot.superpowers.engine.qa_workbook import answer_column
            if not module:
                raise ValueError('固定编号模板需要明确模块')
            template, rows_by_id, _ = _registered_sheet(ws, module)
            registered_attachments.update({page['name']: page for page in template['attachments']})
            headers = template['layout']['headers']
            link_column = next((index for index, name in enumerate(headers, 1)
                                if name in ('附件清单链接', '附件清单（点击跳转）')), None)
            question_groups += len(rows_by_id)
            numbered_rows = []
            for question in template['questions']:
                qid = question['question_id']
                question_row_numbers = ([rows_by_id[qid]] if '调研问题编号' in headers else question['rows'])
                answers, answer_cells, branches = [], [], []
                for row in question_row_numbers:
                    if link_column:
                        link_cell = ws.cell(row, link_column)
                        branches.append({'text': _text(link_cell.value), 'cell': link_cell.coordinate})
                    cell = ws.cell(row, answer_column(template))
                    if cell.data_type == 'f':
                        issues.append({'code': 'formula_answer_not_accepted', 'sheet': ws.title,
                                       'cell': cell.coordinate, 'blocking': True})
                        continue
                    if _text(cell.value):
                        answers.append(_text(cell.value))
                        answer_cells.append(cell.coordinate)
                locator = {'sheet': ws.title, 'cells': answer_cells or [
                    ws.cell(row, answer_column(template)).coordinate for row in question_row_numbers]}
                if question['question'] in ('', '/'):
                    placeholder_questions.append({'question_id': qid, 'question': question['question'],
                                                  'attachment_branches': branches})
                if not answers:
                    unanswered.append({'question_id': qid, 'check_order': question['check_order'], 'locator': locator})
                    continue
                record = _row(question['check_order'], question['config_item'], '\n'.join(answers), locator)
                record.update(question_id=qid, research_question=question['question'],
                              answer_cells=answer_cells, attachment_branches=branches)
                numbered_rows.append(record)
            tables.append(('答案', numbered_rows))
            continue
        if ws.title != "调研问题清单":
            definition = registered_attachments.get(ws.title)
            attachment_header = _attachment_source_header(ws, definition, module)
            headers = [_text(ws.cell(attachment_header, col).value) for col in range(1, ws.max_column + 1)]
            while headers and not headers[-1]:
                headers.pop()
            rows, example_present = [], False
            for row_number in range(attachment_header + 1, ws.max_row + 1):
                values = [_json_cell(ws.cell(row_number, col).value) for col in range(1, ws.max_column + 1)]
                if not any(_text(value) for value in values):
                    continue
                if headers and headers[0] == "返回调研清单" and _text(values[0]):
                    example_present = True
                    continue
                rows.append(values)
            attachment_sheets[ws.title] = {"headers": headers, "rows": rows,
                                           "example_present": example_present}
        header = None
        for row in range(1, min(ws.max_row, 20) + 1):
            names = {_text(c.value): c.column for c in ws[row] if c.value is not None}
            conclusion = next((k for k in names if k.startswith(("调研结果", "调研结论"))), None)
            if conclusion is None and '答案' in names and '调研子项' in names:
                conclusion = '答案'
            order = next((k for k in ("检查编号", "检查顺序") if k in names), None)
            if conclusion and order and "配置项" in names:
                header = row, names, conclusion, order
                break
        if not header:
            continue
        header_row, names, conclusion_label, order_label = header
        table_rows = []

        def structural(row, col):
            if not col:
                return None
            value = ws.cell(row, col).value
            if value is not None:
                return value
            for low, high, left, right in merges:
                if low <= row <= high and left <= col <= right:
                    return ws.cell(low, left).value
            return None

        for row in range(header_row + 1, ws.max_row + 1):
            cell = ws.cell(row, names[conclusion_label])
            # 只有实际业务行才校验；格式化空行和普通附件模板不是调研行。
            if not any(_text(ws.cell(row, col).value) for col in names.values()):
                continue
            new_layout = all(label in names for label in ("配置子项", "调研问题", "已记忆项", "当前状态"))
            answer_value = _text(ws.cell(row, names.get("答案", 0)).value) if "答案" in names else ""
            memo_value = _text(ws.cell(row, names["已记忆项"]).value) if new_layout else ""
            value = answer_value or memo_value or cell.value
            display_order = _text(structural(row, names[order_label]))
            internal_order = display_order
            if module == "expense" and re.fullmatch(r"EXP-\d{3}", display_order):
                internal_order = str(int(display_order[-3:]))
            if conclusion_label == '答案' and not _text(value):
                unanswered.append({'check_order': internal_order,
                                   'research_id': _text(structural(row, names.get('调研子项'))),
                                   'locator': {'sheet': ws.title, 'cell': cell.coordinate}})
                continue
            if cell.data_type == "f":
                target = cached[ws.title][cell.coordinate].value
                if target is None:
                    issues.append({"code": "formula_without_cache", "sheet": ws.title, "cell": cell.coordinate})
                    continue
                value = target
            missing = False
            for label in (order_label, "配置项", conclusion_label):
                field_value = value if label == conclusion_label else structural(row, names[label])
                if not _text(field_value):
                    issues.append({"code": "research_field_missing", "sheet": ws.title,
                                   "cell": ws.cell(row, names[label]).coordinate, "field": label})
                    missing = True
            if missing:
                continue
            hidden = ws.sheet_state != "visible" or bool(ws.row_dimensions[row].hidden)
            if new_layout and not answer_value and memo_value:
                scoped_values = []
                scope_ids = {}
                memo_cell = ws.cell(row, names["已记忆项"])
                if memo_cell.comment:
                    try:
                        metadata = json.loads(memo_cell.comment.text)
                        if not isinstance(metadata, list) or any(not isinstance(entry, dict) for entry in metadata):
                            raise ValueError("范围元数据应为对象列表")
                        for entry in metadata:
                            scope_ids.setdefault(entry.get("scope", ""), []).append(entry)
                    except (ValueError, TypeError):
                        issues.append({"code": "memory_scope_metadata_invalid", "sheet": ws.title,
                                       "cell": memo_cell.coordinate})
                matches = list(re.finditer(r"(?m)^【([^】]+)】", memo_value))
                for index, match in enumerate(matches):
                    end = matches[index + 1].start() if index + 1 < len(matches) else len(memo_value)
                    scope_value = match.group(1)
                    entries = scope_ids.get(scope_value, [])
                    metadata = entries.pop(0) if entries else {}
                    scoped_values.append((scope_value, metadata.get("scope_id", ""),
                                          memo_value[match.end():end].strip(), metadata.get("research_complete")))
                if not matches:
                    scoped_values = [("", "", memo_value, None)]
            else:
                scoped_values = [("", "", _text(value), None)]
            for scope_value, scope_id_value, conclusion_value, complete in scoped_values:
                if not conclusion_value:
                    continue
                table_rows.append(_row(internal_order, structural(row, names["配置项"]),
                                   conclusion_value, {"sheet": ws.title, "cell": cell.coordinate},
                                   structural(row, names.get("适用条件与不适用边界", 0)) or "",
                                   structural(row, names.get("建议材料 / 验证依据", 0)) or "", hidden=hidden))
                record = table_rows[-1]
                if '调研子项' in names:
                    record['research_id'] = _text(structural(row, names['调研子项']))
                if new_layout:
                    record["config_subitem"] = _text(structural(row, names.get("配置子项")))
                    record["research_question"] = _text(structural(row, names.get("调研问题")))
                    record["scope"] = scope_value
                    record["scope_id"] = scope_id_value
                    record["research_complete"] = complete if isinstance(complete, bool) else \
                        _text(structural(row, names.get("当前状态"))) == "已确认"
                if conclusion_label == '答案':
                    record['scope_fields'] = {label: _text(structural(row, names.get(label)))
                                              for label in ('适用公司/院区', '适用业务范围', '上线阶段/期间')}
                    record['applicability'] = '；'.join(f'{label}：{v}' for label, v in record['scope_fields'].items() if v)
                    record['suggested_evidence'] = _text(structural(row, names.get('依据/来源')))
                    record['attachment_materials'] = _text(structural(row, names.get('附件/补充材料')))
                    record['can_write_confirmed'] = False
        tables.append((conclusion_label, table_rows))
    workbook.close()
    cached.close()
    # 保留每张结果表；镜像或冲突由定位回链核对，不因表头相似而丢弃来源。
    rows = [record for _label, table in tables for record in table]
    if len(tables) > 1:
        issues.append({"code": "multiple_conclusion_tables", "count": len(tables),
                       "selected": "全部结论表", "skipped": 0})
    return {"rows": rows, "worksheets": worksheets, "issues": issues,
            'unanswered': unanswered, 'pending_locations': pending_locations,
            'placeholder_questions': placeholder_questions, 'question_groups': question_groups,
            "attachment_sheets": attachment_sheets}


def _json_cell(value):
    if isinstance(value, timedelta):
        sign = '-' if value < timedelta(0) else ''
        span = abs(value)
        hours, seconds = divmod(span.seconds, 3600)
        minutes, seconds = divmod(seconds, 60)
        fraction = f'.{span.microseconds:06d}'.rstrip('0') if span.microseconds else ''
        return f'{sign}P{span.days}DT{hours}H{minutes}M{seconds}{fraction}S'
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def parse_docx(path: Path) -> dict:
    import docx

    document = docx.Document(str(path))
    rows, issues = [], []
    order = item = ""
    for block in iter_block_items(document):
        if block.__class__.__name__ == "Paragraph":
            text = _text(block.text)
            if not text:
                continue
            heading = re.match(r"^第?([一二三四五六七八九十\d]+)[章节、.]\s*(.+)$", text) or \
                      re.match(r"^(\d+(?:\.\d+)+)\s+(.+)$", text)
            if heading:
                order, item = heading.group(1), heading.group(2)[:60]
            elif re.search(r"结论|结果[:：]|答[:：]", text) or len(text) > 15:
                rows.append(_row(order, item, text, {"paragraph": text[:30]}))
        else:  # table
            for r_idx, table_row in enumerate(block.rows, 1):
                cells = [_text(c.text) for c in table_row.cells]
                if len(cells) >= 3 and any(cells):
                    rows.append(_row(cells[0] or order, cells[1] or item, cells[-1],
                                     {"table_row": r_idx}, *(cells[2:-1] + [""] * 2)[:2]))
    return {"rows": rows, "worksheets": [], "issues": issues}


def iter_block_items(parent):
    from docx.document import Document as _Doc
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    body = parent.element.body if isinstance(parent, _Doc) else parent._element
    for child in body.iterchildren():
        if isinstance(child, CT_P):
            yield Paragraph(child, parent)
        elif isinstance(child, CT_Tbl):
            yield Table(child, parent)


def parse_pdf(path: Path) -> dict:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    rows, issues = [], []
    for number, page in enumerate(reader.pages, 1):
        text = _text(page.extract_text())
        if not text:
            issues.append({"code": "page_without_text_layer", "page": number})
            continue
        order = ""
        for line in text.splitlines():
            if not line.strip():
                continue
            heading = re.match(r"^(\d+(?:[.、．]\d+)*)[、.\s]\s*(.{2,40})$", line.strip())
            if heading and len(line.strip()) < 50:
                order, item = heading.group(1), heading.group(2)
                continue
            if re.search(r"结论|结果[:：]|答[:：]|：", line) or order:
                rows.append(_row(order, item if order else line[:20], line,
                                 {"page": number, "excerpt": line[:30]}))
    return {"rows": rows, "worksheets": [], "issues": issues}


def parse_plain(path: Path, *, _visited: frozenset[Path] = frozenset(), _depth: int = 0) -> dict:
    text = _unicode_text(path)
    lines = text.splitlines()
    # 同时出现“问：”与“答：”结构时按 QA 块解析；否则保持逐行清单模式。
    if any(QUESTION.match(line) for line in lines) and any(ANSWER.match(line) for line in lines):
        return _parse_qa_lines(lines, path.parent, _visited=_visited | {path.resolve()}, _depth=_depth)
    rows = []
    order = item = ""
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            heading = re.sub(r"^#+\s*", "", line)
            order, item = ("", heading[:60]) if not re.match(r"^\d", heading) else (re.match(r"^(\S+?)[\s、.]", heading).group(1), heading)
            continue
        if line.startswith(("|", "---")):
            continue
        rows.append(_row(order, item, line, {"line": number}))
    return {"rows": rows, "worksheets": [], "issues": []}


def _parse_qa_lines(
    lines: list[str],
    base_dir: Path,
    *,
    _visited: frozenset[Path] = frozenset(),
    _depth: int = 0,
) -> dict:
    rows, issues = [], []
    state = None  # {"question", "answer", "attachments"}

    def flush():
        nonlocal state
        if state and state["answer"].strip():
            evidence, refs = _attachments(state["attachments"], issues, base_dir, _visited=_visited, _depth=_depth)
            rows.append(_row("", state["question"][:80], state["answer"].strip(),
                             {"question": state["question"], "kind": "qa"},
                             "", "；".join(evidence), detail_refs=refs))
        state = None

    for line in lines:
        line = line.rstrip()
        question, answer, attachment = QUESTION.match(line), ANSWER.match(line), ATTACHMENT.match(line)
        if question:
            flush()
            state = {"question": question.group(1).strip(), "answer": "", "attachments": []}
        elif state is None:
            continue
        elif attachment:
            state["attachments"].append(attachment.group(1).strip())
        elif answer:
            state["answer"] += ("\n" if state["answer"] else "") + answer.group(1).strip()
        elif line.strip():
            state["answer"] += ("\n" if state["answer"] else "") + line.strip()
    flush()
    return {"rows": rows, "worksheets": [], "issues": issues}


def _attachments(
    values: list,
    issues: list,
    base_dir: Path,
    *,
    _visited: frozenset[Path] = frozenset(),
    _depth: int = 0,
) -> tuple[list[str], list[dict]]:
    evidence, refs = [], []
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        evidence_one, ref = _attachment(value.strip(), issues, base_dir, _visited=_visited, _depth=_depth)
        if ref is None:
            continue
        evidence.append(evidence_one)
        refs.append(ref)
    return evidence, refs


def _safe_local_attachment(value: str, base_dir: Path) -> Path | None:
    if not value or "\x00" in value or "\\" in value:
        return None
    win_path = PureWindowsPath(value)
    if win_path.is_absolute() or win_path.drive or win_path.anchor:
        return None
    candidate = Path(value)
    if candidate.is_absolute() or any(part in {".", ".."} for part in candidate.parts):
        return None
    root = base_dir.resolve()
    current = root
    for part in candidate.parts:
        current = current / part
        if current.is_symlink():
            return None
    try:
        resolved = current.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root):
        return None
    return current


def _attachment(
    value: str,
    issues: list,
    base_dir: Path,
    *,
    _visited: frozenset[Path] = frozenset(),
    _depth: int = 0,
) -> tuple[str, dict | None]:
    """附件是链接或本地路径；本工具不做任何网络请求。

    链接只做格式校验（http/https、无凭据）并原样保留为验证依据；需要解析链接内容时，
    由用户把附件下载到本地后在 QA 中引用本地路径，本地文件用既有解析器读取。
    """
    try:
        parsed = urlsplit(value)
        # POSIX 允许 // 开头的本地路径；仅有 authority 不足以把它判成远端链接。
        is_url = parsed.scheme in {"http", "https"} or parsed.username is not None or parsed.password is not None
        rejected = is_url and (parsed.username is not None or parsed.password is not None
                               or parsed.scheme not in {"http", "https"} or not parsed.hostname
                               or any(ord(c) < 32 for c in value))
    except ValueError:
        rejected = True
        is_url = True
    if rejected:
        issues.append({"code": "attachment_rejected", "reason": "链接包含凭据或不是有效链接"})
        return "", None
    if is_url:
        return value, {"attachment": value, "fetched": False,
                       "note": "链接保留为验证依据；解析内容需下载到本地后引用本地路径"}
    path = _safe_local_attachment(value, base_dir)
    if path is None:
        issues.append({"code": "attachment_rejected", "reason": "本地附件路径越界、为绝对路径或包含符号链接"})
        return "", None
    if not path.is_file():
        issues.append({"code": "attachment_missing", "reason": "附件文件不存在"})
        return value, {"attachment": value, "fetched": False}
    resolved = path.resolve()
    if resolved in _visited or _depth >= MAX_ATTACHMENT_DEPTH:
        issues.append({"code": "attachment_cycle_or_depth_exceeded", "reason": "附件存在循环引用或嵌套层级超限"})
        return str(path), {"attachment": str(path), "local": True, "fetched": False}
    parser = PARSERS.get(path.suffix.lower())
    if parser is None:
        issues.append({"code": "attachment_unsupported_type", "suffix": path.suffix})
        return str(path), {"attachment": str(path), "local": True, "fetched": False}
    try:
        if parser in (parse_plain, parse_qa_json):
            parsed = parser(path, _visited=_visited | {resolved}, _depth=_depth + 1)
        else:
            parsed = parser(path)
    except Exception as exc:  # 损坏文件会抛各类异常；保留引用并记录问题，不中断整批解析。
        issues.append({"code": "attachment_parse_failed", "reason": type(exc).__name__})
        return str(path), {"attachment": str(path), "local": True, "fetched": False}
    locations = [row.get("locator") for row in parsed.get("rows", []) if row.get("locator")]
    return str(path), {"attachment": str(path), "local": True, "fetched": True, "parser": path.suffix.lower(),
                       "candidate_issues": parsed.get("issues", []),
                       "rows": len(parsed["rows"]), "locations": locations[:50],
                       "location_count": len(locations), "locations_truncated": len(locations) > 50,
                       "sample": [row.get("conclusion", "")[:60] for row in parsed["rows"][:5]]}


def parse_qa_json(path: Path, *, _visited: frozenset[Path] = frozenset(), _depth: int = 0) -> dict:
    """QA JSON：一个问题 + 一个回答（文本 + 附件链接）；问题映射矩阵键由确认后的 mapping 完成。"""
    data = json.loads(_unicode_text(path))
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("QA JSON 需为对象列表或 {\"items\": [...]}")
    rows, issues = [], []
    visited = _visited | {path.resolve()}
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            issues.append({"code": "qa_item_not_object", "index": index})
            continue
        question, answer = _text(item.get("question")), _text(item.get("answer"))
        if not question or not answer:
            issues.append({"code": "qa_item_missing_question_or_answer", "index": index})
            continue
        attachments = item.get("attachments") or []
        if not isinstance(attachments, list):
            issues.append({"code": "qa_attachments_invalid", "index": index})
            attachments = []
        evidence, refs = _attachments(attachments, issues, path.parent, _visited=visited, _depth=_depth)
        row = _row("", question[:80], answer,
                         {"question": question, "kind": "qa", "index": index},
                         _text(item.get("scope")), "；".join(evidence), detail_refs=refs)
        row["scope"] = _text(item.get("scope"))
        rows.append(row)
    return {"rows": rows, "worksheets": [], "issues": issues}


PARSERS = {".xlsx": parse_xlsx, ".docx": parse_docx, ".pdf": parse_pdf,
           ".md": parse_plain, ".markdown": parse_plain, ".txt": parse_plain,
           ".json": parse_qa_json}


def parse_source(path: Path, module: str) -> dict:
    parser = PARSERS.get(path.suffix.lower())
    if parser is None:
        extracted = {"rows": [], "issues": [{"code": "candidate_reader_unavailable",
                      "suffix": path.suffix.lower(), "blocking": True}]}
    else:
        try:
            extracted = parser(path, module) if parser is parse_xlsx else parser(path)
        except Exception as exc:
            extracted = {"rows": [], "issues": [{"code": "candidate_parse_failed",
                          "error_type": type(exc).__name__, "blocking": True}]}
    return {"schema": "dy-research-source/v1", "module": module,
            "source_file": path.name, "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "records": extracted["rows"], "worksheets": extracted.get("worksheets", []),
            "issues": extracted.get("issues", []),
            'unanswered': extracted.get('unanswered', []),
            'pending_locations': extracted.get('pending_locations', []),
            'placeholder_questions': extracted.get('placeholder_questions', []),
            'attachment_sheets': extracted.get('attachment_sheets', {}),
            "coverage": {"source_subitems": len(extracted["rows"]),
                         'question_groups': extracted.get('question_groups', 0),
                         'source_pending_cells': len(extracted.get('pending_locations', [])),
                         "contains_pending_questions": sum(r["contains_pending_questions"] for r in extracted["rows"]),
                         "confirmed_written": 0},
            "limitations": "解析候选事实不是业务确认；不自动写 confirmed、不改验收矩阵、不把来源要求当系统现状。"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--module", required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--force", action="store_true", help="显式创建新的解析轮次并保留历史")
    args = parser.parse_args()
    if not args.workspace.is_dir():
        parser.error("工作区必须是已存在的目录")
    result = parse_source(args.source, args.module)
    attachments = []
    archived_attachments = {}
    for record in result["records"]:
        for reference in record.get("detail_refs", []):
            attachment = reference.get("attachment")
            if not (reference.get("local") or reference.get("fetched")) or not attachment:
                if attachment:
                    attachments.append({"name": Path(urlsplit(attachment).path).name or "remote-reference",
                                        "status": "not_local", "path": None})
                continue
            source = Path(attachment)
            identity = source.resolve()
            candidate_issues = reference.pop("candidate_issues", [])
            if identity not in archived_attachments:
                archived = archive_source(args.workspace, source, args.module, force=args.force,
                                          candidates={"issues": candidate_issues})
                archived_attachments[identity] = archived
                child_issues = json.loads((args.workspace / archived["path"] / "issues.json").read_text(encoding="utf-8"))
                result["issues"].extend({**issue, "source_component": "attachment_archive",
                                         "attachment": source.name,
                                         "source_sha256": archived["source_sha256"]}
                                        for issue in child_issues if issue.get("blocking", True))
            else:
                archived = archived_attachments[identity]
            reference.update({"attachment": source.name, "archive_path": archived["path"],
                              "source_sha256": archived["source_sha256"], "status": archived["status"]})
            reference.pop("sample", None)
            attachments.append({"name": source.name, "status": archived["status"],
                                "path": archived["path"], "issues": archived["coverage"]["unresolved"]})
    # 同一附件可被多个 QA 引用，但同一阻塞缺口只进入汇总一次。
    unique_issues = {}
    for issue in result["issues"]:
        unique_issues.setdefault(json.dumps(issue, ensure_ascii=False, sort_keys=True), issue)
    result["issues"] = list(unique_issues.values())
    source_archive = archive_source(args.workspace, args.source, args.module, force=args.force,
                                    candidates=result)
    print(json.dumps({"module": args.module, "status": source_archive["status"],
                      "path": source_archive["path"], "source_sha256": source_archive["source_sha256"],
                      "files": {name: f"{source_archive['path']}/{name}.json"
                                for name in ('manifest', 'candidates', 'coverage', 'issues', 'content')},
                      "pending": {"candidate_records": result["coverage"]["contains_pending_questions"],
                                  "source_cells": result["coverage"]["source_pending_cells"],
                                  "unanswered": len(result["unanswered"])},
                      "source_subitems": result["coverage"]["source_subitems"],
                      "issues": source_archive["coverage"]["unresolved"],
                      "worksheets": len(result["worksheets"]), "attachments": attachments},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
