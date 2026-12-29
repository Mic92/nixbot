-- Restart, rerun, recovery, cancellation and retention queries
-- (restarts.py, reruns.py, recovery.py, service.py, effects_run.py,
-- build_reuse.py, reconcile.py).

-- name: AttributeKnown :one
SELECT 1 AS one FROM build_attributes WHERE build_id = $1 AND attr = $2;

-- name: ResetBuildForRestart :exec
-- One atomic statement for a restart (attr NULL = full restart):
-- clear cached failures so the attributes actually build again
-- instead of re-skipping, reset the targeted attribute rows, and
-- requeue the build. Build-owned effect rows of a full restart are
-- dropped by DropEffectsForRerun before this. The build ends up queued:
-- the rerun decides whether this becomes a re-eval (evaluating) or
-- an attribute rerun (building). Clearing finished_at keeps
-- retention cleanup off a build that is about to rerun; clearing
-- error/eval_warnings keeps a stale failure banner off a restart
-- that succeeds.
WITH cleared_failures AS (
    DELETE FROM failed_builds WHERE project_id =
        (SELECT project_id FROM builds
         WHERE builds.id = sqlc.arg(build_id)::bigint)
    AND derivation IN
        (SELECT drv_path FROM build_attributes
         WHERE build_id = sqlc.arg(build_id)::bigint
           AND (sqlc.narg(attr)::text IS NULL OR attr = sqlc.narg(attr)))
), reset_attrs AS (
    UPDATE build_attributes SET status = 'pending', error = NULL,
        started_at = NULL, finished_at = NULL, log_size = 0,
        log_truncated = FALSE
    WHERE build_id = sqlc.arg(build_id)::bigint
      AND (sqlc.narg(attr)::text IS NULL OR attr = sqlc.narg(attr))
), cancel_event_rows AS (
    -- Event effects are re-delivered when the rebuilt build settles.
    -- Finished ones keep their history and log.
    UPDATE effect_runs SET status = 'cancelled', finished_at = now()
    WHERE build_id = sqlc.arg(build_id)::bigint AND owner = 'delivery'
      AND status = 'pending' AND sqlc.narg(attr)::text IS NULL
), cleared_eval_errors AS (
    DELETE FROM effect_eval_errors
    WHERE build_id = sqlc.arg(build_id)::bigint AND sqlc.narg(attr)::text IS NULL
)
UPDATE builds SET status = 'pending', error = NULL,
    eval_warnings = NULL, started_at = NULL, finished_at = NULL
WHERE builds.id = sqlc.arg(build_id)::bigint;

-- name: QueuedAttributeRestarts :many
-- Attribute restarts the live run of a build can take over: the queued
-- ones, and the claimed one that waits for the run (`waiting`). Not
-- those queued after other work for the build, the key stays FIFO.
-- An attribute without a derivation needs a new evaluation.
SELECT a.attr, a.system, a.drv_path, a.outputs
FROM builds b JOIN build_attributes a ON a.build_id = b.id
WHERE b.id = sqlc.arg(build_id)::bigint AND b.eval_completed
  AND a.drv_path IS NOT NULL
  AND (a.attr = sqlc.narg(waiting)::text OR a.attr IN (
    SELECT w.payload->>'attr' FROM work_queue w
    WHERE w.kind = 'rerun' AND w.status = 'pending'
      AND (w.payload->>'build_id')::bigint = sqlc.arg(build_id)::bigint
      AND NOT EXISTS (
        SELECT 1 FROM work_queue o
        WHERE o.dedup_key = w.dedup_key AND o.status = 'pending'
          AND o.payload->>'attr' IS NULL
          AND (o.created_at, o.id) < (w.created_at, w.id)
      )
  ));

