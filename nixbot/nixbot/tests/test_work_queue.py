"""Work-queue claim semantics: dedup, per-key serialization, requeue."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import random
from pathlib import Path

import asyncpg
import pytest
from pydantic import ValidationError

from nixbot.config import Config
from nixbot.db_gen import work_queue as queries
from nixbot.db_gen.maintenance import supersede_pending_changes
from nixbot.webhooks import ChangeRequest
from nixbot.work_queue import WorkQueue

from .support import insert_project

pytestmark = pytest.mark.usefixtures("fresh_work_queue")


async def test_enqueue_dedupes_pending(pool: asyncpg.Pool) -> None:
    queue = WorkQueue(pool)
    assert await queue.enqueue("rerun", "build-1", {"build_id": 1})
    # Double click: identical pending intent collapses.
    assert not await queue.enqueue("rerun", "build-1", {"build_id": 1})
    # A different payload is a distinct intent.
    assert await queue.enqueue("report", "build-1", {"attempt": 2})
    item = await queue.claim_next()
    assert item is not None
    assert item.kind == "rerun"
    assert item.payload == {"build_id": 1}
    # Claimed (running) no longer blocks new intent.
    assert await queue.enqueue("rerun", "build-1", {"build_id": 1})
    await queue.finish(item.id)


async def test_claim_serializes_per_key(pool: asyncpg.Pool) -> None:
    queue = WorkQueue(pool)
    await queue.enqueue("rerun", "build-2")
    first = await queue.claim_next()
    assert first is not None
    await queue.enqueue("effects", "build-2")
    # Same key still running: must not run concurrently.
    assert await queue.claim_next() is None
    # work_queue_running_uniq enforces this in the database.
    with pytest.raises(asyncpg.UniqueViolationError):
        await pool.execute(
            "UPDATE work_queue SET status = 'running' "
            "WHERE kind = 'effects' AND dedup_key = 'build-2'"
        )
    # A different key is unaffected.
    await queue.enqueue("rerun", "build-3")
    other = await queue.claim_next()
    assert other is not None
    assert other.dedup_key == "build-3"
    # An exception with an empty message must still fail the item.
    await queue.finish(first.id, error=str(Exception()))
    row = await pool.fetchrow(
        "SELECT status, error FROM work_queue WHERE id = $1", first.id
    )
    assert (row["status"], row["error"]) == ("failed", "")
    blocked = await queue.claim_next()
    assert blocked is not None
    assert blocked.kind == "effects"


@pytest.mark.parametrize("generated", [False, True], ids=["source", "generated"])
def test_candidate_claim_predicates_match_legacy(*, generated: bool) -> None:
    if generated:
        legacy = queries.CLAIM_NEXT_WORK_ITEM
        candidate = queries.CLAIM_CANDIDATE_WORK_ITEM
        predicate = "AND w.id = $1::bigint"
    else:
        source = (Path(__file__).parents[1] / "queries" / "work_queue.sql").read_text()
        legacy = source.split("-- name: ClaimNextWorkItem :one", 1)[1].split(
            "-- name:", 1
        )[0]
        candidate = source.split("-- name: ClaimCandidateWorkItem :one", 1)[1].split(
            "-- name:", 1
        )[0]
        predicate = "AND w.id = sqlc.arg(candidate_id)::bigint"
    legacy_lines = [
        line.strip()
        for line in legacy.splitlines()
        if line.strip() and not line.lstrip().startswith("--")
    ]
    candidate_lines = [
        line.strip()
        for line in candidate.splitlines()
        if line.strip() and not line.lstrip().startswith("--")
    ]
    assert candidate_lines.count(predicate) == 1
    candidate_lines.remove(predicate)
    assert candidate_lines == legacy_lines


async def test_generated_legacy_claim_api(pool: asyncpg.Pool) -> None:
    queue = WorkQueue(pool)
    await queue.enqueue("rerun", "legacy", {"build_id": 1})
    async with pool.acquire() as conn:
        item = await queries.claim_next_work_item(conn)
        assert isinstance(item, queries.ClaimNextWorkItemRow)
        assert item.dedup_key == "legacy"
        assert json.loads(item.payload) == {"build_id": 1}
        assert await queries.claim_next_work_item(conn) is None


async def test_generated_candidate_claim_is_specific(pool: asyncpg.Pool) -> None:
    queue = WorkQueue(pool)
    await queue.enqueue("rerun", "older")
    await queue.enqueue("rerun", "selected")
    older, selected = await queue.pending_candidates()
    async with pool.acquire() as conn:
        assert await queries.claim_candidate_work_item(conn, candidate_id=0) is None
        item = await queries.claim_candidate_work_item(conn, candidate_id=selected.id_)
        assert isinstance(item, queries.ClaimCandidateWorkItemRow)
        assert item.id_ == selected.id_
        assert (
            await queries.claim_candidate_work_item(conn, candidate_id=item.id_) is None
        )
        next_item = await queries.claim_next_work_item(conn)
        assert next_item is not None
        assert next_item.id_ == older.id_


async def test_candidate_claim_rechecks_due_time(pool: asyncpg.Pool) -> None:
    queue = WorkQueue(pool)
    await queue.enqueue("rerun", "delayed", delay=60)
    item_id = await pool.fetchval(
        "SELECT id FROM work_queue WHERE dedup_key = 'delayed'"
    )
    async with pool.acquire() as conn:
        assert (
            await queries.claim_candidate_work_item(conn, candidate_id=item_id) is None
        )
        await conn.execute(
            "UPDATE work_queue SET not_before = now() WHERE id = $1", item_id
        )
        item = await queries.claim_candidate_work_item(conn, candidate_id=item_id)
        assert item is not None
        assert item.id_ == item_id


async def test_pending_candidate_pages_are_bounded(pool: asyncpg.Pool) -> None:
    queue = WorkQueue(pool)
    for n in range(35):
        await queue.enqueue("effect", f"item-{n}", {"kind": "check", "name": "deploy"})
    first = await queue.pending_candidates()
    last = first[-1]
    second = await queue.pending_candidates(
        after_created_at=last.created_at, after_id=last.id_
    )
    assert len(first) == 32  # noqa: PLR2004
    assert len(second) == 3  # noqa: PLR2004
    assert {row.id_ for row in first}.isdisjoint(row.id_ for row in second)


async def test_candidate_claim_preserves_fifo_and_other_work(
    pool: asyncpg.Pool,
) -> None:
    queue = WorkQueue(pool)
    await queue.enqueue("effect", "same", {"kind": "check", "name": "push.deploy-a"})
    await queue.enqueue("effect", "same", {"kind": "check", "name": "push.deploy-b"})
    await queue.enqueue("effect", "other", {"kind": "check", "name": "free"})
    all_ids = [
        row["id"]
        for row in await pool.fetch("SELECT id FROM work_queue ORDER BY created_at, id")
    ]
    pending = await queue.pending_candidates()
    # The younger same-key item is queue-ineligible and absent from hints.
    assert [row.id_ for row in pending] == [all_ids[0], all_ids[2]]
    assert await queue.claim_next(candidate_id=all_ids[1]) is None
    item = await queue.claim_next(candidate_id=all_ids[2])
    assert item is not None
    assert item.dedup_key == "other"
    await queue.finish(item.id)
    first = await queue.claim_next(candidate_id=all_ids[0])
    assert first is not None
    assert first.payload["name"] == "push.deploy-a"
    assert await queue.claim_next() is None  # younger same-key item cannot overtake


async def test_settle_interrupted_requeues(pool: asyncpg.Pool) -> None:
    queue = WorkQueue(pool)
    await queue.enqueue("change", "proj-1")
    assert await queue.claim_next() is not None
    # Same intent re-enqueued before the crash.
    await queue.enqueue("change", "proj-1")
    await queue.settle_interrupted()
    item = await queue.claim_next()
    assert item is not None
    assert item.dedup_key == "proj-1"
    await queue.finish(item.id)
    assert await queue.claim_next() is None
    superseded = await pool.fetchval(
        "SELECT count(*) FROM work_queue WHERE status = 'failed'"
    )
    assert superseded == 1


@pytest.mark.parametrize("lane", ["[", {"pattern": "[", "concurrency": 2}])
def test_invalid_lane_regex_is_rejected_at_config_load(
    tmp_path: Path, lane: str | dict[str, object]
) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "build_systems": ["x86_64-linux"],
                "url": "http://ci.test",
                "gated_effect_lanes": ["ok", lane],
            }
        )
    )
    with pytest.raises(
        ValidationError, match=r"(?s)gated_effect_lanes.1.*invalid regex"
    ):
        Config.load(path)


def test_lane_typo_rejected() -> None:
    with pytest.raises(ValidationError, match="concurreny"):
        Config.model_validate(
            {
                "build_systems": ["x86_64-linux"],
                "url": "http://ci.test",
                "gated_effect_lanes": [{"pattern": "deploy", "concurreny": 2}],
            }
        )


async def test_release_unstarted_is_idempotent(pool: asyncpg.Pool) -> None:
    queue = WorkQueue(pool)
    await queue.enqueue("effect", "check", {"name": "deploy"})
    item = await queue.claim_next()
    assert item is not None
    await queue.release_unstarted(item.id)
    await queue.release_unstarted(item.id)
    row = await pool.fetchrow(
        "SELECT status, attempts FROM work_queue WHERE id = $1", item.id
    )
    assert (row["status"], row["attempts"]) == ("pending", 0)
    await queue.finish(item.id)
    await queue.release_unstarted(item.id)
    assert (
        await pool.fetchval("SELECT status FROM work_queue WHERE id = $1", item.id)
        == "done"
    )


async def test_release_unstarted_handles_unique_race(
    pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nixbot.db_gen import work_queue as queries  # noqa: PLC0415

    queue = WorkQueue(pool)
    await queue.enqueue("effect", "check", {"name": "deploy"})
    item = await queue.claim_next()
    assert item is not None

    async def raced(*_args: object, **_kwargs: object) -> int:
        await queue.enqueue("effect", "check", {"name": "deploy"})
        raise asyncpg.UniqueViolationError

    monkeypatch.setattr(queries, "release_unstarted_work", raced)
    await queue.release_unstarted(item.id)
    assert (
        await pool.fetchval("SELECT status FROM work_queue WHERE id = $1", item.id)
        == "failed"
    )
    next_item = await queue.claim_next()
    assert next_item is not None
    assert next_item.id != item.id


async def test_concurrent_enqueue_and_release_preserve_intent(
    pool: asyncpg.Pool,
) -> None:
    queue = WorkQueue(pool)
    for n in range(10):
        key = f"raced-{n}"
        await queue.enqueue("effect", key, {"name": "deploy"})
        item = await queue.claim_next()
        assert item is not None
        await asyncio.gather(
            queue.enqueue("effect", key, {"name": "deploy"}),
            queue.release_unstarted(item.id),
        )
        assert (
            await pool.fetchval(
                "SELECT count(*) FROM work_queue "
                "WHERE dedup_key = $1 AND status = 'pending'",
                key,
            )
            == 1
        )
        pending = await queue.claim_next()
        assert pending is not None
        await queue.finish(pending.id)


async def test_release_unstarted_keeps_newer_identical_intent(
    pool: asyncpg.Pool,
) -> None:
    queue = WorkQueue(pool)
    await queue.enqueue("effect", "check", {"name": "deploy"})
    item = await queue.claim_next()
    assert item is not None
    assert await queue.enqueue("effect", "check", {"name": "deploy"})
    await queue.release_unstarted(item.id)
    assert (
        await pool.fetchval("SELECT status FROM work_queue WHERE id = $1", item.id)
        == "failed"
    )
    next_item = await queue.claim_next()
    assert next_item is not None
    assert next_item.id != item.id


async def _enqueue_pr(
    queue: WorkQueue, number: int, base: str, head: str, sha: str
) -> None:
    await _enqueue_change(
        queue,
        ChangeRequest(
            forge="github",
            forge_repo_id="stack",
            branch=base,
            commit_sha=sha,
            pr_number=number,
            base_sha=f"refs/heads/{base}",
            head_in_base_repo=True,
            head_ref=head,
        ),
    )


async def _enqueue_change(queue: WorkQueue, change: ChangeRequest) -> None:
    await queue.enqueue(
        "change",
        f"change-{change.forge}-{change.forge_repo_id}-{change.commit_sha}",
        dataclasses.asdict(change),
    )


async def _settle(pool: asyncpg.Pool) -> None:
    """Age queued items past a stacked PR's arrival wait."""
    await pool.execute(
        "UPDATE work_queue SET created_at = created_at - interval '1 minute'"
    )


