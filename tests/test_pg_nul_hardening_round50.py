"""Regression tests for Round 50 PostgreSQL NUL hardening across runner, MCP, and project memory."""

from threading import Lock
from time import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from dybot.project_data.project_memory import ProjectMemory
from dybot.runtime.runner import _make_log_flusher
from dybot.runtime.store import Run
from dybot.testbot.batches import Batches, TestRunLogChunk
from dybot.tools.catalog import Binding, Catalog, Category, MCPCallLog, Service
from dybot.tools.mcp_collection import CollectionRequest
from dybot.tools.mcp_proxy import MCPProxy


def test_live_log_flusher_sanitizes_nul_bytes_without_stalling(migrated_store):
    store = migrated_store
    user = f"log_u_{uuid4().hex[:8]}"
    env_id = f"log-env-{uuid4().hex[:8]}"
    store.add_user(user, "password123456")
    store.add_environment(env_id, "Log Env", "https://odoo.example", "db1", "admin", "secret")

    batches = Batches(store.engine)
    run_id = uuid4().hex
    attempt_id = uuid4().hex
    with Session(store.engine) as db, db.begin():
        db.add(Run(
            id=run_id, environment_id=env_id, username=user,
            request_id=f"log-nul-{run_id[:8]}", status="test_running", created_at=int(time()),
        ))

    log = bytearray(b"line1\x00with-nul\n")
    lock = Lock()
    claim = SimpleNamespace(run_id=run_id, attempt_id=attempt_id)
    flusher = _make_log_flusher(batches, claim, log, lock)
    flusher()
    log.extend(b"line2-clean-output\n")
    flusher(final=True)

    with Session(store.engine) as db:
        chunks = (
            db.query(TestRunLogChunk)
            .filter_by(run_id=run_id)
            .order_by(TestRunLogChunk.sequence)
            .all()
        )
    assert len(chunks) == 2
    assert chunks[0].content == "line1\ufffdwith-nul\n"
    assert chunks[1].content == "line2-clean-output\n"


def test_append_run_log_directly_sanitizes_nul(migrated_store):
    store = migrated_store
    user = f"log_d_{uuid4().hex[:8]}"
    env_id = f"log-denv-{uuid4().hex[:8]}"
    store.add_user(user, "password123456")
    store.add_environment(env_id, "Log Direct Env", "https://odoo.example", "db1", "admin", "secret")

    batches = Batches(store.engine)
    run_id = uuid4().hex
    attempt_id = uuid4().hex
    with Session(store.engine) as db, db.begin():
        db.add(Run(
            id=run_id, environment_id=env_id, username=user,
            request_id=f"log-direct-{run_id[:8]}", status="test_running", created_at=int(time()),
        ))

    res = batches.append_run_log(run_id, attempt_id, 1, "abc\x00def")
    assert res["accepted"] is True
    with Session(store.engine) as db:
        chunk = db.query(TestRunLogChunk).filter_by(run_id=run_id, sequence=1).one()
    assert chunk.content == "abc\ufffddef"


@pytest.mark.parametrize("kwargs", [
    {"binding_id": "b1\x00bad", "expected_revision": 1, "tool": "t1", "request_id": "req-1"},
    {"binding_id": "b1", "expected_revision": 1, "tool": "t1", "request_id": "req\x00bad"},
    {"binding_id": "b1", "expected_revision": 1, "tool": "t\x001", "request_id": "req-1"},
    {"binding_id": "b1", "expected_revision": 1, "resource_uri": "dybot://r\x001", "request_id": "req-1"},
])
def test_collection_request_rejects_nul_bytes(kwargs):
    with pytest.raises(ValidationError, match="NUL"):
        CollectionRequest(**kwargs)


def test_mcp_proxy_and_catalog_record_call_sanitize_nul(migrated_store):
    store = migrated_store
    user = f"mcp_u_{uuid4().hex[:8]}"
    env_id = f"mcp-env-{uuid4().hex[:8]}"
    store.add_user(user, "password123456")
    store.add_environment(env_id, "MCP Env", "https://odoo.example", "db1", "admin", "secret")

    method, tool = MCPProxy._rpc_metadata(
        b'{"method": "tools/call\\u0000", "params": {"name": "bad\\u0000tool"}}'
    )
    assert method == "tools/call"
    assert tool is None  # method didn't literally equal "tools/call"

    method2, tool2 = MCPProxy._rpc_metadata(
        b'{"method": "tools/call", "params": {"name": "bad\\u0000tool"}}'
    )
    assert method2 == "tools/call"
    assert tool2 == "badtool"

    catalog = Catalog(store.engine)
    cat_id = f"cat-{uuid4().hex[:12]}"
    service_id = f"svc-{uuid4().hex[:12]}"
    binding_id = f"b-{uuid4().hex[:12]}"
    with Session(store.engine) as db, db.begin():
        db.add(Category(id=cat_id, name="Test Cat", position=1))
        db.flush()
        db.add(Service(id=service_id, category_id=cat_id, name="Test Svc", source="builtin"))
        db.flush()
        db.add(Binding(id=binding_id, service_id=service_id, environment_id=env_id, revision=1, enabled=True))
    real_binding = SimpleNamespace(
        id=binding_id, revision=1, environment_id=env_id, service_id=service_id,
    )
    catalog.record_call(
        binding=real_binding, username=user, http_method="POST\x00",
        rpc_method="tools/call\x00", tool_name="bad\x00tool", status_code=200, duration_ms=5,
    )
    with Session(store.engine) as db:
        row = db.query(MCPCallLog).filter_by(binding_id=binding_id).one()
    assert row.http_method == "POST"
    assert row.rpc_method == "tools/call"
    assert row.tool_name == "badtool"


def test_project_memory_register_file_rejects_nul_scope_id(migrated_store):
    memory = ProjectMemory(migrated_store.engine)
    with pytest.raises(ValueError, match="Unknown data scope"):
        memory.register_file("scope\x00bad", "notes.md")
