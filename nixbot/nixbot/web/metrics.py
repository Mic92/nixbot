"""Prometheus /metrics endpoint.

Unauthenticated by design. Never labeled by repository, project or check name.
Configured lane regexes are deliberately public; table-derived values are
aggregated by bounded status/state labels.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import APIRouter
from fastapi.responses import PlainTextResponse

from ..db_gen import web as gen  # noqa: TID252
from ..sql_util import expect  # noqa: TID252

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    import asyncpg

    from ..service import EffectCheckLane, EffectCheckLanes  # noqa: TID252

Sample = tuple["Mapping[str, str]", float]


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class _Gauges:
    # Everything here is a gauge: status transitions and retention
    # cleanup shrink the table-derived values, so they are not counters.
    def __init__(self) -> None:
        self.lines: list[str] = []

    def add(self, name: str, help_: str, samples: Iterable[Sample]) -> None:
        self.lines.append(f"# HELP nixbot_{name} {help_}")
        self.lines.append(f"# TYPE nixbot_{name} gauge")
        for labels, value in samples:
            sel = ",".join(f'{k}="{_escape_label(v)}"' for k, v in labels.items())
            self.lines.append(
                f"nixbot_{name}{{{sel}}} {value}" if sel else f"nixbot_{name} {value}"
            )

    def one(self, name: str, help_: str, value: float) -> None:
        self.add(name, help_, [({}, value)])


@dataclass
class _Backlog:
    count: int = 0
    oldest: float = 0

    def add(self, count: int, age: float) -> None:
        self.count += count
        self.oldest = max(self.oldest, age)


def _lane_stall_metrics(g: _Gauges, configured: Mapping[str, EffectCheckLane]) -> None:
    g.add(
        "effect_check_lane_oldest_active_age_seconds",
        "Elapsed execution time of the oldest check running in this process.",
        [
            ({"pattern": pattern}, lane.oldest_active_age_seconds)
            for pattern, lane in configured.items()
        ],
    )
    g.add(
        "effect_check_lane_saturated",
        "Whether all configured admission slots are held.",
        [
            ({"pattern": pattern}, int(lane.active >= lane.concurrency))
            for pattern, lane in configured.items()
        ],
    )
    g.add(
        "effect_check_lane_available_slots",
        "Admission slots available in this process.",
        [
            ({"pattern": pattern}, max(0, lane.concurrency - lane.active))
            for pattern, lane in configured.items()
        ],
    )
    g.add(
        "effect_check_lane_last_completed_timestamp_seconds",
        "Unix time of the last finished check attempt, excluding cancellation; zero before any completion.",
        [
            ({"pattern": pattern}, lane.last_completed_timestamp)
            for pattern, lane in configured.items()
        ],
    )


def _lane_metrics(
    g: _Gauges,
    lanes: EffectCheckLanes | None,
    rows: Iterable[gen.MetricsEffectCheckWorkRow],
) -> None:
    # Identical patterns shadow later entries. Emit only the reachable first
    # lane, avoiding duplicate Prometheus label sets with conflicting widths.
    configured: dict[str, EffectCheckLane] = {}
    for lane in lanes.lanes if lanes is not None else []:
        configured.setdefault(lane.pattern.pattern, lane)
    pending = {pattern: _Backlog() for pattern in configured}
    unmatched = _Backlog()
    work = {status: _Backlog() for status in ("pending", "running")}
    for row in rows:
        work[row.status].add(row.count, row.age)
        if row.status == "pending":
            assigned = lanes.for_name(row.name) if lanes is not None else None
            backlog = (
                unmatched if assigned is None else pending[assigned.pattern.pattern]
            )
            backlog.add(row.count, row.age)
    g.add(
        "effect_check_lane_capacity",
        "Configured effect-check admission slots per lane.",
        [
            ({"pattern": pattern}, lane.concurrency)
            for pattern, lane in configured.items()
        ],
    )
    g.add(
        "effect_check_lane_active",
        "Process-local effect-check lane slots currently held.",
        [({"pattern": pattern}, lane.active) for pattern, lane in configured.items()],
    )
    _lane_stall_metrics(g, configured)
    g.one(
        "effect_check_configured_lanes",
        "Raw configured lane entries, including exact duplicates and shadowed entries.",
        len(lanes.lanes) if lanes is not None else 0,
    )
    g.add(
        "effect_check_lane_pending",
        "Pending effect checks assigned to each first-matching lane.",
        [({"pattern": pattern}, b.count) for pattern, b in pending.items()],
    )
    g.add(
        "effect_check_lane_oldest_pending_age_seconds",
        "Age of the oldest pending check assigned to each first-matching lane.",
        [({"pattern": pattern}, b.oldest) for pattern, b in pending.items()],
    )
    g.one(
        "effect_check_unmatched_pending",
        "Pending checks without a matching lane.",
        unmatched.count,
    )
    g.one(
        "effect_check_unmatched_oldest_pending_age_seconds",
        "Age of the oldest pending check without a matching lane.",
        unmatched.oldest,
    )
    g.add(
        "effect_check_work_queue",
        "Effect-check dispatcher work items by status, excluding effect runs.",
        [({"status": status}, b.count) for status, b in work.items()],
    )
    g.add(
        "effect_check_work_queue_oldest_age_seconds",
        "Age of the oldest effect-check dispatcher work item by status.",
        [({"status": status}, b.oldest) for status, b in work.items()],
    )


def _lane_ready_metrics(
    g: _Gauges,
    lanes: EffectCheckLanes | None,
    rows: Iterable[gen.MetricsEffectCheckReadyWorkRow],
) -> None:
    ready = (
        {lane.pattern.pattern: _Backlog() for lane in lanes.lanes}
        if lanes is not None
        else {}
    )
    for row in rows:
        assigned = lanes.for_name(row.name) if lanes is not None else None
        if assigned is not None:
            ready[assigned.pattern.pattern].add(row.count, row.age)
    g.add(
        "effect_check_lane_ready_pending",
        "Currently claimable checks before lane admission, excluding current due/FIFO holds.",
        [({"pattern": pattern}, b.count) for pattern, b in ready.items()],
    )
    g.add(
        "effect_check_lane_oldest_ready_pending_age_seconds",
        "Oldest ready backlog age since enqueue or due time, not measured lane-only wait.",
        [({"pattern": pattern}, b.oldest) for pattern, b in ready.items()],
    )


async def render_metrics(
    pool: asyncpg.Pool, lanes: EffectCheckLanes | None = None
) -> str:
    g = _Gauges()

    g.add(
        "builds",
        "Builds by final status.",
        [({"status": r.status}, r.count) for r in await gen.metrics_build_counts(pool)],
    )
    g.add(
        "attributes",
        "Attribute results by status.",
        [
            ({"status": r.status}, r.count)
            for r in await gen.metrics_attribute_counts(pool)
        ],
    )
    g.one(
        "queue_depth",
        "Builds pending or running.",
        expect(await gen.metrics_queue_depth(pool)),
    )
    g.one(
        "builds_oldest_active_age_seconds",
        "Age of the oldest pending or running build.",
        expect(await gen.metrics_build_oldest_active(pool)),
    )

    duration = expect(await gen.metrics_build_duration(pool))
    g.one(
        "build_duration_seconds_sum",
        "Total wall time of finished builds.",
        duration.total,
    )
    g.one(
        "build_duration_seconds_count",
        "Finished builds with a duration.",
        duration.count,
    )
    eval_duration = expect(await gen.metrics_eval_duration(pool))
    g.one(
        "eval_duration_seconds_sum",
        "Total nix-eval-jobs run time.",
        eval_duration.total,
    )
    g.one(
        "eval_duration_seconds_count",
        "Builds with an eval duration.",
        eval_duration.count,
    )

    projects = expect(await gen.metrics_projects(pool))
    g.add(
        "projects",
        "Projects known/enabled.",
        [
            ({"state": "enabled"}, projects.enabled),
            ({"state": "total"}, projects.total),
        ],
    )

    g.add(
        "work_queue",
        "Dispatcher work items by kind and status.",
        [
            ({"kind": w.kind, "status": w.status}, w.count)
            for w in await gen.metrics_work_queue_counts(pool)
        ],
    )
    g.add(
        "work_queue_oldest_age_seconds",
        "Age of the oldest pending or running work item.",
        [
            ({"kind": w.kind, "status": w.status}, w.age)
            for w in await gen.metrics_work_queue_oldest(pool)
        ],
    )

    _lane_metrics(g, lanes, await gen.metrics_effect_check_work(pool))
    ready_rows = (
        await gen.metrics_effect_check_ready_work(pool)
        if lanes is not None and lanes.lanes
        else []
    )
    _lane_ready_metrics(g, lanes, ready_rows)

    g.add(
        "effects",
        "Effect runs by owner and status.",
        [
            ({"owner": e.owner, "status": e.status}, e.count)
            for e in await gen.metrics_effect_counts(pool)
        ],
    )
    g.add(
        "effects_oldest_running_age_seconds",
        "Age of the longest pending or running effect.",
        [
            ({"owner": e.owner}, e.age)
            for e in await gen.metrics_effect_oldest_running(pool)
        ],
    )
    g.add(
        "effect_checks",
        "Effect-check records by status, excluding effect runs.",
        [
            ({"status": r.status}, r.count)
            for r in await gen.metrics_effect_check_counts(pool)
        ],
    )
    g.one(
        "effect_checks_oldest_running_age_seconds",
        "Compatibility name for the oldest pending or running check record age.",
        expect(await gen.metrics_effect_check_oldest_running(pool)),
    )
    check_ages = expect(await gen.metrics_effect_check_ages(pool))
    g.one(
        "effect_checks_oldest_active_age_seconds",
        "Age of the oldest running check record, excluding pending checks and effect runs.",
        check_ages.active_age,
    )
    g.one(
        "effect_checks_oldest_pending_age_seconds",
        "Age of the oldest pending check record, excluding running checks and effect runs.",
        check_ages.pending_age,
    )
    sched = expect(await gen.metrics_schedule_lag(pool))
    if sched.schedules:
        g.one(
            "scheduled_effect_lag_seconds",
            "Time since any scheduled effect last ran.",
            sched.lag,
        )

    uploads = await gen.metrics_upload_queue(pool)
    g.add(
        "upload_queue_depth",
        "Store paths waiting for a binary-cache push.",
        [({"uploader": u.uploader}, u.depth) for u in uploads],
    )
    g.add(
        "upload_queue_retrying",
        "Queued paths whose push failed at least once.",
        [({"uploader": u.uploader}, u.retrying) for u in uploads],
    )
    g.add(
        "upload_queue_oldest_age_seconds",
        "Age of the oldest queued path.",
        [({"uploader": u.uploader}, u.oldest_age) for u in uploads],
    )

    return "\n".join(g.lines) + "\n"


# /metrics is unauthenticated: without a cache anyone could run the
# full-table aggregations in a loop.
CACHE_TTL = 15.0


def create_metrics_router(
    pool: asyncpg.Pool, *, lanes: Callable[[], EffectCheckLanes | None] | None = None
) -> APIRouter:
    router = APIRouter()
    cached: tuple[float, str] | None = None
    lock = asyncio.Lock()

    @router.get("/metrics", response_class=PlainTextResponse)
    async def metrics() -> PlainTextResponse:
        nonlocal cached
        async with lock:  # one query burst even under concurrent scrapes
            if cached is None or time.monotonic() - cached[0] > CACHE_TTL:
                cached = (
                    time.monotonic(),
                    await render_metrics(pool, lanes() if lanes is not None else None),
                )
        return PlainTextResponse(
            cached[1],
            media_type="text/plain; version=0.0.4",
        )

    return router
