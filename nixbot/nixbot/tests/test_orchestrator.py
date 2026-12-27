"""Orchestrator/state-machine tests: ephemeral Postgres,
real git repos, fake eval and executor."""

# ruff: noqa: PLR2004, ARG001, ARG002 (test literals. Protocol fakes ignore args)

from __future__ import annotations

import asyncio
import json
import shutil
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from nixbot_effects import EffectError, EventEffectMeta

from nixbot import build_run as build_run_mod
from nixbot import db
from nixbot.build_scheduler import (
    AttributeResult,
    AttributeStatus,
    BuildOutcome,
)
from nixbot.config import BuildStoreConfig, Config
from nixbot.db import BuildStatus
from nixbot.db_gen import builds as builds_q
from nixbot.effects import EffectMeta, EffectsContext
from nixbot.events import BuildResult, ChangeEvent, EvalReport, Hold, RepoInfo
from nixbot.executor import attribute_log_path, effect_run_log_path
from nixbot.gcroots import GcrootRegistrationError
from nixbot.gitrepo import FetchCredentials, RepoManager
from nixbot.memory import EvalWorkerConfig
from nixbot.models import CacheStatus, NixEvalJobError
from nixbot.nix_eval import EvalError, EvalResult, EvalSettings
from nixbot.orchestrator import AttributeExecutor, EvalRunnerLike, Orchestrator
from nixbot.recovery import fail_interrupted_effects
from nixbot.work_queue import WorkItem, WorkQueue

from .support import (
    FakeCache,
    FakeEffects,
    attribute_statuses,
    git,
    insert_project,
    mk_job,
    wait_started,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from pathlib import Path

    import asyncpg

    from nixbot.db import BuildRecord
    from nixbot.executor import LogWriter
    from nixbot.models import NixEvalJob, NixEvalJobSuccess
    from nixbot.workload_identity import EffectIdentity

pytestmark = [
    pytest.mark.skipif(shutil.which("git") is None, reason="git not available"),
    pytest.mark.usefixtures("fresh_work_queue"),
]


# --- fakes --------------------------------------------------------------------


@dataclass
class FakeEvalRunner:
    jobs: Sequence[NixEvalJob]
    # Emitted as stderr warning lines through on_stderr_line.
    warnings: list[str] = field(default_factory=list)
    calls: int = 0
    last_settings: EvalSettings | None = None
    block: asyncio.Event | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    # Raised after blocking (and optional streaming): simulates eval
    # failures (EvalError) or unexpected crashes (other exceptions).
    error: BaseException | None = None
    # Deliver jobs via on_jobs before raising, like the incremental
    # eval stream that fails mid-way.
    stream_jobs: bool = False
    duration_ms: int = 1500

    async def run(
        self,
        worktree_path: Path,
        branch_config: object,
        settings: EvalSettings,
        on_jobs: object = None,
        on_stderr_line: object = None,
    ) -> EvalResult:
        self.calls += 1
        self.started.set()
        self.last_settings = settings
        settings.gc_roots_dir.mkdir(parents=True, exist_ok=True)
        if self.block is not None:
            await self.block.wait()
        if self.error is not None:
            if self.stream_jobs:
                assert callable(on_jobs)
                await on_jobs(list(self.jobs))
            raise self.error
        if callable(on_stderr_line):
            for warning in self.warnings:
                await on_stderr_line(f"warning: {warning}")
        return EvalResult(jobs=list(self.jobs), duration_ms=self.duration_ms)


@dataclass
class FakeExecutor:
    outcomes: dict[str, BuildOutcome] = field(default_factory=dict)
    built: list[str] = field(default_factory=list)
    # The build store each attribute was handed, for per-repo routing.
    stores: list[BuildStoreConfig | None] = field(default_factory=list)
    # When set, builds wait on this gate (for in-flight tests).
    gate: asyncio.Event | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)

    async def build_attribute(  # noqa: PLR0913
        self,
        build_key: object,
        job: NixEvalJobSuccess,
        log_writer: LogWriter,
        cwd: Path,
        cancel_event: asyncio.Event | None = None,
        on_start: Callable[[], Awaitable[bool]] | None = None,
        on_built: Callable[[str], None] | None = None,
        identity: EffectIdentity | None = None,
        store: BuildStoreConfig | None = None,
    ) -> BuildOutcome:
        self.stores.append(store)
        if on_start is not None and not await on_start():
            return BuildOutcome.cancelled
        self.built.append(job.attr)
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        await log_writer.write(b"fake build output\n")
        return self.outcomes.get(job.attr, BuildOutcome.success)


@dataclass
class RecordingReporter:
    events: list[tuple] = field(default_factory=list)
    started: asyncio.Event = field(default_factory=asyncio.Event)

    async def build_started(self, event: ChangeEvent, build: BuildRecord) -> None:
        self.events.append(("started", build.id_))
        self.started.set()

    async def eval_finished(
        self, event: ChangeEvent, build: BuildRecord, report: EvalReport
    ) -> None:
        self.events.append(("eval", build.id_, report.success, tuple(report.warnings)))

    async def eval_cancelled(self, event: ChangeEvent, build: BuildRecord) -> None:
        self.events.append(("eval-cancelled", build.id_))

    async def build_finished(
        self, event: ChangeEvent, build: BuildRecord, result: BuildResult
    ) -> None:
        self.events.append(("finished", build.id_, result.status, result.generation))

    async def build_restarted(
        self, event: ChangeEvent, build: BuildRecord, attr: str | None
    ) -> None:
        self.events.append(("restarted", build.id_, attr))

    async def effect_started(
        self, event: ChangeEvent, build: BuildRecord, name: str
    ) -> None:
        self.events.append(("effect-started", build.id_, name, event.commit_sha))

    async def effect_finished(
        self,
        event: ChangeEvent,
        build: BuildRecord,
        name: str,
        *,
        success: bool,
        error: str | None = None,
    ) -> None:
        self.events.append(("effect-finished", build.id_, name, success))

    async def effects_started(
        self, event: ChangeEvent, build: BuildRecord, total: int
    ) -> None:
        self.events.append(("effects-started", build.id_, total, event.commit_sha))

    async def effects_finished(
        self,
        event: ChangeEvent,
        build: BuildRecord,
        *,
        failed: int,
        succeeded: int,
    ) -> None:
        self.events.append(
            ("effects-finished", build.id_, failed, succeeded, event.commit_sha)
        )


# --- helpers --------------------------------------------------------------------


async def make_project(pool: asyncpg.Pool, name: str = "widget") -> RepoInfo:
    project_id = await insert_project(
        pool, name, forge_repo_id=f"id-{name}", url="https://x"
    )
    return RepoInfo(
        id=project_id,
        key=f"github/acme/{name}",
        name=f"acme/{name}",
        owner="acme",
        repo=name,
        forge="github",
        clone_url="",  # set per test
        default_branch="main",
    )


def make_orchestrator(
    dsn_pool: asyncpg.Pool,
    tmp_path: Path,
    eval_runner: EvalRunnerLike,
    executor: AttributeExecutor,
) -> tuple[Orchestrator, RecordingReporter]:
    config = Config(
        db_url="unused",
        build_systems=["x86_64-linux"],
        url="https://ci.test",
        state_dir=tmp_path / "state",
    )
    reporter = RecordingReporter()
    registered: list[tuple[Path, str, str, str]] = []

    async def fake_register(
        gcroots_dir: Path, project: str, attr: str, out: str
    ) -> None:
        registered.append((gcroots_dir, project, attr, out))

    orchestrator = Orchestrator(
        config=config,
        pool=dsn_pool,
        repos=RepoManager(config.state_dir),
        eval_runner=eval_runner,
        executor=executor,
        reporter=reporter,
        register_gcroot=fake_register,
    )
    return orchestrator, reporter


type EnvFactory = Callable[
    ..., Awaitable[tuple[Orchestrator, RecordingReporter, RepoInfo]]
]
type EventRunner = Callable[
    ..., Awaitable[tuple[BuildRecord | None, RecordingReporter]]
]
type EffectBuildRunner = Callable[
    [], Awaitable[tuple[BuildRecord | None, Orchestrator, RepoInfo, list[str]]]
]


@pytest.fixture
def make_env(pool: asyncpg.Pool, tmp_path: Path, upstream: Path) -> EnvFactory:
    async def make(
        eval_runner: EvalRunnerLike,
        executor: AttributeExecutor,
        name: str = "widget",
    ) -> tuple[Orchestrator, RecordingReporter, RepoInfo]:
        orchestrator, reporter = make_orchestrator(
            pool, tmp_path, eval_runner, executor
        )
        project = await make_project(pool, name=name)
        project = RepoInfo(**{**project.__dict__, "clone_url": str(upstream)})
        return orchestrator, reporter, project

    return make


@pytest.fixture
def run_event(make_env: EnvFactory, upstream: Path) -> EventRunner:
    async def run(
        eval_runner: EvalRunnerLike,
        executor: AttributeExecutor,
        **event_kwargs: object,
    ) -> tuple[BuildRecord | None, RecordingReporter]:
        orchestrator, reporter, project = await make_env(eval_runner, executor)
        event = ChangeEvent(
            repo=project,
            branch="main",
            commit_sha=git(upstream, "rev-parse", "HEAD"),
            **event_kwargs,  # type: ignore[arg-type]
        )
        build = await orchestrator.handle_change_event(event)
        return build, reporter

    return run


def patch_effects(
    monkeypatch: pytest.MonkeyPatch,
    run_effect: object | None = None,
    effects: dict[str, EffectMeta] | None = None,
) -> FakeEffects:
    """FakeEffects with a "deploy" effect for orchestrators made after
    this. A custom run_effect replaces the recording default."""
    fake = FakeEffects(push=effects or {"deploy": EffectMeta()})
    if run_effect is not None:
        fake.run_effect = run_effect  # type: ignore[method-assign,assignment]
    monkeypatch.setattr("nixbot.orchestrator.default_effects", lambda: fake)
    return fake


@pytest.mark.asyncio
async def test_per_repo_build_store_reaches_the_executor(
    make_env: EnvFactory, upstream: Path
) -> None:
    """A repo listed in build_stores is built in that store."""
    hub = BuildStoreConfig(url="ssh-ng://nixbot@hub", repos=["acme/hubbed"])
    default = BuildStoreConfig(url="grpc://farm:50051")
    executor = FakeExecutor()
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]), executor, name="hubbed"
    )
    orchestrator.config.build_store = default
    orchestrator.config.build_stores = [hub]
    event = ChangeEvent(
        repo=project,
        branch="main",
        commit_sha=git(upstream, "rev-parse", "HEAD"),
    )
    await orchestrator.handle_change_event(event)
    assert [s.url for s in executor.stores if s] == ["ssh-ng://nixbot@hub"]