-- name: TakeAttributeRestarts :many
-- ResetBuildForRestart for a live run: only the attribute rows, the
-- build keeps running. Settles the queued items in the same statement,
-- so a crash leaves either the item or a pending row to resume. An item
-- the dispatcher claimed in the meantime is not taken.
WITH taken AS (
    UPDATE work_queue SET status = 'done', finished_at = now()
    WHERE kind = 'rerun' AND status = 'pending'
      AND (payload->>'build_id')::bigint = sqlc.arg(build_id)::bigint
      AND payload->>'attr' = ANY(sqlc.arg(attrs)::text[])
    RETURNING payload->>'attr' AS attr
), reset_attrs AS (
    UPDATE build_attributes SET status = 'pending', error = NULL,
        started_at = NULL, finished_at = NULL, log_size = 0,
        log_truncated = FALSE
    WHERE build_id = sqlc.arg(build_id)::bigint
      AND attr = ANY(sqlc.arg(attrs)::text[])
      AND (attr = sqlc.narg(waiting)::text OR attr IN (SELECT taken.attr FROM taken))
    RETURNING build_attributes.attr, build_attributes.drv_path
), cleared_failures AS (
    DELETE FROM failed_builds WHERE project_id =
        (SELECT project_id FROM builds
         WHERE builds.id = sqlc.arg(build_id)::bigint)
    AND derivation IN (SELECT reset_attrs.drv_path FROM reset_attrs)
)
SELECT reset_attrs.attr FROM reset_attrs;

-- name: DropEffectsForRerun :exec
-- Drop the started-flag, the named onPush rows (NULL = all build-owned
-- rows) and their queued items in one statement so a crash in between
-- cannot leave re-runnable effects behind a set flag.
WITH flag AS (
    UPDATE builds SET effects_started = FALSE WHERE id = sqlc.arg(build_id)::bigint
), doomed AS (
    -- Same lock order as the inserts.
    SELECT id FROM effect_runs
    WHERE build_id = sqlc.arg(build_id)::bigint AND owner = 'build'
      AND (sqlc.narg(names)::text[] IS NULL
           OR (kind = 'push' AND name = ANY(sqlc.narg(names)::text[])))
    ORDER BY name, kind
    FOR UPDATE
), dropped AS (
    DELETE FROM effect_runs WHERE id IN (SELECT id FROM doomed)
    RETURNING kind, name
)
UPDATE work_queue w SET status = 'done', finished_at = now()
FROM dropped d
WHERE w.id IN (
    SELECT q.id FROM work_queue q
    WHERE q.kind = 'effect' AND q.status = 'pending'
      AND (q.payload->>'build_id')::bigint = sqlc.arg(build_id)::bigint
      AND (q.payload->>'kind', q.payload->>'name') IN (SELECT kind, name FROM dropped)
    ORDER BY q.id
    FOR UPDATE
)
  AND w.payload->>'kind' = d.kind AND w.payload->>'name' = d.name;

-- name: CancelEffects :many
-- Live rows to cancelled (names NULL = every build-owned row, else the
-- named rows of `kind`), their queued items done.
WITH cancelled AS (
    UPDATE effect_runs SET status = 'cancelled', finished_at = now(),
        error = 'cancelled'
    WHERE build_id = sqlc.arg(build_id)::bigint AND status IN ('pending', 'running')
      AND CASE WHEN sqlc.narg(names)::text[] IS NULL THEN owner = 'build'
          ELSE kind = sqlc.arg(kind)::text AND name = ANY(sqlc.narg(names)::text[]) END
    RETURNING kind, name
), items AS (
    UPDATE work_queue w SET status = 'done', finished_at = now()
    FROM cancelled c
    WHERE w.kind = 'effect' AND w.status = 'pending'
      AND (w.payload->>'build_id')::bigint = sqlc.arg(build_id)::bigint
      AND w.payload->>'kind' = c.kind AND w.payload->>'name' = c.name
)
SELECT kind, name FROM cancelled;

