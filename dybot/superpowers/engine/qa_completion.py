"""依据模板规则、已确认业务事实和用户附件判定完成情况。"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter


_CONDITIONS = {
    '需要': True, '本期需要': True, '是': True, '不需要': False, '本期不需要': False, '否': False,
}
_SEPARATE = {'单独设置': True, '本期单独设置': True, '沿用财务设置': False,
             '沿用财务': False, '预算不适用': False, '沿用': False, '不单独设置': False}
_PLACEHOLDERS = {'待填写', '待提供', '待确认', '待补充', '待核对', '待定', '示例'}


def _text(value):
    return str(value).strip() if value is not None else ''


def _review(record):
    return record.get('completion_review') or {}


def _condition(record, policy):
    answer = record.get('answer', '').strip().rstrip('。；;！!')
    known = (_SEPARATE if policy == 'separate_setup' else _CONDITIONS).get(answer)
    review = _review(record)
    selected, basis = review.get('condition'), review.get('condition_basis', '')
    if type(selected) is bool and basis and basis in record.get('answer', ''):
        if known is not None and selected != known:
            return None, basis
        return selected, basis
    return known, answer if known is not None else ''


def _company_evidence(record):
    answer = record.get('answer', '').strip()
    review = _review(record)
    if record.get('pending') or review.get('conflicts'):
        return None, None, ''
    companies, basis = review.get('companies'), review.get('company_basis', '')
    if (isinstance(companies, list) and companies and basis and basis in answer
            and all(isinstance(name, str) and name.strip() and name == name.strip() and name in answer
                    for name in companies)):
        companies = list(dict.fromkeys(companies))
        # 明示数量与人工提取范围冲突时不能用来免交。
        if (len(companies) == 1 and re.search(r'多公司|两家公司|2家公司', answer)) or (
                len(companies) > 1 and re.search(r'单公司|一家公司|1家公司', answer)):
            return None, None, basis
        return companies, len(companies) > 1, basis
    compact = answer.rstrip('。；;！!')
    if re.fullmatch(r'(?:本期)?(?:采用)?(?:单公司|一家公司|1家公司)', compact):
        return None, False, answer
    if re.fullmatch(r'(?:本期)?(?:采用)?(?:多公司|两家公司|2家公司)', compact):
        return None, True, answer
    return None, None, ''


def _company_scope(template, records):
    questions = [q for q in template['questions'] if q.get('config_item') in {'公司', '公司与会计准则'}]
    groups = {q.get('check_order') for q in questions}
    if not questions or None in groups or len(groups) != 1:
        return None, None, ''
    # 公司范围主问题取正式配置组顺序，关联题也按配置组归属，不截断或写死题号。
    primary = questions[0]['question_id']
    owners = {q['question_id'] for q in questions}
    record = next((record for record in records if record['question_id'] == primary), None)
    if record is None:
        return None, None, ''
    companies, multiple, basis = _company_evidence(record)
    for other in records:
        if other is record or other['question_id'] not in owners:
            continue
        if _review(other).get('conflicts'):
            return None, None, basis
        other_companies, other_multiple, _ = _company_evidence(other)
        if ((multiple is not None and other_multiple is not None and multiple != other_multiple)
                or (companies and other_companies and set(companies) != set(other_companies))):
            return None, None, basis
    return companies, multiple, basis


def _missing(value):
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    value = value.strip()
    return (not value or value in _PLACEHOLDERS
            or any(value.startswith(word + separator) for word in _PLACEHOLDERS
                   for separator in ('；', ';', '：', ':', '，', ',', '（', '(')))


def _columns(page, attachment):
    """按表头出现次序定位，重复字段各有独立物理列。"""
    headers = page.get('headers', [])
    available = Counter(headers)
    expected = attachment.get('headers', [])
    required = [header for header in expected if '*' in header or '＊' in header]
    if any(available[header] < count for header, count in Counter(required).items()):
        return None
    used = Counter()
    columns = []
    for header in expected:
        indexes = [index for index, value in enumerate(headers) if value == header]
        if used[header] >= len(indexes):
            continue
        columns.append((header, indexes[used[header]]))
        used[header] += 1
    return columns or None


def _company_column(header):
    normalized = re.sub(r'[\s*＊]', '', header)
    return normalized in {
        '公司', '公司名称', '医院名称', '任职公司/医院', '公司（政策头）',
        '公司／单据范围', '分配公司', '所属公司', '结转医院', '适用公司',
        '适用公司（标准）', '重估医院', '限定公司',
    }


def _has_navigation_column(page):
    headers = page.get('headers', [])
    return bool(headers and _text(headers[0]) == '返回调研清单')


def _is_example(row, attachment, page):
    if _has_navigation_column(page):
        return bool(row and _text(row[0]))
    encoded = json.dumps(row, ensure_ascii=False, separators=(',', ':'), default=str).encode()
    if (hashlib.sha256(encoded).hexdigest() in attachment.get('example_row_hashes', [])
            or bool(row and _text(row[0]) == '示例')):
        return True
    values = list(row)
    while values and values[-1] is None:
        values.pop()
    encoded = json.dumps(values, ensure_ascii=False, separators=(',', ':'), default=str).encode()
    return hashlib.sha256(encoded).hexdigest() in attachment.get('example_row_value_hashes', [])


def _is_header(row, page):
    return [_text(value) for value in row] == [_text(value) for value in page.get('headers', [])]


def data_rows(page, attachment):
    """确认摘要的数据条数口径；无效业务行仍由完成判定单独报告缺口。"""
    if _has_navigation_column(page):
        return [row for row in page.get('rows', [])
                if not _is_example(row, attachment, page) and any(_text(value) for value in row[1:])]
    return [row for row in page.get('rows', [])
            if any(not _missing(value) for value in row)
            and not _is_example(row, attachment, page) and not _is_header(row, page)]


def _inspect_page(page, attachment, companies, condition=None):
    gaps, covered = [], set()
    columns = _columns(page, attachment)
    label = attachment['name']
    if columns is None:
        return [label + '：附件表头与模板不一致'], covered
    rows = [row for row in page.get('rows', []) if any(_text(value) for value in row)]
    if _has_navigation_column(page):
        rows = data_rows(page, attachment)
    if not rows:
        return [label + '：清单为空'], covered
    company_columns = [index for header, index in columns if _company_column(header)]
    for number, row in enumerate(rows, 1):
        if _is_example(row, attachment, page):
            gaps.append(f'{label} 第{number}行仍为模板示例')
            continue
        if _is_header(row, page):
            gaps.append(f'{label} 第{number}行仍为表头')
            continue
        if all(_missing(value) for value in row):
            gaps.append(f'{label} 第{number}行未填写有效数据')
        for header, index in columns:
            value = row[index] if index < len(row) else None
            if ('*' in header or '＊' in header) and _missing(value):
                gaps.append(f'{label} 第{number}行缺少 {header}（第{index + 1}列）')
            if (condition is False and re.sub(r'[\s*＊]', '', header) in ('启用要求', '是否启用')
                    and (value is True or _text(value) in ('是', '启用', '需要启用', '需要'))):
                gaps.append(f'{label} 第{number}行启用要求与答案不一致')
        if companies:
            for index in company_columns:
                value = _text(row[index] if index < len(row) else None)
                covered.update(name for name in companies if name in value)
                residual = value
                for name in sorted(companies, key=len, reverse=True):
                    residual = residual.replace(name, '')
                extra_company = re.search(r'[\u4e00-\u9fffA-Za-z0-9]+(?:公司|医院|集团|院)', residual)
                if value and not _missing(value) and (not any(name in value for name in companies) or extra_company):
                    gaps.append(f'{label} 第{number}行公司与已确认上线范围不一致')
    return gaps, covered


def evaluate(template, records, pages=()):
    """纯判定：不读磁盘、不写状态；返回与 records 同序的逐题依据。"""
    questions = {question['question_id']: question for question in template['questions']}
    attachments = {attachment['name']: attachment for attachment in template['attachments']}
    companies, multiple, company_basis = _company_scope(template, records)
    results = []
    for record in records:
        qid = record['question_id']
        question = questions[qid]
        policy = question.get('attachment_policy', 'none')
        gaps = list(record.get('pending') or []) + list(_review(record).get('conflicts') or [])
        basis = ''
        if policy in ('none', 'optional'):
            required = False
        elif policy == 'required':
            required = True
        elif policy in ('when_needed', 'separate_setup'):
            required, basis = _condition(record, policy)
            if required is None:
                gaps.append('是否需要相关配置尚未确认' if policy == 'when_needed' else '是否单独设置尚未确认')
        elif policy == 'multiple_companies':
            required, basis = multiple, company_basis
            if multiple is None:
                gaps.append('上线公司范围待确认')
            elif multiple and not companies:
                gaps.append('上线公司清单范围待确认')
        else:
            raise ValueError('未知附件必填规则：' + policy)
        selected = [page for page in pages if qid in page.get('question_ids', [])]
        depends_on_companies = policy == 'multiple_companies'
        matched = set()
        covered_by_attachment = {}
        for page in selected:
            if not question.get('attachment_names') and policy == 'none':
                continue
            candidates = [attachments[name] for name in question.get('attachment_names', [])
                          if name in attachments and (page.get('template_sheet') == name
                              or page.get('sheet') == name or _columns(page, attachments[name]) is not None)]
            if len(candidates) != 1:
                gaps.append('已提交附件无法唯一对应本题模板清单')
                continue
            attachment = candidates[0]
            matched.add(attachment['name'])
            # 明确不需要时，空白和模板示例不构成提交材料；真实填写仍须校验。
            if (policy == 'when_needed' and required is False
                    and not any(any(_text(value) for value in row)
                                and not _is_example(row, attachment, page)
                                and not _is_header(row, page)
                                for row in page.get('rows', []))):
                continue
            has_company_columns = any(_company_column(header) for header in page.get('headers', []))
            depends_on_companies |= has_company_columns
            page_gaps, covered = _inspect_page(page, attachment, companies,
                                         required if policy in ('when_needed', 'separate_setup') else None)
            gaps.extend(page_gaps)
            if has_company_columns:
                covered_by_attachment.setdefault(attachment['name'], set()).update(covered)
        if companies:
            for name, covered in covered_by_attachment.items():
                missing = [company for company in companies if company not in covered]
                if missing:
                    gaps.append(name + '：未覆盖公司 ' + '、'.join(missing))
        if required:
            for name in question.get('attachment_names', []):
                if name not in matched:
                    gaps.append(name + '：相关材料待提供')
            if not question.get('attachment_names'):
                gaps.append('相关材料待提供')
        if _missing(record.get('answer')):
            gaps.append('答案待补充')
        if not record.get('research_complete') and not gaps:
            gaps.append(record.get('completion_basis') or '答案业务要素尚未完整确认')
        gaps = list(dict.fromkeys(gaps))
        results.append({'question_id': qid, 'complete': not gaps, 'gaps': gaps,
                        'attachment_required': required, 'policy': policy,
                        'answer_basis': record.get('completion_basis') or record.get('answer', ''),
                        'condition_basis': basis,
                        'company_scope': companies if depends_on_companies else None})
    return results