async def _expire_holds(pool: asyncpg.Pool) -> None:
    await pool.execute(
        "UPDATE work_queue SET created_at = created_at - interval '1 hour'"
    )


async def _claim_prs(queue: WorkQueue) -> dict[int, int]:
    """Claim everything claimable: PR number -> work item id."""
    claimed = {}
    while (item := await queue.claim_next()) is not None:
        claimed[item.payload["pr_number"]] = item.id
    return claimed


async def test_claim_builds_stacked_prs_bottom_up(pool: asyncpg.Pool) -> None:
    """A restack pushes every branch at once, top first here. Each PR
    waits for the PR whose head branch it is based on, failed or not."""
    await insert_project(pool, forge_repo_id="stack")
    queue = WorkQueue(pool)
    await _enqueue_pr(queue, 3, "b2", "b3", "c3")
    await _enqueue_pr(queue, 2, "b1", "b2", "c2")
    await _enqueue_pr(queue, 1, "main", "b1", "c1")
    await _settle(pool)

    bottom = await _claim_prs(queue)
    assert list(bottom) == [1]
    # A newer push to the bottom PR keeps the stack waiting for it.
    await _enqueue_pr(queue, 1, "main", "b1", "c1-new")
    await queue.finish(bottom[1], error="build failed")
    newer = await _claim_prs(queue)
    assert list(newer) == [1]
    await queue.finish(newer[1])

    middle = await _claim_prs(queue)
    assert list(middle) == [2]
    await queue.finish(middle[2])
    assert list(await _claim_prs(queue)) == [3]


