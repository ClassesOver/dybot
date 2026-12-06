"""Minimal structured trace storage with redaction and workspace isolation."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import logging
from logging.handlers import RotatingFileHandler

from datetime import date, datetime, timedelta, timezone
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from .storage import record_lock

SENSITIVE_PARTS = ("password", "passwd", "token", "secret", "api_key", "apikey", "credential",
                   "密码", "口令", "令牌", "密钥")
DOMAIN_PRIVATE_PARTS = (
    "employee", "partner", "email", "phone", "mobile", "vat", "ssn", "passport",
    "identification", "birthday", "salary", "wage", "bank",
)
REDACTED = "[REDACTED]"
TRACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
TRACE_FILE_PATTERN = re.compile(r"^(?P<trace_id>[A-Za-z0-9_-]{1,128})\.(?P<day>\d{4}-\d{2}-\d{2})\.jsonl(?P<backup>\.1)?$")
EVENT_FIELDS = {
    "comparison_digest", "comparison_status", "rows_sha256", "stage",
    "event", "span_id", "parent_span_id", "operation", "tool", "status", "workspace_id", "output",
    "business_description",
    "duration_ms", "error_type", "error_code", "error_detail", "project_id", "target_id", "plan_version", "source_ref", "memory_file",
    "skill", "result", "evidence_ref",
    "model", "module", "count", "result_count", "content_bytes", "backend", "has_more",
    "field_count", "domain_term_count", "limit", "offset", "domain", "domain_truncated", "active_test",
    "found", "requested_count",
    "memory_content", "research_content", "query", "content_truncated",
    "workflow_id", "call_id", "category", "request_id",
    "scope_id", "trace_context", "valid", "error_count", "expected_count", "report_id",
    "intent", "next_action", "route", "percentage", "scope_mode", "answered", "total",
    "confirmed_count", "confirmed_percentage", "partial_count", "unknown_count", "unanswered_count",
}
SECRET_PREFIX = (
    r"(?P<prefix>(?P<key_quote>[\"']?)(?:password|passwd|token|secret|api[_-]?key|credential|confirmed[_ -]?by|"
    r"employee[_ -]?(?:name|id)|(?:work_)?email|(?:work_)?phone|mobile|vat|ssn|passport|"
    r"identification(?:_id)?|birthday|salary|wage|bank_account|密码|口令|令牌|密钥)"
    r"(?P=key_quote)\s*[:：=]\s*)"
)
SECRET_PREFIX_PATTERN = re.compile(r"(?i)" + SECRET_PREFIX + r"$")
PRIVATE_VALUE_PATTERN = re.compile(
    r"((?:手机号|身份证号|银行账号)\s*[:：=]\s*)([^\s,，;；\"']+)"
)
SECRET_VALUE_PATTERN = re.compile(
    r"(?i)" + SECRET_PREFIX +
    r"(?P<value>\"(?:\\[\s\S]|[^\"\\])*\"|'(?:''|\\[\s\S]|[^'\\])*'|"
    r"(?:(?![ \t]+[\u3400-\u9fff]{1,20}\s*[:：=])[^\r\n,;，；])+)|"
    r"(?P<bearer>Bearer\s+)([A-Za-z0-9._~+/=-]+)"
)
TRACE_CODE_PATTERN = re.compile(r"^[A-Za-z0-9_.:/#-]{1,256}$")
TRACE_CONTEXT_FIELDS = {"skill", "module", "scope_id", "environment", "connection_fingerprint", "question_id", "template_revision", "answer_version", "answer_revision", "requirement_id"}
TRACE_RESULTS = {"通过", "部分通过", "不通过", "不适用", "待确认", "未检查", "未知", "ok", "error", "已生成", "已存在"}

MAX_TRACE_DOMAIN_CHARS = 2048
MAX_TRACE_CONTENT_BYTES = 65536
MAX_TRACE_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_TRACE_OUTPUT_DEPTH = 64


def check_trace_output_depth(value: Any, max_depth: int = MAX_TRACE_OUTPUT_DEPTH) -> None:
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise ValueError("trace output exceeds maximum nesting depth")
        if isinstance(current, dict):
            for child in current.values():
                if isinstance(child, (dict, list, tuple)):
                    stack.append((child, depth + 1))
        elif isinstance(current, (list, tuple)):
            for child in current:
                if isinstance(child, (dict, list, tuple)):
                    stack.append((child, depth + 1))
_trace_backend = ContextVar("dybot_mcp_trace_backend", default=None)


@contextmanager
def trace_backend(backend):
    token = _trace_backend.set(backend)
    try:
        yield
    finally:
        _trace_backend.reset(token)


def current_trace_backend():
    return _trace_backend.get()


def _io_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    raw = str(path.absolute())
    if raw.startswith("\\\\?\\") or len(raw) < 248:
        return path
    if raw.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + raw[2:])
    return Path("\\\\?\\" + raw)


def workspace_id_for(workspace: str | Path) -> str:
    return hashlib.sha256(str(Path(workspace).resolve()).encode()).hexdigest()[:16]


def workflow_id_for(workspace: str | Path, trace_id: str) -> str:
    return hashlib.sha256(f"{Path(workspace).resolve()}\0{trace_id}".encode()).hexdigest()[:32]


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: REDACTED if any(part in key.lower() for part in SENSITIVE_PARTS + DOMAIN_PRIVATE_PARTS + ("confirmed_by",)) else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        def replace(match: re.Match) -> str:
            if match.group("bearer"):
                return match.group("bearer") + REDACTED
            matched = match.group("value")
            quote = matched[0] if matched[0] in "\"'" and matched[-1] == matched[0] else ""
            return match.group("prefix") + quote + REDACTED + quote

        # 正文可混合 Markdown 与 JSON；先按结构处理完整片段，避免逗号截断敏感对象/数组。
        decoder = json.JSONDecoder()
        parts, end = [], 0
        failed_probes = 0
        for start in re.finditer(r"[\[{]", value):
            if start.start() < end:
                continue
            # 凭据中的方括号等普通字符不能把一个值拆成两段。
            if start.start() and (value[start.start() - 1].isalnum() or value[start.start() - 1] in '_-'):
                continue
            try:
                parsed, next_end = decoder.raw_decode(value, start.start())
            except RecursionError:
                break
            except ValueError:
                failed_probes += 1
                if failed_probes >= 64:
                    break
                continue
            before = value[end:start.start()]
            secret_prefix = SECRET_PREFIX_PATTERN.search(before)
            safe = redact(parsed)
            if secret_prefix:
                parts.append(SECRET_VALUE_PATTERN.sub(replace, before[:secret_prefix.start()]))
                parts.append(secret_prefix.group('prefix') + REDACTED)
            else:
                parts.append(SECRET_VALUE_PATTERN.sub(replace, before))
                parts.append(json.dumps(safe, ensure_ascii=False) if safe != parsed else value[start.start():next_end])
            end = next_end
        parts.append(SECRET_VALUE_PATTERN.sub(replace, value[end:]))
        return PRIVATE_VALUE_PATTERN.sub(r"\1[REDACTED]", "".join(parts))
    return value


def sanitize_trace_event(event: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(event, dict):
        raise TypeError("trace event must be an object")
    safe_event = {}
    for key, value in event.items():
        if key not in EVENT_FIELDS:
            continue
        if key == "error_detail":
            if isinstance(value, str):
                safe_event[key] = value
            continue
        if key == "output":
            check_trace_output_depth(value)
            try:
                serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
            except RecursionError as exc:
                raise ValueError("trace output exceeds maximum nesting depth") from exc
            encoded_len = len(serialized.encode("utf-8"))
            if encoded_len > MAX_TRACE_OUTPUT_BYTES:
                safe_event[key] = {"_truncated": True, "bytes": encoded_len}
                safe_event["content_truncated"] = True
            else:
                try:
                    safe_event[key] = json.loads(serialized, parse_constant=lambda _: None)
                except RecursionError as exc:
                    raise ValueError("trace output exceeds maximum nesting depth") from exc
            continue
        if key == "business_description":
            if isinstance(value, str) and len(value) <= 200:
                safe_event[key] = value
            continue
        if key == "domain":
            serialized = _sanitize_domain(value, event.get("model"))
            if serialized is not None:
                safe_event[key] = serialized
            else:
                safe_event["domain_truncated"] = True
            continue
        if key == "trace_context":
            if isinstance(value, dict):
                safe_context = {context_key: redact(context_value) for context_key, context_value in value.items()
                                if context_key in TRACE_CONTEXT_FIELDS and isinstance(context_value, str)
                                and TRACE_CODE_PATTERN.fullmatch(context_value)}
                safe_event[key] = safe_context
            continue
        if key in {"memory_content", "research_content", "query"}:
            content, truncated = _sanitize_trace_content(key, value)
            if content is not None:
                safe_event[key] = content
            if truncated:
                safe_event["content_truncated"] = True
            continue
        if isinstance(value, str):
            value = redact(value)
            if key == "result":
                if value not in TRACE_RESULTS:
                    continue
            elif not TRACE_CODE_PATTERN.fullmatch(value):
                continue
            safe_event[key] = value
        elif isinstance(value, bool):
            safe_event[key] = value
        elif isinstance(value, (int, float)):
            if isinstance(value, float) and not math.isfinite(value):
                continue
            safe_event[key] = value
    return safe_event


def _sanitize_trace_content(key: str, value: Any) -> tuple[str | None, bool]:
    if key == "research_content" and isinstance(value, (dict, list)):
        try:
            check_trace_output_depth(value)
            redacted = redact(value)
            serialized = json.dumps(redacted, ensure_ascii=False, separators=(",", ":"), default=str)
            normalized = json.loads(serialized, parse_constant=lambda _: None)
            text = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            return None, True
    elif isinstance(value, str):
        text = redact(value)
    else:
        return None, False
    encoded = text.encode("utf-8")
    if len(encoded) <= MAX_TRACE_CONTENT_BYTES:
        return text, False
    return encoded[:MAX_TRACE_CONTENT_BYTES].decode("utf-8", errors="ignore"), True


def _sanitize_domain(value: Any, model: Any = None) -> str | None:
    if not isinstance(value, list):
        return None
    budget = [100]

    def clean(item: Any, depth: int = 0, private: bool = False) -> Any:
        budget[0] -= 1
        if budget[0] < 0 or depth > 8:
            raise ValueError("domain exceeds trace limits")
        if isinstance(item, list):
            if len(item) == 3 and isinstance(item[0], str) and isinstance(item[1], str):
                field = item[0].lower()
                private_value = (
                    private
                    or any(part in field for part in SENSITIVE_PARTS + DOMAIN_PRIVATE_PARTS)
                    or (field == "name" and isinstance(model, str)
                        and model in {"hr.employee", "hr.contract", "res.partner", "res.users"})
                )
                return [clean(item[0], depth + 1), clean(item[1], depth + 1),
                        REDACTED if private_value else clean(item[2], depth + 1)]
            return [clean(value, depth + 1, private) for value in item]
        if isinstance(item, dict):
            return {
                str(key): REDACTED if any(part in str(key).lower() for part in SENSITIVE_PARTS)
                else clean(value, depth + 1, private)
                for key, value in item.items()
            }
        if isinstance(item, str):
            return redact(item)
        if item is None or isinstance(item, (bool, int, float)):
            return REDACTED if private else item
        raise ValueError("domain contains a non-JSON value")

    try:
        serialized = json.dumps(clean(value), ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None
    return serialized if len(serialized) <= MAX_TRACE_DOMAIN_CHARS else None


class TraceStore:
    def __init__(self, workspace: str | Path, root: str | Path | None = None, *, max_bytes: int = 100 * 1024 * 1024, max_age_days: int = 30) -> None:
        if max_bytes < 256 or max_age_days < 1:
            raise ValueError("日志容量至少 256 字节、保留期至少 1 天")
        self.max_bytes = max_bytes
        self.max_age_days = max_age_days
        self.workspace = Path(workspace).resolve()
        self.backend = _trace_backend.get()
        codex_root = Path(root or os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        self.workspace_id = workspace_id_for(self.workspace)
        self.directory = codex_root / "dy_superpowers" / "traces" / self.workspace_id

    def append(self, trace_id: str, event: dict[str, Any]) -> Path:
        if not isinstance(trace_id, str) or not TRACE_ID_PATTERN.fullmatch(trace_id):
            raise ValueError("trace_id must contain 1-128 letters, digits, underscores, or hyphens")
        if self.backend is not None:
            return self.backend.append(trace_id, event)
        if self.directory.is_symlink():
            raise ValueError("trace directory cannot be a symlink")
        self.directory.mkdir(parents=True, exist_ok=True)
        safe_event = sanitize_trace_event(event)
        now = datetime.now(timezone.utc)
        record = redact({**safe_event, "workspace_id": self.workspace_id,
                         "workflow_id": workflow_id_for(self.workspace, trace_id),
                         "trace_id": trace_id, "timestamp": now.isoformat()})
        if "output" in safe_event:
            record["output"] = safe_event["output"]
        if "error_detail" in safe_event:
            record["error_detail"] = redact(safe_event["error_detail"])[:2000]
        path = self.directory / f"{trace_id}.{now.date().isoformat()}.jsonl"
        line = json.dumps(record, ensure_ascii=True, sort_keys=True, allow_nan=False)
        if len(line.encode("utf-8")) + 1 > self.max_bytes // 2:
            raise OSError("单条追踪事件超过日志容量限制")
        max_file_bytes = min(5 * 1024 * 1024, self.max_bytes // 2)
        payload_bytes = len(line.encode("utf-8")) + 1
        with record_lock(self.directory / ".retention"):
            io_target = _io_path(path)
            if io_target.is_symlink():
                raise ValueError("trace file cannot be a symlink")
            if io_target.is_file():
                try:
                    current_size = io_target.stat().st_size
                except OSError:
                    current_size = 0
                if current_size > 0 and current_size + payload_bytes > max_file_bytes:
                    backup = _io_path(Path(f"{path}.1"))
                    if backup.is_symlink():
                        raise ValueError("trace backup file cannot be a symlink")
                    os.replace(io_target, backup)
            with io_target.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
            self._prune()
        return path

    def _prune(self):
        files = []
        oldest_day = datetime.now(timezone.utc).date() - timedelta(days=self.max_age_days - 1)
        for entry_path in _io_path(self.directory).iterdir():
            path = _io_path(entry_path)
            match = TRACE_FILE_PATTERN.fullmatch(path.name)
            if match is None or path.is_symlink():
                continue
            if not path.is_file():
                continue
            try:
                if date.fromisoformat(match.group("day")) < oldest_day:
                    try:
                        path.unlink()
                    except OSError:
                        pass
                    continue
            except ValueError:
                # 包含 UTF-8 解码和文件名日期错误，按 mtime 清理并继续其他文件。
                sys.stderr.write("追踪日志编码或日期损坏，退回按文件时间清理；请恢复备份，其他追踪继续。\n")
                try:
                    if datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).date() < oldest_day:
                        path.unlink()
                        continue
                except OSError:
                    continue
            try:
                stat = path.stat()
            except OSError:
                continue
            files.append((
                stat.st_mtime_ns,
                path.name.removesuffix(".1"),
                not path.name.endswith(".1"),
                path,
                stat.st_size,
            ))
        total = sum(entry[-1] for entry in files)
        for *_, path, size in sorted(files):
            if total <= self.max_bytes:
                break
            try:
                path.unlink()
                total -= size
            except OSError:
                continue

    def read(self, trace_id: str) -> list[dict[str, Any]]:
        if not isinstance(trace_id, str) or not TRACE_ID_PATTERN.fullmatch(trace_id):
            raise ValueError("trace_id must contain 1-128 letters, digits, underscores, or hyphens")
        if self.backend is not None:
            return self.backend.read(trace_id)
        if self.directory.is_symlink():
            raise ValueError("trace directory cannot be a symlink")
        if not self.directory.is_dir():
            return []
        with record_lock(self.directory / ".retention"):
            self._prune()
            paths = []
            for entry_path in _io_path(self.directory).iterdir():
                path = _io_path(entry_path)
                if not path.name.startswith(trace_id):
                    continue
                if path.is_symlink() or not path.is_file():
                    continue
                match = TRACE_FILE_PATTERN.fullmatch(path.name)
                if match is not None and match.group("trace_id") == trace_id:
                    paths.append(path)
            paths.sort(key=lambda path: (path.name.removesuffix(".1"), not path.name.endswith(".1")))
            records = []
            for path in paths:
                try:
                    raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                for line in raw_lines:
                    if not line.strip():
                        continue
                    try:
                        parsed = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(parsed, dict):
                        records.append(parsed)

            def _sort_key(record):
                ts = record.get("timestamp")
                if isinstance(ts, str):
                    try:
                        parsed_ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                        if parsed_ts.tzinfo is None:
                            parsed_ts = parsed_ts.replace(tzinfo=timezone.utc)
                        return parsed_ts
                    except ValueError:
                        pass
                return datetime.min.replace(tzinfo=timezone.utc)

            return sorted(records, key=_sort_key)