-- name: CountUnfinishedAttributes :one
SELECT count(*) AS count FROM build_attributes
WHERE build_id = $1 AND status IN ('pending', 'building');

-- name: CommitEvalResult :exec
-- The only place the attribute set shrinks. Refreshes non-terminal
-- rows, prunes rows the eval no longer produced, publishes via
-- eval_completed, atomically.
WITH new_rows AS (
    INSERT INTO build_attributes (build_id, attr, system, drv_path, outputs,
        eval_warnings, eval_wall_ms, eval_alloc_bytes, status)
    SELECT sqlc.arg(build_id)::bigint, u.attr, u.system, u.drv_path, u.outputs,
        NULLIF(u.eval_warnings, 'null'::jsonb), NULLIF(u.eval_wall_ms, -1), NULLIF(u.eval_alloc_bytes, -1), 'pending'
    FROM (SELECT unnest(sqlc.arg(attrs)::text[]) AS attr,
                 unnest(sqlc.arg(systems)::text[]) AS system,
                 unnest(sqlc.arg(drv_paths)::text[]) AS drv_path,
                 unnest(sqlc.arg(outputs)::jsonb[]) AS outputs,
                 unnest(sqlc.arg(eval_warnings)::jsonb[]) AS eval_warnings,
                 unnest(sqlc.arg(eval_wall_ms)::int[]) AS eval_wall_ms,
                 unnest(sqlc.arg(eval_alloc_bytes)::bigint[]) AS eval_alloc_bytes) u
    ON CONFLICT (build_id, attr) DO UPDATE SET
        system = EXCLUDED.system,
        drv_path = EXCLUDED.drv_path,
        outputs = EXCLUDED.outputs,
        eval_warnings = EXCLUDED.eval_warnings,
        eval_wall_ms = EXCLUDED.eval_wall_ms,
        eval_alloc_bytes = EXCLUDED.eval_alloc_bytes
    WHERE build_attributes.status IN ('pending', 'building')
), pruned AS (
    DELETE FROM build_attributes WHERE build_id = sqlc.arg(build_id)
    AND attr != ALL(sqlc.arg(attrs)::text[])
    AND (status IN ('pending', 'building') OR drv_path IS NULL)
)
UPDATE builds SET eval_completed = TRUE,
    eval_duration_ms = sqlc.narg(eval_duration_ms)::bigint
WHERE builds.id = sqlc.arg(build_id);

-- name: DeleteAttributesByName :exec
DELETE FROM build_attributes WHERE build_id = $1
AND attr = ANY(sqlc.arg(attrs)::text[]);

-- name: FindUnfinishedBuilds :many
SELECT * FROM builds WHERE status = ANY(sqlc.arg(statuses)::text[])
AND (sqlc.narg(build_id)::bigint IS NULL OR id = sqlc.narg(build_id))
ORDER BY id;

-- name: AttributesForBuilds :many
SELECT build_id, attr, system, drv_path, outputs, status
FROM build_attributes WHERE build_id = ANY(sqlc.arg(build_ids)::bigint[]);

-- name: FailInterruptedEffects :many
-- build_id is null for schedule runs.
UPDATE effect_runs SET status = 'failed',
    error = 'interrupted by a service restart', finished_at = now()
WHERE status = 'running' AND started_at < sqlc.arg(started_before)
RETURNING build_id, name;

