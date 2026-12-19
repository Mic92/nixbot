"""Service composition regression tests (service.py)."""

# ruff: noqa: PLR2004, ARG001, ARG002 (stub callbacks ignore arguments)

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import socket
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest
from nixbot_effects import EffectError

from nixbot import effect_checks, restart_dispatch
from nixbot import service as service_module
from nixbot.bootstrap import _startup, build_service, run_service
from nixbot.config import (
    PrApprovalConfig,
    PullBasedConfig,
    PullBasedRepository,
    resolve_credential_path,
)
from nixbot.db_gen import approvals as approvals_q
from nixbot.db_gen import builds as builds_q
from nixbot.events import BuildResult, ChangeEvent, NullStatusReporter
from nixbot.forge import DiscoveredRepo
from nixbot.schedule_runner import scheduled_worktree_id
from nixbot.schedules import DueEffect, ScheduleWhen
from nixbot.status import CommitStatusStore, PostedStatus, StatusState
from nixbot.webhooks import ChangeRequest, CheckRerequested, PrApproved, PrClosed
from nixbot.work_queue import (
    MAX_WORK_ATTEMPTS,
    TransientError,
    WorkItem,
    WorkQueue,
)

from .support import (
    FakeGitlab,
    git,
    insert_build,
    insert_project,
    make_config,
    mk_job,
    wait_started,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from fastapi import FastAPI

    from nixbot.events import RepoInfo
    from nixbot.service import CIService

pytestmark = pytest.mark.usefixtures("fresh_work_queue")


@pytest.fixture
def git_repo(upstream: Path) -> tuple[Path, str]:
    return upstream, git(upstream, "rev-parse", "HEAD")


type ServiceFactory = Callable[..., Awaitable[tuple[CIService, FastAPI]]]


@pytest.fixture
async def make_service(
    postgres_dsn: str, tmp_path: Path
) -> AsyncIterator[ServiceFactory]:
    services: list[CIService] = []

    async def make(**kwargs: Any) -> tuple[CIService, FastAPI]:
        service, app = await build_service(
            make_config(postgres_dsn, tmp_path / "state", **kwargs)
        )
        services.append(service)
        return service, app

    yield make
    for service in services:
        await service.pool.close()


@pytest.fixture
async def service(make_service: ServiceFactory) -> CIService:
    service, _app = await make_service()
    return service


def capture_run_build(service: CIService) -> list[int]:
    """Replace orchestrator.run_build with a stub recording build ids."""
    build_ids: list[int] = []

    async def fake_run_build(
        event: Any, build: Any, worktree_path: Path, credentials: Any = None
    ) -> None:
        build_ids.append(build.id_)

    service.orchestrator.run_build = fake_run_build  # type: ignore[method-assign]
    return build_ids


def capture_resume(service: CIService) -> list[int]:
    """Replace orchestrator.rerun_pending_attributes with a stub
    recording build ids."""
    build_ids: list[int] = []

    async def fake_resume(
        info: Any, build: Any, jobs: Any, credentials: Any = None
    ) -> None:
        build_ids.append(build.id_)

    service.orchestrator.rerun_pending_attributes = fake_resume  # type: ignore[method-assign, assignment]
    return build_ids


async def insert_pending_check(service: CIService, name: str) -> tuple[int, Any]:
    """Create a project, build and pending check effect_runs row."""
    project = await insert_project(service.pool, f"flow-{name.replace('.', '-')}")
    build_id = await insert_build(service.pool, project)
    await service.pool.execute(
        "INSERT INTO effect_runs (project_id, build_id, kind, name, status) "
        "VALUES ($1, $2, 'check', $3, 'pending')",
        project,
        build_id,
        name,
    )
    build = await builds_q.get_build(service.pool, id_=build_id)
    assert build is not None
    return project, build


def metric_samples(text: str) -> dict[str, float]:
    """Read these scalar gauge fixtures, retaining raw escaped label text."""
    rows = [
        line.rsplit(" ", 1) for line in text.splitlines() if not line.startswith("#")
    ]
    samples = {key: float(value) for key, value in rows}
    assert len(samples) == len(rows)  # No duplicate label sets in a scrape.
    return samples


def lane_value(samples: dict[str, float], metric: str, pattern: str) -> float:
    # JSON quoting matches Prometheus for the backslash/quote/newline fixtures
    # here, not for arbitrary control characters such as tabs.
    return samples[
        f"nixbot_effect_check_lane_{metric}{{pattern={json.dumps(pattern)}}}"
    ]


def log_extra(record: logging.LogRecord, *names: str) -> tuple[Any, ...]:
    values = vars(record)
    return tuple(values[name] for name in names)


def assert_lane_values(
    samples: dict[str, float], pattern: str, expected: dict[str, float]
) -> None:
    assert {name: lane_value(samples, name, pattern) for name in expected} == expected


async def test_gated_drain_work_updates_execution_metrics(
    make_service: ServiceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [10.0, 1000.0]
    monkeypatch.setattr(
        service_module,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[1]),
    )
    service, _ = await make_service(gated_effect_lanes=["^push"])
    queue = WorkQueue(service.pool)
    lane = service.effect_check_lanes.lanes[0]
    await queue.enqueue("effect", "drain", {"kind": "check", "name": "push.deploy"})
    seen: list[str] = []

    async def run(item: WorkItem) -> None:
        assert lane.active == 1
        assert lane.last_completed_timestamp == 0
        clock[:] = [20.0, 2000.0]
        assert lane.oldest_active_age_seconds == 10
        seen.append(item.dedup_key)

    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    try:
        await service.drain_work()
        assert seen == ["drain"]
        assert (
            lane.active,
            lane.oldest_active_age_seconds,
            lane.last_completed_timestamp,
        ) == (0, 0, 2000)
        assert (
            await service.pool.fetchval(
                "SELECT status FROM work_queue WHERE dedup_key = 'drain'"
            )
            == "done"
        )
    finally:
        await service.aclose()


async def test_configured_effect_check_lanes_are_logged(
    make_service: ServiceFactory, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="nixbot.service"):
        await make_service(
            gated_effect_lanes=[
                {"pattern": r"^foo[.]", "concurrency": 2},
                r"^bar[.]",
            ]
        )
    records = [
        record
        for record in caplog.records
        if record.name == "nixbot.service"
        and record.getMessage() == "effect check admission lanes configured"
    ]
    assert len(records) == 1
    assert vars(records[0])["lanes"] == [
        {"pattern": r"^foo[.]", "concurrency": 2},
        {"pattern": r"^bar[.]", "concurrency": 1},
    ]


async def test_enqueued_effect_checks_are_logged(
    service: CIService, caplog: pytest.LogCaptureFixture
) -> None:
    project = await insert_project(service.pool, "queued-checks")
    try:
        build_id = await insert_build(service.pool, project)
        build = await builds_q.get_build(service.pool, id_=build_id)
        assert build is not None
        names = ["push.deploy", "schedule.nightly.gc"]
        with caplog.at_level(logging.INFO, logger="nixbot.effect_checks"):
            await effect_checks.enqueue_checks(
                service.orchestrator,
                cast("ChangeEvent", SimpleNamespace()),
                build,
                names,
            )
        work_ids = {
            row["name"]: row["id"]
            for row in await service.pool.fetch(
                "SELECT id, payload->>'name' AS name FROM work_queue"
            )
        }
        records = [
            record
            for record in caplog.records
            if record.name == "nixbot.effect_checks"
            and record.getMessage() == "effect check queued"
        ]
        assert sorted(
            log_extra(record, "work_id", "build_id", "check") for record in records
        ) == sorted((work_ids[name], build_id, name) for name in names)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="nixbot.effect_checks"):
            await effect_checks.enqueue_checks(
                service.orchestrator,
                cast("ChangeEvent", SimpleNamespace()),
                build,
                names,
            )
        assert not [
            record
            for record in caplog.records
            if record.getMessage() == "effect check queued"
        ]
    finally:
        await service.pool.execute("DELETE FROM projects WHERE id = $1", project)


async def test_gated_lane_logs_check_start_and_finish(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [10.0, 1000.0]
    monkeypatch.setattr(
        service_module,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[1]),
    )
    service, _ = await make_service(
        gated_effect_lanes=[{"pattern": r"^push[.]", "concurrency": 2}]
    )
    queue = WorkQueue(service.pool)
    await queue.enqueue(
        "effect",
        "build-42-check-push.deploy",
        {"build_id": 42, "kind": "check", "name": "push.deploy"},
    )
    work_id = await service.pool.fetchval(
        "SELECT id FROM work_queue WHERE dedup_key = $1",
        "build-42-check-push.deploy",
    )

    async def run(item: WorkItem) -> None:
        clock[0] = 12.5

    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    with caplog.at_level(logging.INFO, logger="nixbot.service"):
        await service.drain_work()
    records = [
        record
        for record in caplog.records
        if record.name == "nixbot.service"
        and record.getMessage()
        in (
            "effect check lane work admitted",
            "effect check lane work started",
            "effect check lane work finished",
        )
    ]
    assert [record.getMessage() for record in records] == [
        "effect check lane work admitted",
        "effect check lane work started",
        "effect check lane work finished",
    ]
    admitted, started, finished = records
    assert log_extra(admitted, "work_id", "build_id", "check", "pattern") == (
        work_id,
        42,
        "push.deploy",
        r"^push[.]",
    )
    assert log_extra(started, "work_id", "build_id", "check", "pattern") == (
        work_id,
        42,
        "push.deploy",
        r"^push[.]",
    )
    assert log_extra(
        finished,
        "work_id",
        "build_id",
        "check",
        "pattern",
        "outcome",
        "duration_seconds",
    ) == (work_id, 42, "push.deploy", r"^push[.]", "completed", 2.5)
    for record in records:
        assert "capacity" not in vars(record)
        assert "active" not in vars(record)


async def test_gated_dispatch_failure_logs_check_context(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[{"pattern": "deploy", "concurrency": 1}]
    )
    queue = WorkQueue(service.pool)
    await queue.enqueue(
        "effect",
        "build-7-check-push.deploy",
        {"build_id": 7, "kind": "check", "name": "push.deploy"},
    )
    work_id = await service.pool.fetchval(
        "SELECT id FROM work_queue WHERE dedup_key = $1",
        "build-7-check-push.deploy",
    )

    async def run(item: WorkItem) -> None:
        msg = "dispatch failed"
        raise RuntimeError(msg)

    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    with caplog.at_level(logging.INFO, logger="nixbot.service"):
        await service.drain_work()
    failed = next(
        record
        for record in caplog.records
        if record.name == "nixbot.service" and record.getMessage() == "work item failed"
    )
    assert log_extra(failed, "work_id", "build_id", "check", "pattern") == (
        work_id,
        7,
        "push.deploy",
        "deploy",
    )
    finished = next(
        record
        for record in caplog.records
        if record.name == "nixbot.service"
        and record.getMessage() == "effect check lane work finished"
    )
    assert vars(finished)["outcome"] == "failed"


async def test_gated_dispatch_outcome_reports_retry_and_give_up(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[{"pattern": "deploy", "concurrency": 1}]
    )
    queue = WorkQueue(service.pool)
    await queue.enqueue(
        "effect", "retry", {"build_id": 1, "kind": "check", "name": "deploy"}
    )
    work_id = await service.pool.fetchval(
        "SELECT id FROM work_queue WHERE dedup_key = $1", "retry"
    )

    async def run(item: WorkItem) -> None:
        msg = "later"
        raise TransientError(msg, retry_after=3600)

    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    with caplog.at_level(logging.INFO, logger="nixbot.service"):
        await service.drain_work()
    finished = [
        record
        for record in caplog.records
        if record.name == "nixbot.service"
        and record.getMessage() == "effect check lane work finished"
    ]
    assert len(finished) == 1
    assert log_extra(
        finished[0], "work_id", "build_id", "check", "pattern", "outcome"
    ) == (work_id, 1, "deploy", "deploy", "retried")
    row = await service.pool.fetchrow(
        "SELECT status, attempts FROM work_queue WHERE id = $1", work_id
    )
    assert (row["status"], row["attempts"]) == ("pending", 1)

    await service.pool.execute(
        "UPDATE work_queue SET attempts = $1, not_before = now() WHERE id = $2",
        MAX_WORK_ATTEMPTS - 1,
        work_id,
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="nixbot.service"):
        await service.drain_work()
    finished = [
        record
        for record in caplog.records
        if record.name == "nixbot.service"
        and record.getMessage() == "effect check lane work finished"
    ]
    assert len(finished) == 1
    assert vars(finished[0])["outcome"] == "failed"
    row = await service.pool.fetchrow(
        "SELECT status, attempts FROM work_queue WHERE id = $1", work_id
    )
    assert (row["status"], row["attempts"]) == (
        "failed",
        MAX_WORK_ATTEMPTS - 1,
    )


