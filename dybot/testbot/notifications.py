"""Deliver sanitized failure and recovery notifications for Testbot CI workflows."""

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import threading
from time import sleep, time
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import BigInteger, cast, func, select, update
from sqlalchemy.orm import Session

from dybot.runtime.store import EnvironmentGrant, Run, User
from dybot.testbot.batches import Batch, BatchRun, TestRepository, TestRunEvent, TestWebhookDelivery, TestWorkflow

logger = logging.getLogger(__name__)
WebhookKind = Literal["webhook", "wecom", "feishu", "dingtalk"]
RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


FORBIDDEN_WEBHOOK_SECRET_PREFIXES = (
    "DYBOT_", "DY_", "PYTHON", "PYTEST_", "LD_", "DYLD_",
    "NODE_", "PLAYWRIGHT_", "UV_", "PIP_", "SSL_", "REQUESTS_", "CURL_",
    "AWS_", "GITHUB_",
)
FORBIDDEN_WEBHOOK_SECRET_REFS = frozenset({
    "DATABASE_URL", "SECRET_KEY", "PATH", "HOME", "USERPROFILE",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
})


def is_allowed_webhook_secret_ref(secret_ref: str | None) -> bool:
    if not isinstance(secret_ref, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", secret_ref):
        return False
    upper = secret_ref.upper()
    if upper in FORBIDDEN_WEBHOOK_SECRET_REFS or upper.startswith(FORBIDDEN_WEBHOOK_SECRET_PREFIXES):
        return False
    return True


def validate_webhook_url(value: str) -> str:
    parsed = urlsplit(value)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Use a credential-free HTTPS notification webhook URL") from exc
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.fragment or any(ch.isspace() for ch in value)):
        raise ValueError("Use a credential-free HTTPS notification webhook URL")
    return value


class WebhookSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    url: str = Field(min_length=8, max_length=500)
    kind: WebhookKind = "webhook"
    secret_ref: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        return validate_webhook_url(value)

    @field_validator("secret_ref")
    @classmethod
    def check_secret_ref(cls, value: str | None) -> str | None:
        if value is not None and not is_allowed_webhook_secret_ref(value):
            raise ValueError("secret_ref cannot reference reserved or system environment variables")
        return value


def _batch_conclusion(runs: list[Run]) -> tuple[str, int, int]:
    total = len(runs)
    passed = sum(r.result is not None and r.result.get("result") == "passed" for r in runs)
    cancelled = sum(r.result is not None and r.result.get("result") == "cancelled" for r in runs)
    if any(r.status == "reconciling" for r in runs):
        return "reconciling", passed, total
    if any(r.status != "finished" for r in runs):
        return "pending", passed, total
    if total > 0 and passed == total:
        return "passed", passed, total
    if cancelled and passed + cancelled == total:
        return "cancelled", passed, total
    return "not_passed", passed, total


def format_notification_body(kind: WebhookKind, payload: dict) -> bytes:
    if kind == "webhook":
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if payload["event"] == "workflow_test":
        summary = (
            f"[TestBot CI] 【连通性测试】 工作流「{payload['workflow_name']}」\n"
            f"环境：{', '.join(payload['environments'])} · 告警通道配置正常"
        )
    elif payload["event"] == "workflow_reconciling":
        summary = (
            f"[TestBot CI] 【待人工对账】 工作流「{payload['workflow_name']}」\n"
            f"批次：{payload['batch_id']}\n"
            f"写槽租约过期或失联，请管理员核对并清理目标库数据后在线解封 · 环境：{', '.join(payload['environments'])}"
        )
    else:
        label = "【已恢复】" if payload["event"] == "workflow_recovered" else "【未通过】"
        summary = (
            f"[TestBot CI] {label} 工作流「{payload['workflow_name']}」\n"
            f"批次：{payload['batch_id']}\n"
            f"通过：{payload['passed_runs']}/{payload['total_runs']} · 环境：{', '.join(payload['environments'])}"
        )
    if kind == "feishu":
        return json.dumps({"msg_type": "text", "content": {"text": summary}}, ensure_ascii=False).encode("utf-8")
    return json.dumps({"msgtype": "text", "text": {"content": summary}}, ensure_ascii=False).encode("utf-8")