-- name: CleanupOldRows :many
-- One retention sweep: builds (cascading to attributes/log rows),
-- scheduled-effect runs, and the per-revision caches (their rows are
-- otherwise only removed on a success flip or explicit rebuild and
-- accumulate forever). Returns the deleted build/run ids so the
-- caller can remove the matching log files.
WITH del_builds AS (
    DELETE FROM builds
    WHERE finished_at IS NOT NULL
      AND finished_at < now() - make_interval(days => sqlc.arg(retention_days)::int)
      -- A restarted build keeps its old finished_at until it
      -- re-aggregates; never delete a build that is running again.
      AND status IN ('succeeded', 'failed', 'cancelled')
    RETURNING builds.id
), del_runs AS (
    DELETE FROM effect_runs
    WHERE build_id IS NULL AND finished_at IS NOT NULL
      AND finished_at < now() - make_interval(days => sqlc.arg(retention_days)::int)
    RETURNING effect_runs.id
), pruned_statuses AS (
    DELETE FROM commit_statuses
    WHERE updated_at < now() - make_interval(days => sqlc.arg(retention_days)::int)
), pruned_failures AS (
    DELETE FROM failed_builds
    WHERE to_timestamp(timestamp)
        < now() - make_interval(days => sqlc.arg(retention_days)::int)
)
SELECT 'build' AS kind, del_builds.id FROM del_builds
UNION ALL
SELECT 'effect_run' AS kind, del_runs.id FROM del_runs
UNION ALL
-- Cascade-deleted with their build, still visible in this snapshot.
SELECT 'effect_run' AS kind, r.id FROM effect_runs r
WHERE r.build_id IN (SELECT del_builds.id FROM del_builds);

-- name: AllBuildIds :many
SELECT id FROM builds;

-- name: SupersedePendingChanges :exec
UPDATE work_queue SET status = 'done', finished_at = now()
WHERE kind = 'change' AND status = 'pending'
  AND payload->>'forge' = sqlc.arg(forge)::text
  AND payload->>'forge_repo_id' = sqlc.arg(forge_repo_id)::text
  AND (payload->>'pr_number')::int = sqlc.arg(pr_number)::int;

-- name: CancelAttribute :execrows
UPDATE build_attributes SET status = 'cancelled', finished_at = now()
WHERE build_id = $1 AND attr = $2 AND status IN ('pending', 'building');

-- name: CancelBuild :one
-- Cancels the build and settles its leftover pending/building
-- attribute rows (they would look running forever) in one statement.
WITH cancelled AS (
    UPDATE builds SET status = 'cancelled', finished_at = now(),
        status_generation = status_generation + 1
    WHERE builds.id = $1 AND builds.status IN ('pending', 'evaluating', 'building')
    RETURNING builds.id, builds.status_generation
), settled AS (
    UPDATE build_attributes SET status = 'cancelled', finished_at = now()
    WHERE build_attributes.build_id IN (SELECT cancelled.id FROM cancelled)
      AND build_attributes.status IN ('pending', 'building')
)
SELECT cancelled.status_generation FROM cancelled;

-- name: DropRemovedEffects :exec
DELETE FROM effect_runs WHERE build_id = $1 AND kind = 'push'
AND NOT (name = ANY(sqlc.arg(names)::text[]));

-- name: EffectStatus :one
SELECT status FROM effect_runs WHERE build_id = $1 AND kind = 'push' AND name = $2;

-- name: EffectRun :one
SELECT * FROM effect_runs WHERE build_id = $1 AND kind = $2 AND name = $3;

-- name: BuildEffectRunIds :many
-- For unlinking logs on reset. NULL names = all of the build's runs.
SELECT id FROM effect_runs WHERE build_id = sqlc.arg(build_id)
  AND (sqlc.narg(names)::text[] IS NULL OR name = ANY(sqlc.narg(names)::text[]));

-- name: SucceededAttributeOutputs :many
SELECT attr, outputs FROM build_attributes
WHERE build_id = $1 AND status IN ('succeeded', 'skipped_local');

-- name: ProjectHasBuilds :one
SELECT 1 AS one FROM builds WHERE project_id = $1
AND status != 'cancelled' LIMIT 1;

-- name: CommitBuilt :one
SELECT 1 AS one FROM builds WHERE project_id = $1 AND commit_sha = $2 LIMIT 1;

-- name: RunningBuildIds :many
SELECT id FROM builds WHERE status IN ('pending', 'evaluating', 'building');