@pytest.fixture
def run_effect_build(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> EffectBuildRunner:
    """One default-branch build with a fake "deploy" effect. Returns
    the recorded effect runs for further assertions."""

    async def run() -> tuple[BuildRecord | None, Orchestrator, RepoInfo, list[str]]:
        ran = patch_effects(monkeypatch).ran
        orchestrator, _, project = await make_env(
            FakeEvalRunner([mk_job("a")]), FakeExecutor()
        )
        event = ChangeEvent(
            repo=project,
            branch="main",
            commit_sha=git(upstream, "rev-parse", "HEAD"),
        )
        build = await orchestrator.handle_change_event(event)
        if build is not None:
            await drain_effect_items(orchestrator, project, pool)
        return build, orchestrator, project, ran

    return run


async def effect_statuses(
    pool: asyncpg.Pool, build_id: int, kind: str = "push"
) -> dict[str, str]:
    rows = await pool.fetch(
        "SELECT name, status FROM effect_runs WHERE build_id = $1 AND kind = $2",
        build_id,
        kind,
    )
    return {r["name"]: r["status"] for r in rows}


async def drain_effect_items(
    orchestrator: Orchestrator, info: RepoInfo, pool: asyncpg.Pool
) -> None:
    """Execute queued effect items (the service dispatcher's job)."""
    queue = WorkQueue(pool)
    while (item := await queue.claim_next()) is not None:
        if item.kind == "effect":
            build = await builds_q.get_build(
                orchestrator.pool, id_=item.payload["build_id"]
            )
            assert build is not None
            await orchestrator.run_effect_item(
                info, build, item.payload["name"], item.payload.get("kind", "push")
            )
        await queue.finish(item.id)


def add_commit(upstream: Path, name: str) -> str:
    (upstream / name).write_text("x")
    git(upstream, "add", ".")
    git(upstream, "commit", "-m", name)
    return git(upstream, "rev-parse", "HEAD")


async def build_status(pool: asyncpg.Pool, build_id: int) -> str:
    return await pool.fetchval("SELECT status FROM builds WHERE id = $1", build_id)


async def eval_duration(pool: asyncpg.Pool, build_id: int) -> int | None:
    return await pool.fetchval(
        "SELECT eval_duration_ms FROM builds WHERE id = $1", build_id
    )


# --- tests --------------------------------------------------------------------


async def test_full_lifecycle(pool: asyncpg.Pool, run_event: EventRunner) -> None:
    eval_runner = FakeEvalRunner([mk_job("a"), mk_job("b")], warnings=["warn1"])
    executor = FakeExecutor()
    build, reporter = await run_event(eval_runner, executor)
    assert build is not None
    row = await pool.fetchrow("SELECT * FROM builds WHERE id = $1", build.id_)
    assert row["status"] == BuildStatus.SUCCEEDED
    assert row["status_generation"] == 1
    assert row["tree_hash"]
    attrs = await pool.fetch(
        "SELECT attr, status FROM build_attributes WHERE build_id = $1",
        build.id_,
    )
    assert {r["attr"]: r["status"] for r in attrs} == {
        "a": "succeeded",
        "b": "succeeded",
    }
    # Log metadata written in the same transaction as completion.
    logs = await pool.fetch(
        "SELECT log_size FROM build_attributes WHERE build_id = $1 AND log_size > 0",
        build.id_,
    )
    assert len(logs) == 2
    kinds = [e[0] for e in reporter.events]
    assert kinds == ["started", "eval", "finished"]
    assert reporter.events[1][3] == ("warn1",)
    assert reporter.events[2][2] == BuildStatus.SUCCEEDED


async def test_failure_aggregation(
    pool: asyncpg.Pool, run_event: EventRunner, upstream: Path
) -> None:
    add_commit(upstream, "f2")
    eval_runner = FakeEvalRunner([mk_job("ok"), mk_job("bad")])
    executor = FakeExecutor({"bad": BuildOutcome.failure})
    build, reporter = await run_event(eval_runner, executor)
    assert build is not None
    assert await build_status(pool, build.id_) == BuildStatus.FAILED
    assert reporter.events[-1][2] == BuildStatus.FAILED
    error = await pool.fetchval(
        "SELECT error FROM build_attributes WHERE build_id = $1 AND attr = 'bad'",
        build.id_,
    )
    assert error is not None
    assert "fake build output" in error


async def test_tree_hash_reuse(run_event: EventRunner, upstream: Path) -> None:
    add_commit(upstream, "f3")
    eval_runner = FakeEvalRunner([mk_job("a")])
    executor = FakeExecutor()
    build1, _ = await run_event(eval_runner, executor)
    # Same tree content from another context: no second build, no
    # second eval. Existing result re-reported.
    build2, reporter2 = await run_event(eval_runner, executor)
    assert build1 is not None
    assert build2 is not None
    assert build1.id_ == build2.id_
    assert eval_runner.calls == 1
    # The eval context must not stay pending on the second commit.
    assert [e[0] for e in reporter2.events] == ["eval", "finished"]


type TreeRebuildRunner = Callable[..., Awaitable[BuildRecord]]


@pytest.fixture
def rebuild_same_tree_after_cancel(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> TreeRebuildRunner:
    """Build once, cancel the build after the fact (as a supersede
    would), then push a new commit with the identical tree."""

    async def run(
        eval_runner: FakeEvalRunner, name: str, *, drvs_valid: bool
    ) -> BuildRecord:
        add_commit(upstream, name)
        sha1 = git(upstream, "rev-parse", "HEAD")
        orchestrator, _, project = await make_env(eval_runner, FakeExecutor(), name)

        async def check(paths: list[str]) -> set[str]:
            return set(paths) if drvs_valid else set()

        orchestrator.check_store_paths = check
        build1 = await orchestrator.handle_change_event(
            ChangeEvent(repo=project, branch="main", commit_sha=sha1)
        )
        assert build1 is not None
        assert eval_runner.calls == 1
        await pool.execute(
            "UPDATE builds SET status = 'cancelled' WHERE id = $1", build1.id_
        )
        git(upstream, "commit", "--allow-empty", "-m", "same tree")
        sha2 = git(upstream, "rev-parse", "HEAD")
        build2 = await orchestrator.handle_change_event(
            ChangeEvent(repo=project, branch="main", commit_sha=sha2)
        )
        assert build2 is not None
        assert build2.id_ != build1.id_
        return build2

    return run


async def test_eval_reuse_from_cancelled_build(
    pool: asyncpg.Pool, rebuild_same_tree_after_cancel: TreeRebuildRunner
) -> None:
    """A new build for a tree whose eval already completed in an
    earlier (cancelled) build reuses the stored jobs instead of
    re-evaluating, as long as the derivations are still in the store."""
    eval_runner = FakeEvalRunner([mk_job("a"), mk_job("b")])
    build2 = await rebuild_same_tree_after_cancel(
        eval_runner, "evalreuse", drvs_valid=True
    )
    assert eval_runner.calls == 1  # eval skipped
    assert await build_status(pool, build2.id_) == BuildStatus.SUCCEEDED
    attrs = await pool.fetch(
        "SELECT attr, status FROM build_attributes WHERE build_id = $1",
        build2.id_,
    )
    assert {r["attr"]: r["status"] for r in attrs} == {
        "a": "succeeded",
        "b": "succeeded",
    }
    # This build did not evaluate, so it has no eval duration.
    assert await eval_duration(pool, build2.id_) is None


async def test_eval_reuse_skipped_when_drvs_gone(
    pool: asyncpg.Pool, rebuild_same_tree_after_cancel: TreeRebuildRunner
) -> None:
    """Garbage-collected derivations force a fresh evaluation."""
    eval_runner = FakeEvalRunner([mk_job("a")])
    build2 = await rebuild_same_tree_after_cancel(
        eval_runner, "evalreuse2", drvs_valid=False
    )
    assert eval_runner.calls == 2  # re-evaluated
    assert await build_status(pool, build2.id_) == BuildStatus.SUCCEEDED
    assert await eval_duration(pool, build2.id_) == eval_runner.duration_ms


async def test_main_push_promotes_reused_pr_build(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """A main push reusing a PR build (identical tree) must shed the
    PR identity and refresh schedules."""

    add_commit(upstream, "promote")
    sha = git(upstream, "rev-parse", "HEAD")
    eval_runner = FakeEvalRunner([mk_job("a")])
    executor = FakeExecutor()
    orchestrator, _, project = await make_env(eval_runner, executor, name="promote")
    pr_build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha, pr_number=7)
    )
    assert pr_build is not None
    assert pr_build.pr_number == 7
    main_build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    assert main_build is not None
    assert main_build.id_ == pr_build.id_
    row = await pool.fetchrow(
        "SELECT branch, pr_number FROM builds WHERE id = $1", pr_build.id_
    )
    assert dict(row) == {"branch": "main", "pr_number": None}
    assert await pool.fetchval(
        "SELECT count(*) FROM work_queue WHERE kind = 'refresh-schedules'"
    )


async def test_merge_conflict_fails_build(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    git(upstream, "checkout", "-b", "pr")
    (upstream / "flake.nix").write_text("{ pr = 1; }")
    git(upstream, "commit", "-am", "pr change")
    head = git(upstream, "rev-parse", "HEAD")
    git(upstream, "checkout", "main")
    (upstream / "flake.nix").write_text("{ main = 1; }")
    git(upstream, "commit", "-am", "main change")
    base = git(upstream, "rev-parse", "HEAD")

    eval_runner = FakeEvalRunner([mk_job("a")])
    orchestrator, reporter, project = await make_env(
        eval_runner, FakeExecutor(), "conflict"
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(
            repo=project,
            branch="main",
            commit_sha=head,
            pr_number=5,
            pr_author="github:alice",
            base_sha=base,
        )
    )
    assert build is not None
    row = await pool.fetchrow("SELECT * FROM builds WHERE id = $1", build.id_)
    assert row["status"] == "failed"
    assert "conflict" in row["error"]
    assert row["pr_author"] == "github:alice"
    assert eval_runner.calls == 0
    assert reporter.events[-1][2] == BuildStatus.FAILED
    # The eval context must get a terminal status too.
    assert ("eval", build.id_, False, ()) in reporter.events


async def test_build_reuse_clears_pr_author_in_other_context(
    pool: asyncpg.Pool, tmp_path: Path
) -> None:
    """A PR build reused for another context (e.g. the default branch
    after the merge) must not stay controllable by the PR author."""

    project = await make_project(pool, name="reuse-author")
    build, created = await db.get_or_create_build(
        pool,
        project.id,
        "tree-reuse",
        "sha",
        "main",
        pr_number=7,
        pr_author="github:alice",
    )
    assert created

    # Re-trigger of the same PR: author keeps control.
    await db.get_or_create_build(
        pool, project.id, "tree-reuse", "sha", "main", pr_number=7
    )
    author = await pool.fetchval(
        "SELECT pr_author FROM builds WHERE id = $1", build.id_
    )
    assert author == "github:alice"

    # Default-branch push producing the same tree: control revoked.
    _, created = await db.get_or_create_build(
        pool, project.id, "tree-reuse", "sha", "main"
    )
    assert not created
    author = await pool.fetchval(
        "SELECT pr_author FROM builds WHERE id = $1", build.id_
    )
    assert author is None


async def test_effects_started_flag(pool: asyncpg.Pool, tmp_path: Path) -> None:
    project = await make_project(pool, name="flag")
    build, _ = await db.get_or_create_build(
        pool, project.id, "tree-flag", "sha", "main"
    )
    assert await builds_q.mark_effects_started(pool, id_=build.id_) is not None
    # Second attempt (e.g. crash recovery) must not re-run.
    assert await builds_q.mark_effects_started(pool, id_=build.id_) is None


async def test_aggregation_generation_monotonic(
    pool: asyncpg.Pool, tmp_path: Path
) -> None:
    project = await make_project(pool, name="gen")
    build, _ = await db.get_or_create_build(pool, project.id, "tree-gen", "sha", "main")
    job = mk_job("x")
    await db.complete_attribute(
        pool,
        build.id_,
        AttributeResult(
            attr="x",
            status=AttributeStatus.failed,
            job=job,
            drv_path=job.drv_path,
            system=job.system,
        ),
    )
    status1, gen1 = await db.aggregate_build(pool, build.id_)
    assert status1 == BuildStatus.FAILED
    # Attribute rebuilt successfully: aggregate flips, generation grows.
    await db.complete_attribute(
        pool,
        build.id_,
        AttributeResult(
            attr="x",
            status=AttributeStatus.succeeded,
            job=job,
            drv_path=job.drv_path,
            system=job.system,
        ),
    )
    status2, gen2 = await db.aggregate_build(pool, build.id_)
    assert status2 == BuildStatus.SUCCEEDED
    assert gen2 > gen1


async def test_internal_error_not_recorded_in_failed_build_cache(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    class CrashingExecutor(FakeExecutor):
        async def build_attribute(
            self, *args: object, **kwargs: object
        ) -> BuildOutcome:
            msg = "executor exploded"
            raise RuntimeError(msg)

    sha = add_commit(upstream, "crash")
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]),
        CrashingExecutor(),
        "crash",
    )
    cache = FakeCache()
    orchestrator.failed_build_cache = lambda _project_id: cache  # type: ignore[assignment]
    orchestrator.config = orchestrator.config.model_copy(
        update={"cache_failed_builds": True}
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    assert build is not None
    assert await build_status(pool, build.id_) == BuildStatus.FAILED
    assert cache.added == []


async def test_log_path_attribute_name_sanitized(
    pool: asyncpg.Pool, run_event: EventRunner, tmp_path: Path, upstream: Path
) -> None:
    add_commit(upstream, "trav")
    evil = '../../../evil".attr'
    build, _ = await run_event(
        FakeEvalRunner([mk_job(evil)]),
        FakeExecutor(),
    )
    assert build is not None
    log_dir = tmp_path / "state" / "logs" / str(build.id_)
    files = list(log_dir.iterdir())
    assert len(files) == 1
    assert files[0].parent == log_dir
    assert not (tmp_path / 'evil".attr.zst').exists()
    state_dir = (tmp_path / "state").resolve()
    path = attribute_log_path(state_dir, build.id_, evil)
    assert path.resolve().is_relative_to(state_dir / "logs")


async def test_cancel_interrupts_evaluation(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    sha = add_commit(upstream, "ceval")
    eval_runner = FakeEvalRunner([mk_job("a")], block=asyncio.Event())
    executor = FakeExecutor()
    orchestrator, reporter, project = await make_env(eval_runner, executor, "ceval")
    task = asyncio.create_task(
        orchestrator.handle_change_event(
            ChangeEvent(repo=project, branch="main", commit_sha=sha)
        )
    )
    await wait_started(eval_runner.started, task)
    for cancel_event in orchestrator.cancel_events.values():
        cancel_event.set()
    build = await asyncio.wait_for(task, timeout=10)
    assert build is not None
    assert await build_status(pool, build.id_) == BuildStatus.CANCELLED
    assert executor.built == []
    # The pending nix-eval status must resolve (merge queues).
    assert ("eval-cancelled", build.id_) in reporter.events


async def test_build_waiting_for_eval_slot_stays_pending(
    pool: asyncpg.Pool, tmp_path: Path, upstream: Path
) -> None:
    """A build waiting on eval_concurrency is pending, not evaluating (#151)."""
    sha = add_commit(upstream, "slot")
    block = asyncio.Event()
    eval_runner = FakeEvalRunner([mk_job("a")], block=block)
    orchestrator, reporter = make_orchestrator(
        pool, tmp_path, eval_runner, FakeExecutor()
    )
    projects = [
        replace(await make_project(pool, name=n), clone_url=str(upstream))
        for n in ("first", "second")
    ]

    async def rows() -> list[asyncpg.Record]:
        return await pool.fetch(
            "SELECT id, status, started_at FROM builds"
            " WHERE project_id = ANY($1) ORDER BY id",
            [p.id for p in projects],
        )

    def start(p: RepoInfo) -> asyncio.Task[BuildRecord | None]:
        return asyncio.create_task(
            orchestrator.handle_change_event(
                ChangeEvent(repo=p, branch="main", commit_sha=sha)
            )
        )

    tasks = [start(projects[0])]
    await wait_started(eval_runner.started, *tasks)
    reporter.started.clear()
    tasks.append(start(projects[1]))
    await wait_started(reporter.started, *tasks)
    await asyncio.sleep(0.05)
    r1, r2 = await rows()
    assert eval_runner.calls == 1
    assert r1["status"] == BuildStatus.EVALUATING
    assert (r2["status"], r2["started_at"]) == (BuildStatus.PENDING, None)

    orchestrator.cancel_events[r2["id"]].set()
    await asyncio.wait_for(tasks[1], timeout=10)
    _, r2 = await rows()
    assert (r2["status"], r2["started_at"]) == (BuildStatus.CANCELLED, None)

    block.set()
    await asyncio.wait_for(tasks[0], timeout=10)
    assert eval_runner.calls == 1


async def test_pending_attribute_rows_recorded_for_crash_recovery(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """Without pending rows a crash mid-build has nothing to resume from."""

    sha = add_commit(upstream, "recov")
    executor = FakeExecutor(gate=asyncio.Event())
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a"), mk_job("b")]),
        executor,
        "recov",
    )
    task = asyncio.create_task(
        orchestrator.handle_change_event(
            ChangeEvent(repo=project, branch="main", commit_sha=sha)
        )
    )
    await wait_started(executor.started, task)
    rows = await pool.fetch(
        "SELECT a.attr, a.status FROM build_attributes a "
        "JOIN builds b ON a.build_id = b.id WHERE b.project_id = $1",
        project.id,
    )
    assert {r["attr"] for r in rows} == {"a", "b"}
    # Both attrs may already be 'building' depending on timing;
    # recovery only needs the unfinished rows to exist.
    assert {r["status"] for r in rows} <= {"pending", "building"}
    assert executor.gate is not None
    executor.gate.set()
    build = await task
    assert build is not None
    assert await build_status(pool, build.id_) == BuildStatus.SUCCEEDED


async def test_eval_warnings_null_when_empty(
    pool: asyncpg.Pool, run_event: EventRunner, upstream: Path
) -> None:
    add_commit(upstream, "warn")
    build, _ = await run_event(
        FakeEvalRunner([mk_job("a")]),
        FakeExecutor(),
    )
    assert build is not None
    warnings = await pool.fetchval(
        "SELECT eval_warnings FROM builds WHERE id = $1", build.id_
    )
    assert warnings is None


async def test_rerun_flips_stale_red_eval_status(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """Resuming from stored eval results skips eval. The eval status
    must still be re-posted green over a stale red one."""
    sha = add_commit(upstream, "eval-flip")
    # Failing attribute: keeps the effects path out of this test.
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([]),
        FakeExecutor(outcomes={"a": BuildOutcome.failure}),
        "eval-flip",
    )
    build, _ = await db.get_or_create_build(
        pool, project.id, "eval-flip-tree", sha, "main"
    )
    await orchestrator.rerun_pending_attributes(project, build, [mk_job("a")])
    assert ("eval", build.id_, True, ()) in reporter.events


async def test_recovery_rerun_failures_not_cached(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """Jobs reconstructed on recovery have empty dependency closures:
    dependents of one broken drv fail individually and must not enter
    the failed-build cache."""

    sha = add_commit(upstream, "recov")
    orchestrator, _, project = await make_env(
        FakeEvalRunner([]),
        FakeExecutor(outcomes={"a": BuildOutcome.failure}),
        "recov",
    )
    cache = FakeCache()
    orchestrator.failed_build_cache = lambda _project_id: cache  # type: ignore[assignment]
    orchestrator.config = orchestrator.config.model_copy(
        update={"cache_failed_builds": True}
    )
    build, _ = await db.get_or_create_build(pool, project.id, "recov-tree", sha, "main")
    await orchestrator.rerun_pending_attributes(project, build, [mk_job("a")])
    assert await attribute_statuses(pool, build.id_) == {"a": "failed"}
    assert cache.added == []


# Each forge serves change-request heads under its own ref namespace.
FORGE_HEAD_REFS = {
    "github": "refs/pull/7/head",
    "gitlab": "refs/merge-requests/7/head",
}


async def setup_forge_mr(
    orchestrator: Orchestrator,
    project: RepoInfo,
    upstream: Path,
    forge: str,
) -> tuple[RepoInfo, str]:
    """Turn a make_env project into one whose PR/MR head is only
    reachable via the forge's ref namespace (refs/pull/* or
    refs/merge-requests/*). The file:// URL forces the full transfer
    protocol, and the bare clone is created before the head ref
    exists: a local-path clone would copy all objects regardless of
    the fetch refspec, masking a wrong refspec."""
    project = RepoInfo(
        **{**project.__dict__, "forge": forge, "clone_url": f"file://{upstream}"}
    )
    await orchestrator.repos.fetch(
        project.key, project.clone_url, ["+refs/heads/*:refs/heads/*"]
    )
    git(upstream, "checkout", "-b", "mrsrc")
    mr_sha = add_commit(upstream, "mr")
    git(upstream, "update-ref", FORGE_HEAD_REFS[forge], mr_sha)
    git(upstream, "checkout", "main")
    git(upstream, "branch", "-D", "mrsrc")
    return project, mr_sha


async def test_gitlab_mr_fetches_merge_request_refs(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """GitLab serves MR heads under refs/merge-requests/*, not the
    GitHub-style refs/pull/*."""

    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]),
        FakeExecutor(),
        "glmr",
    )
    project, mr_sha = await setup_forge_mr(orchestrator, project, upstream, "gitlab")
    event = ChangeEvent(
        repo=project,
        branch="main",
        commit_sha=mr_sha,
        pr_number=7,
        base_sha="refs/heads/main",
    )
    build = await orchestrator.handle_change_event(event)
    assert build is not None
    assert await build_status(pool, build.id_) == BuildStatus.SUCCEEDED


@pytest.mark.parametrize("forge", ["github", "gitlab"])
async def test_rerun_fetches_forge_change_request_refs(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path, forge: str
) -> None:
    """The rerun path must fetch the forge-specific head refspec:
    PR/MR heads are only reachable via refs/pull/* (GitHub) or
    refs/merge-requests/* (GitLab)."""

    orchestrator, _, project = await make_env(
        FakeEvalRunner([]),
        FakeExecutor(),
        f"rerun-{forge}",
    )
    project, mr_sha = await setup_forge_mr(orchestrator, project, upstream, forge)
    build, _ = await db.get_or_create_build(
        pool, project.id, "mr-tree", mr_sha, "main", pr_number=7
    )
    await orchestrator.rerun_pending_attributes(project, build, [mk_job("a")])
    assert await attribute_statuses(pool, build.id_) == {"a": "succeeded"}


async def test_cancelled_build_reuse_rebuilds(
    pool: asyncpg.Pool, run_event: EventRunner, upstream: Path
) -> None:
    add_commit(upstream, "cxl")
    eval_runner = FakeEvalRunner([mk_job("a")])
    build1, _ = await run_event(eval_runner, FakeExecutor())
    assert build1 is not None
    await pool.execute(
        "UPDATE builds SET status = 'cancelled' WHERE id = $1", build1.id_
    )
    build2, _ = await run_event(eval_runner, FakeExecutor())
    # A cancelled build carries no verdict: a re-push of the
    # same tree gets a fresh build instead of reusing it.
    assert build2 is not None
    assert build2.id_ != build1.id_
    assert eval_runner.calls == 2
    assert await build_status(pool, build2.id_) == BuildStatus.SUCCEEDED


async def test_inflight_share_fans_out_final_status(
    make_env: EnvFactory, upstream: Path
) -> None:
    sha = add_commit(upstream, "share")
    git(upstream, "branch", "copy", "main")
    executor = FakeExecutor(gate=asyncio.Event())
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([mk_job("a")]),
        executor,
        "share",
    )
    task = asyncio.create_task(
        orchestrator.handle_change_event(
            ChangeEvent(repo=project, branch="main", commit_sha=sha)
        )
    )
    await wait_started(executor.started, task)
    build2 = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="copy", commit_sha=sha)
    )
    assert executor.gate is not None
    executor.gate.set()
    build1 = await task
    assert build1 is not None
    assert build2 is not None
    assert build1.id_ == build2.id_
    finished = [e for e in reporter.events if e[0] == "finished"]
    assert len(finished) == 2  # one final status per context


