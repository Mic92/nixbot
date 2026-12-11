"""Linked-build and dedup logic: attaching second contexts to an
in-flight build, replaying terminal statuses, reusing terminal builds
for identical content, gcroots/outputs post-processing, and post-build
steps for reused outputs.

Calls back into other concerns only via Orchestrator methods, which
keeps the module dependency graph acyclic.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .after_build import after_build
from .canceller import RegisterOutcome
from .db import BuildStatus
from .db_gen import builds as builds_q
from .db_gen import maintenance as q
from .effects_run import post_effects_summary
from .events import BuildResult, EvalReport
from .gcroots import GcrootRegistrationError
from .gitrepo import GitError, run_git
from .post_build import build_props, run_post_build_steps

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from .db import BuildRecord
    from .events import ChangeEvent
    from .gitrepo import FetchCredentials
    from .orchestrator import Orchestrator
    from .post_build import BuiltAttribute

logger = logging.getLogger(__name__)


async def attach_linked_event(
    o: Orchestrator,
    event: ChangeEvent,
    build: BuildRecord,
    worktree_path: Path,
    credentials: FetchCredentials | None,
) -> None:
    """In-flight (or recovering) build shared with another context:
    attach for the final status fan-out."""
    o.linked_events.setdefault(build.id_, []).append(event)
    await o.reporter.build_started(event, build)
    # The build may have turned terminal between the record fetch
    # and the attach: the final fan-out already happened and would
    # never cover this event. Replay the final status instead.
    current = await builds_q.get_build(o.pool, id_=build.id_)
    if current is not None and current.status in BuildStatus.TERMINAL:
        with contextlib.suppress(KeyError, ValueError):
            o.linked_events[build.id_].remove(event)
        await replay_terminal_status(o, event, current)
        await o.deliver_tag(event, current, current.status)
        await deliver_branch_push(o, event, current)
        if current.status == BuildStatus.SUCCEEDED:
            await _post_process_existing(o, event, current)
        await run_reused_build_steps(o, event, current, worktree_path)
        await run_linked_effects(
            o,
            [event],
            current,
            current.status,
            worktree_path=worktree_path,
            credentials=credentials,
        )


async def replay_terminal_status(
    o: Orchestrator, event: ChangeEvent, build: BuildRecord
) -> None:
    """Re-post the final eval and build statuses of an already
    terminal build for a new context. Without this the context's
    nix-eval/nix-build checks stay pending forever. A succeeded
    build with zero attributes is a genuine empty-but-green eval,
    not an eval failure."""
    if build.status == BuildStatus.CANCELLED:
        await o.reporter.eval_cancelled(event, build)
    else:
        eval_success = build.status == BuildStatus.SUCCEEDED or bool(
            await builds_q.attribute_statuses(o.pool, build_id=build.id_)
        )
        await o.reporter.eval_finished(event, build, EvalReport(success=eval_success))
    await o.reporter.build_finished(
        event, build, BuildResult(build.status, build.status_generation, [])
    )


async def replay_effect_statuses(
    o: Orchestrator, event: ChangeEvent, build: BuildRecord
) -> None:
    """Re-post each finished effect's status and the aggregate summary
    onto the reusing commit's SHA, so a failed deploy is not green.
    onEvent effects are skipped: they post no status when they run, so
    a replayed one would never be updated."""
    for effect in await builds_q.effects_for_build(o.pool, build_id=build.id_):
        if effect.owner == "build" and effect.status in (
            "succeeded",
            "failed",
            "dependency_failed",
        ):
            await o.reporter.effect_finished(
                event,
                build,
                effect.name,
                success=effect.status == "succeeded",
                error=effect.error,
            )
    await post_effects_summary(o, event, build)


async def finish_linked(
    o: Orchestrator,
    build: BuildRecord,
    result: BuildResult,
    *,
    worktree_path: Path,
    eval_success: bool | None = None,
) -> list[ChangeEvent]:
    """Final status fan-out for second contexts attached to this
    build. eval_success is None when no eval result exists."""
    linked_events = o.linked_events.pop(build.id_, [])
    for linked in linked_events:
        if eval_success is not None:
            await o.reporter.eval_finished(
                linked, build, EvalReport(success=eval_success)
            )
        elif result.status == BuildStatus.CANCELLED:
            # Cancel during eval: the linked contexts' nix-eval
            # status would otherwise stay pending forever.
            await o.reporter.eval_cancelled(linked, build)
        await o.reporter.build_finished(linked, build, result)
        await o.deliver_tag(linked, build, result.status)
        await deliver_branch_push(o, linked, build)
        if result.status == BuildStatus.SUCCEEDED:
            await _post_process_existing(o, linked, build)
        await run_reused_build_steps(o, linked, build, worktree_path)

    return linked_events


async def run_linked_effects(  # noqa: PLR0913
    o: Orchestrator,
    linked_events: list[ChangeEvent],
    build: BuildRecord,
    status: str,
    *,
    worktree_path: Path,
    credentials: FetchCredentials | None,
) -> None:
    """onPush effects for branch pushes linked to the build. Runs after
    the build's own effects."""
    if status != BuildStatus.SUCCEEDED:
        return

    for event in linked_events:
        if event.pr_number is None and event.tag is None:
            await o.maybe_run_effects(event, build, worktree_path, credentials)


async def deliver_branch_push(
    o: Orchestrator, event: ChangeEvent, build: BuildRecord
) -> None:
    """The build's build_finished went to the context that started it,
    often a PR. A branch push needs its own."""
    if event.pr_number is not None or event.tag is not None:
        return
    refreshed = await builds_q.get_build(o.pool, id_=build.id_)
    if refreshed is not None:
        await o.deliver_events(event, refreshed)


