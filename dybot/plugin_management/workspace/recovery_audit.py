"""Compare center backup contents and identify work that needs reconciliation."""

from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256

from sqlalchemy import and_, select, text

# Import ORM modules so the inventory includes every model registered by Alembic.
from dybot.plugin_management.tracing import remote_trace
from dybot.plugin_management.workspace import backup as workspace_backup
from dybot.plugin_management.workspace import restore as workspace_restore
from dybot.tools import catalog
from dybot.wkfbot.drafts import Workflow
from dybot.wkfbot.odoo import ApprovalPublication
from dybot.artifacts import ArtifactIntegrityError, Blob
from dybot.plugin_management.deployments import PluginSelection
from dybot.plugin_management.releases import PluginRelease, PluginReleaseCheck, PluginTestReport
from dybot.plugin_management.project_data.project_memory import MemoryRevision
from dybot.plugin_management.project_data.research_templates import ResearchArtifact
from dybot.runtime.store import Base, Run
from dybot.testbot import cases
from dybot.testbot.batches import Script, WriteSlot
from dybot.testbot.replica_records import ReplicaJob
from dybot.testbot.reports import canonical


def _stable_value(value):
    if isinstance(value, bytes):
        return {"sha256": sha256(value).hexdigest(), "size": len(value)}
    if isinstance(value, memoryview):
        return _stable_value(value.tobytes())
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {key: _stable_value(item) for key, item in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_stable_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError(f"Unsupported recovery inventory value type: {type(value).__name__}")


def _fingerprint_table(db, table, content_columns=None):
    primary_key = list(table.primary_key.columns)
    if not primary_key:
        raise ValueError(f"Cannot fingerprint {table.name} without a primary key")
    content_columns = content_columns or {}
    columns = list(table.columns)
    digest = sha256()
    content_digests = {name: sha256() for name in content_columns}
    count = 0
    for row in db.execute(select(*columns).order_by(*primary_key).execution_options(yield_per=10)):
        identity = [row._mapping[column] for column in primary_key]
        values = []
        for column, raw in zip(columns, row):
            if column.name in content_columns:
                if raw is None:
                    values.append(None)
                    continue
                expected_column = content_columns[column.name]
                encoded = raw.encode("utf-8") if isinstance(raw, str) else raw
                actual = sha256(encoded).hexdigest()
                if expected_column is not None and actual != row._mapping[expected_column]:
                    raise ArtifactIntegrityError(f"{table.name} {identity} failed digest verification")
                values.append({"sha256": actual, "size": len(encoded)})
                content_digests[column.name].update(canonical([identity, actual]).encode("utf-8") + b"\n")
            else:
                values.append(_stable_value(raw))
        digest.update(canonical(values).encode("utf-8") + b"\n")
        count += 1
    result = {"count": count, "sha256": digest.hexdigest()}
    result.update({f"{name}_sha256": value.hexdigest() for name, value in content_digests.items()})
    return result


def _postgres_indexes(db, tables):
    return {
        row.name: {"definition": row.definition, "valid": row.valid, "ready": row.ready}
        for row in db.execute(text("""
            SELECT idx.relname AS name, pg_catalog.pg_get_indexdef(idx.oid) AS definition,
                   metadata.indisvalid AS valid, metadata.indisready AS ready
            FROM pg_catalog.pg_index AS metadata
            JOIN pg_catalog.pg_class AS idx ON idx.oid = metadata.indexrelid
            JOIN pg_catalog.pg_class AS tbl ON tbl.oid = metadata.indrelid
            WHERE pg_catalog.pg_table_is_visible(tbl.oid) AND tbl.relname = ANY(:tables)
            ORDER BY idx.relname
        """), {"tables": sorted(tables)})
    }


def capture_recovery_inventory(engine):
    connection = engine.connect()
    if engine.dialect.name == "postgresql":
        connection = connection.execution_options(isolation_level="REPEATABLE READ")
    with connection as db, db.begin():
        if engine.dialect.name == "postgresql":
            db.execute(text("SET TRANSACTION READ ONLY"))
        schema = list(db.scalars(text("SELECT version_num FROM alembic_version ORDER BY version_num")))
        content_columns = {
            Blob.__table__.name: {"content": Blob.__table__.c.sha256},
            ResearchArtifact.__table__.name: {"content": ResearchArtifact.__table__.c.sha256},
            PluginRelease.__table__.name: {"content": PluginRelease.__table__.c.sha256},
            PluginTestReport.__table__.name: {"junit": None},
            PluginReleaseCheck.__table__.name: {"junit": None},
            MemoryRevision.__table__.name: {"content": MemoryRevision.__table__.c.sha256},
            Script.__table__.name: {"content": Script.__table__.c.digest},
        }
        sections = {
            table.name: _fingerprint_table(db, table, content_columns.get(table.name))
            for table in sorted(Base.metadata.tables.values(), key=lambda item: item.name)
        }
        prepared = ReplicaJob.__table__.alias("prepared")
        reclaim = ReplicaJob.__table__.alias("reclaim")
        confirmed_removal = and_(
            reclaim.c.status == "succeeded",
            reclaim.c.receipt["database_removed"].as_boolean().is_(True),
            reclaim.c.receipt["filestore_removed"].as_boolean().is_(True),
        )
        return {
            "format": 2, "schema": schema, "sections": sections,
            **({"postgres_indexes": _postgres_indexes(db, sections)}
               if engine.dialect.name == "postgresql" else {}),
            "reconcile": {
                "approval_workflows": [dict(row) for row in db.execute(select(
                    Workflow.id, Workflow.environment_id, Workflow.model_name, Workflow.current_revision,
                ).order_by(Workflow.id)).mappings()],
                "approval_publications": [dict(row) for row in db.execute(select(
                    ApprovalPublication.workflow_id, ApprovalPublication.revision,
                    ApprovalPublication.environment_id, ApprovalPublication.model_name,
                    ApprovalPublication.snapshot_id, ApprovalPublication.status,
                ).order_by(ApprovalPublication.workflow_id, ApprovalPublication.revision)).mappings()],
                "plugin_selections": [dict(row) for row in db.execute(select(
                    PluginSelection.binding_id, PluginSelection.release_scope_id,
                    PluginSelection.version, PluginSelection.sequence,
                ).order_by(PluginSelection.binding_id)).mappings()],
                "replica_jobs": [dict(row) for row in db.execute(select(
                    ReplicaJob.id, ReplicaJob.run_id, ReplicaJob.operation, ReplicaJob.release, ReplicaJob.status,
                ).where(ReplicaJob.status.in_(("queued", "running"))).order_by(ReplicaJob.id)).mappings()],
                "replicas_pending_cleanup": [dict(row) for row in db.execute(select(
                    prepared.c.id.label("prepare_job_id"), prepared.c.run_id, Run.environment_id,
                    prepared.c.release, prepared.c.receipt["database"].as_string().label("database"),
                    reclaim.c.id.label("reclaim_job_id"), reclaim.c.status.label("reclaim_status"),
                ).select_from(prepared).join(Run, Run.id == prepared.c.run_id).outerjoin(
                    reclaim, and_(reclaim.c.run_id == prepared.c.run_id, reclaim.c.operation == "reclaim"),
                ).where(
                    prepared.c.operation == "prepare", prepared.c.status == "succeeded",
                    confirmed_removal.is_not(True),
                ).order_by(prepared.c.id)).mappings()],
                "write_slots": [dict(row) for row in db.execute(select(
                    WriteSlot.physical_database, WriteSlot.run_id, Run.environment_id,
                    Run.status, WriteSlot.expires_at,
                ).join(Run, Run.id == WriteSlot.run_id).order_by(WriteSlot.run_id)).mappings()],
                "active_test_leases": [dict(row) for row in db.execute(select(
                    Run.id.label("run_id"), Run.environment_id, Run.status, Run.lease_until,
                ).where(Run.status.in_(("test_running", "test_cancelling"))).order_by(Run.id)).mappings()],
            },
        }


def compare_recovery_inventory(expected, current):
    if not isinstance(expected, dict) or expected.get("format") != current["format"]:
        raise ValueError("Unsupported recovery inventory format")
    expected_sections = expected.get("sections")
    if not isinstance(expected_sections, dict):
        raise ValueError("Recovery inventory is missing its sections")
    differences = [
        name for name in sorted(expected_sections.keys() | current["sections"].keys())
        if expected_sections.get(name) != current["sections"].get(name)
    ]
    if expected.get("schema") != current["schema"]:
        differences.append("schema")
    if expected.get("reconcile") != current["reconcile"]:
        differences.append("reconcile")
    if expected.get("postgres_indexes") != current.get("postgres_indexes"):
        differences.append("postgres_indexes")
    return {"matches": not differences, "differences": differences, "reconcile": current["reconcile"]}