async def test_stale_event_does_not_supersede_newer_build(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    old_sha = add_commit(upstream, "older")
    new_sha = add_commit(upstream, "newer")
    executor = FakeExecutor(gate=asyncio.Event())
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]),
        executor,
        "stale",
    )
    task = asyncio.create_task(
        orchestrator.handle_change_event(
            ChangeEvent(repo=project, branch="main", commit_sha=new_sha)
        )
    )
    await wait_started(executor.started, task)
    stale_build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=old_sha)
    )
    assert stale_build is not None
    assert await build_status(pool, stale_build.id_) == BuildStatus.CANCELLED
    assert executor.gate is not None
    executor.gate.set()
    build = await task
    assert build is not None
    assert await build_status(pool, build.id_) == BuildStatus.SUCCEEDED


async def test_eval_failure_cleans_cancel_events(
    make_env: EnvFactory, upstream: Path
) -> None:
    """A leaked cancel_events entry blocks restart/cancel forever."""

    sha = add_commit(upstream, "evf")

    orchestrator, _, project = await make_env(
        FakeEvalRunner([], error=EvalError("boom")),
        FakeExecutor(),
        "evf",
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    assert build is not None
    assert orchestrator.cancel_events == {}


async def test_eval_settings_wired(
    make_env: EnvFactory,
    tmp_path: Path,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pin the auto-sizing: it reads live memory, which shifts under
    # parallel test load.
    monkeypatch.setattr(
        build_run_mod,
        "calculate_eval_workers",
        lambda: EvalWorkerConfig(count=3, max_memory_mib=1234, cgroup_limit_mib=9999),
    )

    sha = add_commit(upstream, "setw")
    eval_runner = FakeEvalRunner([mk_job("a")])
    orchestrator, _, project = await make_env(eval_runner, FakeExecutor(), "setw")
    orchestrator.config.eval_systems = ["aarch64-linux"]
    netrc = tmp_path / "netrc"
    netrc.write_text("")
    await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha),
        FetchCredentials(netrc_file=netrc),
    )
    settings = eval_runner.last_settings
    assert settings is not None
    assert settings.worker_count == 3
    # Auto-sized workers carry the computed per-worker memory
    # limit, capped by the configured ceiling.
    assert settings.max_memory_size_mib == min(
        orchestrator.config.eval_max_memory_size, 1234
    )
    assert settings.memory_limit_mib == 9999
    assert settings.netrc_file == netrc
    assert settings.eval_systems == ["aarch64-linux"]


async def test_eval_netrc_withheld_from_pr_with_instance_wide_creds(
    make_env: EnvFactory, tmp_path: Path, upstream: Path
) -> None:
    """PR-controlled eval fetches arbitrary flake inputs with the
    netrc. An instance-wide Gitea/GitLab token must not reach it.
    Repo-scoped GitHub tokens may."""

    git(upstream, "checkout", "-b", "prsrc")
    pr_sha = add_commit(upstream, "prnetrc")
    git(upstream, "update-ref", "refs/pull/9/head", pr_sha)
    pr_sha2 = add_commit(upstream, "prnetrc2")
    git(upstream, "update-ref", "refs/pull/9/head", pr_sha2)
    git(upstream, "checkout", "main")
    git(upstream, "branch", "-D", "prsrc")

    eval_runner = FakeEvalRunner([mk_job("a")])
    orchestrator, _, project = await make_env(eval_runner, FakeExecutor(), "prnetrc")
    netrc = tmp_path / "netrc"
    netrc.write_text("")
    await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=pr_sha, pr_number=9),
        FetchCredentials(netrc_file=netrc),
    )
    assert eval_runner.last_settings is not None
    assert eval_runner.last_settings.netrc_file is None

    await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=pr_sha2, pr_number=9),
        FetchCredentials(netrc_file=netrc, repo_scoped=True),
    )
    assert eval_runner.last_settings.netrc_file == netrc