async def test_claim_lets_a_restack_land_before_building_it(pool: asyncpg.Pool) -> None:
    """A stacked PR arriving before the PR below it is not claimed until
    that one had time to be queued. The bottom PR does not wait."""
    await insert_project(pool, forge_repo_id="stack")
    queue = WorkQueue(pool)
    await _enqueue_pr(queue, 3, "b2", "b3", "c3")
    assert await _claim_prs(queue) == {}
    await _enqueue_pr(queue, 2, "b1", "b2", "c2")
    await _enqueue_pr(queue, 1, "main", "b1", "c1")

    bottom = await _claim_prs(queue)
    assert list(bottom) == [1]
    await _settle(pool)
    assert await _claim_prs(queue) == {}
    await queue.finish(bottom[1])
    assert list(await _claim_prs(queue)) == [2]


async def test_claim_holds_a_pr_on_a_higher_numbered_base(pool: asyncpg.Pool) -> None:
    """A PR retargeted onto a newer PR's branch still waits for it."""
    await insert_project(pool, forge_repo_id="stack")
    queue = WorkQueue(pool)
    await _enqueue_pr(queue, 9, "b10", "b9", "c9")
    await _enqueue_pr(queue, 10, "main", "b10", "c10")
    await _settle(pool)

    bottom = await _claim_prs(queue)
    assert list(bottom) == [10]
    await queue.finish(bottom[10])
    assert list(await _claim_prs(queue)) == [9]


