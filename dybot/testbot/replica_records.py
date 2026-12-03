"""Legacy replica job tables retained for migration, recovery and retention support."""

from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from dybot.runtime.store import Base


class EnvironmentReplicaAgent(Base):
    __tablename__ = "test_environment_replica_agents"

    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"), primary_key=True)
    endpoint: Mapped[str] = mapped_column(String(500))
    token_ref: Mapped[str] = mapped_column(String(128))
    default_release: Mapped[str] = mapped_column(String(120))


class ReplicaJob(Base):
    __tablename__ = "test_replica_jobs"
    __table_args__ = (UniqueConstraint("run_id", "operation"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("test_batch_runs.run_id"))
    operation: Mapped[str] = mapped_column(String(12))
    release: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(12))
    receipt: Mapped[dict | None] = mapped_column(JSON)
    manifest: Mapped[dict | None] = mapped_column(JSON)
    remote_url: Mapped[str | None] = mapped_column(String(500))