async def test_pr_push_its_branch_moved_past_is_not_built(
    make_env: EnvFactory, upstream: Path
) -> None:
    """Pushes of one PR can pile up in the queue. Only the one that is
    still the head of the PR's branch builds."""
    base = git(upstream, "rev-parse", "main")
    git(upstream, "checkout", "-b", "feature")
    old = add_commit(upstream, "stale-old")
    new = add_commit(upstream, "stale-new")
    git(upstream, "checkout", "main")
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([mk_job("a")]), FakeExecutor(), "stale-pr"
    )

    def push(sha: str) -> ChangeEvent:
        return ChangeEvent(
            repo=project,
            branch="main",
            commit_sha=sha,
            pr_number=5,
            base_sha=base,
            head_ref="feature",
        )

    assert await orchestrator.handle_change_event(push(old)) is None
    assert reporter.events == []
    build = await orchestrator.handle_change_event(push(new))
    assert build is not None
    assert build.commit_sha == new


async def test_eval_gcroots_dir_removed_after_build(
    run_event: EventRunner, tmp_path: Path, upstream: Path
) -> None:
    add_commit(upstream, "gcr")
    build, _ = await run_event(
        FakeEvalRunner([mk_job("a")]),
        FakeExecutor(),
    )
    assert build is not None
    assert not (tmp_path / "state" / "eval-gcroots" / str(build.id_)).exists()


async def test_effects_run_after_default_branch_success(
    pool: asyncpg.Pool, run_effect_build: EffectBuildRunner, upstream: Path
) -> None:
    add_commit(upstream, "eff")
    build, _, _, ran = await run_effect_build()
    assert build is not None
    assert ran == ["deploy"]
    started = await pool.fetchval(
        "SELECT effects_started FROM builds WHERE id = $1", build.id_
    )
    assert started is True


async def changed_rows(pool: asyncpg.Pool, build_id: int) -> dict[str, tuple]:
    rows = await pool.fetch(
        "SELECT r.name, r.status, src.build_id AS src_build"
        " FROM effect_runs r LEFT JOIN effect_runs src ON src.id = r.reused_from"
        " WHERE r.build_id = $1 AND r.kind = 'push'",
        build_id,
    )
    return {r["name"]: (r["status"], r["src_build"]) for r in rows}


async def push_commit(
    orchestrator: Orchestrator, project: RepoInfo, upstream: Path, name: str
) -> BuildRecord:
    build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=add_commit(upstream, name))
    )
    assert build is not None
    return build


async def test_when_changed_reuses_the_last_success(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same inputs as the last real success: the row is succeeded and
    points at that run, the effect does not run, `after` dependents do.
    Other inputs run again."""
    fake = patch_effects(
        monkeypatch,
        effects={
            "hil": EffectMeta(changed={"firmware": "fw-1"}),
            "notify": EffectMeta(after=("hil",)),
        },
    )
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([mk_job("a")]), FakeExecutor(), name="changed"
    )
    first = await push_commit(orchestrator, project, upstream, "c1")
    await drain_effect_items(orchestrator, project, pool)
    assert fake.ran == ["hil", "notify"]

    second = await push_commit(orchestrator, project, upstream, "c2")
    await drain_effect_items(orchestrator, project, pool)
    assert fake.ran == ["hil", "notify", "notify"]
    assert (await changed_rows(pool, second.id_))["hil"] == ("succeeded", first.id_)
    assert ("effects-finished", second.id_, 0, 2) in {e[:4] for e in reporter.events}

    fake.push["hil"] = EffectMeta(changed={"firmware": "fw-2"})
    third = await push_commit(orchestrator, project, upstream, "c3")
    await drain_effect_items(orchestrator, project, pool)
    assert fake.ran[-2:] == ["hil", "notify"]
    assert (await changed_rows(pool, third.id_))["hil"] == ("succeeded", None)


async def test_when_changed_decides_when_the_lock_is_free(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two builds queue behind one lock before either ran. The second
    is decided when it is claimed, so it sees the first's success."""
    fake = patch_effects(
        monkeypatch,
        effects={"hil": EffectMeta(lock="rig", changed={"firmware": "fw-1"})},
    )
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]), FakeExecutor(), name="changed-lock"
    )
    first = await push_commit(orchestrator, project, upstream, "q1")
    second = await push_commit(orchestrator, project, upstream, "q2")
    await drain_effect_items(orchestrator, project, pool)
    assert fake.ran == ["hil"]
    assert (await changed_rows(pool, second.id_))["hil"] == ("succeeded", first.id_)


async def test_when_changed_ignores_failures_and_follows_a_restart(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a success counts. A restart asks for a run, so it runs and
    is no longer marked as reused."""
    outcomes = [False, True]
    ran: list[str] = []

    async def run_effect(_ctx: EffectsContext, name: str, _log: object = None) -> bool:
        ran.append(name)
        return outcomes.pop(0) if outcomes else True

    patch_effects(
        monkeypatch, run_effect, effects={"hil": EffectMeta(changed={"fw": "1"})}
    )
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]), FakeExecutor(), name="changed-fail"
    )
    builds = []
    for name in ("f1", "f2", "f3"):
        builds.append(await push_commit(orchestrator, project, upstream, name))
        await drain_effect_items(orchestrator, project, pool)
    # Failed, ran again and succeeded, then reused.
    assert ran == ["hil", "hil"]
    assert (await changed_rows(pool, builds[2].id_))["hil"][1] == builds[1].id_

    await orchestrator.rerun_effects(project, builds[2])
    await drain_effect_items(orchestrator, project, pool)
    assert ran == ["hil", "hil", "hil"]
    assert (await changed_rows(pool, builds[2].id_))["hil"] == ("succeeded", None)


async def test_pr_worktree_config_cannot_grant_effects(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The effects-gating config must come from the default branch, not
    the PR's merged tree: a PR adding effects_on_pull_requests = true
    to nixbot.toml must not grant itself effects."""

    git(upstream, "checkout", "-b", "pr")
    (upstream / "nixbot.toml").write_text("effects_on_pull_requests = true\n")
    git(upstream, "add", ".")
    git(upstream, "commit", "-m", "grant myself effects")
    head = git(upstream, "rev-parse", "HEAD")
    git(upstream, "checkout", "main")
    base = git(upstream, "rev-parse", "HEAD")

    fake = patch_effects(monkeypatch)
    fake.schedules = {"nightly": {"when": {}, "effects": ["gc"]}}
    ran = fake.ran
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([mk_job("a")]),
        FakeExecutor(),
        name="pr-grant",
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(
            repo=project,
            branch="main",  # PR base ref, as webhooks report it
            commit_sha=head,
            pr_number=9,
            base_sha=base,
        )
    )
    assert build is not None
    await drain_effect_items(orchestrator, project, pool)
    assert ran == []
    assert not await pool.fetchval(
        "SELECT effects_started FROM builds WHERE id = $1", build.id_
    )
    # Listed for visibility (Mic92/nixbot#106), never queued or reported.
    assert await effect_statuses(pool, build.id_) == {"deploy": "skipped"}
    # The gated effect and the scheduled effect were built as checks.
    assert sorted(fake.checked) == ["deploy", "schedule.nightly.gc"]
    assert await effect_statuses(pool, build.id_, "check") == {
        "push.deploy": "succeeded",
        "schedule.nightly.gc": "succeeded",
    }
    # The PR gets an effects status for its checks: started 2, 0 failed.
    kinds = [e[0] for e in reporter.events if e[0].startswith("effect")]
    assert kinds == ["effects-started", "effects-finished"]


async def test_rerun_effects_runs_effects_again(
    pool: asyncpg.Pool, run_effect_build: EffectBuildRunner, upstream: Path
) -> None:
    """Effects-only restart: re-runs effects from a fresh worktree
    without touching the build's attributes."""

    add_commit(upstream, "eff2")
    build, orchestrator, project, ran = await run_effect_build()
    assert build is not None
    assert ran == ["deploy"]
    attrs_before = await pool.fetch(
        "SELECT attr, status, finished_at FROM build_attributes WHERE build_id = $1",
        build.id_,
    )
    # A stale row from an effect no longer in the flake.
    await pool.execute(
        "INSERT INTO effect_runs (project_id, kind, build_id, name, status) "
        "VALUES ((SELECT project_id FROM builds WHERE id = $1), 'push', $1, 'removed', 'failed')",
        build.id_,
    )
    await orchestrator.rerun_effects(project, build)
    await drain_effect_items(orchestrator, project, pool)
    assert ran == ["deploy", "deploy"]
    # Restarts must queue a schedule refresh too.
    assert await pool.fetchval(
        "SELECT count(*) FROM work_queue WHERE kind = 'refresh-schedules'"
    )
    rows = await pool.fetch(
        "SELECT name, status FROM effect_runs WHERE build_id = $1",
        build.id_,
    )
    assert [(r["name"], r["status"]) for r in rows] == [("deploy", "succeeded")]
    attrs_after = await pool.fetch(
        "SELECT attr, status, finished_at FROM build_attributes WHERE build_id = $1",
        build.id_,
    )
    assert attrs_before == attrs_after