def _host_allowlisted_private(hostname: str) -> bool:
    raw = os.getenv("DYBOT_WEBHOOK_ALLOW_PRIVATE_HOSTS", "").strip()
    if not raw:
        return False
    host = hostname.lower().rstrip(".")
    for entry in raw.split(","):
        rule = entry.strip().lower().rstrip(".")
        if not rule:
            continue
        if rule.startswith(".") and host.endswith(rule):
            return True
        if host == rule:
            return True
    return False


def assert_safe_webhook_destination(url: str, *, resolver=None) -> None:
    parsed = urlsplit(validate_webhook_url(url))
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("Webhook hostname is required")
    allow_private = _host_allowlisted_private(hostname)
    if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(".localhost"):
        raise ValueError("Webhook target resolves to a blocked loopback host")

    def _check_ip(ip_str: str):
        addr = ipaddress.ip_address(ip_str)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified or addr.is_reserved:
            raise ValueError("Webhook target resolves to a blocked network address")
        if addr.is_private and not allow_private:
            raise ValueError("Webhook target resolves to a private network address")

    try:
        _check_ip(hostname)
        return
    except ValueError as exc:
        if "blocked" in str(exc) or "private" in str(exc):
            raise

    resolve = resolver or (lambda h, p: socket.getaddrinfo(h, p, type=socket.SOCK_STREAM))
    port = parsed.port or 443
    try:
        infos = resolve(hostname, port)
    except OSError as exc:
        raise ValueError("Webhook hostname could not be resolved") from exc
    if not infos:
        raise ValueError("Webhook hostname could not be resolved")
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            _check_ip(sockaddr[0])


def default_webhook_sender(url: str, body: bytes, headers: dict[str, str]):
    assert_safe_webhook_destination(url)
    with httpx.Client(timeout=10, verify=ssl.create_default_context(), trust_env=False) as client:
        response = client.post(url, content=body, headers=headers)
        response.raise_for_status()
        return response.status_code


def _build_headers(body: bytes, secret_ref: str | None) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if secret_ref and is_allowed_webhook_secret_ref(secret_ref):
        secret = os.getenv(secret_ref, "")
        if secret:
            sig = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
            headers["X-Dybot-Signature-256"] = f"sha256={sig}"
    return headers


def _deliver_with_retries(
    engine,
    *,
    workflow_id: str,
    batch_id: str | None,
    event: str,
    kind: WebhookKind,
    url: str,
    body: bytes,
    headers: dict[str, str],
    sender,
    max_attempts: int = 3,
    retry_delays: tuple[float, ...] = (0.5, 1.5),
) -> dict:
    started_at = int(time())
    attempts = 0
    http_status: int | None = None
    error_message: str | None = None
    delivered_at: int | None = None

    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        try:
            result = sender(url, body, headers)
            http_status = int(result) if isinstance(result, int) else 200
            delivered_at = int(time())
            error_message = None
            break
        except httpx.HTTPStatusError as exc:
            http_status = exc.response.status_code
            error_message = f"HTTP {http_status}"
            if http_status not in RETRYABLE_STATUS or attempt >= max_attempts:
                break
        except ValueError as exc:
            error_message = f"{type(exc).__name__}: {str(exc)}"[:240]
            break
        except Exception as exc:
            error_message = f"{type(exc).__name__}: {str(exc)}"[:240]
            if attempt >= max_attempts:
                break
        delay = retry_delays[min(attempt - 1, len(retry_delays) - 1)] if retry_delays else 0
        if delay > 0:
            sleep(delay)

    status = "delivered" if delivered_at is not None else "failed"
    if status == "failed":
        logger.warning("Testbot CI webhook delivery failed for workflow %s batch %s after %d attempts (%s)",
                       workflow_id, batch_id, attempts, error_message)
    row = TestWebhookDelivery(
        id=uuid4().hex,
        workflow_id=workflow_id,
        batch_id=batch_id,
        event=event,
        webhook_kind=kind,
        attempts=attempts,
        status=status,
        http_status=http_status,
        error=error_message,
        created_at=started_at,
        delivered_at=delivered_at,
    )
    public = row.public()
    try:
        with Session(engine) as db, db.begin():
            db.add(row)
        return public
    except Exception:
        logger.warning("Could not persist Testbot webhook delivery audit row for workflow %s", workflow_id)
        return public


