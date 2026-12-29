"""Attribute restarts that join the live run of their build, through the
real work queue and dispatcher."""

# ruff: noqa: ARG002, ASYNC110 (stub arguments, polled database rows)

from __future__ import annotations

import asyncio
import contextlib
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from nixbot.bootstrap import build_service
from nixbot.build_scheduler import BuildOutcome
from nixbot.effects import EffectMeta
from nixbot.events import ChangeEvent
from nixbot.repos import repo_info
from nixbot.work_queue import WorkQueue

from .support import (
    WAIT_STARTED_TIMEOUT,
    FakeEffects,
    attribute_statuses,
    insert_project,
    make_config,
    mk_job,
    wait_started,
)
from .test_orchestrator import (
    FakeEvalRunner,
    RecordingReporter,
    add_commit,
    build_status,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

    from nixbot.events import RepoInfo
    from nixbot.models import NixEvalJobSuccess
    from nixbot.nix_eval import EvalResult
    from nixbot.service import CIService

pytestmark = pytest.mark.usefixtures("fresh_work_queue")

# c depends on a: it fails with a, and is restarted on its own.
JOBS = [mk_job("a"), mk_job("b"), mk_job("c", deps=["a"])]


@dataclass
class GatedExecutor:
    """Builds end when the gate of their attribute opens, or cancelled."""

    outcomes: dict[str, BuildOutcome] = field(default_factory=dict)
    built: list[str] = field(default_factory=list)
    gates: defaultdict[str, asyncio.Event] = field(
        default_factory=lambda: defaultdict(asyncio.Event)
    )

    def open(self, *attrs: str) -> None:
        for attr in attrs:
            self.gates[attr].set()

    def close(self) -> None:
        self.gates.clear()

    async def build_attribute(
        self,
        build_key: object,
        job: NixEvalJobSuccess,
        log_writer: object,
        cwd: Path,
        cancel_event: asyncio.Event | None = None,
        *_args: Any,
        **kwargs: Any,
    ) -> BuildOutcome:
        assert cancel_event is not None
        if cancel_event.is_set() or not await kwargs["on_start"]():
            return BuildOutcome.cancelled
        self.built.append(job.attr)
        outcome = self.outcomes.get(job.attr, BuildOutcome.success)
        waits = {
            asyncio.create_task(event.wait())
            for event in (self.gates[job.attr], cancel_event)
        }
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
        return BuildOutcome.cancelled if cancel_event.is_set() else outcome


@dataclass
class Env:
    service: CIService
    project: RepoInfo
    upstream: Path
    executor: GatedExecutor
    reporter: RecordingReporter
    effects: FakeEffects
    dispatcher: asyncio.Task[None] | None = None

    def dispatch(self) -> None:
        self.dispatcher = asyncio.create_task(self.service.work_loop())

    async def stop(self) -> None:
        if self.dispatcher is not None:
            self.dispatcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.dispatcher
        await self.service.aclose()

    async def push(self, name: str) -> int:
        build = await self.service.orchestrator.handle_change_event(
            ChangeEvent(
                repo=self.project,
                branch="main",
                commit_sha=add_commit(self.upstream, name),
            )
        )
        assert build is not None
        return build.id_

    async def failed_build(self) -> int:
        """A finished build: a and b failed, c failed with a."""
        self.executor.outcomes = dict.fromkeys("ab", BuildOutcome.failure)
        self.executor.open("a", "b")
        build_id = await self.push("failed")
        assert await self.attrs(build_id) == {
            "a": "failed",
            "b": "failed",
            "c": "dependency_failed",
        }
        self.executor.outcomes.clear()
        self.executor.built.clear()
        self.executor.close()
        self.reporter.events.clear()
        return build_id

    async def attrs(self, build_id: int) -> dict[str, str]:
        return await attribute_statuses(self.service.pool, build_id)

    async def reached(self, build_id: int, **statuses: str) -> None:
        async with asyncio.timeout(WAIT_STARTED_TIMEOUT):
            while not statuses.items() <= (await self.attrs(build_id)).items():
                await asyncio.sleep(0.01)

    def reports(self) -> list[str]:
        """Build results posted to the forge."""
        return [event[2] for event in self.reporter.events if event[0] == "finished"]

    async def queue_has(self, status: str) -> None:
        while not await self.service.pool.fetchval(
            "SELECT count(*) FROM work_queue WHERE status = $1", status
        ):
            await asyncio.sleep(0.01)

    async def idle(self) -> None:
        while await self.service.pool.fetchval(
            "SELECT count(*) FROM work_queue WHERE status IN ('pending', 'running')"
        ):
            await asyncio.sleep(0.01)


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(WAIT_STARTED_TIMEOUT):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.fixture
async def env(postgres_dsn: str, tmp_path: Path, upstream: Path) -> AsyncIterator[Env]:
    service, _app = await build_service(make_config(postgres_dsn, tmp_path / "state"))
    # Crash recovery resumes every unfinished build of the module's database.
    await service.pool.execute("DELETE FROM builds")
    project_id = await insert_project(
        service.pool, forge_repo_id=f"join-{tmp_path.name}", url=str(upstream)
    )
    project = await service.repo_store.by_id(project_id)
    assert project is not None

    async def all_valid(paths: list[str]) -> set[str]:
        return set(paths)

    async def no_gcroot(*_args: object) -> None:
        pass

    executor = GatedExecutor()
    reporter = RecordingReporter()
    effects = FakeEffects(push={"deploy": EffectMeta()})
    orchestrator = service.orchestrator
    orchestrator.executor = executor
    orchestrator.eval_runner = FakeEvalRunner(JOBS)
    orchestrator.reporter = reporter
    orchestrator.effects = effects
    orchestrator.register_gcroot = no_gcroot
    orchestrator.check_store_paths = all_valid
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("nixbot.restart_dispatch.check_store_paths", all_valid)
        env = Env(service, repo_info(project), upstream, executor, reporter, effects)
        yield env
        await env.stop()
    await service.pool.close()


@pytest.mark.parametrize("queued_first", [False, True], ids=["later", "queued"])
async def test_restarts_of_a_build_run_at_the_same_time(
    env: Env, *, queued_first: bool
) -> None:
    """Also when the first restart already builds as the others arrive.
    The build reports and runs its effects once, after the last one."""
    build_id = await env.failed_build()
    if not queued_first:
        env.dispatch()
    await env.service.restart_attribute(build_id, "a")
    if not queued_first:
        await until(lambda: env.executor.built == ["a"])
    await env.service.restart_attribute(build_id, "b")
    await env.service.restart_attribute(build_id, "c")
    if queued_first:
        env.dispatch()

    await until(lambda: sorted(env.executor.built) == ["a", "b", "c"])
    env.executor.open("b")
    await env.reached(build_id, b="succeeded")
    assert env.reports() == []
    assert await build_status(env.service.pool, build_id) == "building"
    assert env.effects.ran == []

    env.executor.open("a", "c")
    await env.idle()
    assert set((await env.attrs(build_id)).values()) == {"succeeded"}
    assert env.reports() == ["succeeded"]
    assert env.effects.ran == ["deploy"]
    assert sorted(env.executor.built) == ["a", "b", "c"]


async def test_one_failed_restart_fails_the_build(env: Env) -> None:
    build_id = await env.failed_build()
    env.executor.outcomes["b"] = BuildOutcome.failure
    env.executor.open("a", "b", "c")
    for attr in "abc":
        await env.service.restart_attribute(build_id, attr)
    env.dispatch()
    await env.idle()
    assert await env.attrs(build_id) == {
        "a": "succeeded",
        "b": "failed",
        "c": "succeeded",
    }
    assert env.reports() == ["failed"]
    assert env.effects.ran == []


class StreamingEvalRunner(FakeEvalRunner):
    async def run(self, *args: Any, **kwargs: Any) -> EvalResult:
        await kwargs["on_jobs"](list(self.jobs))
        return await super().run(*args, **kwargs)


@pytest.mark.parametrize("evaluating", [False, True], ids=["evaluated", "evaluating"])
async def test_restart_joins_a_build_that_still_runs(
    env: Env, *, evaluating: bool
) -> None:
    """The failed attributes are restarted before the build ended, so it
    never reports their failure. The evaluation must end first: until
    then the stored attributes are incomplete."""
    evaluated = asyncio.Event()
    if not evaluating:
        evaluated.set()
    env.service.orchestrator.eval_runner = StreamingEvalRunner(JOBS, block=evaluated)
    env.executor.outcomes["a"] = BuildOutcome.failure
    env.executor.open("a", "c")
    env.dispatch()
    push = asyncio.create_task(env.push("live"))
    await wait_started(env.reporter.started, push)
    _, build_id = env.reporter.events[-1]
    await env.reached(build_id, a="failed", b="building", c="dependency_failed")

    env.executor.outcomes.clear()
    await env.service.restart_attribute(build_id, "a")
    await env.service.restart_attribute(build_id, "c")
    if evaluating:
        await env.queue_has("running")
        assert sorted(env.executor.built) == ["a", "b"]
        evaluated.set()
    await until(lambda: sorted(env.executor.built) == ["a", "a", "b", "c"])
    assert not push.done()
    env.executor.open("b")
    assert await push == build_id
    env.service.wake_work()
    await env.idle()
    assert set((await env.attrs(build_id)).values()) == {"succeeded"}
    assert env.reports() == ["succeeded"]
    assert env.effects.ran == ["deploy"]


async def test_restart_of_a_building_attribute_starts_it_again(env: Env) -> None:
    build_id = await env.failed_build()
    env.dispatch()
    await env.service.restart_attribute(build_id, "a")
    for n in (1, 2):
        await until(lambda n=n: env.executor.built == ["a"] * n)  # type: ignore[misc]
        await env.service.restart_attribute(build_id, "a")
    await until(lambda: env.executor.built == ["a"] * 3)
    env.executor.open("a")
    await env.idle()
    assert (await env.attrs(build_id))["a"] == "succeeded"
    # b and c still count as failed.
    assert env.reports() == ["failed"]
    assert env.executor.built == ["a"] * 3


async def test_whole_restart_ends_the_joined_ones(env: Env) -> None:
    build_id = await env.failed_build()
    env.dispatch()
    await env.service.restart_attribute(build_id, "a")
    await until(lambda: env.executor.built == ["a"])
    await env.service.restart_attribute(build_id, "b")
    await until(lambda: env.executor.built == ["a", "b"])
    env.executor.built.clear()

    await env.service.restart_build(build_id)
    await until(lambda: sorted(env.executor.built) == ["a", "b", "c"])
    env.executor.open("a", "b", "c")
    await env.idle()
    assert set((await env.attrs(build_id)).values()) == {"succeeded"}
    assert env.reports() == ["failed", "succeeded"]
    assert env.effects.ran == ["deploy"]


async def test_restart_does_not_overtake_a_whole_restart(env: Env) -> None:
    build_id = await env.failed_build()
    await env.service.restart_attribute(build_id, "a")
    await env.service.restart_build(build_id)
    await env.service.restart_attribute(build_id, "b")
    env.dispatch()
    await until(lambda: env.executor.built == ["a"])
    await asyncio.sleep(0.1)
    assert env.executor.built == ["a"]
    env.executor.open("a", "b", "c")
    await env.idle()
    assert set((await env.attrs(build_id)).values()) == {"succeeded"}


async def test_cancelled_build_does_not_swallow_a_later_restart(env: Env) -> None:
    build_id = await env.failed_build()
    env.dispatch()
    await env.service.restart_attribute(build_id, "a")
    await until(lambda: env.executor.built == ["a"])
    await env.service.restart_attribute(build_id, "b")
    await until(lambda: env.executor.built == ["a", "b"])

    await env.service.cancel_build(build_id)
    await env.service.restart_attribute(build_id, "c")
    await until(lambda: env.executor.built == ["a", "b", "c"])
    env.executor.open("c")
    await env.idle()
    assert await env.attrs(build_id) == {
        "a": "cancelled",
        "b": "cancelled",
        "c": "succeeded",
    }
    # c had failed before, and that counts more than a cancelled attribute.
    assert env.reports() == ["failed", "cancelled"]


async def test_joined_restarts_resume_after_a_crash(env: Env) -> None:
    build_id = await env.failed_build()
    env.dispatch()
    await env.service.restart_attribute(build_id, "a")
    await until(lambda: env.executor.built == ["a"])
    await env.service.restart_attribute(build_id, "b")
    await until(lambda: env.executor.built == ["a", "b"])
    await env.stop()
    assert env.reports() == []
    env.executor.built.clear()

    await WorkQueue(env.service.pool).settle_interrupted()
    await env.service.recover_unfinished_builds()
    env.dispatch()
    await until(lambda: sorted(env.executor.built) == ["a", "b"])
    env.executor.open("a", "b")
    await env.idle()
    assert await env.attrs(build_id) == {
        "a": "succeeded",
        "b": "succeeded",
        "c": "dependency_failed",
    }
    assert env.reports() == ["failed"]