async def test_rerun_effects_cancels_hung_effect(
    pool: asyncpg.Pool,
    run_effect_build: EffectBuildRunner,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #139: a restart cancels a hung effect run instead of
    starving forever behind its work-queue dedup key."""
    add_commit(upstream, "hung")
    build, orchestrator, project, _ran = await run_effect_build()
    assert build is not None

    async def hung_run(ctx: object, name: str, log_write: object = None) -> bool:
        await asyncio.Event().wait()
        return True

    orchestrator.effects.run_effect = hung_run  # type: ignore[method-assign,assignment]
    await orchestrator.rerun_effects(project, build)
    queue = WorkQueue(pool)
    item = await queue.claim_next()
    assert item is not None
    assert item.kind == "effect"
    hung_item = asyncio.create_task(
        orchestrator.run_effect_item(project, build, item.payload["name"])
    )
    await asyncio.sleep(0)
    assert (build.id_, "push", "deploy") in orchestrator.running_effects

    fresh = FakeEffects(push={"deploy": EffectMeta()})
    orchestrator.effects = fresh
    ran2 = fresh.ran
    await asyncio.wait_for(orchestrator.rerun_effects(project, build), timeout=5)
    await hung_item
    await queue.finish(item.id)
    await drain_effect_items(orchestrator, project, pool)
    assert ran2 == ["deploy"]
    status = await pool.fetchval(
        "SELECT status FROM effect_runs WHERE build_id = $1 AND name = 'deploy'",
        build.id_,
    )
    assert status == "succeeded"


async def test_cancel_hung_effect(
    pool: asyncpg.Pool, run_effect_build: EffectBuildRunner, upstream: Path
) -> None:
    """Issue #211: a stuck effect can be stopped without re-running it."""
    add_commit(upstream, "cancel")
    build, orchestrator, project, _ran = await run_effect_build()
    assert build is not None

    async def hung_run(ctx: object, name: str, log_write: object = None) -> bool:
        await asyncio.Event().wait()
        return True

    orchestrator.effects.run_effect = hung_run  # type: ignore[method-assign,assignment]
    await orchestrator.rerun_effects(project, build)
    queue = WorkQueue(pool)
    item = await queue.claim_next()
    assert item is not None
    hung_item = asyncio.create_task(
        orchestrator.run_effect_item(project, build, item.payload["name"])
    )
    await asyncio.sleep(0)
    assert (build.id_, "push", "deploy") in orchestrator.running_effects

    cancelled = await asyncio.wait_for(
        orchestrator.cancel_effects(build.id_, "push", ["deploy"]), timeout=5
    )
    await hung_item
    assert cancelled == [("push", "deploy")]
    assert not orchestrator.running_effects
    assert await effect_statuses(pool, build.id_) == {"deploy": "cancelled"}
    assert await orchestrator.cancel_effects(build.id_, "push", None) == []


async def test_rerun_single_effect(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rerunning one effect resets that effect and the dependents
    skipped because of it. Every other effect keeps its result."""
    add_commit(upstream, "single")
    fail_deploy = True
    ran: list[str] = []

    async def run(ctx: object, name: str, log_write: object = None) -> bool:
        ran.append(name)
        return not (name == "deploy" and fail_deploy)

    patch_effects(
        monkeypatch,
        run_effect=run,
        effects={
            "deploy": EffectMeta(),
            "notify": EffectMeta(after=("deploy",)),
            "other": EffectMeta(),
        },
    )
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]), FakeExecutor()
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(
            repo=project, branch="main", commit_sha=git(upstream, "rev-parse", "HEAD")
        )
    )
    assert build is not None
    await drain_effect_items(orchestrator, project, pool)
    assert sorted(ran) == ["deploy", "other"]  # notify skipped
    statuses = {
        r["name"]: r["status"]
        for r in await pool.fetch(
            "SELECT name, status FROM effect_runs WHERE build_id = $1", build.id_
        )
    }
    assert statuses == {
        "deploy": "failed",
        "notify": "dependency_failed",
        "other": "succeeded",
    }
    other_finished = await pool.fetchval(
        "SELECT finished_at FROM effect_runs WHERE build_id = $1 AND name = 'other'",
        build.id_,
    )

    fail_deploy = False
    ran.clear()
    await orchestrator.rerun_effects(project, build, only="deploy")
    await drain_effect_items(orchestrator, project, pool)
    assert sorted(ran) == ["deploy", "notify"]  # "other" untouched
    statuses = {
        r["name"]: r["status"]
        for r in await pool.fetch(
            "SELECT name, status FROM effect_runs WHERE build_id = $1", build.id_
        )
    }
    assert statuses == {
        "deploy": "succeeded",
        "notify": "succeeded",
        "other": "succeeded",
    }
    assert (
        await pool.fetchval(
            "SELECT finished_at FROM effect_runs "
            "WHERE build_id = $1 AND name = 'other'",
            build.id_,
        )
        == other_finished
    )


async def test_recovery_rerun_runs_effects(
    pool: asyncpg.Pool, run_effect_build: EffectBuildRunner, upstream: Path
) -> None:
    """A build recovered after a crash that happened before effects
    started must still run them on success."""

    add_commit(upstream, "rec")
    build, orchestrator, project, ran = await run_effect_build()
    assert build is not None
    assert ran == ["deploy"]
    # Simulate a crash before effects started.
    await pool.execute(
        "UPDATE builds SET effects_started = FALSE WHERE id = $1", build.id_
    )
    await pool.execute(
        "UPDATE build_attributes SET status = 'pending' WHERE build_id = $1",
        build.id_,
    )
    await orchestrator.rerun_pending_attributes(project, build, [mk_job("a")])
    await drain_effect_items(orchestrator, project, pool)
    assert ran == ["deploy", "deploy"]


async def test_unsupported_system_attr_does_not_block_aggregation(
    pool: asyncpg.Pool, run_event: EventRunner, upstream: Path
) -> None:
    """The scheduler drops unsupported systems. A pending row for them
    would keep the build non-terminal forever."""

    add_commit(upstream, "sys")
    jobs = [mk_job("a"), mk_job("other", system="riscv64-linux")]
    build, _ = await run_event(FakeEvalRunner(jobs), FakeExecutor())
    assert build is not None
    assert await build_status(pool, build.id_) == BuildStatus.SUCCEEDED
    attrs = await pool.fetch(
        "SELECT attr, status FROM build_attributes WHERE build_id = $1",
        build.id_,
    )
    assert {r["attr"]: r["status"] for r in attrs} == {"a": "succeeded"}


async def test_linked_context_reported_on_eval_failure(
    make_env: EnvFactory, upstream: Path
) -> None:
    sha = add_commit(upstream, "lef")
    git(upstream, "branch", "lef-copy", "main")

    eval_runner = FakeEvalRunner([], block=asyncio.Event(), error=EvalError("boom"))
    orchestrator, reporter, project = await make_env(eval_runner, FakeExecutor(), "lef")
    task = asyncio.create_task(
        orchestrator.handle_change_event(
            ChangeEvent(repo=project, branch="main", commit_sha=sha)
        )
    )
    await wait_started(eval_runner.started, task)
    build2 = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="lef-copy", commit_sha=sha)
    )
    assert eval_runner.block is not None
    eval_runner.block.set()
    build1 = await task
    assert build1 is not None
    assert build2 is not None
    assert build1.id_ == build2.id_
    finished = [e for e in reporter.events if e[0] == "finished"]
    assert len(finished) == 2
    assert all(e[2] == BuildStatus.FAILED for e in finished)


async def test_eval_failure_settles_streamed_attributes(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    # Eval streams a batch (rows recorded as pending), then fails:
    # the rows must not stay pending/building on the failed build.
    sha = add_commit(upstream, "evstream")

    orchestrator, _, project = await make_env(
        FakeEvalRunner(
            [mk_job("streamed")],
            error=EvalError("boom after streaming"),
            stream_jobs=True,
        ),
        FakeExecutor(),
        "evstream",
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    assert build is not None
    assert await build_status(pool, build.id_) == BuildStatus.FAILED
    rows = await pool.fetch(
        "SELECT attr, status FROM build_attributes WHERE build_id = $1",
        build.id_,
    )
    assert {r["attr"]: r["status"] for r in rows} == {"streamed": "cancelled"}


async def test_effect_rows_roundtrip(pool: asyncpg.Pool, tmp_path: Path) -> None:
    """Insert, claim and finish of effect rows. Only a pending row can
    be claimed."""

    project = await make_project(pool, name="fx")
    build, _ = await db.get_or_create_build(pool, project.id, "tree-fx", "sha", "main")

    async def claim() -> int | None:
        return await builds_q.claim_effect(
            pool, build_id=build.id_, kind="push", name="deploy", status="running"
        )

    assert await claim() is None
    await builds_q.insert_build_effects(
        pool,
        build_id=build.id_,
        kind="push",
        status="pending",
        names=["deploy"],
        deps=["[]"],
        changed=[""],
        force_run=False,
    )
    assert await claim() is not None
    assert await claim() is None
    await builds_q.finish_effect(
        pool,
        build_id=build.id_,
        kind="push",
        name="deploy",
        status="failed",
        error="ssh: connection refused",
        log_size=123,
        log_truncated=False,
    )
    effects = await builds_q.effects_for_build(pool, build_id=build.id_)
    assert [(e.name, e.status, e.error) for e in effects] == [
        ("deploy", "failed", "ssh: connection refused")
    ]
    assert effects[0].finished_at is not None
    assert await claim() is None


async def test_pending_effects_replace_skipped_rows(pool: asyncpg.Pool) -> None:
    """Gated and allowed passes can reuse one build concurrently; the
    allowed one must end up with pending rows whichever records first."""

    project = await make_project(pool, name="fx-race")
    build, _ = await db.get_or_create_build(pool, project.id, "tree-r", "sha", "main")

    async def record(status: str) -> None:
        await builds_q.insert_build_effects(
            pool,
            build_id=build.id_,
            kind="push",
            status=status,
            names=["deploy"],
            deps=["[]"],
            changed=[""],
            force_run=False,
        )

    await record("skipped")
    await record("pending")
    assert [
        e.status for e in await builds_q.effects_for_build(pool, build_id=build.id_)
    ] == ["pending"]
    await record("skipped")
    assert [
        e.status for e in await builds_q.effects_for_build(pool, build_id=build.id_)
    ] == ["pending"]
    assert await builds_q.claim_effect(
        pool, build_id=build.id_, kind="push", name="deploy", status="running"
    )


async def test_effect_items_resume_only_pending(
    pool: asyncpg.Pool, run_effect_build: EffectBuildRunner, upstream: Path
) -> None:
    """After a crash, pending effects re-run via their queued items;
    a row caught mid-run (swept to failed) must not re-deploy."""

    add_commit(upstream, "eff-resume")
    build, orchestrator, project, ran = await run_effect_build()
    assert build is not None
    assert ran == ["deploy"]
    # Crash mid-run: the sweep settles the row. The requeued
    # item must skip it.
    await pool.execute(
        "UPDATE effect_runs SET status = 'running' WHERE build_id = $1",
        build.id_,
    )
    await fail_interrupted_effects(pool, datetime.now(UTC) + timedelta(minutes=1))
    await orchestrator.run_effect_item(project, build, "deploy")
    assert ran == ["deploy"]
    # Crash before the run: the pending row resumes.
    await pool.execute(
        "UPDATE effect_runs SET status = 'pending' WHERE build_id = $1",
        build.id_,
    )
    await orchestrator.run_effect_item(project, build, "deploy")
    assert ran == ["deploy", "deploy"]


async def test_effect_crash_settles_the_row(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpected exception inside an effect run must not leave the
    row running: nothing re-runs effects, so it would stick until the
    next service restart."""

    async def broken_run(ctx: object, name: str, log_write: object = None) -> bool:
        msg = "unexpected"
        raise RuntimeError(msg)

    patch_effects(monkeypatch, run_effect=broken_run)
    add_commit(upstream, "eff-crash")
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]),
        FakeExecutor(),
        name="eff-crash",
    )
    event = ChangeEvent(
        repo=project,
        branch="main",
        commit_sha=git(upstream, "rev-parse", "HEAD"),
    )
    build = await orchestrator.handle_change_event(event)
    await drain_effect_items(orchestrator, project, pool)
    assert build is not None
    row = await pool.fetchrow(
        "SELECT status, finished_at FROM effect_runs WHERE build_id = $1",
        build.id_,
    )
    assert row is not None
    assert row["status"] == "failed"
    assert row["finished_at"] is not None


async def _effects_build(
    make_env: EnvFactory, upstream: Path, name: str
) -> tuple[Orchestrator, RepoInfo, BuildRecord]:
    """One default-branch build with effects discovery already patched."""
    add_commit(upstream, name)
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]), FakeExecutor(), name=name
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(
            repo=project,
            branch="main",
            commit_sha=git(upstream, "rev-parse", "HEAD"),
        )
    )
    assert build is not None
    return orchestrator, project, build


