"""Structured log flow for one effect-check attempt.

Flow records carry unbounded-cardinality check identity and observed execution
state: queued/admitted/started transitions, execution stage and coalesced
backend-output progress, explicit check outcome, and dispatcher settlement.
Aggregate lane gauges stay in Prometheus; per-item flow records do not copy
lane capacity, active, backlog, or age values.
"""

from __future__ import annotations

import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Coalesce noisy backend output into periodic per-check progress events. The
# first observed output emits immediately so even one progress line is visible
# before a check blocks.
PROGRESS_LOG_INTERVAL = 1.0
PROGRESS_LOG_LINES = 64
PROGRESS_LOG_BYTES = 64 * 1024


@dataclass
class CheckFlow:
    """Identity and elapsed state for one effect-check work item."""

    work_id: int | None
    build_id: int | None
    check: str
    pattern: str | None
    started_at: float = field(default_factory=time.monotonic)
    _stage: str | None = field(init=False, default=None)
    _output_lines: int = field(init=False, default=0)
    _output_bytes: int = field(init=False, default=0)
    _pending_lines: int = field(init=False, default=0)
    _pending_bytes: int = field(init=False, default=0)
    _emitted_progress: bool = field(init=False, default=False)
    _last_progress_at: float = field(init=False, default=0.0)

    def fields(self) -> dict[str, Any]:
        return {
            "work_id": self.work_id,
            "build_id": self.build_id,
            "check": self.check,
            "pattern": self.pattern,
        }

    def log(self, message: str, **extra: Any) -> None:
        logger.info(message, extra={**self.fields(), **extra})

    def stage(self, stage: str) -> None:
        """Record a meaningful execution-stage transition once."""
        if stage == self._stage:
            return
        self._stage = stage
        self.log(
            "effect check stage",
            stage=stage,
            elapsed_seconds=round(max(0.0, time.monotonic() - self.started_at), 3),
        )

    def _emit_progress(self, now: float) -> None:
        self.log(
            "effect check progress",
            stage=self._stage,
            output_lines=self._pending_lines,
            output_bytes=self._pending_bytes,
            total_output_lines=self._output_lines,
            total_output_bytes=self._output_bytes,
            elapsed_seconds=round(max(0.0, now - self.started_at), 3),
        )
        self._pending_lines = 0
        self._pending_bytes = 0
        self._last_progress_at = now
        self._emitted_progress = True

    def flush_progress(self) -> None:
        """Emit any coalesced final progress chunk before the outcome."""
        if self._pending_lines <= 0 and self._pending_bytes <= 0:
            return
        self._emit_progress(time.monotonic())

    def observe_output(self, data: bytes) -> None:
        """Coalesce observed backend output into an item progress event."""
        if not data:
            return
        now = time.monotonic()
        lines = data.count(b"\n") or 1
        self._output_lines += lines
        self._output_bytes += len(data)
        self._pending_lines += lines
        self._pending_bytes += len(data)
        if (
            not self._emitted_progress
            or self._pending_lines >= PROGRESS_LOG_LINES
            or self._pending_bytes >= PROGRESS_LOG_BYTES
            or now - self._last_progress_at >= PROGRESS_LOG_INTERVAL
        ):
            self._emit_progress(now)

    def outcome(
        self,
        outcome: str,
        *,
        duration_seconds: float | None = None,
        **extra: Any,
    ) -> None:
        self.flush_progress()
        duration = (
            max(0.0, time.monotonic() - self.started_at)
            if duration_seconds is None
            else duration_seconds
        )
        self.log(
            "effect check outcome",
            outcome=outcome,
            duration_seconds=round(duration, 3),
            **extra,
        )


_current_check_flow: ContextVar[CheckFlow | None] = ContextVar(
    "check_flow", default=None
)


def current_check_flow() -> CheckFlow | None:
    return _current_check_flow.get()


def bind_check_flow(flow: CheckFlow | None) -> Any:
    return _current_check_flow.set(flow)


def reset_check_flow(token: Any) -> None:
    _current_check_flow.reset(token)


def check_flow_fields(flow: CheckFlow | None) -> dict[str, Any]:
    """Fields for service/runner logs, empty for non-check work."""
    return flow.fields() if flow is not None else {}
