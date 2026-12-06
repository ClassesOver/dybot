"""Tool runtime for validation, centralized trace writes, and Odoo query audit."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import cached_property
from pathlib import Path
import sys
from threading import RLock
from typing import Iterator

from ..odoo_jsonrpc import OdooConfigurationError, OdooReadClient, OdooRPCError, OdooSettings
from ..trace import TRACE_CONTEXT_FIELDS, TraceStore


class ToolRequestError(Exception):
    def __init__(self, code: int, message: str, *, category: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.category = category


# 当前工具调用的 trace 关联字段，自动并入本次调用写出的每条事件。
_trace_context: ContextVar[dict] = ContextVar('dy_trace_context', default={})


@contextmanager
def trace_scope(call_id: str, trace_context: dict | None = None) -> Iterator[None]:
    context = {key: value for key, value in (trace_context or {}).items() if key in TRACE_CONTEXT_FIELDS}
    token = _trace_context.set({**context, 'call_id': call_id})
    try:
        yield
    finally:
        _trace_context.reset(token)


def append_trace(store: TraceStore, trace_id: str, event: dict) -> bool:
    try:
        store.append(trace_id, {**_trace_context.get(), **event})
        return True
    except Exception as exc:
        sys.stderr.write(f"本地操作追踪写入失败（{type(exc).__name__}），请检查日志目录。\n")
        return False


@contextmanager
def invalid_arguments(*errors):
    """把领域校验异常一对一转换为参数错误（-32602）；作用范围与原 try 块一致。"""
    try:
        yield
    except (errors or (ValueError,)) as exc:
        raise ToolRequestError(-32602, str(exc)) from exc


@contextmanager
def odoo_errors(rpc_message=None):
    """Odoo 配置错误转为参数错误；远程调用失败时丢弃缓存连接并转为 -32603。"""
    try:
        yield
    except OdooConfigurationError as exc:
        raise ToolRequestError(-32602, str(exc)) from exc
    except OdooRPCError as exc:
        clear_odoo_client()
        raise ToolRequestError(-32603, rpc_message or str(exc)) from exc


odoo_lock = RLock()
_odoo_cached: ContextVar[tuple | None] = ContextVar("dy_request_odoo_client", default=None)


def clear_odoo_client():
    cached = _odoo_cached.get()
    if cached is not None:
        try:
            cached[2].close()
        except Exception:
            pass
        _odoo_cached.set(None)


def odoo_client(workspace):
    settings = OdooSettings.from_environment()
    key = (Path(workspace).resolve(), settings)
    cached = _odoo_cached.get()
    if cached is None or cached[:2] != key:
        clear_odoo_client()
        cached = (*key, OdooReadClient(settings))
        _odoo_cached.set(cached)
    return cached[2]


@contextmanager
def trace_odoo_query(store, trace_id, metadata):
    append_trace(store, trace_id, dict(metadata, event='odoo.query', status='running'))
    try:
        yield
    except Exception as exc:
        failure = {'error_type': type(exc).__name__}
        if isinstance(exc, OdooRPCError) and exc.diagnostic:
            category_codes = {
                '权限拒绝': 'permission_denied', '认证拒绝': 'authentication_denied',
                '业务校验失败': 'business_validation', '业务操作被拒绝': 'operation_rejected',
                '记录不存在或不可访问': 'record_unavailable', '服务端错误': 'server_error',
                '请求超时': 'timeout', '连接失败': 'connection_failed',
            }
            mapped_category = category_codes.get(exc.diagnostic.get('category'))
            if mapped_category is not None:
                failure['category'] = mapped_category
            if exc.diagnostic.get('request_id') is not None:
                failure['request_id'] = exc.diagnostic['request_id']
        elif isinstance(exc, ToolRequestError):
            failure['error_code'] = exc.code
        append_trace(store, trace_id, dict(metadata, event='odoo.error', status='error', **failure))
        raise


class AuditedOdoo:
    """唯一的 Odoo 查询审计：先记 odoo.query，成功后记 odoo.read；返回行不进入 trace。"""

    def __init__(self, client_factory, store, arguments, tool, span_id):
        self.client_factory, self.store, self.arguments = client_factory, store, arguments
        self.tool, self.span_id = tool, span_id

    @cached_property
    def client(self):
        return self.client_factory()

    def connect(self):
        """显式初始化延迟连接，供健康检查记录真实认证状态。"""
        return self.client

    def __getattr__(self, key):
        return getattr(self.client, key)

    def search_read(self, model, domain, fields, limit, offset=0, *, summary=None, **kwargs):
        metadata = dict(
            operation='search_read', tool=self.tool, model=model, domain=domain,
            field_count=len(fields) if isinstance(fields, (list, tuple)) else 0,
            domain_term_count=len(domain) if isinstance(domain, (list, tuple)) else 0,
            limit=limit, offset=offset,
            active_test=(kwargs.get('context') or {}).get('active_test', True),
            trace_context=self.arguments.get('trace_context', {}), span_id=self.span_id,
        )
        with trace_odoo_query(self.store, self.arguments['trace_id'], metadata):
            rows = self.client.search_read(model, domain, fields, limit, offset, **kwargs)
        from ..report_appendices import rows_digest
        append_trace(self.store, self.arguments['trace_id'],
                     dict(metadata, **(summary(rows) if summary else {}), event='odoo.read', status='ok',
                          count=len(rows), result_count=len(rows), rows_sha256=rows_digest(rows)))
        return rows

    def module_records(self, module=None, installed_only=False, offset=0):
        domain = [['name', '=', module]] if module else []
        if installed_only:
            domain.append(['state', '=', 'installed'])
        return self.search_read('ir.module.module', domain, ['name', 'state', 'latest_version'], 100, offset)