async def test_claim_holds_only_on_open_pr_branches(pool: asyncpg.Pool) -> None:
    """No hold on a fork's head, on the default branch (a main to
    release PR), or on a base PR closed meanwhile. PRs based on each
    other wait until the hold expires."""
    await insert_project(pool, forge_repo_id="stack")
    queue = WorkQueue(pool)
    await _enqueue_change(
        queue,
        ChangeRequest(
            forge="github",
            forge_repo_id="stack",
            branch="main",
            commit_sha="c1",
            pr_number=1,
            head_ref="fork-main",
        ),
    )
    await _enqueue_pr(queue, 2, "fork-main", "b2", "c2")
    await _enqueue_pr(queue, 3, "release", "main", "c3")
    await _enqueue_pr(queue, 4, "main", "b4", "c4")
    await _enqueue_pr(queue, 5, "y", "x", "c5")
    await _enqueue_pr(queue, 6, "x", "y", "c6")
    await _enqueue_pr(queue, 7, "main", "b7", "c7")
    await _enqueue_pr(queue, 8, "b7", "b8", "c8")
    await supersede_pending_changes(
        pool, forge="github", forge_repo_id="stack", pr_number=7
    )
    await _settle(pool)
    claimed = await _claim_prs(queue)
    assert list(claimed) == [1, 2, 3, 4, 8]
    await _expire_holds(pool)
    assert list(await _claim_prs(queue)) == [5, 6]


@pytest.mark.fuzz
@pytest.mark.parametrize("seed", range(40))
async def test_stacked_prs_always_drain(pool: asyncpg.Pool, seed: int) -> None:
    """No set of queued PRs, whatever their bases, holds each other
    forever."""
    rng = random.Random(seed)  # noqa: S311
    await insert_project(pool, forge_repo_id="stack")
    queue = WorkQueue(pool)
    heads = ["a", "b", "c", "d"]
    for i in range(rng.randint(2, 8)):
        number = rng.randint(1, len(heads))
        head = heads[number - 1]
        base = rng.choice([b for b in ["main", *heads] if b != head])
        await _enqueue_pr(queue, number, base, head, f"c{i}")
    await _settle(pool)
    for _ in range(2):
        while (item := await queue.claim_next()) is not None:
            await queue.finish(item.id)
        await _expire_holds(pool)
    stuck = await pool.fetch(
        "SELECT payload->>'pr_number' AS pr, payload->>'branch' AS base,"
        " payload->>'head_ref' AS head FROM work_queue WHERE status = 'pending'"
    )
    assert [tuple(r) for r in stuck] == []
