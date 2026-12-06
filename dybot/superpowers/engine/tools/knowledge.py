"""本地 HRP 知识检索工具。"""
from __future__ import annotations

from pathlib import Path
import json

from .. import knowledge as knowledge_lib
from ..qa_basis import answer_items
from ..qa_store import read_qa
from ..trace import TRACE_ID_PATTERN, TraceStore
from .runtime import ToolRequestError, invalid_arguments


MAX_QA_SEARCH_WINDOWS = 16


def _handle_knowledge_module_info(name: str, arguments: dict, workspace: Path, store: TraceStore, span_id: str):
    with invalid_arguments():
        return knowledge_lib.module_info(arguments.get('module', ''))


def _handle_knowledge_search(name: str, arguments: dict, workspace: Path, store: TraceStore, span_id: str):
    query = arguments.get('query')
    with invalid_arguments():
        qa_fields = ('qa_module', 'scope_id', 'question_id')
        using_qa = any(key in arguments for key in qa_fields)
        if using_qa:
            if not all(isinstance(arguments.get(key), str) and arguments[key].strip() for key in qa_fields):
                raise ToolRequestError(-32602, 'qa_module、scope_id、question_id 必须同时提供',
                                       category='qa_input_incomplete')
            if 'context' in arguments or 'config_path' in arguments:
                raise ToolRequestError(-32602, 'QA 自动检索不接受手工覆盖 context 或 config_path',
                                       category='qa_input_conflict')
            if 'query' in arguments:
                raise ToolRequestError(-32602, 'QA 自动检索使用模板问题，不接受 query 覆盖',
                                       category='qa_input_conflict')
            query, context, config_path, basis = _qa_search_inputs(workspace, arguments)
            all_windows = [context[index:index + 512] for index in range(0, len(context), 512)] or ['']
            windows_truncated = len(all_windows) > MAX_QA_SEARCH_WINDOWS
            windows = all_windows[:MAX_QA_SEARCH_WINDOWS]
            responses = []
            filters = {key: arguments[key] for key in ('module', 'knowledge_type', 'limit', 'retrieval_mode') if key in arguments}
            filters.setdefault('retrieval_mode', 'hybrid')
            for window in windows:
                responses.append(knowledge_lib.search(query, context=window, config_path=config_path, **filters))
                current = read_qa(workspace, arguments['qa_module'], arguments['scope_id'])
                if (current.get('answer_version') != basis['answer_version']
                        or current.get('template_revision') != basis['template_revision']
                        or any(change['question_id'] in basis['question_ids']
                               for change in current['attachment_changes'])):
                    raise ToolRequestError(-32602, 'QA 答案或附件在检索期间发生修订，请重新读取后检索',
                                           category='qa_basis_changed')
            result = responses[0]
            if len(responses) > 1:
                scores, rows = {}, {}
                for response in responses:
                    seen = set()
                    for rank, row in enumerate(response.get('results', []), 1):
                        key = row.get('path') or row['reference']
                        if key not in seen:
                            seen.add(key)
                            scores[key] = scores.get(key, 0) + 1 / (60 + rank)
                            rows.setdefault(key, row)
                merged = [rows[key] for key in sorted(scores, key=lambda key: -scores[key])]
                result = {**result, 'results': merged[:filters.get('limit', 20)], 'count': min(len(merged), filters.get('limit', 20))}
                statuses = [response.get('semantic', {}).get('status') for response in responses]
                if any(status == 'degraded' for status in statuses):
                    result['semantic'] = {'status': 'partial' if 'ok' in statuses else 'degraded',
                                          'reason': '检索窗口存在降级', 'window_statuses': statuses}
                modes = {response.get('actual_retrieval_mode', 'lexical') for response in responses}
                result['actual_retrieval_mode'] = 'partial_hybrid' if len(modes) > 1 else modes.pop()
                result['total_known'] = False
                result['total_count'] = None
                result['truncated'] = any(r.get('truncated', False) for r in responses) or len(merged) > result['count']
                # 首窗的关联证据/提示不能冒充合并结果的证据；主引用仍可完整回读。
                for key in ('related_sources', 'related_sources_truncated', 'inspection_hints'):
                    result.pop(key, None)
                result['qa_window_statuses'] = [
                    {'window': i, 'semantic': r.get('semantic'), 'lexical': r.get('lexical')}
                    for i, r in enumerate(responses, 1)]
            result.pop('search_context', None)
            result['qa_basis'] = basis
            result['qa_window_count'] = len(windows)
            if windows_truncated:
                result['qa_windows_truncated'] = True
                result['truncated'] = True
            while len(json.dumps(result, ensure_ascii=False).encode()) > 65536:
                if result.get('results'):
                    result['results'].pop()
                    result.update(count=len(result['results']), truncated=True)
                else:
                    raise ValueError('QA 检索状态超过响应上限，请缩小已确认清单范围')
            return result
        if not isinstance(query, str) or not query.strip():
            raise ToolRequestError(-32602, 'query 必须是非空文本，或提供 QA 自动检索参数')
        filters = {key: arguments[key] for key in ('module', 'knowledge_type', 'limit', 'retrieval_mode', 'context', 'config_path') if key in arguments}
        filters.setdefault('retrieval_mode', 'hybrid')
        return knowledge_lib.search(query, **filters)


