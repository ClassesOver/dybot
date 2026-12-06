"""模块调研答卷工具。"""
from __future__ import annotations

import os
from pathlib import Path

from ..memory import validate_module
from ..qa_store import commit_qa, export_qa, normalize_scope, read_qa, observe_stages, check_inspection_revision
from .. import qa_drafts, qa_save_control, qa_imports, qa_recovery
from ..trace import TRACE_ID_PATTERN
from ..qa_templates import load_template, template_modules
from ..trace import TraceStore
from .runtime import append_trace, invalid_arguments


def _qa_trace_records(records):
    """调研正文仍可追踪；已确认附件明细只保存在工作区版本与答卷。"""
    return [{**record, 'attachments': [{key: value for key, value in bound.items() if key != 'details'}
            for bound in record['attachments']]} for record in records]


def _handle_module_memory_read(name: str, arguments: dict, workspace: Path, store: TraceStore, span_id: str):
    with invalid_arguments(ValueError, KeyError):
        module = validate_module(arguments.get('module'))
        if arguments.get('inspection'):
            check_inspection_revision(workspace, module, arguments.get('scope_id'))
        result = read_qa(workspace, module, arguments.get('scope_id'), arguments.get('question_ids'))
    append_trace(store, arguments['trace_id'], {'event': 'memory.module.read', 'operation': 'qa_read',
        'tool': name, 'status': 'ok', 'module': module, 'scope_id': result['scope_id'],
        'research_content': _qa_trace_records(result['records']), 'span_id': span_id})
    return result


def _handle_research_progress(name: str, arguments: dict, workspace: Path, store: TraceStore, span_id: str):
    with invalid_arguments(ValueError, KeyError):
        module = validate_module(arguments.get('module'))
        intent = arguments.get('intent')
        if intent is not None and intent not in ('research', 'progress', 'export', 'import', 'confirm'):
            raise ValueError('intent 必须为 research、progress、export、import 或 confirm')
        scope, scope_id = arguments.get('scope'), arguments.get('scope_id')
        result = read_qa(workspace, module, scope_id)
        if scope is not None and result.get('scope') != normalize_scope(scope):
            raise ValueError('请按最新 QA 选择真实 scope_id')
        result['unknown_count'] = 0
        result['intent'] = intent
        result['next_action'] = 'classify_intent' if intent is None else {
            'progress': 'report_progress', 'export': 'export_checklist', 'import': 'confirm_source',
            'confirm': 'save_confirmed',
            'research': 'choose_method',
        }[intent]
        if intent == 'research':
            if arguments.get('draft_id'):
                state = qa_drafts._load(workspace, module, arguments['draft_id'])
                template = load_template(module)
                if state['template_revision'] != template['revision']:
                    raise ValueError('不支持旧草稿，请使用最新版模板重新填答')
                if scope_id is not None and state['scope_id'] != scope_id:
                    raise ValueError('草稿业务范围与进度范围不一致')
                if state['scope_id'] != result['scope_id']:
                    result = {**result, **read_qa(workspace, module, state['scope_id'])}
                result.update(qa_drafts.next_step(template, state, result))
            else:
                result['method_prompt'] = '请选择调研方式：\n1. 模板填答\n2. 逐题问答'
        if result['recovery_status'] == 'required':
            result['next_action'] = 'resolve_answer_conflicts'
    event = {'event': 'research.progress', 'operation': 'calculate_progress', 'tool': name, 'status': 'ok',
             'module': module, 'scope_id': result['scope_id'], 'scope_mode': result['scope_mode'],
             'answered': result['answered'], 'total': result['total'],
             'confirmed_count': result['confirmed_count'], 'confirmed_percentage': result['confirmed_percentage'],
             'partial_count': result['partial_count'], 'unknown_count': result['unknown_count'],
             'unanswered_count': result['unanswered_count'],
             'percentage': result['percentage'], 'route': result['route'],
             'intent': intent or 'unset', 'next_action': result['next_action'], 'span_id': span_id}
    append_trace(store, arguments['trace_id'], event)
    return result


def _handle_research_unanswered_export(name: str, arguments: dict, workspace: Path, store: TraceStore, span_id: str):
    with invalid_arguments(PermissionError, ValueError, KeyError):
        if 'scope' in arguments:
            raise ValueError('新版答卷按 scope_id 导出，不接受 scope 文本，请先读取真实范围标识')
        result = export_qa(workspace, arguments['module'], scope_id=arguments.get('scope_id'),
                           confirmed=arguments.get('confirmed'))
    return result