@pytest.mark.parametrize(
    ("check_name", "backend_method"),
    [
        ("push.deploy", "check_effect"),
        ("pull_request.deploy", "check_event_effect"),
        ("schedule.nightly.gc", "check_scheduled_effect"),
    ],
)
async def test_effect_check_runner_logs_stage_progress_and_outcome(  # noqa: PLR0913, PLR0915
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    check_name: str,
    backend_method: str,
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[{"pattern": ".", "concurrency": 2}]
    )
    project, build = await insert_pending_check(service, check_name)
    queue = WorkQueue(service.pool)
    dedup_key = f"build-{build.id_}-check-{check_name}"
    await queue.enqueue(
        "effect",
        dedup_key,
        {"build_id": build.id_, "kind": "check", "name": check_name},
    )
    work_id = await service.pool.fetchval(
        "SELECT id FROM work_queue WHERE dedup_key = $1", dedup_key
    )
    progressed = asyncio.Event()
    release = asyncio.Event()

    async def fake_check(ctx: Any) -> None:
        assert ctx.on_stage is not None
        assert ctx.log is not None
        ctx.on_stage("evaluating")
        await ctx.log(b"evaluating output\n")
        ctx.on_stage("building")
        await ctx.log(b"building output\n")
        progressed.set()
        await release.wait()

    async def wrapper(*args: Any) -> None:
        await fake_check(args[0])

    monkeypatch.setattr(service.orchestrator.effects, backend_method, wrapper)

    @contextlib.asynccontextmanager
    async def fake_worktree(
        info: Any, build: Any, prefix: str, credentials: Any
    ) -> AsyncIterator[tuple[Any, Path]]:
        yield (
            SimpleNamespace(
                repo=info, commit_sha=build.commit_sha, branch=build.branch
            ),
            tmp_path,
        )

    monkeypatch.setattr(service.orchestrator, "rerun_worktree", fake_worktree)
    task = asyncio.create_task(service.drain_work())
    try:
        with caplog.at_level(logging.INFO):
            await asyncio.wait_for(progressed.wait(), 5)
            before = [
                record
                for record in caplog.records
                if record.name == "nixbot.check_flow"
            ]
            assert [
                vars(record)["stage"]
                for record in before
                if record.getMessage() == "effect check stage"
            ] == ["checkout", "checking", "evaluating", "building"]
            progress = [
                record
                for record in before
                if record.getMessage() == "effect check progress"
            ]
            assert progress
            assert vars(progress[0])["output_lines"] >= 1
            assert not any(
                record.getMessage() == "effect check outcome" for record in before
            )
            assert not any(
                record.name == "nixbot.service"
                and record.getMessage() == "effect check lane work finished"
                for record in caplog.records
            )
            for record in before:
                assert log_extra(record, "work_id", "build_id", "check", "pattern") == (
                    work_id,
                    build.id_,
                    check_name,
                    ".",
                )
                assert "capacity" not in vars(record)
                assert "active" not in vars(record)
            release.set()
            await asyncio.wait_for(task, 5)
        flow_records = [
            record
            for record in caplog.records
            if record.name == "nixbot.check_flow"
            and getattr(record, "check", None) == check_name
        ]
        assert [record.getMessage() for record in flow_records[-2:]] == [
            "effect check progress",
            "effect check outcome",
        ]
        assert vars(flow_records[-2])["total_output_lines"] == 2
        outcomes = [
            record
            for record in caplog.records
            if record.name == "nixbot.check_flow"
            and record.getMessage() == "effect check outcome"
            and getattr(record, "check", None) == check_name
        ]
        assert len(outcomes) == 1
        assert vars(outcomes[0])["outcome"] == "succeeded"
        assert (
            await service.pool.fetchval(
                "SELECT status FROM effect_runs WHERE build_id = $1 AND name = $2",
                build.id_,
                check_name,
            )
            == "succeeded"
        )
    finally:
        release.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await service.pool.execute("DELETE FROM projects WHERE id = $1", project)


async def test_check_runner_logs_failed_outcome(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[{"pattern": "deploy", "concurrency": 1}]
    )
    project, build = await insert_pending_check(service, "push.deploy")
    queue = WorkQueue(service.pool)
    dedup_key = f"build-{build.id_}-check-push.deploy"
    await queue.enqueue(
        "effect",
        dedup_key,
        {"build_id": build.id_, "kind": "check", "name": "push.deploy"},
    )

    async def fail(*_args: Any) -> None:
        msg = "boom"
        raise EffectError(msg)

    monkeypatch.setattr(service.orchestrator.effects, "check_effect", fail)

    @contextlib.asynccontextmanager
    async def fake_worktree(
        info: Any, build: Any, prefix: str, credentials: Any
    ) -> AsyncIterator[tuple[Any, Path]]:
        yield (
            SimpleNamespace(
                repo=info, commit_sha=build.commit_sha, branch=build.branch
            ),
            tmp_path,
        )

    monkeypatch.setattr(service.orchestrator, "rerun_worktree", fake_worktree)
    try:
        with caplog.at_level(logging.INFO):
            await service.drain_work()
        outcome = next(
            record
            for record in caplog.records
            if record.name == "nixbot.check_flow"
            and record.getMessage() == "effect check outcome"
        )
        assert vars(outcome)["outcome"] == "failed"
        row = await service.pool.fetchrow(
            "SELECT status, error FROM effect_runs WHERE build_id = $1 AND name = $2",
            build.id_,
            "push.deploy",
        )
        assert row["status"] == "failed"
        assert "boom" in row["error"]
    finally:
        await service.pool.execute("DELETE FROM projects WHERE id = $1", project)


async def test_check_runner_preserves_success_when_result_persistence_fails(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[{"pattern": "deploy", "concurrency": 1}]
    )
    project, build = await insert_pending_check(service, "push.deploy")
    queue = WorkQueue(service.pool)
    dedup_key = f"build-{build.id_}-check-push.deploy"
    await queue.enqueue(
        "effect",
        dedup_key,
        {"build_id": build.id_, "kind": "check", "name": "push.deploy"},
    )
    work_id = await service.pool.fetchval(
        "SELECT id FROM work_queue WHERE dedup_key = $1", dedup_key
    )

    async def succeed(*_args: Any) -> None:
        return None

    async def fail_finish(*_args: Any, **_kwargs: Any) -> None:
        msg = "result persistence failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(service.orchestrator.effects, "check_effect", succeed)

    @contextlib.asynccontextmanager
    async def fake_worktree(
        info: Any, build: Any, prefix: str, credentials: Any
    ) -> AsyncIterator[tuple[Any, Path]]:
        yield (
            SimpleNamespace(
                repo=info, commit_sha=build.commit_sha, branch=build.branch
            ),
            tmp_path,
        )

    monkeypatch.setattr(service.orchestrator, "rerun_worktree", fake_worktree)
    monkeypatch.setattr(builds_q, "finish_effect", fail_finish)
    try:
        with caplog.at_level(logging.INFO):
            await service.drain_work()
        outcome = next(
            record
            for record in caplog.records
            if record.name == "nixbot.check_flow"
            and record.getMessage() == "effect check outcome"
        )
        assert vars(outcome)["outcome"] == "succeeded"
        persistence = [
            record
            for record in caplog.records
            if record.name == "nixbot.effect_checks"
            and record.getMessage() == "effect check outcome persistence failed"
        ]
        assert len(persistence) == 1
        assert log_extra(
            persistence[0],
            "work_id",
            "build_id",
            "check",
            "pattern",
            "outcome",
            "error",
        ) == (
            work_id,
            build.id_,
            "push.deploy",
            "deploy",
            "succeeded",
            "result persistence failed",
        )
        finished = next(
            record
            for record in caplog.records
            if record.name == "nixbot.service"
            and record.getMessage() == "effect check lane work finished"
        )
        assert vars(finished)["outcome"] == "failed"
    finally:
        await service.pool.execute("DELETE FROM projects WHERE id = $1", project)


