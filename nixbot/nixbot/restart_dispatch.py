"""Build rerun paths driven from the work queue: restarts, resuming
pending attributes from stored eval results, falling back to
re-evaluation, and effects-only restarts. A build's rows have a single
writer, so restart resets happen here once the previous run released
the build, never from the request handler.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from . import db
from .build_run import failed_status
from .db_gen import approvals as approvals_q
from .db_gen import builds as builds_q
from .db_gen import maintenance as q
from .events import (
    BuildResult,
    ChangeEvent,
    EvalReport,
    Hold,
    effects_event_for_build,
    event_for_build,
)
from .recovery import check_store_paths, find_unfinished_builds
from .repos import repo_info

if TYPE_CHECKING:
    from .db import BuildRecord
    from .events import RepoInfo
    from .gitrepo import FetchCredentials
    from .models import NixEvalJobSuccess
    from .recovery import ResumableBuild
    from .service import CIService

logger = logging.getLogger(__name__)


async def cancel_effects(
    s: CIService, build_id: int, name: str | None, kind: str
) -> None:
    """Stop live effects (name None: every build-owned one) and tell the
    forge, without re-running anything."""
    o = s.orchestrator
    build = await builds_q.get_build(o.pool, id_=build_id)
    if build is None:
        return
    project = await s.repo_store.by_id(build.project_id)
    if project is None:
        return
    cancelled = await o.cancel_effects(build_id, kind, None if name is None else [name])
    if not cancelled:
        return
    event = effects_event_for_build(repo_info(project), build)
    for _, n in cancelled:
        await o.reporter.effect_finished(
            event, build, n, success=False, error="cancelled"
        )
    await o.post_effects_summary(event, build)


async def restart_effects(s: CIService, build_id: int, name: str | None = None) -> None:
    if build_id in s.orchestrator.cancel_events:
        return  # build (or an effects rerun) still running
    build = await builds_q.get_build(s.orchestrator.pool, id_=build_id)
    if build is None or build.status != "succeeded":
        return  # effects only ever run after a successful build
    project = await s.repo_store.by_id(build.project_id)
    if project is None:
        return
    info = repo_info(project)
    async with s.fetch_credentials(info) as credentials:
        await s.orchestrator.rerun_effects(info, build, credentials, only=name)


async def rerun(
    s: CIService, build_id: int, *, restart: bool = False, attr: str | None = None
) -> None:
    """Resume the pending attributes of a build from stored eval
    results, falling back to a re-evaluation. With `restart`, first
    reset the build (or one attribute) to pending. A held build is only
    evaluated again: its PR's author may restart it."""
    o = s.orchestrator
    # Single writer: never reset or rerun under a live run.
    await o.wait_idle(build_id)
    build = await builds_q.get_build(o.pool, id_=build_id)
    if build is None:
        return
    project = await s.repo_store.by_id(build.project_id)
    if project is None:
        return
    info = repo_info(project)
    if (
        build.hold == Hold.APPROVAL
        and build.pr_number is not None
        and await approvals_q.pr_approved(
            s.pool, project_id=project.id_, pr_number=build.pr_number
        )
    ):
        await builds_q.set_build_hold(s.pool, id_=build_id, hold=None)
        build.hold = None
    if restart:
        await o.reset_build_for_restart(build_id, attr)
        build = await builds_q.get_build(o.pool, id_=build_id)
        if build is None:
            return
        await o.reporter.build_restarted(event_for_build(info, build), build, attr)
    results = await find_unfinished_builds(s.pool, build_id=build_id)
    resumable = results[0] if results else None
    if resumable is None:
        return
    jobs = await _resumable_eval_jobs(s, build, resumable)
    if jobs is not None:
        async with s.fetch_credentials(info) as credentials:
            await o.rerun_pending_attributes(info, build, jobs, credentials)
        return
    # No usable stored eval: re-evaluate rather than rerun an empty set
    # that would aggregate straight to "succeeded".
    try:
        async with s.fetch_credentials(info) as credentials:
            await _reeval(s, info, build, credentials)
    except Exception:
        logger.exception("re-evaluation failed", extra={"build_id": build_id})
        await db.set_build_status(
            s.orchestrator.pool,
            build_id,
            failed_status(event_for_build(info, build).hold),
            error="re-evaluation failed; see service logs",
        )
        await _report_interrupted(s, info, build_id)


async def _resumable_eval_jobs(
    s: CIService, build: BuildRecord, resumable: ResumableBuild
) -> list[NixEvalJobSuccess] | None:
    """Return the build's stored pending jobs if they form a complete,
    runnable eval result, otherwise None so the caller re-evaluates.

    This is the one place that decides whether a build can resume from
    its stored rows. build_attributes holds both the live eval progress
    and the cached result, and only eval_completed tells them apart.
    """
    if not build.eval_completed:
        # A partial set (crash or cancellation mid-eval) would resume as
        # an incomplete build reporting success.
        return None
    if not resumable.has_attributes:
        return None
    unfinished_count = await q.count_unfinished_attributes(s.pool, build_id=build.id_)
    if len(resumable.pending_jobs) != unfinished_count:
        return None
    # Stored drv paths may have been garbage-collected since the eval;
    # rerunning them would fail with "path does not exist".
    drvs = [job.drv_path for job in resumable.pending_jobs]
    valid = await check_store_paths(drvs)
    if not all(drv in valid for drv in drvs):
        logger.info(
            "stored derivations missing from the store; re-evaluating",
            extra={"build_id": build.id_},
        )
        return None
    return resumable.pending_jobs


async def _reeval(
    s: CIService,
    info: RepoInfo,
    build: BuildRecord,
    credentials: FetchCredentials | None,
) -> None:
    try:
        async with s.orchestrator.rerun_worktree(info, build, "rerun", credentials) as (
            event,
            worktree_path,
        ):
            await s.orchestrator.run_build(event, build, worktree_path)
    finally:
        s.orchestrator.release_run(build.id_)


async def change_event_for(
    s: CIService, resumable: ResumableBuild
) -> ChangeEvent | None:
    project = await s.repo_store.by_id(resumable.project_id)
    if project is None:
        return None
    return ChangeEvent(
        repo=repo_info(project),
        branch=resumable.branch,
        commit_sha=resumable.commit_sha,
        pr_number=resumable.pr_number,
    )


async def _report_interrupted(s: CIService, info: RepoInfo, build_id: int) -> None:
    """Post the failure to the forge. Otherwise the commit status
    stays pending forever after an interrupted evaluation."""
    build = await builds_q.get_build(s.orchestrator.pool, id_=build_id)
    if build is None:
        return
    event = event_for_build(info, build)
    await s.orchestrator.reporter.eval_finished(event, build, EvalReport(success=False))
    await s.orchestrator.reporter.build_finished(
        event, build, BuildResult(build.status, build.status_generation, [])
    )