def _handle_research_answers_save(name, arguments, workspace, store, span_id):
    def observe(stage, duration_ms, status):
        append_trace(store, arguments['trace_id'], dict(event='research.save.stage', stage=stage,
            duration_ms=duration_ms, status=status, module=arguments.get('module'), tool=name, span_id=span_id))
    with invalid_arguments(ValueError, PermissionError, KeyError), observe_stages(observe):
        if arguments.get('import_id') and arguments.get('confirmed') is False:
            card = qa_imports.prepare_confirmation(workspace, arguments['import_id'], arguments.get('attachment_bindings'),
                scope=arguments['scope'], scope_id=arguments.get('scope_id'), answers=arguments['answers'])
            if card['module'] != arguments['module'] or card['template_revision'] != arguments['template_revision']:
                raise ValueError('上传快照模块或模板版本不匹配')
            return card
        confirmed_by = os.environ.get('FEISHU_CODEX_BOT_SENDER_USER_ID', '').strip() or '当前会话用户'
        module, batch = arguments['module'], arguments['batch_id']
        with qa_save_control.attempt(workspace, module, batch, arguments.get('draft_id')) as (key, attempt_id):
            try:
                control = (module, key, attempt_id)
                if 'draft_id' in arguments:
                    result = qa_drafts.commit_draft(workspace, module,
                        draft_id=arguments['draft_id'], draft_revision=arguments['draft_revision'],
                        confirmation_digest=arguments['confirmation_digest'], question_ids=arguments['question_ids'],
                        batch_id=batch, confirmed=arguments['confirmed'], confirmed_by=confirmed_by,
                        save_control=control)
                else:
                    result = commit_qa(workspace, module, scope=arguments['scope'],
                        scope_id=arguments.get('scope_id'), template_revision=arguments['template_revision'],
                        answers=arguments['answers'], batch_id=batch, confirmed=arguments['confirmed'],
                        confirmed_by=confirmed_by, save_control=control,
                        import_id=arguments.get('import_id'), attachment_bindings=arguments.get('attachment_bindings'),
                        confirmation_digest=arguments.get('confirmation_digest'))
                qa_save_control.finish(workspace, module, key, attempt_id, 'saved',
                                       version=result.get('answer_version'))
                result['attempt_id'] = attempt_id
            except qa_drafts.qa.SaveCancelled:
                qa_save_control.finish(workspace, module, key, attempt_id, 'cancelled')
                result = dict(module=module, status='cancelled', saved=False,
                              draft_preserved='draft_id' in arguments, attempt_id=attempt_id)
            except Exception as exc:
                qa_save_control.finish(workspace, module, key, attempt_id, 'failed', error=type(exc).__name__)
                raise
    if result.get('status') != 'cancelled':
        append_trace(store, arguments['trace_id'], {'event': 'research.write', 'operation': 'qa_batch',
            'tool': name, 'status': 'ok', 'module': module, 'scope_id': result.get('scope_id'),
            'research_content': _qa_trace_records(result.get('records', [])), 'span_id': span_id})
    return result


def _handle_research_draft(name, arguments, workspace, store, span_id):
    with invalid_arguments(ValueError, PermissionError, KeyError):
        return qa_drafts.draft_action(workspace, arguments['module'], action=arguments['action'],
            draft_id=arguments.get('draft_id'), expected_revision=arguments.get('expected_revision'),
            answers=arguments.get('answers'), phase=arguments.get('phase'), mode=arguments.get('mode'),
            paused_question_ids=arguments.get('paused_question_ids'), scope_id=arguments.get('scope_id'),
            question_ids=arguments.get('question_ids'), recovered=arguments.get('recovered', False),
            uploads=arguments.get('uploads'), remove_import_ids=arguments.get('remove_import_ids'),
            resolved_migration_candidates=arguments.get('resolved_migration_candidates'))


def _handle_research_save_control(name, arguments, workspace, store, span_id):
    with invalid_arguments(ValueError, PermissionError):
        if arguments['action'] == 'status':
            return qa_save_control.state(workspace, arguments['module'], arguments['batch_id'])
        if not arguments.get('attempt_id'):
            raise ValueError('取消保存须提供当前查询到的保存尝试')
        return qa_save_control.request_cancel(workspace, arguments['module'], arguments['batch_id'],
                                               arguments['attempt_id'])