def notify_workflow_batch_if_needed(engine, batch_id: str, *, sender=None, async_delivery: bool = True) -> dict | None:
    """Send at-most-once sanitized notification when a workflow batch fails or recovers from failure."""
    use_async = async_delivery and sender is None and os.getenv("DYBOT_SYNC_WEBHOOKS", "") != "1"
    send = sender or default_webhook_sender
    with Session(engine) as db, db.begin():
        batch = db.get(Batch, batch_id)
        if batch is None or batch.workflow_id is None:
            return None
        previous_notified = batch.notified_conclusion
        if previous_notified is not None and previous_notified != "workflow_reconciling":
            return None
        workflow = db.get(TestWorkflow, batch.workflow_id)
        if workflow is None or not workflow.webhook_url:
            return None
        runs = db.scalars(
            select(Run).join(BatchRun, BatchRun.run_id == Run.id).where(BatchRun.batch_id == batch.id)
        ).all()
        if not runs:
            return None
        has_reconciling = any(r.status == "reconciling" for r in runs)
        if not has_reconciling and any(r.status != "finished" for r in runs):
            return None
        conclusion, passed_count, total_count = _batch_conclusion(runs)
        event = None
        if conclusion == "reconciling":
            event = "workflow_reconciling"
        elif conclusion == "not_passed":
            event = "workflow_failed"
        elif conclusion == "passed":
            submitted_at = func.coalesce(
                func.min(TestRunEvent.occurred_at_ms), cast(func.min(Run.created_at), BigInteger) * 1000,
            )
            latest_finished_ids = db.scalars(
                select(Batch.id)
                .join(BatchRun, BatchRun.batch_id == Batch.id)
                .join(Run, Run.id == BatchRun.run_id)
                .outerjoin(TestRunEvent, (TestRunEvent.run_id == Run.id) & (TestRunEvent.kind == "run_created"))
                .where(Batch.workflow_id == workflow.id)
                .group_by(Batch.id)
                .having(func.sum(sa_not_finished(Run)) == 0)
                .order_by(submitted_at.desc(), Batch.id.desc())
                .limit(2)
            ).all()
            if len(latest_finished_ids) == 2 and latest_finished_ids[0] == batch.id:
                prev_runs = db.scalars(
                    select(Run).join(BatchRun, BatchRun.run_id == Run.id)
                    .where(BatchRun.batch_id == latest_finished_ids[1])
                ).all()
                prev_conclusion, _, _ = _batch_conclusion(prev_runs)
                if prev_conclusion == "not_passed":
                    event = "workflow_recovered"
        if previous_notified == "workflow_reconciling" and event == "workflow_reconciling":
            return None
        marker = event or "skipped"
        expected_prev = (
            Batch.notified_conclusion.is_(None)
            if previous_notified is None
            else Batch.notified_conclusion == previous_notified
        )
        claimed = db.scalar(
            update(Batch)
            .where(Batch.id == batch.id, expected_prev)
            .values(notified_conclusion=marker)
            .returning(Batch.id)
        )
        if claimed is None or event is None:
            return None
        kind: WebhookKind = (workflow.webhook_kind or "webhook")  # type: ignore[assignment]
        url = workflow.webhook_url
        secret_ref = workflow.webhook_secret_ref
        workflow_id = workflow.id
        payload = {
            "event": event,
            "workflow_id": workflow.id,
            "workflow_name": workflow.name,
            "workflow_revision": batch.workflow_revision or 1,
            "batch_id": batch.id,
            "conclusion": conclusion,
            "passed_runs": passed_count,
            "total_runs": total_count,
            "environments": sorted({r.environment_id for r in runs}),
        }
    body = format_notification_body(kind, payload)
    headers = _build_headers(body, secret_ref)
    retry_delays = (0.0,) if sender is not None else (0.5, 1.5)
    kwargs = dict(
        workflow_id=workflow_id,
        batch_id=batch_id,
        event=event,
        kind=kind,
        url=url,
        body=body,
        headers=headers,
        sender=send,
        retry_delays=retry_delays,
    )
    if use_async:
        thread = threading.Thread(
            target=_deliver_with_retries, args=(engine,), kwargs=kwargs, daemon=True,
            name=f"testbot-webhook-{batch_id[:8]}",
        )
        thread.start()
    else:
        _deliver_with_retries(engine, **kwargs)
    return payload