async def is_ancestor(
    o: Orchestrator, project_key: str, ancestor: str, descendant: str
) -> bool:
    try:
        await run_git(
            ["merge-base", "--is-ancestor", ancestor, descendant],
            cwd=o.repos.clone_path(project_key),
        )
    except GitError:
        return False
    return True


async def reuse_terminal_build(  # noqa: PLR0913
    o: Orchestrator,
    event: ChangeEvent,
    build: BuildRecord,
    key: str,
    tree_hash: str,
    *,
    worktree_path: Path,
    credentials: FetchCredentials | None,
    incoming_stale: bool,
) -> None:
    """Same content already built in another context: only report
    the existing result for this context. Still register so an
    in-flight build of this context's previous content is
    superseded, and a push reusing a PR build gets its
    gcroots/outputs updates."""
    logger.info(
        "reusing build for tree hash",
        extra={"build_id": build.id_, "tree_hash": tree_hash},
    )
    outcome = o.canceller.register(
        event.repo.id,
        key,
        build.id_,
        tree_hash,
        event.commit_sha,
        asyncio.Event(),
        incoming_is_ancestor_of_running=incoming_stale,
    )
    if outcome == RegisterOutcome.STALE:
        # Redelivered out-of-order event: superseding the in-flight
        # newer build with this old result would cancel it.
        return
    o.canceller.complete(build.id_)
    if build.status == BuildStatus.SUCCEEDED:
        await _post_process_existing(o, event, build)
    await run_reused_build_steps(o, event, build, worktree_path)
    await after_build(
        o,
        event,
        build,
        build.status,
        worktree_path=worktree_path,
        credentials=credentials,
        reused=True,
    )
    await replay_terminal_status(o, event, build)


@dataclass(frozen=True)
class StoredAttribute:
    attr: str
    outputs: dict[str, str | None]
    drv_path: str
    system: str


async def succeeded_attributes(o: Orchestrator, build_id: int) -> list[StoredAttribute]:
    return [
        StoredAttribute(
            attr=row.attr,
            outputs=json.loads(row.outputs) if row.outputs else {},
            drv_path=row.drv_path or "",
            system=row.system or "",
        )
        for row in await q.succeeded_attribute_outputs(o.pool, build_id=build_id)
    ]


async def run_reused_build_steps(
    o: Orchestrator, event: ChangeEvent, build: BuildRecord, cwd: Path
) -> None:
    if not any(step.on_reuse for step in o.config.post_build_steps):
        return
    try:
        await run_reuse_steps(
            o,
            event,
            await succeeded_attributes(o, build.id_),
            built_revision=build.commit_sha,
            cwd=cwd,
        )
    except Exception:
        logger.exception(
            "post-build steps for reused outputs failed",
            extra={"build_id": build.id_, "sha": event.commit_sha},
        )


async def run_reuse_steps(
    o: Orchestrator,
    event: ChangeEvent,
    attributes: Sequence[BuiltAttribute],
    *,
    built_revision: str,
    cwd: Path,
) -> None:
    steps = [step for step in o.config.post_build_steps if step.on_reuse]
    if not steps:
        return
    for attribute in attributes:
        paths = [p for p in attribute.outputs.values() if p]
        uploads = await asyncio.gather(*(u.upload(paths) for u in o.uploaders))
        for uploader, upload in zip(o.uploaders, uploads, strict=True):
            if not upload.success:
                logger.warning(
                    "upload of reused outputs failed",
                    extra={
                        "uploader": uploader.name,
                        "attr": attribute.attr,
                        "output": upload.output[-2000:],
                    },
                )
        props = build_props(event, attribute) | {
            "out_link": "",
            "built_revision": built_revision,
        }
        for result in await run_post_build_steps(steps, props, cwd):
            extra = {
                "step": result.name,
                "attr": attribute.attr,
                "sha": event.commit_sha,
                "built_revision": built_revision,
            }
            if result.success:
                logger.info("post-build step ran for reused outputs", extra=extra)
            else:
                logger.warning(
                    "post-build step failed for reused outputs",
                    extra={**extra, "output": result.output[-2000:]},
                )


async def _post_process_existing(
    o: Orchestrator, event: ChangeEvent, build: BuildRecord
) -> None:
    """Gcroots/outputs updates for a context reusing or linked to an
    already succeeded build (e.g. default-branch push reusing a PR build)."""
    try:
        attributes = await succeeded_attributes(o, build.id_)
        await post_process_skipped(
            o, event, [(a.attr, a.outputs.get("out") or "") for a in attributes]
        )
    except Exception:
        logger.exception(
            "gcroots/outputs for reused build failed", extra={"build_id": build.id_}
        )


async def post_process_skipped(
    o: Orchestrator, event: ChangeEvent, skipped: list[tuple[str, str]]
) -> None:
    branches = o.config.branches
    repo = event.repo
    if event.pr_number is not None:
        return  # push events only, matching current behavior
    for attr, out_path in skipped:
        if not out_path:
            continue
        # Forge-scoped paths: the same owner/repo on two forges
        # must not share gc-roots or outputs files.
        if branches.do_register_gcroot(repo.default_branch, event.branch):
            try:
                await o.register_gcroot(o.config.gcroots_dir, repo.key, attr, out_path)
            except GcrootRegistrationError as e:
                # A recorded output may be gone (remote-built, GC'd). Not
                # worth failing the reuse or the remaining attrs over.
                logger.warning(
                    "gcroot not registered",
                    extra={"attr": attr, "out_path": out_path, "error": str(e)[:200]},
                )
        if o.config.outputs_path is not None and branches.do_update_outputs(
            repo.default_branch, event.branch
        ):
            o.write_output_path(
                o.config.outputs_path,
                repo.forge,
                repo.owner,
                repo.repo,
                event.branch,
                attr,
                out_path,
            )
