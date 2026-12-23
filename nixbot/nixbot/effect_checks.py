"""Effect checks, stored as effect_runs of kind 'check'. Every build
evaluates the onPush/onEvent/onSchedule effects of its own commit and
builds their dependencies without running them, the way hercules-ci-agent
treats a `runIf false` effect. That turns a pull request red when it
breaks an effect, before the effect would run on the default branch.
Check names are `<kind>.<effect>`; kind is `push`, an event kind, or
`schedule.<schedule>`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING

from nixbot_effects import EffectError

from .check_flow import CheckFlow, current_check_flow
from .db_gen import builds as builds_q
from .db_gen import work_queue as wq
from .effects import EffectsContext, effects_context
from .executor import failure_excerpt

if TYPE_CHECKING:
    from pathlib import Path

    from .db import BuildRecord
    from .events import ChangeEvent, RepoInfo
    from .gitrepo import FetchCredentials
    from .orchestrator import Orchestrator

logger = logging.getLogger(__name__)

KIND = "check"
# Prefix of a schedule check name: schedule.<schedule>.<effect>.
SCHEDULE = "schedule"


def build_context(
    o: Orchestrator, event: ChangeEvent, worktree_path: Path
) -> EffectsContext:
    """Context for evaluating and building only. The tree was already
    evaluated by the build, and nothing runs, so no tokens or secrets."""
    return effects_context(
        o.config,
        event.repo,
        worktree_path=worktree_path,
        rev=event.commit_sha,
        branch=event.branch,
        git_token=None,
        task_token=None,
    )


async def record_eval_error(
    o: Orchestrator, build: BuildRecord, source: str, error: Exception | None
) -> None:
    """Remember that `source` (onPush or onEvent) of the built commit
    failed to evaluate, or clear it with error=None."""
    if error is None:
        await builds_q.clear_effect_eval_error(
            o.pool, build_id=build.id_, source=source
        )
        return
    logger.info(
        "effect definitions failed to evaluate",
        extra={"build_id": build.id_, "source": source},
    )
    await builds_q.record_effect_eval_error(
        o.pool,
        build_id=build.id_,
        source=source,
        error=str(error)[-8000:],
        code_rev=None,
    )


async def discover_checks(
    o: Orchestrator,
    event: ChangeEvent,
    build: BuildRecord,
    worktree_path: Path,
    gated_push_effects: list[str],
) -> list[str] | None:
    """Names of the checks this build should run: all onEvent and
    onSchedule effects of the built commit, plus the onPush effects that
    are gated off on this ref and so would otherwise go untested. None if
    the definitions do not evaluate."""
    ctx = build_context(o, event, worktree_path)
    try:
        listing = await o.effects.list_all_event_effects(ctx)
        schedules = await o.effects.list_scheduled_effects(ctx)
    except (EffectError, OSError) as e:
        await record_eval_error(o, build, "onEvent", e)
        return None
    await record_eval_error(o, build, "onEvent", None)
    names = [f"push.{n}" for n in gated_push_effects]
    names += [f"{kind}.{n}" for kind, effects in listing.items() for n in effects]
    names += [
        f"schedule.{schedule}.{n}"
        for schedule, meta in schedules.items()
        for n in meta.get("effects", ())
    ]
    return names


async def enqueue_checks(
    o: Orchestrator, event: ChangeEvent, build: BuildRecord, names: list[str]
) -> None:
    await builds_q.drop_removed_checks(o.pool, build_id=build.id_, names=names)
    if not names:
        return
    await builds_q.insert_build_effects(
        o.pool,
        build_id=build.id_,
        kind=KIND,
        status="pending",
        names=names,
        deps=["null"] * len(names),
        changed=[""] * len(names),
        force_run=False,
    )
    await o.reporter.effects_started(event, build, len(names))
    inserted = await wq.enqueue_effect_items(
        o.pool,
        build_id=build.id_,
        kind=KIND,
        names=names,
        dedup_keys=[f"build-{build.id_}-check-{n}" for n in names],
    )
    for row in inserted:
        payload = json.loads(row.payload)
        logger.info(
            "effect check queued",
            extra={
                "work_id": row.id_,
                "build_id": payload.get("build_id"),
                "check": payload.get("name"),
            },
        )


async def _check(o: Orchestrator, ctx: EffectsContext, name: str) -> None:
    """Dispatch a check name back to the effect it was listed from."""
    kind, _, effect = name.partition(".")
    if kind == "push":
        await o.effects.check_effect(ctx, effect)
    elif kind == SCHEDULE:
        schedule, _, effect = effect.partition(".")
        await o.effects.check_scheduled_effect(ctx, schedule, effect)
    else:
        await o.effects.check_event_effect(ctx, kind, effect)


async def run_check_item(
    o: Orchestrator,
    info: RepoInfo,
    build: BuildRecord,
    name: str,
    credentials: FetchCredentials | None,
) -> None:
    flow = current_check_flow()
    if flow is None:
        flow = CheckFlow(
            work_id=None,
            build_id=build.id_,
            check=name,
            pattern=None,
        )
    run_id = await builds_q.claim_effect(
        o.pool, build_id=build.id_, kind=KIND, name=name, status="running"
    )
    if run_id is None:
        flow.outcome("skipped", reason="claim_unavailable")
        return
    success = False
    outcome: str | None = None
    try:
        flow.stage("checkout")
        async with o.open_effect_log(run_id) as writer:

            async def write_and_count(data: bytes) -> None:
                await writer.write(data)
                flow.observe_output(data)

            try:
                async with o.rerun_worktree(info, build, "check", credentials) as (
                    event,
                    worktree_path,
                ):
                    ctx = build_context(o, event, worktree_path)
                    ctx.log = write_and_count
                    ctx.on_stage = flow.stage
                    flow.stage("checking")
                    await _check(o, ctx, name)
                    success = True
            except EffectError as e:
                await writer.write(f"error: {e}\n".encode())
            except Exception as e:
                logger.exception("effect check crashed", extra=flow.fields())
                await writer.write(f"\n{e}\n".encode())
        outcome = "succeeded" if success else "failed"
        error = None if success else failure_excerpt(writer.tail_lines()) or None
        try:
            await builds_q.finish_effect(
                o.pool,
                build_id=build.id_,
                kind=KIND,
                name=name,
                status="succeeded" if success else "failed",
                error=error,
                log_size=writer.bytes_seen,
                log_truncated=writer.truncated,
            )
        except asyncio.CancelledError as e:
            logger.warning(
                "effect check outcome persistence failed",
                extra={
                    **flow.fields(),
                    "outcome": outcome,
                    "error": str(e) or type(e).__name__,
                },
            )
            raise
        except Exception as e:
            logger.exception(
                "effect check outcome persistence failed",
                extra={
                    **flow.fields(),
                    "outcome": outcome,
                    "error": str(e) or type(e).__name__,
                },
            )
            raise
    except asyncio.CancelledError:
        if outcome is None:
            outcome = "cancelled"
        raise
    finally:
        flow.outcome(outcome or "failed")