async def test_concurrent_effects_use_independent_worktrees(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for #114: concurrent effect items must not share a
    worktree."""
    barrier = asyncio.Barrier(2)
    seen: dict[str, Path] = {}

    async def blocking_run(
        ctx: EffectsContext, name: str, log_write: object = None
    ) -> bool:
        seen[name] = ctx.path
        await barrier.wait()
        return ctx.path.is_dir()

    patch_effects(
        monkeypatch,
        run_effect=blocking_run,
        effects={"deploy-alaska": EffectMeta(), "deploy-kk": EffectMeta()},
    )
    orchestrator, project, build = await _effects_build(make_env, upstream, "eff-race")
    await asyncio.gather(
        orchestrator.run_effect_item(project, build, "deploy-alaska"),
        orchestrator.run_effect_item(project, build, "deploy-kk"),
    )
    assert seen["deploy-alaska"] != seen["deploy-kk"]
    rows = {
        r["name"]: r["status"]
        for r in await pool.fetch(
            "SELECT name, status FROM effect_runs WHERE build_id = $1", build.id_
        )
    }
    assert rows == {"deploy-alaska": "succeeded", "deploy-kk": "succeeded"}


async def test_locked_effect_gets_shared_dedup_key(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Effects with a lock share a per-project dedup key so runs
    serialize across builds; unlocked effects get per-effect keys and
    can run in parallel."""
    patch_effects(
        monkeypatch,
        effects={"deploy": EffectMeta(lock="hw-lab"), "notify": EffectMeta()},
    )
    _, _project, build = await _effects_build(make_env, upstream, "eff-lock")
    keys = dict(
        await pool.fetch(
            "SELECT payload->>'name' AS name, dedup_key FROM work_queue"
            " WHERE kind = 'effect' AND (payload->>'build_id')::bigint = $1",
            build.id_,
        )
    )
    assert keys == {
        "deploy": f"effect-lock-{build.project_id}-hw-lab",
        "notify": f"build-{build.id_}-effect-notify",
    }


async def test_effect_item_not_claimable_until_dep_settles(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The claim query holds back an effect item while its dependency
    is still pending or running, and releases it once the dependency
    settled (here: failed, so the runner skips it)."""

    async def failing_run(ctx: object, name: str, log_write: object = None) -> bool:
        return False

    patch_effects(
        monkeypatch,
        run_effect=failing_run,
        effects={
            "build-image": EffectMeta(),
            "deploy": EffectMeta(after=("build-image",)),
        },
    )
    orchestrator, project, build = await _effects_build(make_env, upstream, "eff-claim")
    queue = WorkQueue(pool)

    async def claim_effect() -> WorkItem | None:
        # The build also queues non-effect items (e.g. reports); settle
        # them so only effect readiness decides what is claimable.
        while (item := await queue.claim_next()) is not None:
            if item.kind == "effect":
                return item
            await queue.finish(item.id)
        return None

    first = await claim_effect()
    assert first is not None
    assert first.payload["name"] == "build-image"
    # Dependency claimed but not settled: deploy stays unclaimable.
    assert await claim_effect() is None
    await orchestrator.run_effect_item(project, build, "build-image")
    await queue.finish(first.id)
    second = await claim_effect()
    assert second is not None
    assert second.payload["name"] == "deploy"
    await orchestrator.run_effect_item(project, build, "deploy")
    row = await pool.fetchrow(
        "SELECT status FROM effect_runs WHERE build_id = $1 AND name = 'deploy'",
        build.id_,
    )
    assert row["status"] == "dependency_failed"


async def test_effect_dep_failure_skips_dependent(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An effect whose dependency failed is marked dependency_failed and
    never runs. It counts as a failure in the summary."""

    async def failing_run(ctx: object, name: str, log_write: object = None) -> bool:
        return False

    patch_effects(
        monkeypatch,
        run_effect=failing_run,
        effects={
            "build-image": EffectMeta(),
            "deploy": EffectMeta(after=("build-image",)),
        },
    )
    orchestrator, project, build = await _effects_build(make_env, upstream, "eff-skip")
    await orchestrator.run_effect_item(project, build, "build-image")
    await orchestrator.run_effect_item(project, build, "deploy")
    rows = {
        r["name"]: (r["status"], r["error"])
        for r in await pool.fetch(
            "SELECT name, status, error FROM effect_runs WHERE build_id = $1",
            build.id_,
        )
    }
    assert rows["build-image"][0] == "failed"
    assert rows["deploy"][0] == "dependency_failed"
    assert "build-image" in rows["deploy"][1]


async def test_lock_serializes_builds_without_interleaving(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Effects on one lock run in build order: a later build's locked
    effect must not start while an earlier build still has a pending
    effect on that lock, even if the later build's dependency settled
    first."""
    patch_effects(
        monkeypatch,
        effects={
            "build-image": EffectMeta(),
            "deploy": EffectMeta(after=("build-image",), lock="prod"),
        },
    )
    orchestrator, project, build1 = await _effects_build(make_env, upstream, "eff-fifo")
    add_commit(upstream, "eff-fifo-2")
    build2 = await orchestrator.handle_change_event(
        ChangeEvent(
            repo=project,
            branch="main",
            commit_sha=git(upstream, "rev-parse", "HEAD"),
        )
    )
    assert build2 is not None
    queue = WorkQueue(pool)

    async def claim_effect() -> WorkItem | None:
        while (item := await queue.claim_next()) is not None:
            if item.kind == "effect":
                return item
            await queue.finish(item.id)
        return None

    def ident(item: WorkItem) -> tuple[int, str]:
        return (item.payload["build_id"], item.payload["name"])

    images = [await claim_effect(), await claim_effect()]
    assert {ident(i) for i in images if i is not None} == {
        (build1.id_, "build-image"),
        (build2.id_, "build-image"),
    }
    # Settle build 2's dependency first: its deploy is ready before
    # build 1's, but build 1 owns the front of the 'prod' lock queue.
    b1_image, b2_image = sorted(
        (i for i in images if i is not None), key=lambda i: i.payload["build_id"]
    )
    await orchestrator.run_effect_item(project, build2, "build-image")
    await queue.finish(b2_image.id)
    assert await claim_effect() is None
    await orchestrator.run_effect_item(project, build1, "build-image")
    await queue.finish(b1_image.id)
    first_deploy = await claim_effect()
    assert first_deploy is not None
    assert ident(first_deploy) == (build1.id_, "deploy")


async def test_effect_dep_cycle_fails_discovery(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dependency cycle is a repo mistake: discovery fails, no effect
    runs, the (already reported) build stays green, the error is kept
    for the build page and the effects status is failed."""

    fake = patch_effects(monkeypatch)
    fake.push_error = EffectError("dependency cycle between effects")
    fake.events = {"comment": {"apply": EventEffectMeta()}}
    orchestrator, project, build = await _effects_build(make_env, upstream, "eff-cycle")
    await drain_effect_items(orchestrator, project, pool)
    assert await build_status(pool, build.id_) == BuildStatus.SUCCEEDED
    rows = await pool.fetch(
        "SELECT kind, name, status FROM effect_runs WHERE build_id = $1 ORDER BY name",
        build.id_,
    )
    assert [tuple(r) for r in rows] == [("check", "comment.apply", "succeeded")]
    errors = await builds_q.effect_eval_errors(pool, build_id=build.id_)
    assert [(x.source, "cycle" in x.error) for x in errors] == [("onPush", True)]
    summary = await builds_q.effects_summary(pool, build_id=build.id_)
    assert summary is not None
    assert summary.status == "failed"


async def test_failed_effect_reports_failure_status(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed effect must post a failure commit status. Otherwise a
    failed deploy leaves the commit green (issue #30)."""

    async def failing_run(ctx: object, name: str, log_write: object = None) -> bool:
        return False

    patch_effects(monkeypatch, run_effect=failing_run)
    add_commit(upstream, "eff-fail")
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([mk_job("a")]),
        FakeExecutor(),
        name="eff-fail",
    )
    event = ChangeEvent(
        repo=project,
        branch="main",
        commit_sha=git(upstream, "rev-parse", "HEAD"),
    )
    build = await orchestrator.handle_change_event(event)
    assert build is not None
    await drain_effect_items(orchestrator, project, pool)

    effect_events = [e for e in reporter.events if e[0].startswith("effect")]
    assert ("effect-started", build.id_, "deploy", event.commit_sha) in effect_events
    assert ("effect-finished", build.id_, "deploy", False) in effect_events
    # Aggregate summary mirrors the nix-build summary.
    assert any(e[:3] == ("effects-started", build.id_, 1) for e in effect_events)
    assert any(e[:4] == ("effects-finished", build.id_, 1, 0) for e in effect_events)


async def test_post_process_error_does_not_wedge_build(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """A gcroot/outputs failure after the attributes settled must not
    leave the build stuck in 'building' without a final status."""

    add_commit(upstream, "pp-err")
    eval_runner = FakeEvalRunner(
        [mk_job("a", cache_status=CacheStatus.local, out="/nix/store/a-out")]
    )
    executor = FakeExecutor()
    orchestrator, reporter, project = await make_env(
        eval_runner, executor, name="pp-err"
    )

    async def boom(gcroots_dir: Path, proj: str, attr: str, out: str) -> None:
        msg = "disk full"
        raise OSError(msg)

    orchestrator.register_gcroot = boom
    build = await orchestrator.handle_change_event(
        ChangeEvent(
            repo=project,
            branch="main",
            commit_sha=git(upstream, "rev-parse", "HEAD"),
        )
    )
    assert build is not None
    row = await pool.fetchrow(
        "SELECT status, error FROM builds WHERE id = $1", build.id_
    )
    assert row["status"] == BuildStatus.FAILED
    assert "disk full" in row["error"]
    finished = [e for e in reporter.events if e[0] == "finished"]
    assert finished
    assert finished[-1][2] == BuildStatus.FAILED
    # The eval succeeded. Only the build may turn red.
    assert ("eval", build.id_, False, ()) not in reporter.events


async def test_unexpected_eval_path_error_settles_build(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """Any exception on the eval path (not just EvalError) must settle
    the build as failed instead of wedging it in 'evaluating' and
    leaking the build task blocked on the jobs queue."""

    add_commit(upstream, "eval-boom")
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([], error=RuntimeError("db outage")),
        FakeExecutor(),
        name="eval-boom",
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(
            repo=project,
            branch="main",
            commit_sha=git(upstream, "rev-parse", "HEAD"),
        )
    )
    assert build is not None
    row = await pool.fetchrow(
        "SELECT status, error FROM builds WHERE id = $1", build.id_
    )
    assert row["status"] == BuildStatus.FAILED
    assert "db outage" in row["error"]
    assert ("eval", build.id_, False, ()) in reporter.events
    assert reporter.events[-1][2] == BuildStatus.FAILED
    # No leaked consumer task blocked on the jobs queue.
    leaked = [
        t
        for t in asyncio.all_tasks()
        if t is not asyncio.current_task() and not t.done()
    ]
    assert leaked == []


async def test_reuse_empty_succeeded_build_posts_eval_success(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """Reusing a genuinely empty-but-green build must not report
    'evaluation failed' on the new commit."""

    add_commit(upstream, "empty-green")
    eval_runner = FakeEvalRunner([])
    executor = FakeExecutor()
    orchestrator, reporter, project = await make_env(
        eval_runner, executor, name="empty-green"
    )
    sha = git(upstream, "rev-parse", "HEAD")
    build1 = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    assert build1 is not None
    assert await build_status(pool, build1.id_) == BuildStatus.SUCCEEDED
    build2 = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha, pr_number=3)
    )
    assert build2 is not None
    assert build2.id_ == build1.id_
    evals = [e for e in reporter.events if e[0] == "eval"]
    assert evals[-1][2] is True


async def test_stale_event_reusing_old_build_does_not_cancel_newer(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """A redelivered push event for an ancestor commit whose tree
    matches an old terminal build must not supersede the in-flight
    newer build."""

    sha1 = add_commit(upstream, "stale-1")
    eval_runner1 = FakeEvalRunner([mk_job("a")])
    executor = FakeExecutor()
    orchestrator, _, project = await make_env(eval_runner1, executor, name="stale")
    build1 = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha1)
    )
    assert build1 is not None
    sha2 = add_commit(upstream, "stale-2")
    eval_runner2 = FakeEvalRunner([mk_job("a")], block=asyncio.Event())
    orchestrator.eval_runner = eval_runner2
    task2 = asyncio.create_task(
        orchestrator.handle_change_event(
            ChangeEvent(repo=project, branch="main", commit_sha=sha2)
        )
    )
    await eval_runner2.started.wait()
    await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha1)
    )
    assert eval_runner2.block is not None
    eval_runner2.block.set()
    build2 = await task2
    assert build2 is not None
    assert await build_status(pool, build2.id_) == BuildStatus.SUCCEEDED


async def test_reuse_for_default_branch_push_runs_effects(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A main push reusing a succeeded PR build must still deploy (the
    PR run never started effects) and report the effects on the main
    commit, not the build's stored PR-head commit."""

    ran = patch_effects(monkeypatch).ran
    add_commit(upstream, "reuse-deploy")
    pr_sha = git(upstream, "rev-parse", "HEAD")
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([mk_job("a")]),
        FakeExecutor(),
        name="reuse-deploy",
    )
    pr_build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=pr_sha, pr_number=9)
    )
    assert pr_build is not None
    await drain_effect_items(orchestrator, project, pool)
    assert ran == []
    assert await effect_statuses(pool, pr_build.id_) == {"deploy": "skipped"}

    # Squash-merge: an identical tree under a new SHA reuses the build.
    git(upstream, "commit", "--allow-empty", "-m", "reuse-deploy-merge")
    main_sha = git(upstream, "rev-parse", "HEAD")
    assert main_sha != pr_sha
    reporter.events.clear()
    main_build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=main_sha)
    )
    assert main_build is not None
    assert main_build.id_ == pr_build.id_
    await drain_effect_items(orchestrator, project, pool)
    assert ran == ["deploy"]
    assert await effect_statuses(pool, pr_build.id_) == {"deploy": "succeeded"}
    # Effects ran for the main merge, so their statuses belong on the
    # main commit -- not the build's stored PR-head commit (pr_sha).
    sha_events = ("effect-started", "effects-started", "effects-finished")
    effect_shas = {e[-1] for e in reporter.events if e[0] in sha_events}
    assert effect_shas == {main_sha}


async def build_finished_deliveries(pool: asyncpg.Pool) -> list[dict[str, object]]:
    rows = await pool.fetch(
        "SELECT payload FROM work_queue"
        " WHERE kind = 'deliver' AND payload->>'kind' = 'build_finished'"
        " ORDER BY id"
    )
    return [json.loads(r["payload"]) for r in rows]


async def test_push_reusing_pr_build_delivers_build_finished(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """A branch push reusing a PR's build gets its own build_finished; a
    PR reusing a build gets none."""
    pr_sha = add_commit(upstream, "reuse-finished")
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]), FakeExecutor(), name="reuse-finished"
    )
    pr_build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=pr_sha, pr_number=9)
    )
    assert pr_build is not None
    [pr_delivery] = await build_finished_deliveries(pool)
    assert pr_delivery["pr_number"] == 9
    await pool.execute("DELETE FROM work_queue WHERE kind = 'deliver'")

    git(upstream, "commit", "--allow-empty", "-m", "reuse-finished-merge")
    main_sha = git(upstream, "rev-parse", "HEAD")
    main_build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=main_sha)
    )
    assert main_build is not None
    assert main_build.id_ == pr_build.id_
    [main_delivery] = await build_finished_deliveries(pool)
    assert main_delivery.get("pr_number") is None
    assert main_delivery["rev"] == main_sha
    await pool.execute("DELETE FROM work_queue WHERE kind = 'deliver'")

    git(upstream, "commit", "--allow-empty", "-m", "reuse-finished-again")
    again_sha = git(upstream, "rev-parse", "HEAD")
    await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=again_sha)
    )
    [again_delivery] = await build_finished_deliveries(pool)
    assert again_delivery["rev"] == again_sha
    await pool.execute("DELETE FROM work_queue WHERE kind = 'deliver'")

    await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=again_sha, pr_number=10)
    )
    assert await build_finished_deliveries(pool) == []


async def test_push_linking_running_pr_build_delivers_build_finished(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """A branch push that links to a PR's still running build gets its own
    build_finished when it finishes. A PR linking to it gets none."""
    pr_sha = add_commit(upstream, "link-running")
    executor = FakeExecutor(gate=asyncio.Event())
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]), executor, name="link-running"
    )
    pr_task = asyncio.create_task(
        orchestrator.handle_change_event(
            ChangeEvent(repo=project, branch="main", commit_sha=pr_sha, pr_number=9)
        )
    )
    await wait_started(executor.started, pr_task)

    git(upstream, "commit", "--allow-empty", "-m", "link-running-merge")
    main_sha = git(upstream, "rev-parse", "HEAD")
    main_build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=main_sha)
    )
    pr_build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=main_sha, pr_number=10)
    )
    assert executor.gate is not None
    executor.gate.set()
    built = await asyncio.wait_for(pr_task, timeout=10)
    assert built is not None
    assert main_build is not None
    assert pr_build is not None
    assert main_build.id_ == pr_build.id_ == built.id_

    deliveries = await build_finished_deliveries(pool)
    assert sorted((d.get("pr_number") or 0, d["rev"]) for d in deliveries) == [
        (0, main_sha),
        (9, pr_sha),
    ]


