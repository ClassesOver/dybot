"""Periodic scheduler for Testbot scheduled workflows and optional retention pruning."""

import asyncio
import logging
import math
import os
from time import time

from dybot.testbot.batches import Batches
from dybot.testbot.repositories import Repositories
from dybot.testbot.retention import prune_history

logger = logging.getLogger(__name__)


def scheduler_interval() -> float:
    raw = os.getenv("DYBOT_TESTBOT_SCHEDULER_INTERVAL", "").strip()
    if not raw:
        return 30.0
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("DYBOT_TESTBOT_SCHEDULER_INTERVAL must be a finite number")
    return value


class TestbotScheduler:
    __test__ = False
    def __init__(
        self,
        batches: Batches,
        *,
        poll_interval_seconds: float = 30.0,
        retention_keep_days: int | None = None,
        retention_keep_min_batches: int = 20,
        retention_interval_seconds: int = 86400,
    ):
        if not math.isfinite(poll_interval_seconds) or poll_interval_seconds < 1:
            raise ValueError("poll_interval_seconds must be a finite number at least 1")
        if retention_keep_days is not None and retention_keep_days < 1:
            raise ValueError("retention_keep_days must be positive")
        if retention_keep_min_batches < 1:
            raise ValueError("retention_keep_min_batches must be positive")
        self.batches = batches
        self.repositories = Repositories(batches)
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.retention_keep_days = retention_keep_days
        self.retention_keep_min_batches = retention_keep_min_batches
        self.retention_interval_seconds = max(60, int(retention_interval_seconds))
        self._last_prune_at: int | None = None

    @classmethod
    def from_env(cls, batches: Batches) -> "TestbotScheduler | None":
        interval = scheduler_interval()
        if interval <= 0:
            return None
        raw_days = os.getenv("DYBOT_TESTBOT_RETENTION_DAYS", "").strip()
        parsed_days = int(raw_days) if raw_days else 0
        keep_days = parsed_days if parsed_days > 0 else None
        raw_min = os.getenv("DYBOT_TESTBOT_RETENTION_MIN_BATCHES", "20").strip()
        keep_min = max(1, int(raw_min)) if raw_min else 20
        raw_ret_interval = os.getenv("DYBOT_TESTBOT_RETENTION_INTERVAL", "86400").strip()
        ret_interval = max(60, int(raw_ret_interval)) if raw_ret_interval else 86400
        return cls(
            batches,
            poll_interval_seconds=max(5.0, interval),
            retention_keep_days=keep_days,
            retention_keep_min_batches=keep_min,
            retention_interval_seconds=ret_interval,
        )

    def run_once(self, *, now: int | None = None) -> dict[str, object]:
        current = int(time()) if now is None else int(now)
        swept = self.batches.sweep_expired_leases(now=current)
        dispatched = self.repositories.dispatch_due_schedules(now=current)
        pruned = None
        if self.retention_keep_days is not None and (
            self._last_prune_at is None or (current - self._last_prune_at) >= self.retention_interval_seconds
        ):
            pruned = prune_history(
                self.batches.engine,
                keep_days=self.retention_keep_days,
                keep_min_batches=self.retention_keep_min_batches,
                dry_run=False,
                now=current,
            )
            self._last_prune_at = current
        return {"swept": swept, "dispatched": dispatched, "pruned": pruned, "checked_at": current}

    async def run_forever(self, stop_event: asyncio.Event):
        while not stop_event.is_set():
            try:
                await asyncio.to_thread(self.run_once)
            except Exception:
                logger.exception("Testbot background scheduler tick failed")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.poll_interval_seconds)
            except asyncio.TimeoutError:
                pass