async def test_cancel_during_check_logs_cancelled_outcome(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[{"pattern": "deploy", "concurrency": 1}]
    )
    project, build = await insert_pending_check(service, "push.deploy")
    queue = WorkQueue(service.pool)
    dedup_key = f"build-{build.id_}-check-push.deploy"
    await queue.enqueue(
        "effect",
        dedup_key,
        {"build_id": build.id_, "kind": "check", "name": "push.deploy"},
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def block(ctx: Any) -> None:
        assert ctx.log is not None
        await ctx.log(b"working\n")
        entered.set()
        await release.wait()

    async def wrapper(*args: Any) -> None:
        await block(args[0])

    monkeypatch.setattr(service.orchestrator.effects, "check_effect", wrapper)

    @contextlib.asynccontextmanager
    async def fake_worktree(
        info: Any, build: Any, prefix: str, credentials: Any
    ) -> AsyncIterator[tuple[Any, Path]]:
        yield (
            SimpleNamespace(
                repo=info, commit_sha=build.commit_sha, branch=build.branch
            ),
            tmp_path,
        )

    monkeypatch.setattr(service.orchestrator, "rerun_worktree", fake_worktree)
    task = asyncio.create_task(service.drain_work())
    try:
        with caplog.at_level(logging.INFO):
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        outcome = next(
            record
            for record in caplog.records
            if record.name == "nixbot.check_flow"
            and record.getMessage() == "effect check outcome"
        )
        assert vars(outcome)["outcome"] == "cancelled"
    finally:
        release.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await service.pool.execute("DELETE FROM projects WHERE id = $1", project)


async def test_cancel_during_result_persistence_preserves_check_outcome(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[{"pattern": "deploy", "concurrency": 1}]
    )
    project, build = await insert_pending_check(service, "push.deploy")
    queue = WorkQueue(service.pool)
    dedup_key = f"build-{build.id_}-check-push.deploy"
    await queue.enqueue(
        "effect",
        dedup_key,
        {"build_id": build.id_, "kind": "check", "name": "push.deploy"},
    )

    async def succeed(*_args: Any) -> None:
        return None

    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocking_finish(*_args: Any, **_kwargs: Any) -> None:
        entered.set()
        await release.wait()

    monkeypatch.setattr(service.orchestrator.effects, "check_effect", succeed)

    @contextlib.asynccontextmanager
    async def fake_worktree(
        info: Any, build: Any, prefix: str, credentials: Any
    ) -> AsyncIterator[tuple[Any, Path]]:
        yield (
            SimpleNamespace(
                repo=info, commit_sha=build.commit_sha, branch=build.branch
            ),
            tmp_path,
        )

    monkeypatch.setattr(service.orchestrator, "rerun_worktree", fake_worktree)
    monkeypatch.setattr(builds_q, "finish_effect", blocking_finish)
    task = asyncio.create_task(service.drain_work())
    try:
        with caplog.at_level(logging.INFO):
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        outcome = next(
            record
            for record in caplog.records
            if record.name == "nixbot.check_flow"
            and record.getMessage() == "effect check outcome"
        )
        assert vars(outcome)["outcome"] == "succeeded"
        persistence = [
            record
            for record in caplog.records
            if record.name == "nixbot.effect_checks"
            and record.getMessage() == "effect check outcome persistence failed"
        ]
        assert len(persistence) == 1
        assert vars(persistence[0])["outcome"] == "succeeded"
        assert vars(persistence[0])["error"] == "CancelledError"
        finished = next(
            record
            for record in caplog.records
            if record.name == "nixbot.service"
            and record.getMessage() == "effect check lane work finished"
        )
        assert vars(finished)["outcome"] == "cancelled"
    finally:
        release.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await service.pool.execute("DELETE FROM projects WHERE id = $1", project)


async def test_check_runner_logs_skipped_outcome_without_claim(
    service: CIService, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="nixbot.check_flow"):
        await effect_checks.run_check_item(
            service.orchestrator,
            cast("RepoInfo", SimpleNamespace()),
            cast("Any", SimpleNamespace(id_=987654)),
            "push.deploy",
            None,
        )
    outcome = next(
        record
        for record in caplog.records
        if record.name == "nixbot.check_flow"
        and record.getMessage() == "effect check outcome"
    )
    assert log_extra(
        outcome, "work_id", "build_id", "check", "pattern", "outcome", "reason"
    ) == (None, 987654, "push.deploy", None, "skipped", "claim_unavailable")


async def test_lane_stall_metrics_follow_running_workers(
    make_service: ServiceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nixbot.web import metrics  # noqa: PLC0415

    clock = [100.0, 1700000000.0]
    monkeypatch.setattr(
        service_module,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[1]),
    )
    monkeypatch.setattr(metrics, "CACHE_TTL", 0)
    service, app = await make_service(
        gated_effect_lanes=[
            {"pattern": "^push", "concurrency": 2},
            {"pattern": "^push[.]one", "concurrency": 1},
        ]
    )
    queue = WorkQueue(service.pool)
    entered = {name: asyncio.Event() for name in ("one", "two")}
    release = {name: asyncio.Event() for name in entered}

    async def run(item: WorkItem) -> None:
        entered[item.dedup_key].set()
        await release[item.dedup_key].wait()

    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    tasks = []
    try:
        for name, started_at in [("one", 100.0), ("two", 125.0)]:
            clock[0] = started_at
            await queue.enqueue(
                "effect", name, {"kind": "check", "name": f"push.{name}"}
            )
            admitted = await service._claim_admitted(queue)  # noqa: SLF001
            assert isinstance(admitted, tuple)
            item, lane = admitted
            assert lane is not None
            tasks.append(service._spawn(service._run_gated_work(lane, queue, item)))  # noqa: SLF001
            await asyncio.wait_for(entered[name].wait(), 2)
        clock[0] = 160.0
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            full = metric_samples((await client.get("/metrics")).text)
            assert_lane_values(
                full,
                "^push",
                {
                    "active": 2,
                    "oldest_active_age_seconds": 60,
                    "saturated": 1,
                    "available_slots": 0,
                    "last_completed_timestamp_seconds": 0,
                },
            )
            assert_lane_values(
                full,
                "^push[.]one",
                {
                    "active": 0,
                    "oldest_active_age_seconds": 0,
                    "saturated": 0,
                    "available_slots": 1,
                },
            )
            assert full["nixbot_effect_check_configured_lanes"] == 2
            release["one"].set()
            await tasks[0]
            clock[:] = [190.0, 1700000030.0]
            partial = metric_samples((await client.get("/metrics")).text)
            assert_lane_values(
                partial,
                "^push",
                {
                    "active": 1,
                    "oldest_active_age_seconds": 65,
                    "saturated": 0,
                    "available_slots": 1,
                    "last_completed_timestamp_seconds": 1700000000,
                },
            )
            tasks[1].cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await tasks[1]
            empty = metric_samples((await client.get("/metrics")).text)
            assert_lane_values(
                empty,
                "^push",
                {
                    "active": 0,
                    "oldest_active_age_seconds": 0,
                    "saturated": 0,
                    "available_slots": 2,
                    "last_completed_timestamp_seconds": 1700000000,
                },
            )
    finally:
        for event in release.values():
            event.set()
        await service.aclose()


async def test_lane_ready_backlog_excludes_current_queue_holds(
    make_service: ServiceFactory,
) -> None:
    service, app = await make_service(gated_effect_lanes=["^push", "^push[.]deploy"])
    await service.pool.executemany(
        "INSERT INTO work_queue (kind, dedup_key, payload, created_at, not_before) "
        "VALUES ('effect', $1, jsonb_build_object('kind', 'check', 'name', $2::text), "
        "now() - make_interval(secs => $3::double precision), "
        "CASE WHEN $4::double precision IS NOT NULL THEN now() + make_interval(secs => $4::double precision) END)",
        [
            ("ready", "push.deploy-ready", 300, -10),
            ("ready-2", "push.deploy-ready", 5, None),
            ("future", "push.deploy-future", 900, 300),
            ("held", "push.deploy-held", 600, None),
            ("fifo", "push.deploy-first", 700, 300),
            ("fifo", "push.deploy-second", 650, None),
            ("unmatched", "private-free", 100, None),
        ],
    )
    queue = WorkQueue(service.pool)
    await queue.enqueue("effect", "held", {"kind": "push", "name": "deploy"})
    await service.pool.execute(
        "UPDATE work_queue SET status = 'running' WHERE payload->>'kind' = 'push'"
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            text = (await client.get("/metrics")).text
        samples = metric_samples(text)
        assert_lane_values(samples, "^push", {"pending": 6, "ready_pending": 2})
        assert lane_value(
            samples, "oldest_pending_age_seconds", "^push"
        ) == pytest.approx(900, abs=2)
        assert lane_value(
            samples, "oldest_ready_pending_age_seconds", "^push"
        ) == pytest.approx(10, abs=2)
        assert_lane_values(
            samples,
            "^push[.]deploy",
            {
                "ready_pending": 0,
                "oldest_ready_pending_age_seconds": 0,
            },
        )
        assert samples["nixbot_effect_check_unmatched_pending"] == 1
        assert "private-free" not in text
        assert (
            await service.pool.fetchval(
                "SELECT count(*) FROM work_queue WHERE status = 'pending'"
            )
            == 7
        )
    finally:
        await service.aclose()


async def test_metrics_expose_effect_check_lane_backlog(
    make_service: ServiceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    special = '^quote\\."\n'
    service, app = await make_service(
        gated_effect_lanes=[
            {"pattern": "^push[.]", "concurrency": 2},
            {"pattern": "^push[.]deploy", "concurrency": 1},
            {"pattern": "^bar", "concurrency": 1},
            {"pattern": special, "concurrency": 3},
            {"pattern": "^push[.]", "concurrency": 7},
        ]
    )
    queue = WorkQueue(service.pool)
    await queue.enqueue("effect", "running", {"kind": "check", "name": "push.running"})
    admitted = await service._claim_admitted(queue)  # noqa: SLF001
    assert isinstance(admitted, tuple)
    item, lane = admitted
    assert lane is not None
    for key, name, age, delay in [
        ("running", "push.running", 300, 0),
        ("a", "push.deploy-a", 180, 0),
        ("b", "push.deploy-b", 120, 300),
        ("c", "push.deploy-a", 60, 0),
        ("bar", "bar.first", 90, 0),
        ("unmatched", "private-check", 240, 0),
        ("unmatched-2", "other-private-check", 30, 0),
    ]:
        if key != "running":
            await queue.enqueue(
                "effect", key, {"kind": "check", "name": name}, delay=delay
            )
        await service.pool.execute(
            "UPDATE work_queue SET created_at = now() - make_interval(secs => $1) WHERE dedup_key = $2",
            age,
            key,
        )
    # The c check shares a running key and b is not due. Both must count.
    # Older non-check work must not affect check counts, ages or lane assignment.
    await queue.enqueue("effect", "c", {"kind": "push", "name": "push.deploy-a"})
    await queue.enqueue(
        "report", "not-effect", {"kind": "check", "name": "push.deploy-a"}
    )
    await service.pool.execute(
        "UPDATE work_queue SET status = 'running', created_at = now() - interval '1 hour' "
        "WHERE dedup_key IN ('c', 'not-effect') AND (kind <> 'effect' OR payload->>'kind' <> 'check')"
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/metrics")
            assert response.status_code == 200
            samples = metric_samples(response.text)

            assert (
                lane_value(samples, "capacity", "^push[.]"),
                lane_value(samples, "active", "^push[.]"),
                samples["nixbot_effect_check_configured_lanes"],
                lane_value(samples, "oldest_active_age_seconds", "^push[.]"),
                lane_value(samples, "last_completed_timestamp_seconds", "^push[.]"),
            ) == (2, 1, 5, 0, 0)
            assert lane_value(samples, "pending", "^push[.]") == 3
            assert lane_value(
                samples, "oldest_pending_age_seconds", "^push[.]"
            ) == pytest.approx(180, abs=2)
            assert lane_value(samples, "pending", "^push[.]deploy") == 0
            assert (
                lane_value(samples, "oldest_pending_age_seconds", "^push[.]deploy") == 0
            )
            assert lane_value(samples, "pending", "^bar") == 1
            assert lane_value(
                samples, "oldest_pending_age_seconds", "^bar"
            ) == pytest.approx(90, abs=2)
            assert lane_value(samples, "capacity", special) == 3
            assert lane_value(samples, "active", special) == 0
            assert samples["nixbot_effect_check_unmatched_pending"] == 2
            assert samples[
                "nixbot_effect_check_unmatched_oldest_pending_age_seconds"
            ] == pytest.approx(240, abs=2)
            assert samples['nixbot_effect_check_work_queue{status="pending"}'] == 6
            assert samples['nixbot_effect_check_work_queue{status="running"}'] == 1
            assert samples[
                'nixbot_effect_check_work_queue_oldest_age_seconds{status="running"}'
            ] == pytest.approx(300, abs=2)
            assert "private-check" not in response.text
            assert "# TYPE nixbot_effect_check_lane_pending gauge" in response.text

            await queue.finish(item.id)
            lane.release()
            await queue.enqueue("effect", "new", {"kind": "check", "name": "free"})
            assert (await client.get("/metrics")).text == response.text
            # Expiry must refresh both service counters and database backlog.
            from nixbot.web import metrics  # noqa: PLC0415

            monkeypatch.setattr(metrics, "CACHE_TTL", 0)
            fresh = metric_samples((await client.get("/metrics")).text)
            assert fresh['nixbot_effect_check_lane_active{pattern="^push[.]"}'] == 0
            assert fresh["nixbot_effect_check_unmatched_pending"] == 3
            assert (
                fresh['nixbot_effect_check_work_queue{status="running"}'],
                fresh[
                    'nixbot_effect_check_work_queue_oldest_age_seconds{status="running"}'
                ],
            ) == (0, 0)
    finally:
        if lane.active:
            lane.release()
        await service.aclose()


async def test_metrics_distinguish_check_effect_records_from_runs(
    make_service: ServiceFactory,
) -> None:
    service, app = await make_service()
    project = await insert_project(
        service.pool, "private-metrics-project", private=True
    )
    build = await insert_build(service.pool, project)
    for kind, status, age in [
        ("check", "pending", 180),
        ("check", "running", 120),
        ("check", "succeeded", 1000),
        ("push", "running", 900),
    ]:
        await service.pool.execute(
            "INSERT INTO effect_runs (project_id, build_id, kind, name, status, started_at) "
            "VALUES ($1, $2, $3, $4, $5, now() - make_interval(secs => $6))",
            project,
            build,
            kind,
            f"private-{kind}-{status}",
            status,
            age,
        )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/metrics")
        samples = metric_samples(response.text)
        assert samples['nixbot_effect_checks{status="pending"}'] == 1
        assert samples['nixbot_effect_checks{status="running"}'] == 1
        assert samples['nixbot_effect_checks{status="succeeded"}'] == 1
        assert samples[
            "nixbot_effect_checks_oldest_running_age_seconds"
        ] == pytest.approx(180, abs=2)
        assert samples[
            "nixbot_effect_checks_oldest_active_age_seconds"
        ] == pytest.approx(120, abs=2)
        assert samples[
            "nixbot_effect_checks_oldest_pending_age_seconds"
        ] == pytest.approx(180, abs=2)
        # Existing series keep their mixed semantics and label sets.
        assert samples['nixbot_effects{owner="build",status="running"}'] == 2
        assert samples[
            'nixbot_effects_oldest_running_age_seconds{owner="build"}'
        ] == pytest.approx(900, abs=2)
        assert "private-metrics-project" not in response.text
        assert "private-check" not in response.text
    finally:
        await service.pool.execute("DELETE FROM projects WHERE id = $1", project)
        await service.aclose()


async def test_metrics_with_no_lanes_report_unmatched_checks(
    make_service: ServiceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nixbot.web import metrics  # noqa: PLC0415

    monkeypatch.setattr(metrics, "CACHE_TTL", 0)

    def no_ready_query(_pool: object) -> None:
        pytest.fail("disabled lanes do not need the lane-readiness query")

    monkeypatch.setattr(metrics.gen, "metrics_effect_check_ready_work", no_ready_query)
    service, app = await make_service()
    queue = WorkQueue(service.pool)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            empty = metric_samples((await client.get("/metrics")).text)
            assert empty["nixbot_effect_check_unmatched_pending"] == 0
            assert (
                empty["nixbot_effect_check_unmatched_oldest_pending_age_seconds"] == 0
            )
            assert empty['nixbot_effect_check_work_queue{status="pending"}'] == 0
            assert empty["nixbot_effect_checks_oldest_running_age_seconds"] == 0
            assert empty["nixbot_effect_check_configured_lanes"] == 0
            assert (
                empty["nixbot_effect_checks_oldest_active_age_seconds"],
                empty["nixbot_effect_checks_oldest_pending_age_seconds"],
            ) == (0, 0)
            assert not any("{pattern=" in key for key in empty)
            await queue.enqueue(
                "effect", "check", {"kind": "check", "name": "private"}, delay=300
            )
            await service.pool.execute(
                "UPDATE work_queue SET created_at = now() - interval '2 minutes'"
            )
            samples = metric_samples((await client.get("/metrics")).text)
            assert samples["nixbot_effect_check_unmatched_pending"] == 1
            assert samples[
                "nixbot_effect_check_unmatched_oldest_pending_age_seconds"
            ] == pytest.approx(120, abs=2)
            assert samples['nixbot_effect_check_work_queue{status="pending"}'] == 1
    finally:
        await service.aclose()


async def test_lane_counter_releases_when_candidate_cannot_be_claimed(
    make_service: ServiceFactory,
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    queue = WorkQueue(service.pool)
    await queue.enqueue(
        "effect", "same", {"kind": "check", "name": "deploy-first"}, delay=300
    )
    await queue.enqueue("effect", "same", {"kind": "check", "name": "deploy-second"})
    try:
        # The due hint cannot overtake the older not-yet-due item sharing its key.
        assert await service._claim_admitted(queue) is None  # noqa: SLF001
        assert service.effect_check_lanes.lanes[0].active == 0
    finally:
        await service.aclose()


async def test_empty_lanes_use_legacy_claim_without_candidates(
    make_service: ServiceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = await make_service(gated_effect_lanes=[])
    queue = WorkQueue(service.pool)
    await queue.enqueue("rerun", "legacy")

    async def no_candidates(*, after_created_at: Any = None, after_id: int = 0) -> None:
        pytest.fail("empty lanes must not read admission candidates")

    monkeypatch.setattr(queue, "pending_candidates", no_candidates)
    try:
        admitted = await service._claim_admitted(queue)  # noqa: SLF001
        assert isinstance(admitted, tuple)
        item, lane = admitted
        assert item.dedup_key == "legacy"
        assert lane is None
    finally:
        await service.aclose()


@pytest.mark.parametrize("width", [1, 2])
async def test_gated_backlog_stays_pending_and_unmatched_runs(
    make_service: ServiceFactory, width: int
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[
            {"pattern": r"^push[.]", "concurrency": width},
            {"pattern": r"^push[.]deploy-", "concurrency": width + 1},
        ]
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    free_done = asyncio.Event()
    active = 0
    peak = 0
    started: list[str] = []

    async def run(item: WorkItem) -> None:
        nonlocal active, peak
        name = item.payload["name"]
        started.append(name)
        if name == "free":
            free_done.set()
            return
        active += 1
        peak = max(peak, active)
        if active == width:
            entered.set()
        try:
            await release.wait()
        finally:
            active -= 1

    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    loop = asyncio.create_task(service.work_loop())
    try:
        for n in range(width + 4):
            await service.enqueue_work(
                "effect",
                f"deploy-{n}",
                {"kind": "check", "name": f"push.deploy-{n}"},
            )
        await service.enqueue_work("effect", "free", {"kind": "check", "name": "free"})
        await asyncio.wait_for(asyncio.gather(entered.wait(), free_done.wait()), 5)
        rows = await service.pool.fetch(
            "SELECT status, attempts FROM work_queue "
            "WHERE dedup_key LIKE 'deploy-%' ORDER BY id"
        )
        assert [r["status"] for r in rows] == ["running"] * width + ["pending"] * 4
        assert all(r["attempts"] == 0 for r in rows)
        assert peak == width
        assert service.effect_check_lanes.lanes[0].active == width
        assert "free" in started
        release.set()
        for _ in range(100):
            if (
                await service.pool.fetchval(
                    "SELECT count(*) FROM work_queue WHERE status = 'done'"
                )
                == width + 5
            ):
                break
            await asyncio.sleep(0.02)
        assert (
            await service.pool.fetchval(
                "SELECT count(*) FROM work_queue WHERE status = 'done'"
            )
            == width + 5
        )
        assert peak == width  # Overlapping deploy rule never wins over ^push[.]
    finally:
        release.set()
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop
        await service.aclose()


async def test_failed_check_releases_lane_for_next_check(
    make_service: ServiceFactory,
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    queue = WorkQueue(service.pool)
    for key in ("first", "second"):
        await queue.enqueue("effect", key, {"kind": "check", "name": "deploy"})
    started: list[str] = []

    async def run(item: WorkItem) -> None:
        started.append(item.dedup_key)
        if item.dedup_key == "first":
            msg = "check failed"
            raise RuntimeError(msg)

    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    try:
        for _ in range(2):
            admitted = await service._claim_admitted(queue)  # noqa: SLF001
            assert isinstance(admitted, tuple)
            item, lane = admitted
            assert lane is not None
            assert lane.active == 1
            await service._run_gated_work(lane, queue, item)  # noqa: SLF001
            assert not lane.slots.locked()
            assert lane.active == 0
            assert lane.oldest_active_age_seconds == 0
            assert lane.last_completed_timestamp > 0
        assert started == ["first", "second"]
        rows = await service.pool.fetch(
            "SELECT status, error FROM work_queue ORDER BY id"
        )
        assert [(r["status"], r["error"]) for r in rows] == [
            ("failed", "check failed"),
            ("done", None),
        ]
    finally:
        await service.aclose()


async def test_escaping_finish_failure_releases_lane_without_completion(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [10.0, 1000.0]
    monkeypatch.setattr(
        service_module,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[1]),
    )
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    queue = WorkQueue(service.pool)
    await queue.enqueue("effect", "deploy", {"kind": "check", "name": "deploy"})
    admitted = await service._claim_admitted(queue)  # noqa: SLF001
    assert isinstance(admitted, tuple)
    item, lane = admitted
    assert lane is not None

    async def run(item: WorkItem) -> None:
        clock[:] = [20.0, 2000.0]

    async def finish(item_id: int, *, error: str | None = None) -> None:
        msg = "finish failed"
        raise RuntimeError(msg)

    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    monkeypatch.setattr(queue, "finish", finish)
    try:
        with (
            caplog.at_level(logging.INFO, logger="nixbot.service"),
            pytest.raises(RuntimeError, match="finish failed"),
        ):
            await service._run_gated_work(lane, queue, item)  # noqa: SLF001
        assert lane.active == 0
        assert not lane.slots.locked()
        assert lane.oldest_active_age_seconds == 0
        assert lane.last_completed_timestamp == 0
        failed = next(
            record
            for record in caplog.records
            if record.name == "nixbot.service"
            and record.getMessage() == "effect check lane work failed"
        )
        assert log_extra(failed, "work_id", "build_id", "check", "pattern") == (
            item.id,
            None,
            "deploy",
            "deploy",
        )
        finished = next(
            record
            for record in caplog.records
            if record.name == "nixbot.service"
            and record.getMessage() == "effect check lane work finished"
        )
        assert vars(finished)["outcome"] == "errored"
        assert (
            await service.pool.fetchval(
                "SELECT status FROM work_queue WHERE id = $1", item.id
            )
            == "running"
        )
    finally:
        await service.aclose()


async def test_disjoint_configured_lanes_run_at_independent_widths(  # noqa: PLR0915
    make_service: ServiceFactory,
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[
            {"pattern": r"^foo[.]", "concurrency": 1},
            {"pattern": r"^bar[.]", "concurrency": 2},
        ]
    )
    queue = WorkQueue(service.pool)
    foo_lane, bar_lane = service.effect_check_lanes.lanes
    names = [f"foo.{n}" for n in range(4)] + [f"bar.{n}" for n in range(5)]
    for name in names:
        await queue.enqueue("effect", name, {"kind": "check", "name": name})
    active = {"foo": 0, "bar": 0}
    peaks = {"foo": 0, "bar": 0}
    started: dict[str, list[str]] = {"foo": [], "bar": []}
    at_capacity = asyncio.Event()
    release_bar_slot = asyncio.Event()
    bar_refilled = asyncio.Event()
    release_rest = asyncio.Event()

    async def run(item: WorkItem) -> None:
        name = item.payload["name"]
        family = name.split(".", 1)[0]
        active[family] += 1
        peaks[family] = max(peaks[family], active[family])
        started[family].append(name)
        if active["foo"] == 1 and active["bar"] == 2:
            at_capacity.set()
        if name == "bar.2":
            bar_refilled.set()
        try:
            if name == "bar.0":
                await release_bar_slot.wait()
            else:
                await release_rest.wait()
        finally:
            active[family] -= 1

    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    loop = asyncio.create_task(service.work_loop())
    try:
        await asyncio.wait_for(at_capacity.wait(), 5)
        assert peaks == {"foo": 1, "bar": 2}
        assert started == {"foo": ["foo.0"], "bar": ["bar.0", "bar.1"]}
        assert (foo_lane.active, bar_lane.active) == (1, 2)
        assert (
            await service.pool.fetchval(
                "SELECT count(*) FROM work_queue WHERE status = 'pending'"
            )
            == 6
        )
        release_bar_slot.set()
        await asyncio.wait_for(bar_refilled.wait(), 5)
        assert peaks == {"foo": 1, "bar": 2}
        assert started == {"foo": ["foo.0"], "bar": ["bar.0", "bar.1", "bar.2"]}
        assert (foo_lane.active, bar_lane.active) == (1, 2)
        release_rest.set()
        for _ in range(100):
            if (
                await service.pool.fetchval(
                    "SELECT count(*) FROM work_queue WHERE status = 'done'"
                )
                == 9
            ):
                break
            await asyncio.sleep(0.02)
        assert (
            await service.pool.fetchval(
                "SELECT count(*) FROM work_queue WHERE status = 'done'"
            )
            == 9
        )
        assert peaks == {"foo": 1, "bar": 2}
    finally:
        release_bar_slot.set()
        release_rest.set()
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop
        await service.aclose()


async def test_shutdown_leaves_unadmitted_check_pending(
    make_service: ServiceFactory,
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    started = asyncio.Event()
    release = asyncio.Event()

    async def run(item: WorkItem) -> None:
        started.set()
        await release.wait()

    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    await service.enqueue_work("effect", "first", {"kind": "check", "name": "deploy"})
    await service.enqueue_work("effect", "second", {"kind": "check", "name": "deploy"})
    loop = asyncio.create_task(service.work_loop())
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert (
            await service.pool.fetchval(
                "SELECT status FROM work_queue WHERE dedup_key = 'second'"
            )
            == "pending"
        )
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop
        await service.aclose()
        row = await service.pool.fetchrow(
            "SELECT status, attempts FROM work_queue WHERE dedup_key = 'second'"
        )
        assert (row["status"], row["attempts"]) == ("pending", 0)
    finally:
        release.set()
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop


async def test_cancel_before_gated_worker_starts_requeues_claim(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    queue = WorkQueue(service.pool)
    await queue.enqueue("effect", "first", {"kind": "check", "name": "deploy"})
    admitted = await service._claim_admitted(queue)  # noqa: SLF001
    assert isinstance(admitted, tuple)
    item, lane = admitted
    assert lane is not None
    service._waiting_claims[item.id] = (queue, lane, item)  # noqa: SLF001
    task = service._spawn(service._run_gated_work(lane, queue, item))  # noqa: SLF001
    task.cancel()  # Before the coroutine's first instruction.
    with caplog.at_level(logging.INFO, logger="nixbot.service"):
        await service.aclose()
    released = next(
        record
        for record in caplog.records
        if record.name == "nixbot.service"
        and record.getMessage() == "effect check lane work released unstarted"
    )
    assert log_extra(released, "work_id", "build_id", "check", "pattern") == (
        item.id,
        None,
        "deploy",
        "deploy",
    )
    row = await service.pool.fetchrow(
        "SELECT status, attempts FROM work_queue WHERE id = $1", item.id
    )
    assert (row["status"], row["attempts"]) == ("pending", 0)
    assert not lane.slots.locked()
    assert lane.active == 0
    assert lane.oldest_active_age_seconds == 0
    assert lane.last_completed_timestamp == 0


async def test_aclose_logs_superseded_unstarted_settlement(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    queue = WorkQueue(service.pool)
    await queue.enqueue("effect", "first", {"kind": "check", "name": "deploy"})
    admitted = await service._claim_admitted(queue)  # noqa: SLF001
    assert isinstance(admitted, tuple)
    item, lane = admitted
    assert lane is not None
    service._waiting_claims[item.id] = (queue, lane, item)  # noqa: SLF001
    assert await queue.enqueue("effect", "first", {"kind": "check", "name": "deploy"})
    with caplog.at_level(logging.INFO, logger="nixbot.service"):
        await service.aclose()
    settled = next(
        record
        for record in caplog.records
        if record.name == "nixbot.service"
        and record.getMessage() == "effect check lane work settled unstarted"
    )
    assert log_extra(settled, "work_id", "check", "pattern", "settlement") == (
        item.id,
        "deploy",
        "deploy",
        "superseded",
    )
    row = await service.pool.fetchrow(
        "SELECT status, error FROM work_queue WHERE id = $1", item.id
    )
    assert row["status"] == "failed"
    assert "superseded" in row["error"]
    assert not lane.slots.locked()
    assert lane.active == 0


async def test_aclose_logs_unchanged_unstarted_settlement(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    queue = WorkQueue(service.pool)
    await queue.enqueue("effect", "first", {"kind": "check", "name": "deploy"})
    admitted = await service._claim_admitted(queue)  # noqa: SLF001
    assert isinstance(admitted, tuple)
    item, lane = admitted
    assert lane is not None
    service._waiting_claims[item.id] = (queue, lane, item)  # noqa: SLF001
    await queue.finish(item.id, error="settled elsewhere")
    with caplog.at_level(logging.INFO, logger="nixbot.service"):
        await service.aclose()
    unchanged = next(
        record
        for record in caplog.records
        if record.name == "nixbot.service"
        and record.getMessage() == "effect check lane work release unchanged"
    )
    assert log_extra(unchanged, "work_id", "check", "pattern", "settlement") == (
        item.id,
        "deploy",
        "deploy",
        "unchanged",
    )
    assert not any(
        record.getMessage() == "effect check lane work released unstarted"
        for record in caplog.records
    )
    row = await service.pool.fetchrow(
        "SELECT status, error FROM work_queue WHERE id = $1", item.id
    )
    assert (row["status"], row["error"]) == ("failed", "settled elsewhere")
    assert not lane.slots.locked()
    assert lane.active == 0


async def test_saturated_lane_logs_waiting_once(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[{"pattern": "deploy", "concurrency": 1}]
    )
    queue = WorkQueue(service.pool)
    await queue.enqueue(
        "effect", "first", {"build_id": 1, "kind": "check", "name": "deploy.one"}
    )
    await queue.enqueue(
        "effect", "second", {"build_id": 2, "kind": "check", "name": "deploy.two"}
    )
    second_id = await service.pool.fetchval(
        "SELECT id FROM work_queue WHERE dedup_key = $1", "second"
    )
    with caplog.at_level(logging.INFO, logger="nixbot.service"):
        first = await service._claim_admitted(queue)  # noqa: SLF001
        assert isinstance(first, tuple)
        first_item, lane = first
        assert lane is not None
        try:
            assert await service._claim_admitted(queue) is None  # noqa: SLF001
            assert await service._claim_admitted(queue) is None  # noqa: SLF001
        finally:
            await queue.finish(first_item.id, error="cleanup")
            lane.release()
    waiting = [
        record
        for record in caplog.records
        if record.name == "nixbot.service"
        and record.getMessage() == "effect check lane work waiting"
    ]
    assert len(waiting) == 1
    assert log_extra(
        waiting[0], "work_id", "build_id", "check", "pattern", "reason"
    ) == (second_id, 2, "deploy.two", "deploy", "lane_saturated")


async def test_claim_contention_waiting_reason_is_distinct(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[{"pattern": "deploy", "concurrency": 1}]
    )
    queue = WorkQueue(service.pool)
    await queue.enqueue(
        "effect", "race", {"build_id": 4, "kind": "check", "name": "deploy"}
    )
    work_id = await service.pool.fetchval(
        "SELECT id FROM work_queue WHERE dedup_key = $1", "race"
    )

    async def lost_claim(self: WorkQueue, *, candidate_id: int = 0) -> None:
        return None

    monkeypatch.setattr(WorkQueue, "claim_next", lost_claim)
    with caplog.at_level(logging.INFO, logger="nixbot.service"):
        assert await service._claim_admitted(queue) is None  # noqa: SLF001
    assert not service.effect_check_lanes.lanes[0].slots.locked()
    waiting = [
        record
        for record in caplog.records
        if record.name == "nixbot.service"
        and record.getMessage() == "effect check lane work waiting"
    ]
    assert len(waiting) == 1
    assert log_extra(waiting[0], "work_id", "check", "reason") == (
        work_id,
        "deploy",
        "claim_contended",
    )


async def test_waiting_dedupe_tracks_latest_reason_and_is_bounded(
    make_service: ServiceFactory,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    monkeypatch.setattr(service_module, "MAX_REPORTED_WAITING", 2)
    lane = service._gated_lanes.lanes[0]  # noqa: SLF001
    payload = {"build_id": 5, "kind": "check", "name": "deploy"}
    encoded = json.dumps(payload)

    def candidate(work_id: int) -> Any:
        return SimpleNamespace(id_=work_id, kind="effect", payload=encoded)

    with caplog.at_level(logging.INFO, logger="nixbot.service"):
        service._log_check_waiting(  # noqa: SLF001
            candidate(1), payload, lane, "lane_saturated"
        )
        service._log_check_waiting(  # noqa: SLF001
            candidate(1), payload, lane, "lane_saturated"
        )
        service._log_check_waiting(  # noqa: SLF001
            candidate(1), payload, lane, "claim_contended"
        )
        service._log_check_waiting(  # noqa: SLF001
            candidate(2), payload, lane, "lane_saturated"
        )
        service._log_check_waiting(  # noqa: SLF001
            candidate(3), payload, lane, "lane_saturated"
        )
    waiting = [
        record
        for record in caplog.records
        if record.name == "nixbot.service"
        and record.getMessage() == "effect check lane work waiting"
    ]
    assert [log_extra(record, "work_id", "reason") for record in waiting] == [
        (1, "lane_saturated"),
        (1, "claim_contended"),
        (2, "lane_saturated"),
        (3, "lane_saturated"),
    ]
    assert set(service._reported_waiting) == {2, 3}  # noqa: SLF001


async def test_cancelled_candidate_claim_releases_lane(
    make_service: ServiceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    queue = WorkQueue(service.pool)
    await queue.enqueue("effect", "deploy", {"kind": "check", "name": "deploy"})
    entered = asyncio.Event()
    blocked = asyncio.Event()

    async def claim_next(*, candidate_id: int = 0) -> WorkItem | None:
        assert candidate_id
        entered.set()
        await blocked.wait()
        return None

    monkeypatch.setattr(queue, "claim_next", claim_next)
    lane = service.effect_check_lanes.lanes[0]
    task = asyncio.create_task(service._claim_admitted(queue))  # noqa: SLF001
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert lane.active == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert lane.active == 0
        assert not lane.slots.locked()
        assert lane.oldest_active_age_seconds == 0
        assert lane.last_completed_timestamp == 0
        assert (
            await service.pool.fetchval(
                "SELECT status FROM work_queue WHERE dedup_key = 'deploy'"
            )
            == "pending"
        )
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await service.aclose()


async def test_failed_candidate_claim_releases_lane(
    make_service: ServiceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    queue = WorkQueue(service.pool)
    await queue.enqueue("effect", "deploy", {"kind": "check", "name": "deploy"})

    async def claim_next(*, candidate_id: int = 0) -> WorkItem | None:
        assert candidate_id
        msg = "claim failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(queue, "claim_next", claim_next)
    try:
        with pytest.raises(RuntimeError, match="claim failed"):
            await service._claim_admitted(queue)  # noqa: SLF001
        lane = service.effect_check_lanes.lanes[0]
        assert lane.active == 0
        assert not lane.slots.locked()
        assert lane.oldest_active_age_seconds == 0
        assert lane.last_completed_timestamp == 0
        assert (
            await service.pool.fetchval(
                "SELECT status FROM work_queue WHERE dedup_key = 'deploy'"
            )
            == "pending"
        )
    finally:
        await service.aclose()


@pytest.mark.parametrize("backlog", [70, 300])
async def test_work_loop_reaches_work_behind_multiple_blocked_pages(
    make_service: ServiceFactory, backlog: int
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    queue = WorkQueue(service.pool)
    for n in range(backlog):
        await queue.enqueue(
            "effect", f"blocked-{n}", {"kind": "check", "name": "deploy"}
        )
    await queue.enqueue("effect", "free", {"kind": "check", "name": "free"})
    free_done = asyncio.Event()

    async def run(item: WorkItem) -> None:
        assert item.dedup_key == "free"
        free_done.set()

    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    lane = service._gated_lanes.lanes[0]  # noqa: SLF001
    await lane.acquire()
    loop = asyncio.create_task(service.work_loop())
    try:
        # Cross page and per-pass budget boundaries without a 5-second wait.
        await asyncio.wait_for(free_done.wait(), 2)
        assert (
            await service.pool.fetchval(
                "SELECT count(*) FROM work_queue WHERE status = 'pending'"
            )
            == backlog
        )
    finally:
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop
        lane.release()
        await service.aclose()


async def test_work_loop_restarts_oldest_first_after_full_rotation(
    make_service: ServiceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    queue = WorkQueue(service.pool)
    for n in range(301):
        await queue.enqueue(
            "effect", f"blocked-{n}", {"kind": "check", "name": "deploy"}
        )
    rotated = asyncio.Event()
    idle = asyncio.Event()
    second_started = asyncio.Event()
    release_first = asyncio.Event()
    release_rest = asyncio.Event()
    names: list[str] = []
    original_wait = service._work_event.wait  # noqa: SLF001
    original_candidates = WorkQueue.pending_candidates

    async def read_candidates(
        self: WorkQueue,
        *,
        after_created_at: Any = None,
        after_id: int = 0,
    ) -> Any:
        rows = await original_candidates(
            self, after_created_at=after_created_at, after_id=after_id
        )
        if not rows:
            rotated.set()
        return rows

    async def wait_for_work() -> None:
        if rotated.is_set():
            idle.set()
        await original_wait()

    async def run(item: WorkItem) -> None:
        names.append(item.dedup_key)
        if len(names) == 1:
            await release_first.wait()
        else:
            second_started.set()
            await release_rest.wait()

    monkeypatch.setattr(WorkQueue, "pending_candidates", read_candidates)
    monkeypatch.setattr(service._work_event, "wait", wait_for_work)  # noqa: SLF001
    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    loop = asyncio.create_task(service.work_loop())
    try:
        # The first handler holds the slot while a complete multi-pass rotation
        # reaches the real idle wait. Its normal completion must restart at zero.
        await asyncio.wait_for(idle.wait(), 2)
        assert names == ["blocked-0"]
        release_first.set()
        await asyncio.wait_for(second_started.wait(), 2)
        assert names == ["blocked-0", "blocked-1"]
    finally:
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop
        release_first.set()
        release_rest.set()
        await service.aclose()


async def test_slot_release_restarts_a_partial_rotation(
    make_service: ServiceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    queue = WorkQueue(service.pool)
    for n in range(301):
        await queue.enqueue(
            "effect", f"blocked-{n}", {"kind": "check", "name": "deploy"}
        )
    paused = asyncio.Event()
    resume = asyncio.Event()
    release_first = asyncio.Event()
    first_finished = asyncio.Event()
    second_started = asyncio.Event()
    release_rest = asyncio.Event()
    names: list[str] = []
    original_candidates = WorkQueue.pending_candidates
    original_worker = service._run_gated_work  # noqa: SLF001

    calls = 0

    async def read_candidates(
        self: WorkQueue,
        *,
        after_created_at: Any = None,
        after_id: int = 0,
    ) -> Any:
        nonlocal calls
        calls += 1
        if calls == 9 and not paused.is_set():
            paused.set()
            await resume.wait()
        return await original_candidates(
            self, after_created_at=after_created_at, after_id=after_id
        )

    async def run(item: WorkItem) -> None:
        names.append(item.dedup_key)
        if len(names) == 1:
            await release_first.wait()
        else:
            second_started.set()
            await release_rest.wait()

    async def worker(lane: Any, queue: WorkQueue, item: WorkItem) -> None:
        await original_worker(lane, queue, item)
        first_finished.set()

    monkeypatch.setattr(WorkQueue, "pending_candidates", read_candidates)
    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    service._run_gated_work = worker  # type: ignore[method-assign]  # noqa: SLF001
    loop = asyncio.create_task(service.work_loop())
    try:
        await asyncio.wait_for(paused.wait(), 2)
        release_first.set()
        await asyncio.wait_for(first_finished.wait(), 2)
        resume.set()
        await asyncio.wait_for(second_started.wait(), 2)
        assert names == ["blocked-0", "blocked-1"]
    finally:
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop
        resume.set()
        release_first.set()
        release_rest.set()
        await service.aclose()


async def test_drain_work_scans_past_bounded_pass_budget(
    make_service: ServiceFactory,
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    queue = WorkQueue(service.pool)
    for n in range(300):
        await queue.enqueue(
            "effect", f"blocked-{n}", {"kind": "check", "name": "deploy"}
        )
    await queue.enqueue("effect", "free", {"kind": "check", "name": "free"})
    lane = service.effect_check_lanes.lanes[0]
    await lane.acquire()
    seen: list[str] = []

    async def run(item: WorkItem) -> None:
        seen.append(item.dedup_key)

    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    try:
        await asyncio.wait_for(service.drain_work(), 5)
        assert seen == ["free"]
        assert (
            await service.pool.fetchval(
                "SELECT count(*) FROM work_queue WHERE status = 'pending'"
            )
            == 300
        )
    finally:
        lane.release()
        await service.aclose()


async def test_admission_filters_held_prefix_without_claim_replay(
    make_service: ServiceFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = await make_service(gated_effect_lanes=["^never$"])
    await service.pool.execute(
        """
        INSERT INTO work_queue (kind, dedup_key, payload, created_at)
        SELECT 'rerun', 'held', jsonb_build_object('n', n),
               now() - interval '1 hour'
        FROM generate_series(1, 200) AS n
        """
    )
    await service.pool.execute(
        """
        INSERT INTO work_queue (kind, dedup_key, payload, status, claimed_at)
        VALUES ('rerun', 'held', '{"n": 0}'::jsonb, 'running', now())
        """
    )
    await service.pool.execute(
        """
        INSERT INTO work_queue (kind, dedup_key, payload)
        SELECT 'report', 'free-' || n, jsonb_build_object('n', n)
        FROM generate_series(1, 25) AS n
        """
    )
    original_pending = WorkQueue.pending_candidates
    original_claim = WorkQueue.claim_next
    hint_calls = 0
    claim_calls = 0

    async def counted_pending(
        self: WorkQueue,
        *,
        after_created_at: Any = None,
        after_id: int = 0,
    ) -> Any:
        nonlocal hint_calls
        hint_calls += 1
        return await original_pending(
            self, after_created_at=after_created_at, after_id=after_id
        )

    async def counted_claim(self: WorkQueue, *, candidate_id: int = 0) -> Any:
        nonlocal claim_calls
        claim_calls += 1
        return await original_claim(self, candidate_id=candidate_id)

    monkeypatch.setattr(WorkQueue, "pending_candidates", counted_pending)
    monkeypatch.setattr(WorkQueue, "claim_next", counted_claim)
    done: list[str] = []

    async def run(item: WorkItem) -> None:
        done.append(item.dedup_key)

    service._dispatch_work = run  # type: ignore[method-assign]  # noqa: SLF001
    try:
        await asyncio.wait_for(service.drain_work(), 10)
        assert done == [f"free-{n}" for n in range(1, 26)]
        assert claim_calls == len(done)
        assert hint_calls <= len(done) + 2
    finally:
        await service.aclose()


async def test_saturated_candidate_traversal_is_keyset_linear(
    make_service: ServiceFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[{"pattern": "deploy", "concurrency": 1}]
    )
    await service.pool.execute(
        """
        INSERT INTO work_queue (kind, dedup_key, payload, created_at)
        SELECT 'effect', 'blocked-' || n,
               jsonb_build_object('kind', 'check', 'name', 'deploy'),
               now() - interval '1 hour' + make_interval(secs => n)
        FROM generate_series(0, 299) AS n
        """
    )
    lane = service.effect_check_lanes.lanes[0]
    await lane.acquire()
    original_pending = WorkQueue.pending_candidates
    rows_seen = 0
    queries = 0
    cursors: list[tuple[Any, int]] = []

    async def counted_pending(
        self: WorkQueue,
        *,
        after_created_at: Any = None,
        after_id: int = 0,
    ) -> Any:
        nonlocal queries, rows_seen
        queries += 1
        rows = await original_pending(
            self, after_created_at=after_created_at, after_id=after_id
        )
        rows_seen += len(rows)
        if rows:
            cursors.append((rows[-1].created_at, rows[-1].id_))
        return rows

    monkeypatch.setattr(WorkQueue, "pending_candidates", counted_pending)
    queue = WorkQueue(service.pool)
    try:
        while True:
            admitted = await service._claim_admitted(queue)  # noqa: SLF001
            assert not isinstance(admitted, tuple)
            if admitted is None:
                break
        assert rows_seen == 300
        assert queries == 11
        assert cursors == sorted(cursors)
        assert len(set(cursors)) == len(cursors)
    finally:
        lane.release()
        await service.aclose()


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        "null",
        '{"kind": "check", "name": null}',
        '{"kind": "check", "name": 7}',
        '{"kind": "check", "name": ["deploy"]}',
        '{"kind": "check"}',
    ],
)
async def test_invalid_candidate_payload_does_not_block_other_work(
    make_service: ServiceFactory, caplog: pytest.LogCaptureFixture, payload: str
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    queue = WorkQueue(service.pool)
    await service.pool.execute(
        "INSERT INTO work_queue (kind, dedup_key, payload) VALUES ('effect', 'bad', $1::jsonb)",
        payload,
    )
    await queue.enqueue("effect", "free", {"kind": "check", "name": "free"})
    try:
        admitted = await service._claim_admitted(queue)  # noqa: SLF001
        assert isinstance(admitted, tuple)
        item, lane = admitted
        assert (item.dedup_key, lane) == ("free", None)
        assert "invalid work candidate payload" in caplog.text
        row = await service.pool.fetchrow(
            "SELECT status, error FROM work_queue WHERE dedup_key = 'bad'"
        )
        assert row["status"] == "failed"
        assert row["error"].startswith("invalid work candidate payload: ")
        caplog.clear()
        assert await service._claim_admitted(queue) is None  # noqa: SLF001
        assert "invalid work candidate payload" not in caplog.text
    finally:
        await service.aclose()


async def test_work_loop_tracks_unstarted_gated_claim(
    make_service: ServiceFactory,
) -> None:
    service, _ = await make_service(gated_effect_lanes=["deploy"])
    await service.enqueue_work("effect", "first", {"kind": "check", "name": "deploy"})
    spawned = asyncio.Event()
    original_spawn = service._spawn  # noqa: SLF001
    seen: list[int] = []

    def cancel_at_spawn(coro: Any) -> asyncio.Task:
        task = original_spawn(coro)
        seen.extend(service._waiting_claims)  # noqa: SLF001
        task.cancel()  # Before the gated coroutine starts.
        spawned.set()
        return task

    service._spawn = cancel_at_spawn  # type: ignore[method-assign]  # noqa: SLF001
    loop = asyncio.create_task(service.work_loop())
    try:
        await asyncio.wait_for(spawned.wait(), 5)
        assert len(seen) == 1
        assert seen[0] in service._waiting_claims  # noqa: SLF001
    finally:
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop
        await service.aclose()
    row = await service.pool.fetchrow(
        "SELECT status, attempts FROM work_queue WHERE id = $1", seen[0]
    )
    assert (row["status"], row["attempts"]) == ("pending", 0)


async def test_aclose_releases_later_claim_after_release_error(
    make_service: ServiceFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[{"pattern": "deploy", "concurrency": 2}]
    )
    queue = WorkQueue(service.pool)
    for name in ("first", "second"):
        await queue.enqueue("effect", name, {"kind": "check", "name": "deploy"})
        item = await queue.claim_next()
        assert item is not None
        lane = service._gated_lanes.lanes[0]  # noqa: SLF001
        await lane.acquire()
        service._waiting_claims[item.id] = (queue, lane, item)  # noqa: SLF001
    original_release = queue.release_unstarted
    failed = next(iter(service._waiting_claims))  # noqa: SLF001

    async def release(item_id: int) -> None:
        if item_id == failed:
            raise RuntimeError(item_id)
        await original_release(item_id)

    monkeypatch.setattr(queue, "release_unstarted", release)
    await service.aclose()
    assert "unstarted work release failed" in caplog.text
    assert not service._waiting_claims  # noqa: SLF001
    assert all(lane.active == 0 for lane in service.effect_check_lanes.lanes)
    rows = await service.pool.fetch(
        "SELECT status FROM work_queue WHERE dedup_key IN ('first', 'second') ORDER BY id"
    )
    assert [row["status"] for row in rows] == ["running", "pending"]


async def test_effect_check_lane_first_match_and_only_checks(
    make_service: ServiceFactory,
) -> None:
    service, _ = await make_service(
        gated_effect_lanes=[
            {"pattern": r"^push[.]", "concurrency": 1},
            {"pattern": r"^push[.]deploy-", "concurrency": 2},
        ]
    )
    lanes = service._gated_lanes  # noqa: SLF001
    payload = {"kind": "check", "name": "push.deploy-a"}
    assert lanes.for_payload("effect", payload) is lanes.lanes[0]
    assert (
        lanes.for_payload("effect", {"kind": "push", "name": "push.deploy-a"}) is None
    )
    assert lanes.for_payload("change", {}) is None
    assert lanes.for_payload("effect", {"kind": "check", "name": "free"}) is None


# --- pure helpers ------------------------------------------------------


def test_scheduled_worktree_id_distinct_per_effect() -> None:
    when = ScheduleWhen()
    a = DueEffect(project_id=1, schedule_name="s", effect="deploy", when=when)
    b = DueEffect(project_id=1, schedule_name="s", effect="notify", when=when)
    assert scheduled_worktree_id(a) != scheduled_worktree_id(b)


def test_scheduled_worktree_id_sanitizes_traversal() -> None:
    due = DueEffect(
        project_id=1,
        schedule_name="../../../etc",
        effect="x/../../y",
        when=ScheduleWhen(),
    )
    wid = scheduled_worktree_id(due)
    assert "/" not in wid
    assert ".." not in wid


def test_resolve_credential_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    assert resolve_credential_path(Path("name")) == Path("name")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", "/run/credentials/x")
    assert resolve_credential_path(Path("name")) == Path("/run/credentials/x/name")
    assert resolve_credential_path(Path("/abs/key")) == Path("/abs/key")
    assert resolve_credential_path(None) is None


# --- composition -------------------------------------------------------


async def test_build_service_accepts_asyncpg_dsn(
    postgres_dsn: str, tmp_path: Path
) -> None:
    """SQLAlchemy-style URLs must be normalized before apply_migrations
    too, not only for the pool."""

    dsn = postgres_dsn.replace("postgresql://", "postgresql+asyncpg://")
    service, _app = await build_service(make_config(dsn, tmp_path / "state"))
    try:
        assert await service.pool.fetchval("SELECT 1") == 1
    finally:
        await service.pool.close()


async def test_visibility_fetcher_and_cache_ttl_wired(
    make_service: ServiceFactory,
) -> None:
    _service, app = await make_service(repo_acl_cache_ttl=123)
    visibility = app.state.web_context.visibility
    assert visibility.fetcher is not None
    assert visibility.cache.ttl == 123


# --- restart semantics --------------------------------------------------


async def seed_project(pool: Any, url: str) -> int:
    return await insert_project(
        pool, forge_repo_id=f"svc-{time.monotonic_ns()}", url=url
    )


async def test_aclose_cancels_in_flight_tasks(service: CIService) -> None:
    """Shutdown must cancel spawned build tasks (and await their
    cleanup), not orphan them, so an interrupted build unwinds and
    leaves itself resumable instead of being killed mid-write."""
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def long_running() -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = service._spawn(long_running())  # noqa: SLF001
    await started.wait()
    await service.aclose()
    assert task.cancelled()
    assert cancelled.is_set()
    assert not service._tasks  # noqa: SLF001


async def test_pr_close_discards_queued_changes(service: CIService) -> None:
    """A queued change event for a closed PR must not build it later."""

    pool = service.pool
    project_id = await seed_project(pool, "http://x")
    forge_repo_id = await pool.fetchval(
        "SELECT forge_repo_id FROM projects WHERE id = $1", project_id
    )
    await service.submit(
        ChangeRequest(
            forge="github",
            forge_repo_id=forge_repo_id,
            branch="refs/pull/12/head",
            commit_sha="abc",
            pr_number=12,
        )
    )
    await service.submit(
        PrClosed(forge="github", forge_repo_id=forge_repo_id, pr_number=12)
    )
    handled: list[Any] = []

    async def fake_handle(event: Any, credentials: Any = None) -> None:
        handled.append((event, credentials))

    service.orchestrator.handle_change_event = fake_handle  # type: ignore[method-assign]
    await service.drain_work()
    assert handled == []
    status = await pool.fetchval("SELECT status FROM work_queue WHERE kind = 'change'")
    assert status == "done"


async def test_build_branches_gates_branch_pushes(
    service: CIService, git_repo: tuple[Path, str]
) -> None:
    """`build_branches` in the default branch's nixbot.toml decides
    which non-default branches build."""
    repo, sha = git_repo
    (repo / "nixbot.toml").write_text('build_branches = ["release-*"]\n')
    git(repo, "add", "nixbot.toml")
    git(repo, "commit", "-m", "opt release branches into CI")

    pool = service.pool
    project_id = await seed_project(pool, f"file://{repo}")
    forge_repo_id = await pool.fetchval(
        "SELECT forge_repo_id FROM projects WHERE id = $1", project_id
    )
    handled: list[Any] = []

    async def fake_handle(event: Any, credentials: Any = None) -> None:
        handled.append(event.branch)

    service.orchestrator.handle_change_event = fake_handle  # type: ignore[method-assign]

    for branch in ("release-1.0", "random-feature"):
        await service.submit(
            ChangeRequest(
                forge="github",
                forge_repo_id=forge_repo_id,
                branch=branch,
                commit_sha=sha,
            )
        )
    await service.drain_work()
    assert handled == ["release-1.0"]


async def test_tag_push_builds_peeled_commit(
    service: CIService, git_repo: tuple[Path, str]
) -> None:
    """An annotated tag's object is peeled to its commit."""
    repo, _sha = git_repo
    commit = git(repo, "rev-parse", "HEAD")
    git(repo, "tag", "-a", "v1.0", "-m", "v1.0")
    git(repo, "tag", "nightly")
    tag_object = git(repo, "rev-parse", "v1.0")
    assert tag_object != commit

    pool = service.pool
    project_id = await seed_project(pool, f"file://{repo}")
    forge_repo_id = await pool.fetchval(
        "SELECT forge_repo_id FROM projects WHERE id = $1", project_id
    )
    # main built the tagged tree already.
    await insert_build(
        pool,
        project_id,
        commit_sha=commit,
        tree_hash=git(repo, "rev-parse", "HEAD^{tree}"),
        status="succeeded",
    )
    handled: list[tuple[str | None, str, str]] = []

    async def fake_handle(event: Any, credentials: Any = None) -> None:
        handled.append((event.tag, event.branch, event.commit_sha))

    service.orchestrator.handle_change_event = fake_handle  # type: ignore[method-assign]

    for tag, sha in (("v1.0", tag_object), ("nightly", commit)):
        await service.submit(
            ChangeRequest(
                forge="github",
                forge_repo_id=forge_repo_id,
                branch=tag,
                commit_sha=sha,
                tag=tag,
            )
        )
    await service.drain_work()
    assert handled == [("v1.0", "v1.0", commit), ("nightly", "nightly", commit)]


async def test_tag_push_waits_for_a_branch_to_build_its_commit(
    service: CIService, git_repo: tuple[Path, str]
) -> None:
    """`git push origin main v1.0` delivers both pushes in either order.
    A tag that started the build would leave main attached to it, and
    main's own onPush run would never happen. So the tag waits for a
    build of its tree, and only builds a commit no branch built on its
    last attempt."""
    repo, _sha = git_repo
    git(repo, "tag", "v1.0")
    pool = service.pool
    project_id = await seed_project(pool, f"file://{repo}")
    forge_repo_id = await pool.fetchval(
        "SELECT forge_repo_id FROM projects WHERE id = $1", project_id
    )
    handled: list[str | None] = []

    async def fake_handle(event: Any, credentials: Any = None) -> None:
        handled.append(event.tag)

    service.orchestrator.handle_change_event = fake_handle  # type: ignore[method-assign]
    await service.submit(
        ChangeRequest(
            forge="github",
            forge_repo_id=forge_repo_id,
            branch="v1.0",
            commit_sha=git(repo, "rev-parse", "v1.0"),
            tag="v1.0",
        )
    )
    await service.drain_work()
    item = await pool.fetchrow(
        "SELECT status, attempts FROM work_queue WHERE kind = 'change'"
    )
    assert (item["status"], item["attempts"]) == ("done", MAX_WORK_ATTEMPTS - 1)
    assert handled == ["v1.0"]


async def test_pr_approval_gate(
    make_service: ServiceFactory, git_repo: tuple[Path, str]
) -> None:
    """Untrusted GitHub PRs are held until approved. Approval builds
    the held head and unlocks later pushes. Trusted authors and the
    per-repo `require_approval = false` opt-out bypass the gate."""
    repo, sha = git_repo
    service, _app = await make_service(pr_approval=PrApprovalConfig(enable=True))
    pool = service.pool
    project_id = await seed_project(pool, f"file://{repo}")
    forge_repo_id = await pool.fetchval(
        "SELECT forge_repo_id FROM projects WHERE id = $1", project_id
    )
    handled: list[tuple[int | None, str]] = []
    gates: list[tuple[str, int]] = []

    async def fake_handle(event: Any, credentials: Any = None) -> None:
        handled.append((event.pr_number, event.commit_sha))

    class FakeGate:
        async def approval_required(
            self, repo: RepoInfo, sha: str, pr_number: int
        ) -> None:
            gates.append((sha, pr_number))

    service.orchestrator.handle_change_event = fake_handle  # type: ignore[method-assign]
    service.gate_poster = FakeGate()

    def pr(number: int, commit: str, association: str) -> ChangeRequest:
        return ChangeRequest(
            forge="github",
            forge_repo_id=forge_repo_id,
            branch="main",
            commit_sha=commit,
            pr_number=number,
            pr_author="github:eve",
            author_association=association,
        )

    # App/bot PRs report NONE but push to the base repo: trusted.
    await service.submit(
        dataclasses.replace(pr(4, "c0", "NONE"), head_in_base_repo=True)
    )
    await service.drain_work()
    assert handled == [(4, "c0")]
    handled.clear()

    await service.submit(pr(5, sha, "MEMBER"))
    await service.submit(pr(6, "c1", "FIRST_TIME_CONTRIBUTOR"))
    await service.submit(pr(6, "c2", "FIRST_TIME_CONTRIBUTOR"))
    await service.drain_work()
    assert handled == [(5, sha)]
    assert gates == [("c1", 6), ("c2", 6)]
    pending = await approvals_q.pending_approvals(pool, project_id=project_id)
    assert [(p.pr_number, p.commit_sha) for p in pending] == [(6, "c2")]

    await service.submit(
        PrApproved(forge="github", forge_repo_id=forge_repo_id, pr_number=6)
    )
    await service.drain_work()
    assert handled[-1] == (6, "c2")
    assert not await approvals_q.pending_approvals(pool, project_id=project_id)
    # Double click: nothing pending, no second build.
    await service.approve_pr(project_id, 6, "github:maint")
    await service.drain_work()
    assert len(handled) == 2

    await service.submit(pr(6, "c3", "FIRST_TIME_CONTRIBUTOR"))
    await service.drain_work()
    assert handled[-1] == (6, "c3")
    assert len(gates) == 2

    # Pre-approval (no held change yet) still unlocks the PR.
    await service.approve_pr(project_id, 8, "github:maint")
    await service.submit(pr(8, "c5", "NONE"))
    await service.drain_work()
    assert handled[-1] == (8, "c5")

    (repo / "nixbot.toml").write_text("require_approval = false\n")
    git(repo, "add", "nixbot.toml")
    git(repo, "commit", "-m", "opt out of the contributor gate")
    await service.submit(pr(7, "c4", "NONE"))
    await service.drain_work()
    assert handled[-1] == (7, "c4")


async def test_pr_approval_disabled_by_default(service: CIService) -> None:
    pool = service.pool
    project_id = await seed_project(pool, "http://x")
    forge_repo_id = await pool.fetchval(
        "SELECT forge_repo_id FROM projects WHERE id = $1", project_id
    )
    handled: list[Any] = []

    async def fake_handle(event: Any, credentials: Any = None) -> None:
        handled.append(event.pr_number)

    service.orchestrator.handle_change_event = fake_handle  # type: ignore[method-assign]
    await service.submit(
        ChangeRequest(
            forge="github",
            forge_repo_id=forge_repo_id,
            branch="main",
            commit_sha="c1",
            pr_number=3,
            author_association="NONE",
        )
    )
    await service.drain_work()
    assert handled == [3]


async def test_restart_gitlab_mr_build_fetches_mr_refs(
    service: CIService, git_repo: tuple[Path, str]
) -> None:
    """The re-eval restart path must fetch GitLab MR heads via
    refs/merge-requests/*, not refs/pull/*."""
    repo, _sha = git_repo

    pool = service.pool
    try:
        project_id = await insert_project(
            pool,
            forge="gitlab",
            forge_repo_id=f"svc-{time.monotonic_ns()}",
            url=f"file://{repo}",
        )
        # file:// forces the full transfer protocol. Clone before
        # the MR ref exists so only the fetch refspec can bring it
        # in (see test_orchestrator.make_gitlab_mr_env).
        await service.orchestrator.repos.fetch(
            "gitlab/acme/widget", f"file://{repo}", ["+refs/heads/*:refs/heads/*"]
        )
        git(repo, "checkout", "-b", "mrsrc")
        (repo / "mr").write_text("x")
        git(repo, "add", ".")
        git(repo, "commit", "-m", "mr")
        mr_sha = git(repo, "rev-parse", "HEAD")
        git(repo, "update-ref", "refs/merge-requests/9/head", mr_sha)
        git(repo, "checkout", "main")
        git(repo, "branch", "-D", "mrsrc")
        build_id = await insert_build(
            pool,
            project_id,
            commit_sha=mr_sha,
            status="failed",
            pr_number=9,
            error="eval boom",
        )

        reevals = capture_run_build(service)
        await service.restart_build(build_id)
        await service.drain_work()
        await asyncio.gather(*service._tasks)  # noqa: SLF001
        assert reevals == [build_id]
    finally:
        # Module-shared database: an enabled gitlab project would
        # leak into the discovery/hook-registration tests.
        await pool.execute("DELETE FROM projects WHERE id = $1", project_id)


async def test_restart_eval_failed_build_reevaluates(
    service: CIService, git_repo: tuple[Path, str]
) -> None:
    """A build that failed before eval produced attributes has nothing
    to resume. Restarting it must re-evaluate instead of aggregating an
    empty attribute set to 'succeeded'."""
    repo, sha = git_repo

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    build_id = await insert_build(
        pool, project_id, commit_sha=sha, status="failed", error="eval boom"
    )

    reevals: list[int] = []

    async def fake_run_build(
        event: Any,
        build: Any,
        worktree_path: Path,
        credentials: Any = None,
    ) -> None:
        assert await asyncio.to_thread(worktree_path.exists)
        reevals.append(build.id_)

    service.orchestrator.run_build = fake_run_build  # type: ignore[method-assign]
    await service.restart_build(build_id)
    await service.drain_work()
    await asyncio.gather(*service._tasks)  # noqa: SLF001

    assert reevals == [build_id]
    status = await pool.fetchval("SELECT status FROM builds WHERE id = $1", build_id)
    assert status != "succeeded"


async def test_restart_clears_stale_error_and_warnings(
    service: CIService, git_repo: tuple[Path, str]
) -> None:
    """A successful restart must not keep showing the old failure
    banner: builds.error / eval_warnings are cleared on the claim."""
    repo, sha = git_repo

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    build_id = await insert_build(
        pool, project_id, commit_sha=sha, status="failed", error="eval boom"
    )
    await pool.execute(
        "UPDATE builds SET eval_warnings = '[\"w\"]'::jsonb WHERE id = $1",
        build_id,
    )

    capture_run_build(service)
    await service.restart_build(build_id)
    await service.drain_work()
    await asyncio.gather(*service._tasks)  # noqa: SLF001

    row = await pool.fetchrow(
        "SELECT error, eval_warnings FROM builds WHERE id = $1", build_id
    )
    assert row["error"] is None
    assert row["eval_warnings"] is None


async def test_restart_unknown_attribute_is_a_noop(
    service: CIService, git_repo: tuple[Path, str]
) -> None:
    """Restarting a nonexistent attribute must not reset the build row,
    settle attributes, or spawn a rerun."""
    repo, sha = git_repo

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    build_id = await insert_build(
        pool, project_id, commit_sha=sha, status="failed", error="boom"
    )
    await pool.execute(
        "INSERT INTO build_attributes (build_id, attr, system, status, "
        "drv_path) VALUES ($1, 'real', 'x86_64-linux', 'succeeded', '/d')",
        build_id,
    )

    reruns = capture_run_build(service)
    await service.restart_attribute(build_id, "ghost")
    await service.drain_work()
    await asyncio.gather(*service._tasks)  # noqa: SLF001

    assert reruns == []
    row = await pool.fetchrow(
        "SELECT status, error FROM builds WHERE id = $1", build_id
    )
    assert (row["status"], row["error"]) == ("failed", "boom")
    attr_status = await pool.fetchval(
        "SELECT status FROM build_attributes WHERE build_id = $1", build_id
    )
    assert attr_status == "succeeded"


async def test_restart_failed_eval_attribute_reevaluates(
    service: CIService, git_repo: tuple[Path, str]
) -> None:
    """failed_eval attributes have no drv_path. Resetting them to
    pending must trigger a re-eval, not wedge the build in 'building'."""
    repo, sha = git_repo

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    build_id = await insert_build(pool, project_id, commit_sha=sha, status="failed")
    await pool.execute(
        "INSERT INTO build_attributes (build_id, attr, system, status, "
        "error) VALUES ($1, 'broken', 'x86_64-linux', 'failed_eval', 'e')",
        build_id,
    )

    reevals = capture_run_build(service)
    await service.restart_build(build_id)
    await service.drain_work()
    await asyncio.gather(*service._tasks)  # noqa: SLF001

    assert reevals == [build_id]
    status = await pool.fetchval("SELECT status FROM builds WHERE id = $1", build_id)
    assert status == "pending"
    # The stale row survives until a successful eval commits its
    # result. Interrupted re-evals must never lose rows.
    count = await pool.fetchval(
        "SELECT count(*) FROM build_attributes WHERE build_id = $1",
        build_id,
    )
    assert count == 1


async def test_interrupted_reeval_keeps_attribute_rows(
    service: CIService, git_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An attribute restart falls back to re-evaluation when the stored
    derivations were garbage-collected. A re-eval that never completes
    (cancel, crash) must not lose any attribute rows."""
    repo, sha = git_repo

    async def all_gcd(paths: list[str]) -> set[str]:
        return set()

    monkeypatch.setattr("nixbot.restart_dispatch.check_store_paths", all_gcd)

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    build_id = await insert_build(
        pool, project_id, commit_sha=sha, status="failed", eval_completed=True
    )
    await pool.execute(
        "INSERT INTO build_attributes (build_id, attr, system, status, drv_path) "
        "VALUES ($1, 'ok', 'x86_64-linux', 'succeeded', '/nix/store/aaa.drv'), "
        "($1, 'bad', 'x86_64-linux', 'failed', '/nix/store/bbb.drv')",
        build_id,
    )

    capture_run_build(service)  # the re-eval never records a result
    await service.restart_attribute(build_id, "bad")
    await service.drain_work()
    await asyncio.gather(*service._tasks)  # noqa: SLF001

    attrs = {
        r["attr"]: r["status"]
        for r in await pool.fetch(
            "SELECT attr, status FROM build_attributes WHERE build_id = $1", build_id
        )
    }
    assert set(attrs) == {"ok", "bad"}
    assert attrs["ok"] == "succeeded"


async def test_restart_cancelled_build_reschedules_attributes(
    service: CIService,
    git_repo: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restarting a cancelled build must rebuild its cancelled
    attributes from the stored eval results."""
    repo, sha = git_repo

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    build_id = await insert_build(pool, project_id, commit_sha=sha, status="cancelled")
    await pool.execute(
        "INSERT INTO build_attributes (build_id, attr, system, status, drv_path) "
        "VALUES ($1, 'a', 'x86_64-linux', 'cancelled', '/nix/store/a.drv'), "
        "($1, 'b', 'x86_64-linux', 'cancelled', '/nix/store/b.drv')",
        build_id,
    )

    async def fake_check_store_paths(drvs: list[str]) -> set[str]:
        return set(drvs)

    monkeypatch.setattr(
        "nixbot.restart_dispatch.check_store_paths", fake_check_store_paths
    )

    rescheduled: list[list[str]] = []

    async def fake_rerun_pending_attributes(
        info: Any, build: Any, pending_jobs: Any, credentials: Any = None
    ) -> None:
        rescheduled.append(sorted(job.attr for job in pending_jobs))

    service.orchestrator.rerun_pending_attributes = fake_rerun_pending_attributes  # type: ignore[method-assign]
    await service.restart_build(build_id)
    await service.drain_work()
    await asyncio.gather(*service._tasks)  # noqa: SLF001

    assert rescheduled == [["a", "b"]]


async def test_restart_cancelled_mid_eval_reevaluates(
    service: CIService, git_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build cancelled mid-eval has a partial attribute set with
    eval_completed unset. Restarting must re-evaluate, not resume the
    partial set, even when its derivations are still in the store."""
    repo, sha = git_repo

    async def all_valid(paths: list[str]) -> set[str]:
        return set(paths)

    monkeypatch.setattr("nixbot.restart_dispatch.check_store_paths", all_valid)

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    # Post-reset state: status and attrs back to pending, but a mid-eval
    # cancellation never set eval_completed.
    build_id = await insert_build(
        pool,
        project_id,
        commit_sha=sha,
        status="pending",
        eval_completed=False,
    )
    await pool.execute(
        "INSERT INTO build_attributes (build_id, attr, system, status, "
        "drv_path) VALUES ($1, 'partial', 'x86_64-linux', 'pending', "
        "'/nix/store/p.drv')",
        build_id,
    )

    reevals = capture_run_build(service)
    resumes = capture_resume(service)
    await restart_dispatch.rerun(service, build_id)

    assert resumes == []
    assert reevals == [build_id]


async def test_restart_while_unwinding_waits_then_runs(
    service: CIService,
    git_repo: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restart clicked while the old run is still unwinding (e.g.
    right after a cancel) must neither reset rows under that run nor
    drop the rerun: it waits for the run to release the build."""
    repo, sha = git_repo

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    build_id = await insert_build(pool, project_id, commit_sha=sha, status="cancelled")
    await pool.execute(
        "INSERT INTO build_attributes (build_id, attr, system, status, drv_path) "
        "VALUES ($1, 'a', 'x86_64-linux', 'cancelled', '/nix/store/a.drv')",
        build_id,
    )

    async def fake_check_store_paths(drvs: list[str]) -> set[str]:
        return set(drvs)

    monkeypatch.setattr(
        "nixbot.restart_dispatch.check_store_paths", fake_check_store_paths
    )

    rescheduled: list[int] = []

    async def fake_rerun_pending_attributes(
        info: Any, build: Any, pending_jobs: Any, credentials: Any = None
    ) -> None:
        rescheduled.append(build.id_)

    service.orchestrator.rerun_pending_attributes = fake_rerun_pending_attributes  # type: ignore[method-assign]

    # Simulate the cancelled run still unwinding.
    service.orchestrator.cancel_events[build_id] = asyncio.Event()
    await service.restart_build(build_id)
    drain = asyncio.create_task(service.drain_work())
    await asyncio.sleep(0.05)
    assert not drain.done()
    assert rescheduled == []
    assert (
        await pool.fetchval("SELECT status FROM builds WHERE id = $1", build_id)
        == "cancelled"
    )

    # Old run finished. The waiting rerun now resets and goes through.
    service.orchestrator.release_run(build_id)
    await drain
    await asyncio.gather(*service._tasks)  # noqa: SLF001
    assert rescheduled == [build_id]
    assert (
        await pool.fetchval("SELECT status FROM builds WHERE id = $1", build_id)
        == "pending"
    )


async def test_restart_attribute_while_build_running(
    service: CIService, git_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restarting one attribute of a build that is still running must
    not reset rows under the live run. Otherwise the run finishes onto
    the reset rows: nothing re-executes and the build ends terminal
    with started_at NULL ("took \u2014" in the UI)."""
    from nixbot.repos import repo_info  # noqa: PLC0415

    from .test_orchestrator import FakeExecutor  # noqa: PLC0415

    repo, sha = git_repo

    async def all_valid(paths: list[str]) -> set[str]:
        return set(paths)

    monkeypatch.setattr("nixbot.restart_dispatch.check_store_paths", all_valid)

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    build_id = await insert_build(
        pool, project_id, commit_sha=sha, status="pending", eval_completed=True
    )
    await pool.execute(
        "INSERT INTO build_attributes (build_id, attr, system, status, drv_path) "
        "VALUES ($1, 'a', 'x86_64-linux', 'pending', '/nix/store/a.drv'), "
        "($1, 'b', 'x86_64-linux', 'pending', '/nix/store/b.drv')",
        build_id,
    )
    executor = FakeExecutor(gate=asyncio.Event())
    service.orchestrator.executor = executor
    project = await service.repo_store.by_id(project_id)
    assert project is not None
    build = await builds_q.get_build(pool, id_=build_id)
    assert build is not None

    run = asyncio.create_task(
        service.orchestrator.rerun_pending_attributes(
            repo_info(project), build, [mk_job("a"), mk_job("b")]
        )
    )
    await wait_started(executor.started, run)

    await service.restart_attribute(build_id, "a")
    drain = asyncio.create_task(service.drain_work())
    # The restart must not have touched rows owned by the live run.
    assert (
        await pool.fetchval("SELECT status FROM builds WHERE id = $1", build_id)
        == "building"
    )
    assert executor.gate is not None
    executor.gate.set()
    await run
    await drain
    await asyncio.gather(*service._tasks)  # noqa: SLF001

    row = await pool.fetchrow(
        "SELECT status, started_at, finished_at FROM builds WHERE id = $1", build_id
    )
    assert row["status"] == "succeeded"
    assert row["started_at"] is not None
    assert row["finished_at"] >= row["started_at"]
    attr = await pool.fetchrow(
        "SELECT status, started_at FROM build_attributes "
        "WHERE build_id = $1 AND attr = 'a'",
        build_id,
    )
    assert (attr["status"], attr["started_at"] is not None) == ("succeeded", True)
    # 'a' ran in the original run and again for the restart.
    assert sorted(executor.built) == ["a", "a", "b"]


# --- cancel of a non-running build ---------------------------------------


class RecordingReporter(NullStatusReporter):
    def __init__(self) -> None:
        self.finished: list[tuple[int, str, int]] = []

    async def build_finished(self, event: Any, build: Any, result: BuildResult) -> None:
        self.finished.append((build.id_, result.status, result.generation))


async def test_cancel_not_running_posts_forge_status(service: CIService) -> None:
    pool = service.pool
    project_id = await seed_project(pool, "http://example/repo")
    build_id = await insert_build(pool, project_id, commit_sha="c1", status="building")
    reporter = RecordingReporter()
    service.orchestrator.reporter = reporter

    await service.cancel_build(build_id)

    assert (
        await pool.fetchval("SELECT status FROM builds WHERE id = $1", build_id)
        == "cancelled"
    )
    assert len(reporter.finished) == 1
    reported_id, status, generation = reporter.finished[0]
    assert (reported_id, status) == (build_id, "cancelled")
    assert generation == 1  # bumped so stale posts lose

    # Cancelling again is a no-op: no duplicate forge status.
    await service.cancel_build(build_id)
    assert len(reporter.finished) == 1


async def test_check_rerequested_dispatch(service: CIService) -> None:
    """GitHub Re-run button: per-attr name -> attribute restart,
    summary / suite -> full restart, foreign external_id falls back
    to the head_sha lookup."""
    pool = service.pool
    project_id = await seed_project(pool, "http://example/repo")
    forge_repo_id = await pool.fetchval(
        "SELECT forge_repo_id FROM projects WHERE id = $1", project_id
    )
    build_id = await insert_build(pool, project_id, commit_sha="deadbeef")
    await pool.execute(
        "INSERT INTO build_attributes (build_id, attr, system, status) "
        "VALUES ($1, 'flaky', 'x86_64-linux', 'failed')",
        build_id,
    )
    store = CommitStatusStore(pool)
    await store.set(
        project_id, "deadbeef", "nixbot/nix-build", PostedStatus(StatusState.success)
    )
    await store.set(
        project_id,
        "deadbeef",
        "nixbot/nix-build a",
        PostedStatus(StatusState.failure, "flaky"),
    )

    calls: list[tuple[int, str | None]] = []

    async def fake_restart(build_id: int, *, attr: str | None) -> None:
        calls.append((build_id, attr))

    service._restart = fake_restart  # type: ignore[method-assign,assignment]  # noqa: SLF001

    base = {"forge": "github", "forge_repo_id": forge_repo_id, "head_sha": "deadbeef"}
    await service.submit(
        CheckRerequested(**base, build_id=build_id, name="nixbot/nix-build a")
    )
    await service.submit(
        CheckRerequested(**base, build_id=build_id, name="nixbot/nix-build")
    )
    # check_suite: no build_id, no name. Resolved via LatestBuildForSha.
    await service.submit(CheckRerequested(**base))
    # external_id from another project's app must not be honoured.
    await service.submit(CheckRerequested(**base, build_id=99999999))
    assert calls == [
        (build_id, "flaky"),
        (build_id, None),
        (build_id, None),
        (build_id, None),
    ]


async def test_cancel_not_running_settles_attribute_rows(service: CIService) -> None:
    """Direct cancel (no running task) must not leave pending/building
    attribute rows non-terminal forever."""

    pool = service.pool
    project_id = await seed_project(pool, "http://example/repo")
    build_id = await insert_build(pool, project_id, commit_sha="c2", status="building")
    await pool.execute(
        "INSERT INTO build_attributes (build_id, attr, system, status) "
        "VALUES ($1, 'p', 'x', 'pending'), ($1, 'b', 'x', 'building'), "
        "($1, 'ok', 'x', 'succeeded')",
        build_id,
    )
    service.orchestrator.reporter = RecordingReporter()

    await service.cancel_build(build_id)

    rows = await pool.fetch(
        "SELECT attr, status FROM build_attributes WHERE build_id = $1",
        build_id,
    )
    statuses = {row["attr"]: row["status"] for row in rows}
    assert statuses == {
        "p": "cancelled",
        "b": "cancelled",
        "ok": "succeeded",
    }


async def test_cancel_attribute_not_running_reaggregates_build(
    service: CIService,
) -> None:
    """Direct attribute cancel must re-aggregate the build. Otherwise
    the build stays 'building' forever with all rows terminal."""

    pool = service.pool
    project_id = await seed_project(pool, "http://example/repo")
    build_id = await insert_build(pool, project_id, commit_sha="c3", status="building")
    await pool.execute(
        "INSERT INTO build_attributes (build_id, attr, system, status) "
        "VALUES ($1, 'only', 'x', 'pending')",
        build_id,
    )
    service.orchestrator.reporter = RecordingReporter()

    await service.cancel_attribute(build_id, "only")

    assert (
        await pool.fetchval(
            "SELECT status FROM build_attributes WHERE build_id = $1 AND attr = 'only'",
            build_id,
        )
        == "cancelled"
    )
    assert (
        await pool.fetchval("SELECT status FROM builds WHERE id = $1", build_id)
        == "cancelled"
    )


# --- pull-based projects --------------------------------------------------


async def test_pull_based_projects_synced_and_buildable(
    make_service: ServiceFactory, tmp_path: Path
) -> None:
    """Polled head changes are dropped unless an enabled projects row
    exists for forge='pull_based'."""

    key = tmp_path / "id_ed25519"
    key.write_text("fake-key")

    def config_with(names: list[str]) -> PullBasedConfig:
        return PullBasedConfig(
            repositories={
                name: PullBasedRepository(
                    name=name,
                    default_branch="main",
                    url=f"ssh://git@example.com/x/{name}.git",
                    ssh_private_key_file=key,
                )
                for name in names
            }
        )

    service, _app = await make_service(pull_based=config_with(["myrepo", "obsolete"]))
    pool = service.pool
    await service.discover_once()
    row = await pool.fetchrow(
        "SELECT * FROM projects WHERE forge = 'pull_based' AND forge_repo_id = 'myrepo'"
    )
    assert row is not None
    assert row["enabled"] is True
    assert row["default_branch"] == "main"

    events: list[Any] = []

    async def fake_handle(event: Any, credentials: Any = None) -> None:
        events.append((event, credentials))

    service.orchestrator.handle_change_event = fake_handle  # type: ignore[method-assign]
    await service.submit(
        ChangeRequest(
            forge="pull_based",
            forge_repo_id="myrepo",
            branch="main",
            commit_sha="abc",
        )
    )
    await service.drain_work()
    assert len(events) == 1
    event, credentials = events[0]
    assert event.repo.forge == "pull_based"
    # SSH credentials resolved for the polled repository.
    assert credentials.ssh_private_key_file == key

    # Disabled rows of repos removed from the config are pruned (issue #76)
    await pool.execute(
        "UPDATE projects SET enabled = FALSE "
        "WHERE forge = 'pull_based' AND forge_repo_id = 'obsolete'"
    )
    service.config = service.config.model_copy(
        update={"pull_based": config_with(["myrepo"])}
    )
    await service.discover_once()
    rows = {
        r["forge_repo_id"]: r["enabled"]
        for r in await pool.fetch(
            "SELECT * FROM projects WHERE forge = 'pull_based' "
            "AND forge_repo_id IN ('myrepo', 'obsolete')"
        )
    }
    assert rows == {"myrepo": True}


# --- discovery topic handling ----------------------------------------------


class StubGitHub:
    def __init__(self, repos: list[DiscoveredRepo]) -> None:
        self.repos = repos

    async def discover_repos(self) -> list[DiscoveredRepo]:
        return self.repos


async def test_topic_does_not_hard_filter_discovery(
    make_service: ServiceFactory, tmp_path: Path
) -> None:
    """The topic is a one-shot legacy import aid. Repos without it must
    still be discovered (disabled) so admins can enable them in the UI."""

    secret = tmp_path / "gh.pem"
    secret.write_text("k")
    webhook_secret = tmp_path / "webhook-secret"
    webhook_secret.write_text("s")
    service, _app = await make_service(
        github={
            "id": 1,
            "secret_key_file": str(secret),
            "webhook_secret_file": str(webhook_secret),
            "filters": {"topic": "build-with-buildbot"},
        }
    )
    pool = service.pool
    service.github = StubGitHub(  # type: ignore[assignment]
        [
            DiscoveredRepo(
                forge="github",
                forge_repo_id="999001",
                owner="acme",
                repo="untagged",
                default_branch="main",
                clone_url="http://example/acme/untagged",
                private=False,
                topics=(),
            )
        ]
    )
    await service.discover_once()
    row = await pool.fetchrow(
        "SELECT * FROM projects WHERE forge = 'github' AND forge_repo_id = '999001'"
    )
    assert row is not None
    assert row["name"] == "untagged"


async def test_startup_reevaluates_interrupted_eval(
    service: CIService, git_repo: tuple[Path, str]
) -> None:
    """A build interrupted mid-eval (no attribute rows) re-evaluates at
    startup instead of being marked failed."""
    repo, sha = git_repo

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    build_id = await insert_build(pool, project_id, commit_sha=sha, status="evaluating")

    reevals = capture_run_build(service)
    await _startup(service)
    await service.drain_work()
    await asyncio.gather(*service._tasks)  # noqa: SLF001

    # The shared database may hold other tests' unfinished builds.
    assert build_id in reevals
    status = await pool.fetchval("SELECT status FROM builds WHERE id = $1", build_id)
    assert status != "failed"


async def test_rerun_of_interrupted_eval_reevaluates(
    service: CIService, git_repo: tuple[Path, str]
) -> None:
    """A crash mid-evaluation leaves a partial attribute set. Resuming
    only those rows would report success for a build that never
    finished evaluating. It must re-evaluate."""
    repo, sha = git_repo

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    build_id = await insert_build(pool, project_id, commit_sha=sha, status="evaluating")
    await pool.execute(
        "INSERT INTO build_attributes (build_id, attr, system, status, "
        "drv_path) VALUES ($1, 'partial', 'x86_64-linux', 'pending', "
        "'/nix/store/p.drv')",
        build_id,
    )

    reevals = capture_run_build(service)
    resumes = capture_resume(service)
    await restart_dispatch.rerun(service, build_id)

    assert resumes == []
    assert reevals == [build_id]


async def test_rerun_resumes_building_rows_and_keeps_finished(
    service: CIService, git_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that crashed with an attribute in 'building' resumes that
    attribute. Already-finished rows are kept, not re-evaluated away."""
    repo, sha = git_repo

    async def all_valid(paths: list[str]) -> set[str]:
        return set(paths)

    monkeypatch.setattr("nixbot.restart_dispatch.check_store_paths", all_valid)

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    build_id = await insert_build(pool, project_id, commit_sha=sha, status="building")
    await pool.execute(
        "INSERT INTO build_attributes (build_id, attr, system, status, "
        "drv_path) VALUES "
        "($1, 'done', 'x86_64-linux', 'succeeded', '/nix/store/d.drv'), "
        "($1, 'mid', 'x86_64-linux', 'building', '/nix/store/m.drv')",
        build_id,
    )

    reevals = capture_run_build(service)
    resumed_attrs: list[str] = []

    async def fake_resume(
        info: Any, build: Any, jobs: Any, credentials: Any = None
    ) -> None:
        resumed_attrs.extend(job.attr for job in jobs)

    service.orchestrator.rerun_pending_attributes = fake_resume  # type: ignore[method-assign, assignment]
    await restart_dispatch.rerun(service, build_id)

    assert reevals == []
    assert resumed_attrs == ["mid"]
    kept = await pool.fetchval(
        "SELECT status FROM build_attributes WHERE build_id = $1 AND attr = 'done'",
        build_id,
    )
    assert kept == "succeeded"


async def test_rerun_reevaluates_when_drv_paths_were_garbage_collected(
    service: CIService, git_repo: tuple[Path, str]
) -> None:
    """Stored drv paths can be GC'd between the build and its restart;
    blindly rerunning them fails with "path does not exist". Missing
    drvs must fall back to a re-evaluation."""
    repo, sha = git_repo

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    build_id = await insert_build(pool, project_id, commit_sha=sha, status="building")
    await pool.execute(
        "INSERT INTO build_attributes (build_id, attr, system, status, "
        "drv_path) VALUES ($1, 'gone', 'x86_64-linux', 'pending', "
        "'/nix/store/gcd.drv')",
        build_id,
    )

    reevals = capture_run_build(service)
    resumes = capture_resume(service)
    # The real path checker: /nix/store/gcd.drv does not exist.
    await restart_dispatch.rerun(service, build_id)

    assert resumes == []
    assert reevals == [build_id]


async def test_reeval_failure_marks_build_failed(
    service: CIService, git_repo: tuple[Path, str]
) -> None:
    """A failed re-eval marks the build failed instead of leaving it
    pending."""
    repo, sha = git_repo

    pool = service.pool
    project_id = await seed_project(pool, str(repo))
    build_id = await insert_build(
        pool, project_id, commit_sha=sha, status="failed", error="boom"
    )

    async def broken_run_build(
        event: Any,
        build: Any,
        worktree_path: Path,
        credentials: Any = None,
    ) -> None:
        msg = "eval exploded"
        raise RuntimeError(msg)

    service.orchestrator.run_build = broken_run_build  # type: ignore[method-assign]
    await service.restart_build(build_id)
    await service.drain_work()
    await asyncio.gather(*service._tasks, return_exceptions=True)  # noqa: SLF001

    row = await pool.fetchrow(
        "SELECT status, error FROM builds WHERE id = $1", build_id
    )
    assert row["status"] == "failed"
    assert "re-evaluation" in row["error"]


async def test_gitlab_discovery_and_hook_registration(
    make_service: ServiceFactory, tmp_path: Path
) -> None:
    forge = FakeGitlab(
        [
            {
                "id": 41,
                "path_with_namespace": "Mic92/dotfiles",
                "default_branch": "main",
                "http_url_to_repo": "https://gitlab.com/Mic92/dotfiles.git",
                "visibility": "public",
            }
        ],
        token="glpat-x",
    )

    token = tmp_path / "gitlab-token"
    token.write_text("glpat-x")
    service, _app = await make_service(gitlab={"token_file": str(token)})
    pool = service.pool
    service.gitlab = forge.client(base_url="https://gitlab.com")
    await service.discover_once()
    project = await pool.fetchrow(
        "SELECT * FROM projects WHERE forge = 'gitlab' AND forge_repo_id = '41'"
    )
    assert project is not None
    assert project["name"] == "dotfiles"
    assert not forge.created  # disabled projects get no hook

    await pool.execute(
        "UPDATE projects SET enabled = TRUE WHERE id = $1", project["id"]
    )
    await service._register_hooks()  # noqa: SLF001
    assert forge.created[0]["url"] == "http://ci.test/webhooks/gitlab"
    secret = await pool.fetchval(
        "SELECT secret FROM webhook_secrets WHERE project_id = $1",
        project["id"],
    )
    assert forge.created[0]["token"] == secret


async def test_health_serves_while_startup_blocks(
    postgres_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The HTTP server binds while discovery/recovery still run."""

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = make_config(postgres_dsn, tmp_path / "state", http_port=port)

    started = asyncio.Event()

    async def stalled_startup(service: object) -> None:
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr("nixbot.bootstrap._startup", stalled_startup)
    runner = asyncio.create_task(run_service(config))
    try:
        await asyncio.wait_for(started.wait(), timeout=30)
        async with httpx.AsyncClient() as client:
            for _ in range(100):
                try:
                    response = await client.get(f"http://127.0.0.1:{port}/health")
                    break
                except httpx.TransportError:
                    await asyncio.sleep(0.1)
            else:
                msg = "server did not bind while startup was blocked"
                raise AssertionError(msg)
        assert response.status_code == 200
    finally:
        runner.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await runner