async def tag_deliveries(pool: asyncpg.Pool) -> list[dict[str, object]]:
    rows = await pool.fetch(
        "SELECT payload FROM work_queue"
        " WHERE kind = 'deliver' AND payload->>'kind' = 'tag' ORDER BY id"
    )
    return [json.loads(r["payload"]) for r in rows]


async def test_tag_reusing_deployed_build_delivers_its_own_effects(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tagging a commit main already built and deployed must still
    release: the tag's effects are a delivery of their own, not the
    build's once-only onPush run, which stays untouched."""
    ran = patch_effects(monkeypatch).ran
    sha = add_commit(upstream, "tag-reuse")
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]), FakeExecutor(), name="tag-reuse"
    )
    main_build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    assert main_build is not None
    await drain_effect_items(orchestrator, project, pool)
    assert ran == ["deploy"]

    tag_build = await orchestrator.handle_change_event(
        ChangeEvent(
            repo=project, branch="v1.0", commit_sha=sha, tag="v1.0", actor="github:a"
        )
    )
    assert tag_build is not None
    assert tag_build.id_ == main_build.id_
    assert await tag_deliveries(pool) == [
        {
            "kind": "tag",
            "build_id": main_build.id_,
            "actor": "github:a",
            "tag": "v1.0",
            "rev": sha,
        }
    ]
    await drain_effect_items(orchestrator, project, pool)
    assert ran == ["deploy"]


async def test_tag_attached_to_in_flight_build_delivers_on_success(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """`git push origin main v1.0` lands the tag while main's build of
    the same tree runs. The tag delivers once that build succeeds."""
    sha = add_commit(upstream, "tag-in-flight")
    executor = FakeExecutor(gate=asyncio.Event())
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]), executor, name="tag-in-flight"
    )
    main = asyncio.create_task(
        orchestrator.handle_change_event(
            ChangeEvent(repo=project, branch="main", commit_sha=sha)
        )
    )
    await wait_started(executor.started, main)
    await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="v1.0", commit_sha=sha, tag="v1.0")
    )
    assert await tag_deliveries(pool) == []
    assert executor.gate is not None
    executor.gate.set()
    build = await main
    assert build is not None
    assert [d["tag"] for d in await tag_deliveries(pool)] == ["v1.0"]


async def test_restart_of_gated_build_settles_effect_rows(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restarting a PR build must not leave its onPush rows pending."""
    patch_effects(monkeypatch)
    add_commit(upstream, "gated-restart")
    sha = git(upstream, "rev-parse", "HEAD")
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]), FakeExecutor(), name="gated-restart"
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha, pr_number=5)
    )
    assert build is not None
    await drain_effect_items(orchestrator, project, pool)
    assert await effect_statuses(pool, build.id_) == {"deploy": "skipped"}

    await orchestrator.reset_build_for_restart(build.id_, None)
    build = await builds_q.get_build(pool, id_=build.id_)
    assert build is not None
    await orchestrator.rerun_pending_attributes(project, build, [mk_job("a")])
    await drain_effect_items(orchestrator, project, pool)
    assert await effect_statuses(pool, build.id_) == {"deploy": "skipped"}
    summary = await builds_q.effects_summary(pool, build_id=build.id_)
    assert summary is not None
    assert summary.status not in ("pending", "running")


async def test_restart_build_drops_queued_effect_items(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deploy queued by the previous run must not fire against the
    reset build."""
    ran = patch_effects(monkeypatch).ran
    add_commit(upstream, "restart-drain")
    sha = git(upstream, "rev-parse", "HEAD")
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]), FakeExecutor(), name="restart-drain"
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    assert build is not None
    assert await effect_statuses(pool, build.id_) == {"deploy": "pending"}

    await orchestrator.reset_build_for_restart(build.id_, None)
    await drain_effect_items(orchestrator, project, pool)
    assert ran == []
    assert await effect_statuses(pool, build.id_) == {}


async def test_restart_effects_after_pr_attach_keeps_effects_ref(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A main build later attached to a PR with the same tree still
    reruns its effects for main."""
    ran = patch_effects(monkeypatch).ran
    add_commit(upstream, "attach-restart")
    sha = git(upstream, "rev-parse", "HEAD")
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]), FakeExecutor(), name="attach-restart"
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    assert build is not None
    await drain_effect_items(orchestrator, project, pool)
    assert ran == ["deploy"]
    await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha, pr_number=9)
    )
    build = await builds_q.get_build(pool, id_=build.id_)
    assert build is not None
    assert build.pr_number == 9

    await orchestrator.rerun_effects(project, build)
    await drain_effect_items(orchestrator, project, pool)
    assert ran == ["deploy", "deploy"]
    assert await effect_statuses(pool, build.id_) == {"deploy": "succeeded"}

    # Same for a full build restart.
    await orchestrator.reset_build_for_restart(build.id_, None)
    build = await builds_q.get_build(pool, id_=build.id_)
    assert build is not None
    await orchestrator.rerun_pending_attributes(project, build, [mk_job("a")])
    await drain_effect_items(orchestrator, project, pool)
    assert ran == ["deploy", "deploy", "deploy"]


async def test_gated_restart_then_allowed_reuse_deploys(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A PR build that recorded a gated ref still deploys when main
    reuses it."""
    ran = patch_effects(monkeypatch).ran
    add_commit(upstream, "gated-then-main")
    sha = git(upstream, "rev-parse", "HEAD")
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("a")]), FakeExecutor(), name="gated-then-main"
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha, pr_number=5)
    )
    assert build is not None
    await orchestrator.rerun_effects(project, build)
    await drain_effect_items(orchestrator, project, pool)
    assert ran == []
    assert await effect_statuses(pool, build.id_) == {"deploy": "skipped"}

    git(upstream, "commit", "--allow-empty", "-m", "merge")
    await orchestrator.handle_change_event(
        ChangeEvent(
            repo=project, branch="main", commit_sha=git(upstream, "rev-parse", "HEAD")
        )
    )
    await drain_effect_items(orchestrator, project, pool)
    assert ran == ["deploy"]
    assert await effect_statuses(pool, build.id_) == {"deploy": "succeeded"}


async def test_rerun_single_effect_takes_pending_dependents(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restarting A while B (after A) is still queued must not strand B."""
    patch_effects(
        monkeypatch,
        effects={"a": EffectMeta(), "b": EffectMeta(after=("a",))},
    )
    add_commit(upstream, "dep-restart")
    sha = git(upstream, "rev-parse", "HEAD")
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("x")]), FakeExecutor(), name="dep-restart"
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    assert build is not None
    # Run only A's item, leave B queued.
    queue = WorkQueue(pool)
    item = await queue.claim_next()
    assert item is not None
    assert item.payload["name"] == "a"
    await orchestrator.run_effect_item(project, build, "a")
    await queue.finish(item.id)
    assert await effect_statuses(pool, build.id_) == {"a": "succeeded", "b": "pending"}

    build = await builds_q.get_build(pool, id_=build.id_)
    assert build is not None
    await orchestrator.rerun_effects(project, build, only="a")
    await drain_effect_items(orchestrator, project, pool)
    assert await effect_statuses(pool, build.id_) == {
        "a": "succeeded",
        "b": "succeeded",
    }


async def test_reuse_replays_effect_statuses_to_new_commit(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit reusing a build whose effects already ran must get
    those effect statuses replayed onto its SHA (Mic92/nixbot#30)."""

    async def failing_run(ctx: object, name: str, log_write: object = None) -> bool:
        return False

    patch_effects(monkeypatch, run_effect=failing_run)
    add_commit(upstream, "reuse-replay")
    sha = git(upstream, "rev-parse", "HEAD")
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([mk_job("a")]),
        FakeExecutor(),
        name="reuse-replay",
    )
    first = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    assert first is not None
    await drain_effect_items(orchestrator, project, pool)
    # A failed onEvent effect of the same build must not be replayed.
    await pool.execute(
        "INSERT INTO effect_runs (project_id, kind, build_id, name, status, payload)"
        " VALUES ($1, 'pull_request', $2, 'preview', 'failed', '{}')",
        project.id,
        first.id_,
    )

    # A second commit with an identical tree reuses the build. Its
    # effects do not re-run, so the statuses must be replayed.
    git(upstream, "commit", "--allow-empty", "-m", "reuse-replay-empty")
    sha2 = git(upstream, "rev-parse", "HEAD")
    reporter.events.clear()
    reused = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha2)
    )
    assert reused is not None
    assert reused.id_ == first.id_
    replayed = [e for e in reporter.events if e[0].startswith("effect")]
    assert ("effect-finished", first.id_, "deploy", False) in replayed
    assert not any(e[:3] == ("effect-finished", first.id_, "preview") for e in replayed)
    assert any(e[:4] == ("effects-finished", first.id_, 1, 0) for e in replayed)


async def test_attach_to_already_terminal_build_replays_status(
    pool: asyncpg.Pool, make_env: EnvFactory, tmp_path: Path, upstream: Path
) -> None:
    """An event attaching to a build that turned terminal between the
    record fetch and the attach must get the final status replayed,
    not stay pending forever."""

    add_commit(upstream, "attach-late")
    sha = git(upstream, "rev-parse", "HEAD")
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([mk_job("a")]),
        FakeExecutor(),
        name="attach-late",
    )
    try:
        build = await orchestrator.handle_change_event(
            ChangeEvent(repo=project, branch="main", commit_sha=sha)
        )
        assert build is not None
        assert await build_status(pool, build.id_) == BuildStatus.SUCCEEDED
        # Simulate the race: record fetched before completion,
        # cancel event still registered (build "in flight").
        stale_record = replace(build, status=BuildStatus.BUILDING)
        orchestrator.cancel_events[build.id_] = asyncio.Event()
        reporter.events.clear()
        event2 = ChangeEvent(repo=project, branch="main", commit_sha=sha, pr_number=11)
        await orchestrator._dispatch_build(  # noqa: SLF001
            event2,
            stale_record,
            created=False,
            tree_hash=build.tree_hash or "",
            worktree_path=tmp_path,
            credentials=None,
        )
        finished = [e for e in reporter.events if e[0] == "finished"]
        assert finished
        assert finished[-1][2] == BuildStatus.SUCCEEDED
    finally:
        orchestrator.cancel_events.clear()


async def test_cancel_during_eval_resolves_linked_eval_contexts(
    make_env: EnvFactory, upstream: Path
) -> None:
    """Cancelling a build mid-eval must resolve the nix-eval context of
    every linked event, not only the primary one."""

    add_commit(upstream, "linked-cancel")
    sha = git(upstream, "rev-parse", "HEAD")
    eval_runner = FakeEvalRunner([mk_job("a")], block=asyncio.Event())
    orchestrator, reporter, project = await make_env(
        eval_runner,
        FakeExecutor(),
        name="linked-cancel",
    )
    task1 = asyncio.create_task(
        orchestrator.handle_change_event(
            ChangeEvent(repo=project, branch="main", commit_sha=sha)
        )
    )
    await eval_runner.started.wait()
    build2 = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha, pr_number=4)
    )
    assert build2 is not None
    orchestrator.cancel_events[build2.id_].set()
    await task1
    cancelled_evals = [e for e in reporter.events if e[0] == "eval-cancelled"]
    assert len(cancelled_evals) == 2
    finished = [e for e in reporter.events if e[0] == "finished"]
    assert len(finished) == 2
    assert all(e[2] == BuildStatus.CANCELLED for e in finished)