def _qa_search_inputs(workspace: Path, arguments: dict):
    module, scope_id, question_id = (arguments[key] for key in ('qa_module', 'scope_id', 'question_id'))
    try:
        state = read_qa(workspace, module, scope_id)
    except ValueError as exc:
        raise ToolRequestError(-32602, str(exc), category='qa_basis_unavailable') from exc
    questions = {q['question_id']: q for q in state['questions']}
    if question_id not in questions:
        raise ToolRequestError(-32602, '问题不在当前模板中', category='qa_question_unknown')
    selected = []
    current = questions[question_id]
    while current and current['question_id'] not in {q['question_id'] for q in selected}:
        selected.append(current)
        current = questions.get(current.get('reuse_question_id'))
    answers = {r['question_id']: r for r in state['records']}
    ready = dict((q['question_id'], status) for q, _, status in answer_items(state))
    readiness = {ready[q['question_id']] for q in selected}
    if 'attachment_changed' in readiness:
        raise ToolRequestError(-32602, '题目关联的确认附件已变化，不能自动检索',
                               category='qa_attachment_changed')
    if 'missing' in readiness:
        raise ToolRequestError(-32602, '题目或共用题缺少已确认答案，不能自动检索',
                               category='qa_answer_missing')
    context_parts, paths, ids = [], [], []
    for q in reversed(selected):
        ids.append(q['question_id'])
        context_parts.extend([q.get('config_item', ''), q.get('question', '') if q.get('question') != '/' else ''])
        paths.append(q.get('config_path', ''))
        answer = answers[q['question_id']]
        context_parts.append(answer.get('answer', ''))
        context_parts.append('附件清单：' + '；'.join(q.get('attachment_names', [])))
        context_parts.append(q.get('attachment_instruction', ''))
        for bound in answer.get('attachments', []):
            context_parts.append('附件要求：' + '；'.join(bound.get('requirements', [])))
            for detail in bound.get('details', []):
                context_parts.append(json.dumps(detail, ensure_ascii=False))
    query = '；'.join(dict.fromkeys(q.get('config_item', '') for q in reversed(selected) if q.get('config_item')))
    return query, '\n'.join(part for part in context_parts if part), '；'.join(dict.fromkeys(p for p in paths if p)), {
        'module': module, 'scope_id': scope_id, 'answer_version': state.get('answer_version'),
        'question_ids': ids, 'template_revision': state.get('template_revision'),
        'answer_revisions': {qid: answers[qid]['revision'] for qid in ids},
        'readiness': {qid: ready[qid] for qid in ids}}