def _handle_research_answers_import(name, arguments, workspace, store, span_id):
    with invalid_arguments(ValueError, OSError):
        return qa_imports.import_upload(workspace, arguments['path'], module=arguments.get('module'),
            scope_id=arguments.get('scope_id'), mode=arguments.get('mode', 'full_workbook'),
            session_id=arguments['trace_id'], context=arguments.get('context'))


def _handle_recovery_prepare(name, arguments, workspace, store, span_id):
    with invalid_arguments(ValueError, PermissionError):
        return qa_recovery.prepare(workspace, arguments['module'],
            scope_id=arguments['scope_id'], answers=arguments['answers'])


def _handle_recovery_save(name, arguments, workspace, store, span_id):
    with invalid_arguments(ValueError, PermissionError):
        result = qa_recovery.save(workspace, arguments['module'], recovery_id=arguments['recovery_id'],
            confirmation_digest=arguments['confirmation_digest'], confirmed=arguments['confirmed'],
            confirmed_by=os.environ.get('FEISHU_CODEX_BOT_SENDER_USER_ID', '').strip() or '当前会话用户')
    append_trace(store, arguments['trace_id'], dict(event='research.write', operation='qa_recovery',
        tool=name, status='ok', module=arguments['module'], scope_id=result['scope_id'],
        research_content=_qa_trace_records(result['records']), span_id=span_id))
    return result


COMPLETION_PROPERTIES = {
    'pending': {'type': 'array', 'items': {'type': 'string'}},
    'completion_basis': {'type': 'string'},
    'completion_review': {'type': 'object', 'additionalProperties': False, 'properties': {
        'condition': {'type': ['boolean', 'null']}, 'condition_basis': {'type': 'string'},
        'companies': {'type': ['array', 'null'], 'items': {'type': 'string'}, 'uniqueItems': True},
        'company_basis': {'type': 'string'},
        'conflicts': {'type': 'array', 'items': {'type': 'string'}}}},
}