async def test_effect_log_does_not_collide_with_attribute_log(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An attribute named "effect-deploy" and an effect named "deploy"
    must not share one log file."""

    patch_effects(monkeypatch)
    add_commit(upstream, "log-collide")
    orchestrator, _, project = await make_env(
        FakeEvalRunner([mk_job("effect-deploy")]),
        FakeExecutor(),
        name="log-collide",
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(
            repo=project,
            branch="main",
            commit_sha=git(upstream, "rev-parse", "HEAD"),
        )
    )
    assert build is not None
    await drain_effect_items(orchestrator, project, pool)
    state_dir = orchestrator.config.state_dir
    attr_log = attribute_log_path(state_dir, build.id_, "effect-deploy")
    run_id = await pool.fetchval(
        "SELECT id FROM effect_runs WHERE build_id = $1 AND name = 'deploy'", build.id_
    )
    effect_log = effect_run_log_path(state_dir, run_id)
    assert attr_log != effect_log
    assert attr_log.exists()
    assert effect_log.exists()


async def test_post_process_paths_are_forge_scoped(
    make_env: EnvFactory, tmp_path: Path, upstream: Path
) -> None:
    """Gcroots and outputs for the same owner/repo on two forges must
    not collide. The forge belongs in both path schemes."""

    add_commit(upstream, "forge-scope")
    orchestrator, _, project = await make_env(
        FakeEvalRunner(
            [mk_job("a", cache_status=CacheStatus.local, out="/nix/store/a-out")]
        ),
        FakeExecutor(),
        name="forge-scope",
    )
    gcroot_projects: list[str] = []
    output_calls: list[tuple] = []

    async def capture_gcroot(gcroots_dir: Path, proj: str, attr: str, out: str) -> None:
        gcroot_projects.append(proj)

    def capture_output(*args: object) -> Path:
        output_calls.append(args)
        return tmp_path / "out"

    orchestrator.register_gcroot = capture_gcroot
    orchestrator.write_output_path = capture_output
    orchestrator.config.outputs_path = tmp_path / "outputs"
    build = await orchestrator.handle_change_event(
        ChangeEvent(
            repo=project,
            branch="main",
            commit_sha=git(upstream, "rev-parse", "HEAD"),
        )
    )
    assert build is not None
    assert gcroot_projects == [project.key]
    assert output_calls
    assert "github" in output_calls[0]


async def test_effects_phase_error_keeps_succeeded_build(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exception after the final fan-out (effects discovery here)
    must not flip an already-succeeded build to failed."""

    patch_effects(monkeypatch).push_error = RuntimeError("state api down")
    add_commit(upstream, "late-boom")
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([mk_job("a")]),
        FakeExecutor(),
        name="late-boom",
    )
    build = await orchestrator.handle_change_event(
        ChangeEvent(
            repo=project,
            branch="main",
            commit_sha=git(upstream, "rev-parse", "HEAD"),
        )
    )
    assert build is not None
    assert await build_status(pool, build.id_) == BuildStatus.SUCCEEDED
    finished = [e for e in reporter.events if e[0] == "finished"]
    assert finished[-1][2] == BuildStatus.SUCCEEDED


async def test_reuse_post_process_error_still_reports_status(
    make_env: EnvFactory, upstream: Path
) -> None:
    """A gcroot/outputs failure on the reuse path must not strand the
    new context without a final status (same wedge as in-build
    post-processing)."""

    add_commit(upstream, "reuse-pp-err")
    sha = git(upstream, "rev-parse", "HEAD")
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([mk_job("a")]),
        FakeExecutor(),
        name="reuse-pp-err",
    )
    build1 = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    assert build1 is not None

    async def boom(gcroots_dir: Path, proj: str, attr: str, out: str) -> None:
        msg = "disk full"
        raise OSError(msg)

    orchestrator.register_gcroot = boom
    reporter.events.clear()
    build2 = await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    assert build2 is not None
    finished = [e for e in reporter.events if e[0] == "finished"]
    assert finished
    assert finished[-1][2] == BuildStatus.SUCCEEDED


async def test_reuse_with_missing_output_still_post_processes(
    make_env: EnvFactory, upstream: Path, pool: asyncpg.Pool
) -> None:
    """An output that is gone from the local store (remote-built,
    GC'd) must not abort the reuse: the rest of post-processing
    (schedules, events) still happens."""
    add_commit(upstream, "reuse-gone")
    sha = git(upstream, "rev-parse", "HEAD")
    orchestrator, _reporter, project = await make_env(
        FakeEvalRunner([mk_job("a"), mk_job("b")]),
        FakeExecutor(),
        name="reuse-gone",
    )
    assert await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    registered: list[str] = []

    async def gone(gcroots_dir: Path, proj: str, attr: str, out: str) -> None:
        if attr == "a":
            msg = "don't know how to build these paths"
            raise GcrootRegistrationError(msg)
        registered.append(attr)

    orchestrator.register_gcroot = gone
    await pool.execute("DELETE FROM work_queue WHERE kind = 'refresh-schedules'")
    assert await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="main", commit_sha=sha)
    )
    assert registered == ["b"]
    assert await pool.fetchval(
        "SELECT count(*) FROM work_queue WHERE kind = 'refresh-schedules'"
    )


# --- held pull requests ---------------------------------------------------------


def pr_event(upstream: Path, project: RepoInfo, name: str) -> ChangeEvent:
    """A pull request whose tree becomes main's when it merges."""
    sha = add_commit(upstream, name)
    git(upstream, "update-ref", "refs/pull/5/head", sha)
    return ChangeEvent(
        repo=project,
        branch="main",
        commit_sha=sha,
        pr_number=5,
        hold=Hold.APPROVAL,
    )


def finished(reporter: RecordingReporter) -> list[str]:
    return [e[2] for e in reporter.events if e[0] == "finished"]


def evals(reporter: RecordingReporter) -> list[bool]:
    return [e[2] for e in reporter.events if e[0] == "eval"]


async def test_unapproved_pr_is_evaluated_not_built(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran = patch_effects(monkeypatch).ran
    eval_runner, executor = FakeEvalRunner([mk_job("a")]), FakeExecutor()
    orchestrator, reporter, project = await make_env(eval_runner, executor)
    orchestrator.config.build_store = BuildStoreConfig(url="grpc://farm:50051")
    prefetched: list[Path] = []

    async def prefetch(worktree: Path, *args: object, **kwargs: object) -> None:
        prefetched.append(worktree)

    monkeypatch.setattr(build_run_mod, "prefetch_flake_inputs", prefetch)
    netrc = tmp_path / "netrc"
    netrc.write_text("")
    event = pr_event(upstream, project, "held")
    credentials = FetchCredentials(netrc_file=netrc, repo_scoped=True)

    build = await orchestrator.handle_change_event(event, credentials)
    assert build is not None
    assert await build_status(pool, build.id_) == BuildStatus.HELD
    assert await attribute_statuses(pool, build.id_) == {"a": "pending"}
    stored = await builds_q.get_build(pool, id_=build.id_)
    assert stored is not None
    assert not stored.eval_completed
    assert executor.built == []
    assert prefetched == []
    settings = eval_runner.last_settings
    assert settings is not None
    assert settings.untrusted
    assert settings.netrc_file is None
    assert settings.build_store_url is None
    assert settings.timeout == build_run_mod.UNTRUSTED_EVAL_TIMEOUT
    assert await pool.fetchval("SELECT count(*) FROM work_queue") == 0

    # The same tree again: the verdict stands, nothing runs.
    await orchestrator.handle_change_event(event, credentials)
    assert eval_runner.calls == 1
    assert evals(reporter) == [True, True]
    assert finished(reporter) == [BuildStatus.HELD, BuildStatus.HELD]

    # Approved: evaluated again without the restrictions, then built.
    approved = replace(event, hold=None)
    released = await orchestrator.handle_change_event(approved, credentials)
    assert released is not None
    assert released.id_ == build.id_
    assert await build_status(pool, build.id_) == BuildStatus.SUCCEEDED
    assert executor.built == ["a"]
    assert len(prefetched) == 1
    assert eval_runner.last_settings is not None
    assert not eval_runner.last_settings.untrusted
    assert eval_runner.last_settings.netrc_file == netrc
    assert eval_runner.last_settings.build_store_url == "grpc://farm:50051"
    assert ran == []


async def test_draft_is_evaluated_with_full_settings_not_built(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    broken = NixEvalJobError(error="boom", attr="bad", attr_path=["bad"])
    eval_runner = FakeEvalRunner([mk_job("a"), broken])
    executor = FakeExecutor()
    orchestrator, reporter, project = await make_env(eval_runner, executor)
    event = replace(pr_event(upstream, project, "draft"), hold=Hold.DRAFT)
    build = await orchestrator.handle_change_event(event)
    assert build is not None
    assert await build_status(pool, build.id_) == BuildStatus.HELD
    assert executor.built == []
    assert eval_runner.last_settings is not None
    assert not eval_runner.last_settings.untrusted
    # nix-eval is the only check that can say so.
    assert evals(reporter) == [False]
    assert await attribute_statuses(pool, build.id_) == {
        "a": "pending",
        "bad": "failed_eval",
    }

    # Fixed by something outside the tree: the stale row must go.
    eval_runner.jobs = [mk_job("a"), mk_job("bad")]
    await orchestrator.handle_change_event(replace(event, hold=None))
    assert await attribute_statuses(pool, build.id_) == {
        "a": "succeeded",
        "bad": "succeeded",
    }


async def test_denied_ifd_is_not_an_eval_failure(
    make_env: EnvFactory, upstream: Path
) -> None:
    denied = NixEvalJobError(
        error="cannot build during evaluation because the option "
        "'allow-import-from-derivation' is disabled",
        attr="ifd",
        attr_path=["ifd"],
    )
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([mk_job("a"), denied]), FakeExecutor()
    )
    event = pr_event(upstream, project, "ifd")
    await orchestrator.handle_change_event(event)
    await orchestrator.handle_change_event(event)
    assert evals(reporter) == [True, True]
    warnings = next(e[3] for e in reporter.events if e[0] == "eval")
    assert warnings == (
        "ifd needs import-from-derivation, which waits for the approval",
    )


async def test_approved_draft_is_evaluated_without_restrictions(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    eval_runner, executor = FakeEvalRunner([mk_job("a")]), FakeExecutor()
    orchestrator, _, project = await make_env(eval_runner, executor)
    event = pr_event(upstream, project, "approved-draft")
    build = await orchestrator.handle_change_event(event)
    assert build is not None
    await orchestrator.handle_change_event(replace(event, hold=Hold.DRAFT))
    assert eval_runner.last_settings is not None
    assert not eval_runner.last_settings.untrusted
    stored = await builds_q.get_build(pool, id_=build.id_)
    assert stored is not None
    assert (stored.status, stored.hold) == (BuildStatus.HELD, Hold.DRAFT)
    assert executor.built == []


async def test_release_before_the_held_run_starts(
    pool: asyncpg.Pool,
    make_env: EnvFactory,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The releasing event attaches to the run, so the run must build."""
    create = db.get_or_create_build

    async def create_then_release(*args: Any, **kwargs: Any) -> Any:
        build, created = await create(*args, **kwargs)
        await builds_q.set_build_hold(pool, id_=build.id_, hold=None)
        return build, created

    monkeypatch.setattr(db, "get_or_create_build", create_then_release)
    eval_runner, executor = FakeEvalRunner([mk_job("a")]), FakeExecutor()
    orchestrator, _, project = await make_env(eval_runner, executor)
    await orchestrator.handle_change_event(pr_event(upstream, project, "race"))
    assert executor.built == ["a"]
    assert eval_runner.last_settings is not None
    assert not eval_runner.last_settings.untrusted


async def test_failed_untrusted_eval_runs_again_after_approval(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """It can fail for lack of credentials, so it is not the verdict."""
    eval_runner = FakeEvalRunner([mk_job("a")], error=EvalError("no access"))
    executor = FakeExecutor()
    orchestrator, reporter, project = await make_env(eval_runner, executor)
    event = pr_event(upstream, project, "noaccess")
    build = await orchestrator.handle_change_event(event)
    assert build is not None
    assert await build_status(pool, build.id_) == BuildStatus.HELD
    assert evals(reporter) == [False]
    assert finished(reporter) == [BuildStatus.HELD]

    eval_runner.error = None
    await orchestrator.handle_change_event(replace(event, hold=None))
    assert await build_status(pool, build.id_) == BuildStatus.SUCCEEDED
    assert executor.built == ["a"]


async def test_push_of_a_tree_under_held_evaluation_is_built(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    """Merged while the held PR evaluates: sharing that run would leave
    main without a build."""
    eval_runner = FakeEvalRunner([mk_job("a")], block=asyncio.Event())
    executor = FakeExecutor()
    orchestrator, reporter, project = await make_env(eval_runner, executor)
    event = pr_event(upstream, project, "merged")
    held = asyncio.create_task(orchestrator.handle_change_event(event))
    await wait_started(eval_runner.started, held)
    push = asyncio.create_task(
        orchestrator.handle_change_event(
            ChangeEvent(repo=project, branch="main", commit_sha=event.commit_sha)
        )
    )
    await asyncio.sleep(0.2)
    assert eval_runner.block is not None
    eval_runner.block.set()
    await held
    build = await push
    assert build is not None
    assert await build_status(pool, build.id_) == BuildStatus.SUCCEEDED
    assert executor.built == ["a"]
    assert finished(reporter) == [BuildStatus.HELD, BuildStatus.SUCCEEDED]


async def test_held_pr_reusing_a_build_runs_no_effects(
    pool: asyncpg.Pool, make_env: EnvFactory, upstream: Path
) -> None:
    orchestrator, reporter, project = await make_env(
        FakeEvalRunner([mk_job("a")]), FakeExecutor()
    )
    event = pr_event(upstream, project, "reused")
    await orchestrator.handle_change_event(
        ChangeEvent(repo=project, branch="other", commit_sha=event.commit_sha)
    )
    before = await pool.fetchval("SELECT count(*) FROM work_queue")
    await orchestrator.handle_change_event(event)
    assert finished(reporter) == [BuildStatus.SUCCEEDED, BuildStatus.SUCCEEDED]
    assert await pool.fetchval("SELECT count(*) FROM work_queue") == before
