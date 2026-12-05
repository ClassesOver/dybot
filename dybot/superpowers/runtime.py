"""Execute Superpowers domain tools through dybot's authenticated MCP gateway."""

import logging
from time import monotonic
from uuid import uuid4

from dybot.superpowers.engine.tools import dispatch_tool
from dybot.superpowers.engine.tools.runtime import ToolRequestError, append_trace, trace_scope
from dybot.superpowers.engine.trace import TRACE_CODE_PATTERN, TRACE_CONTEXT_FIELDS, TRACE_ID_PATTERN, trace_backend

logger = logging.getLogger(__name__)


def execute_tool(name, arguments, workspace, store):
    if not isinstance(arguments, dict):
        return None, {"code": -32602, "message": "tool arguments must be an object"}
    trace_id = arguments.get("trace_id")
    if not isinstance(trace_id, str) or not TRACE_ID_PATTERN.fullmatch(trace_id):
        return None, {"code": -32602, "message": "trace_id must contain 1-128 letters, digits, underscores, or hyphens"}

    trace_context = arguments.get("trace_context", {})
    if not isinstance(trace_context, dict) or any(
        key not in TRACE_CONTEXT_FIELDS or not isinstance(value, str)
        or not TRACE_CODE_PATTERN.fullmatch(value)
        for key, value in trace_context.items()
    ):
        return None, {"code": -32602, "message": "Invalid trace_context"}

    span_id = uuid4().hex
    started_at = monotonic()
    started = False
    status = "error"
    result = None
    error = None
    error_type = None
    error_code = None
    error_category = None
    error_detail = None
    with trace_scope(span_id, trace_context), trace_backend(store):
        try:
            append_trace(store, trace_id, {"event": "tool.start", "tool": name,
                                           "status": "running", "span_id": span_id})
            started = True
            result = dispatch_tool(name, arguments, workspace, store, span_id)
            status = "ok"
            try:
                append_trace(store, trace_id, {"event": "tool.result", "tool": name,
                                              "status": status, "span_id": span_id, "output": result})
            except Exception:
                logger.exception("Unable to record the result for trace %s", trace_id)
        except ToolRequestError as exc:
            error = {"code": exc.code, "message": str(exc)}
            error_type = "invalid_request" if exc.code == -32602 else "tool_error"
            error_code = exc.code
            error_category = exc.category
            error_detail = str(exc)
        except Exception as exc:
            error = {"code": -32603, "message": "tool execution failed"}
            error_type = type(exc).__name__
            error_code = -32603
            error_detail = str(exc)
        finally:
            if started:
                if error is not None:
                    error_event = {"event": "tool.error", "tool": name, "status": "error",
                                   "error_type": error_type, "error_code": error_code,
                                   "error_detail": error_detail, "span_id": span_id}
                    if error_category:
                        error_event["category"] = error_category
                    try:
                        append_trace(store, trace_id, error_event)
                    except Exception:
                        logger.exception("Unable to record the error event for trace %s", trace_id)
                try:
                    append_trace(store, trace_id, {
                        "event": "tool.end", "tool": name, "status": status,
                        "duration_ms": round((monotonic() - started_at) * 1000, 2), "span_id": span_id,
                    })
                except Exception:
                    logger.exception("Unable to record the end event for trace %s", trace_id)
    return result, error