def _authorized_workflow(db, username: str, workflow_id: str, bound_environment: str | None, *, require_edit: bool = False):
    row = db.execute(
        select(TestWorkflow, TestRepository, EnvironmentGrant.test_case_edit)
        .join(TestRepository, TestRepository.id == TestWorkflow.repository_id)
        .join(EnvironmentGrant, EnvironmentGrant.environment_id == TestRepository.environment_id)
        .join(User, User.username == EnvironmentGrant.username)
        .where(
            TestWorkflow.id == workflow_id,
            EnvironmentGrant.username == username,
            User.active.is_(True),
        )
    ).one_or_none()
    if row is None:
        return None
    workflow, repo, can_edit = row
    if bound_environment is not None and repo.environment_id != bound_environment:
        return None
    if require_edit and not can_edit:
        raise PermissionError("Test case editing permission required")
    return workflow, repo


def send_test_webhook(engine, username: str, workflow_id: str, bound_environment: str | None = None, *, sender=None) -> dict | None:
    with Session(engine) as db:
        auth = _authorized_workflow(db, username, workflow_id, bound_environment, require_edit=True)
        if auth is None:
            return None
        workflow, repo = auth
        if not workflow.webhook_url:
            raise ValueError("Workflow has no webhook configured")
        kind: WebhookKind = (workflow.webhook_kind or "webhook")  # type: ignore[assignment]
        url = workflow.webhook_url
        secret_ref = workflow.webhook_secret_ref
        payload = {
            "event": "workflow_test",
            "workflow_id": workflow.id,
            "workflow_name": workflow.name,
            "workflow_revision": workflow.revision,
            "batch_id": None,
            "environments": [repo.environment_id],
        }
    body = format_notification_body(kind, payload)
    headers = _build_headers(body, secret_ref)
    return _deliver_with_retries(
        engine,
        workflow_id=workflow_id,
        batch_id=None,
        event="workflow_test",
        kind=kind,
        url=url,
        body=body,
        headers=headers,
        sender=sender or default_webhook_sender,
        max_attempts=2,
        retry_delays=(0.0,) if sender is not None else (0.5,),
    )


def list_webhook_deliveries(engine, username: str, workflow_id: str, bound_environment: str | None = None, *, limit: int = 20) -> list[dict] | None:
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    with Session(engine) as db:
        auth = _authorized_workflow(db, username, workflow_id, bound_environment, require_edit=False)
        if auth is None:
            return None
        rows = db.scalars(
            select(TestWebhookDelivery)
            .where(TestWebhookDelivery.workflow_id == workflow_id)
            .order_by(TestWebhookDelivery.created_at.desc(), TestWebhookDelivery.id.desc())
            .limit(limit)
        ).all()
        return [row.public() for row in rows]


def sa_not_finished(run_model):
    from sqlalchemy import case
    return case((run_model.status == "finished", 0), else_=1)