def _handle_knowledge_read(name: str, arguments: dict, workspace: Path, store: TraceStore, span_id: str):
    with invalid_arguments(ValueError, KeyError):
        return knowledge_lib.read(arguments['reference'], offset=arguments.get('offset', 0), limit=arguments.get('limit', 4000))


TOOLS = {
    'dy_knowledge_module_info': (
        '读取本地 HRP/Odoo 模块知识。',
        {'type': 'object',
         'required': ['trace_id', 'module'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern}, 'module': {'type': 'string'}}},
        _handle_knowledge_module_info,
    ),
    'dy_knowledge_search': (
        '按确认答卷检索时，同时提供 qa_module、scope_id、question_id，不传 query/context/config_path；服务自动读取当前范围正式确认答案及完整性状态、附件要求和明细，合并模板共用题并分窗检索。局部缺口允许继续定位，缺少确认答案或附件变化时拒绝；检索成功不代表相关要求已核验。返回 qa_basis、qa_window_count；多窗口状态见 qa_window_statuses，混合降级时实际模式为 partial_hybrid。普通定位仍使用 query。'
        '检索本地HRP源码及人工业务摘要，为巡检和配置核验提供可追溯的源码证据入口。默认 hybrid，结合预构建向量索引与 embedding 服务；可显式指定 retrieval_mode=lexical。context 可传题目标题或业务上下文，config_path 可传模板配置路径；两者仅用于扩大检索上下文，不代表线上已安装或配置正确。配置 DY_HRP_SOURCE_ROOT 时，索引结果不足会追加只读实时源码扫描，并以 source_mode=live_scan、SHA-256 和 live 引用标记；未配置时不扫描任意目录。semantic.status/index_coverage 说明语义执行及索引覆盖，失败明确降级；混合检索不返回全库相关总数。related_sources 沿实际片段的静态模型和方法线索最多追踪两跳，每层最多24次查询（模型/继承最多16次，方法最多8次），两层总量最多48次；第一跳最多6条，第二跳按问题词面筛选最多2条。relation_kind区分模型定义与继承扩展，relation_query_terms/relation_score显示匹配依据，relation_depth/reference_chain表示来源链。snippet_sections为带真实行号的独立连续源码段，不得拼成连续代码。inspection_hints仅提供已展示AST证据中的模型、字段、方法及只读工具建议，不自动访问Odoo。related_sources_truncated表示达到预算或深度边界。补充证据不参与主排名，不证明线上安装、配置正确或执行顺序。按reference完整回读核对源码，再结合Odoo只读工具核验实际配置；不支持模型/字段语义过滤。',
        {'type': 'object', 'additionalProperties': False,
         'required': ['trace_id'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern}, 'query': {'type': 'string', 'minLength': 1, 'maxLength': 1024},
                        'qa_module': {'type': 'string', 'enum': ['expense', 'general-ledger']},
                        'scope_id': {'type': 'string', 'minLength': 1},
                        'question_id': {'type': 'string', 'minLength': 1},
                        'module': {'type': 'string', 'minLength': 1},
                        'context': {'type': 'string', 'minLength': 1, 'maxLength': 512},
                        'config_path': {'type': 'string', 'minLength': 1, 'maxLength': 512},
                        'knowledge_type': {'type': 'string', 'enum': ['source', 'summary']},
                        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50},
                        'retrieval_mode': {'type': 'string', 'enum': ['lexical', 'hybrid'], 'default': 'hybrid'}}},
        _handle_knowledge_search,
    ),
    'dy_knowledge_read': (
        '按 Knowledge 返回的 reference 分段读取规则或代码；不接受文件路径。',
        {'type': 'object', 'additionalProperties': False,
         'required': ['trace_id', 'reference'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
                        'reference': {'type': 'string', 'minLength': 1, 'maxLength': 2048},
                        'offset': {'type': 'integer', 'minimum': 0},
                        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 16000}}},
        _handle_knowledge_read,
    ),
}