TOOLS = {
    'dy_research_recovery_prepare': (
        '逐题提交冲突答案选择或修改，生成恢复确认卡片及摘要；不发布正式答案。',
        {'type': 'object', 'additionalProperties': False,
         'required': ['trace_id', 'module', 'scope_id', 'answers'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
             'module': {'type': 'string', 'enum': list(template_modules())}, 'scope_id': {'type': 'string'},
             'answers': {'type': 'array', 'minItems': 1, 'items': {'type': 'object', 'additionalProperties': False,
                 'required': ['question_id', 'answer', 'research_complete'], 'properties': {
                     'question_id': {'type': 'string'}, 'answer': {'type': 'string', 'minLength': 1},
                     'research_complete': {'type': 'boolean'}, **COMPLETION_PROPERTIES}}}}},
        _handle_recovery_prepare,
    ),
    'dy_research_recovery_save': (
        '用户明确确认恢复卡片后，校验摘要与当前版本并发布一致的新版本；重复确认幂等。',
        {'type': 'object', 'additionalProperties': False,
         'required': ['trace_id', 'module', 'recovery_id', 'confirmation_digest', 'confirmed'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
             'module': {'type': 'string', 'enum': list(template_modules())},
             'recovery_id': {'type': 'string', 'pattern': '^[a-f0-9]{32}$'},
             'confirmation_digest': {'type': 'string', 'pattern': '^[a-f0-9]{64}$'},
             'confirmed': {'type': 'boolean'}}},
        _handle_recovery_save,
    ),
    'dy_research_answers_save': (
        '确认后批次保存当前模板问题答案；答案整项替换，其他问题保留，返回同步版本答卷路径。',
        {'type': 'object', 'additionalProperties': False,
         'required': ['trace_id', 'module', 'batch_id', 'confirmed'],
         'oneOf': [
             {'required': ['draft_id', 'draft_revision', 'confirmation_digest', 'question_ids'],
              'not': {'anyOf': [{'required': [field]} for field in ('answers', 'scope', 'scope_id', 'template_revision', 'import_id', 'attachment_bindings')]}},
             {'required': ['scope', 'template_revision', 'answers'],
              'not': {'anyOf': [{'required': [field]} for field in ('draft_id', 'draft_revision', 'question_ids')]}},
         ],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern}, 'module': {'type': 'string', 'enum': list(template_modules())},
             'scope': {'type': 'string', 'minLength': 1, 'maxLength': 500}, 'scope_id': {'type': 'string'},
             'template_revision': {'type': 'string'}, 'batch_id': {'type': 'string', 'minLength': 1},
             'confirmed': {'type': 'boolean'}, 'draft_id': {'type': 'string'}, 'draft_revision': {'type': 'string'},
             'confirmation_digest': {'type': 'string'}, 'question_ids': {'type': 'array', 'items': {'type': 'string'}},
             'import_id': {'type': 'string', 'pattern': '^[a-f0-9]{32}$'},
             'attachment_bindings': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
                 'required': ['attachment_id', 'question_ids', 'action'], 'properties': {
                     'attachment_id': {'type': 'string'}, 'question_ids': {'type': 'array', 'minItems': 1, 'uniqueItems': True, 'items': {'type': 'string'}},
                     'action': {'type': 'string', 'enum': ['replace', 'append', 'new_sheet', 'reject']}}}},
             'answers': {'type': 'array', 'items': {
                 'type': 'object', 'additionalProperties': False,
                 'required': ['question_id', 'answer', 'research_complete', 'expected_revision'],
                 'properties': {'question_id': {'type': 'string'}, 'answer': {'type': 'string'},
                     'research_complete': {'type': 'boolean'}, 'expected_revision': {'type': ['string', 'null']},
                     **COMPLETION_PROPERTIES,
                     'attachments': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
                         'required': ['reference', 'sha256', 'requirements'], 'properties': {
                             'reference': {'type': 'string'}, 'sha256': {'type': 'string', 'pattern': '^[a-f0-9]{64}$'},
                             'requirements': {'type': 'array', 'items': {'type': 'string'}},
                             'details': {'type': 'array', 'description': '只读历史兼容字段；新附件内容必须引用用户上传的 import_id，不得由模型创建或修改。',
                                 'items': {'type': 'object', 'additionalProperties': False, 'required': ['sheet', 'rows'],
                                     'properties': {'sheet': {'type': 'string'}, 'rows': {'type': 'array',
                                         'items': {'type': 'object', 'additionalProperties': {'type': ['string', 'number', 'boolean', 'null']}}}}}}}}}}}}}},
        _handle_research_answers_save,
    ),
    'dy_research_draft': (
        '每次启动或恢复用start进入待选择方式，choose_method选择模板填答或逐题问答。save只暂存答案与上传绑定；结束或主动保存用prepare_confirmation汇总全部候选，用户确认后统一保存。',
        {'type': 'object', 'additionalProperties': False, 'required': ['trace_id', 'module', 'action'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
            'module': {'type': 'string', 'enum': list(template_modules())},
            'action': {'type': 'string', 'enum': ['start', 'choose_method', 'save', 'read', 'prepare_confirmation', 'continue', 'discard']}, 'draft_id': {'type': 'string'},
            'expected_revision': {'type': 'string'}, 'answers': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': True}},
            'phase': {'type': 'string', 'enum': ['asking', 'ending']},
            'mode': {'type': 'string', 'enum': ['interactive', 'template']},
            'paused_question_ids': {'type': 'array', 'items': {'type': 'string'}},
            'scope_id': {'type': 'string'}, 'question_ids': {'type': 'array', 'items': {'type': 'string'}},
            'uploads': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
                'required': ['import_id', 'attachment_bindings'], 'properties': {
                    'import_id': {'type': 'string', 'pattern': '^[a-f0-9]{32}$'},
                    'attachment_bindings': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
                        'required': ['attachment_id', 'question_ids', 'action'], 'properties': {
                            'attachment_id': {'type': 'string'},
                            'question_ids': {'type': 'array', 'minItems': 1, 'uniqueItems': True, 'items': {'type': 'string'}},
                            'action': {'type': 'string', 'enum': ['replace', 'append', 'new_sheet', 'reject']}}}}}}},
            'remove_import_ids': {'type': 'array', 'uniqueItems': True,
                                  'items': {'type': 'string', 'pattern': '^[a-f0-9]{32}$'}},
            'resolved_migration_candidates': {'type': 'array', 'uniqueItems': True,
                'description': '用户已明确处置的迁移候选，仅save可用；按旧模板修订和原题号精确选择，保留处置审计。',
                'items': {'type': 'object', 'additionalProperties': False,
                    'required': ['source_revision', 'source_question_id'],
                    'properties': {'source_revision': {'type': 'string', 'minLength': 1},
                                   'source_question_id': {'type': 'string', 'minLength': 1}}}},
            'recovered': {'type': 'boolean'}}},
        _handle_research_draft,
    ),
    'dy_research_save_control': (
        '查询保存批次状态或请求取消；取消为协作式，最终状态以正式批次收据和发布指针核实。',
        {'type': 'object', 'additionalProperties': False, 'required': ['trace_id', 'module', 'batch_id', 'action'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
            'module': {'type': 'string', 'enum': list(template_modules())},
            'batch_id': {'type': 'string', 'minLength': 1}, 'action': {'type': 'string', 'enum': ['status', 'cancel']},
            'attempt_id': {'type': 'string'}}},
        _handle_research_save_control,
    ),
    'dy_research_answers_import': (
        '导入完整答卷或独立 Excel/CSV 附件。客户端使用环境绑定的 Bearer 授权码，先 POST 文件字节到 /api/superpowers/uploads?name=<文件名>，将返回的 path 传给本工具。导入生成候选；同轮选择绑定后用草稿save暂存uploads，结束或主动保存时prepare_confirmation统一预览确认。',
        {'type': 'object', 'additionalProperties': False, 'required': ['trace_id', 'path'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern}, 'path': {'type': 'string', 'minLength': 1},
             'module': {'type': 'string', 'enum': list(template_modules())}, 'scope_id': {'type': 'string'},
             'mode': {'type': 'string', 'enum': ['full_workbook', 'attachment_only']},
             'context': {'type': 'object', 'additionalProperties': False, 'properties': {
                 'answered_question_ids': {'type': 'array', 'items': {'type': 'string'}},
                 'question_group': {'type': 'string'}, 'current_group': {'type': 'string'},
                 'mentions': {'type': 'array', 'items': {'type': 'string'}}}}}},
        _handle_research_answers_import,
    ),
    'dy_module_memory_read': (
        '读取当前问题投影对应的QA，按scope_id/question_ids过滤，默认返回全量问题与当前确认答案。巡检时传inspection=true，仅校验和读取当前正式答卷，不迁移历史导入。不接受任意文件路径。',
        {'type': 'object', 'additionalProperties': False,
         'required': ['trace_id', 'module'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
                        'module': {'type': 'string', 'enum': list(template_modules())},
                        'inspection': {'type': 'boolean'},
                        'scope_id': {'type': 'string'},
                        'question_ids': {'type': 'array', 'items': {'type': 'string'}}}},
        _handle_module_memory_read,
    ),
    'dy_research_progress': (
        '按本轮意图返回下一步；启动或恢复先选择模板填答／逐题问答，70%仅保留进度统计，不决定方式。同一轮传draft_id接续草稿；重新启动须先用草稿start。查询、下载、上传及已有确认不触发入口。本工具只读，next_action不代表授权。',
        {'type': 'object', 'required': ['trace_id', 'module'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
                        'module': {'type': 'string', 'enum': list(template_modules())},
                        'intent': {'type': 'string', 'enum': ['research', 'progress', 'export', 'import', 'confirm'],
                                   'description': '必填：模型识别当前请求，开始/继续调研research；只查进度progress；明确要清单export；本轮导入/核对已填来源import；回应当前明确确认/保存批次confirm。'},
                        'scope': {'type': 'string'}, 'scope_id': {'type': 'string'}, 'draft_id': {'type': 'string'}}},
        _handle_research_progress,
    ),
    'dy_research_unanswered_export': (
        '导出当前问卷完整答卷；本轮明确下载即授权confirmed=true，不受70%门槛。按scope_id选择真实范围，省略时唯一范围复用、多范围分别生成登记副本，不能拼接答案。包含问题投影全量、最新确认答案和附件明细，不覆盖原版本或旧下载。scope文本不支持。',
        {'type': 'object', 'required': ['trace_id', 'module', 'confirmed'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
                        'module': {'type': 'string', 'enum': list(template_modules())},
                        'scope': {'type': 'string'}, 'scope_id': {'type': 'string'},
                        'confirmed': {'type': 'boolean'}}},
        _handle_research_unanswered_export,
    ),
}
