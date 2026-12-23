-- Read queries for the web UI (web/queries.py, web/logs.py,
-- web/metrics.py, web/control_routes.py). Queries with dynamically
-- assembled WHERE/ORDER clauses stay in web/queries.py.

-- name: WebProjects :many
SELECT * FROM projects
WHERE (sqlc.narg(enabled)::boolean IS NULL OR enabled = sqlc.narg(enabled))
  AND (sqlc.narg(pattern)::text IS NULL OR owner || '/' || name ILIKE sqlc.narg(pattern))
ORDER BY owner, name;

-- name: WebRepo :one
SELECT * FROM projects WHERE forge = $1 AND owner = $2 AND name = $3;

-- name: WebRepoByBadgeToken :one
SELECT * FROM projects WHERE badge_token = $1;

-- name: WebRepoCandidates :many
SELECT * FROM projects WHERE owner = $1 AND name = $2
ORDER BY forge, id;

-- name: WebRepoOverview :many
SELECT p.*,
       lb.number AS last_number, lb.status AS last_status,
       lb.branch AS last_branch, lb.created_at AS last_created_at,
       lb.started_at, lb.finished_at,
       h.history, m.median_secs, m.pass_rate
FROM projects p
LEFT JOIN LATERAL (
    SELECT * FROM builds b WHERE b.project_id = p.id
      AND b.pr_number IS NULL AND b.branch = p.default_branch
    ORDER BY b.number DESC LIMIT 1
) lb ON true
LEFT JOIN LATERAL (
    SELECT json_agg(
        json_build_object(
            'number', t.number, 'status', t.status,
            'secs', EXTRACT(EPOCH FROM (t.finished_at - t.started_at))
        )
        ORDER BY t.number
    ) AS history
    FROM (
        SELECT number, status, started_at, finished_at FROM builds b
        WHERE b.project_id = p.id
          AND b.pr_number IS NULL AND b.branch = p.default_branch
        ORDER BY number DESC LIMIT 10
    ) t
) h ON true
LEFT JOIN LATERAL (
    -- Median, not mean: one build stuck behind a busy nix daemon must
    -- not dominate the typical duration.
    SELECT percentile_cont(0.5) WITHIN GROUP (
               ORDER BY EXTRACT(EPOCH FROM (t.finished_at - t.started_at))
           ) FILTER (WHERE t.status = 'succeeded') AS median_secs,
           -- Cancelled builds say nothing about the code: they must
           -- not drag the pass rate toward zero.
           count(*) FILTER (WHERE t.status = 'succeeded')::float
               / NULLIF(
                   count(*) FILTER (
                       WHERE t.status IN ('succeeded', 'failed')
                   ), 0) AS pass_rate
    FROM (
        SELECT status, started_at, finished_at FROM builds b
        WHERE b.project_id = p.id
          AND b.pr_number IS NULL AND b.branch = p.default_branch
          AND b.status IN ('succeeded', 'failed', 'cancelled')
        ORDER BY b.number DESC LIMIT 30
    ) t
) m ON true
WHERE p.enabled AND (sqlc.narg(project_ids)::bigint[] IS NULL OR p.id = ANY(sqlc.narg(project_ids)))
  AND (sqlc.narg(pattern)::text IS NULL OR p.owner || '/' || p.name ILIKE sqlc.narg(pattern))
ORDER BY p.owner, p.name;

-- name: WebRecentBuilds :many
SELECT b.*, p.owner, p.name AS project_name, p.forge, p.url,
       (SELECT CASE
            WHEN bool_or(r.status = 'running')
              OR (bool_or(r.status = 'pending') AND NOT bool_and(r.status = 'pending'))
              THEN 'running'
            WHEN bool_or(r.status IN ('failed', 'dependency_failed')) THEN 'failed'
            WHEN bool_or(r.status = 'pending') THEN 'pending'
            WHEN bool_or(r.status = 'succeeded') THEN 'succeeded' END
        FROM effect_runs r WHERE r.build_id = b.id AND r.owner = 'build')::text
       AS effects_status
FROM builds b JOIN projects p ON p.id = b.project_id
WHERE (sqlc.narg(project_ids)::bigint[] IS NULL OR b.project_id = ANY(sqlc.narg(project_ids)))
  AND (sqlc.narg(before)::bigint IS NULL OR b.id < sqlc.narg(before))
ORDER BY b.id DESC LIMIT sqlc.arg(limit_)::bigint;
-- name: WebBuildsForRepo :many
-- Build list page with optional filters; commit is a prefix match so
-- agents can pass short revs. Fetches limit+1 rows for has_next.
SELECT b.*,
       (SELECT CASE
            WHEN bool_or(r.status = 'running')
              OR (bool_or(r.status = 'pending') AND NOT bool_and(r.status = 'pending'))
              THEN 'running'
            WHEN bool_or(r.status IN ('failed', 'dependency_failed')) THEN 'failed'
            WHEN bool_or(r.status = 'pending') THEN 'pending'
            WHEN bool_or(r.status = 'succeeded') THEN 'succeeded' END
        FROM effect_runs r WHERE r.build_id = b.id AND r.owner = 'build')::text
       AS effects_status
FROM builds b
WHERE b.project_id = $1
  AND (sqlc.narg(status)::text IS NULL OR b.status = sqlc.narg(status))
  AND (sqlc.narg(branch)::text IS NULL OR b.branch = sqlc.narg(branch))
  AND (sqlc.narg(pr_number)::int IS NULL OR b.pr_number = sqlc.narg(pr_number))
  AND (sqlc.narg(commit_prefix)::text IS NULL
       OR starts_with(b.commit_sha, sqlc.narg(commit_prefix)))
  AND (sqlc.narg(before)::bigint IS NULL OR b.id < sqlc.narg(before))
ORDER BY b.number DESC LIMIT sqlc.arg('limit') OFFSET sqlc.arg('offset');

-- name: WebBuildByNumber :one
SELECT * FROM builds WHERE project_id = $1 AND number = $2;

-- name: WebNeighborNumbers :one
SELECT (max(number) FILTER (WHERE number < sqlc.arg(number)))::bigint AS prev,
       (min(number) FILTER (WHERE number > sqlc.arg(number)))::bigint AS next
FROM builds WHERE project_id = $1;

-- name: WebAttributes :many
SELECT a.* FROM build_attributes a
WHERE a.build_id = $1
-- Display order: failures first, then running, then the rest.
ORDER BY CASE
    WHEN a.status IN ('failed', 'failed_eval', 'dependency_failed',
                      'cached_failure') THEN 0
    WHEN a.status = 'building' THEN 1
    WHEN a.status = 'pending' THEN 2
    WHEN a.status = 'cancelled' THEN 3
    ELSE 4
END, a.attr;

-- name: WebAttributesFinishedAfter :many
-- Cursor feed for build watchers: (after, after_id) is the last row already seen.
SELECT a.* FROM build_attributes a
WHERE a.build_id = $1 AND a.finished_at IS NOT NULL
  AND (sqlc.narg(after)::timestamptz IS NULL
       OR (a.finished_at, a.id) > (sqlc.narg(after)::timestamptz,
                                   sqlc.arg(after_id)::bigint))
ORDER BY a.finished_at, a.id;

-- name: EffectRunDetail :one
-- Any kind. The build number is joined for the log page header.
SELECT r.id, r.kind, r.build_id, r.schedule_name, r.name AS effect, r.status,
       r.error, r.skip_reason, r.started_at, r.finished_at, r.reused_from,
       b.number AS build_number
FROM effect_runs r LEFT JOIN builds b ON b.id = r.build_id
WHERE r.id = $1 AND r.project_id = $2;

-- name: EffectRunId :one
SELECT id FROM effect_runs WHERE build_id = $1 AND kind = 'push' AND name = $2;

-- name: WebEffects :many
-- Worst first.
SELECT * FROM effect_runs WHERE build_id = $1
ORDER BY array_position(
    ARRAY['failed', 'dependency_failed', 'running', 'pending', 'succeeded', 'skipped'],
    status), name;

-- name: WebAttributeCounts :many
SELECT status, count(*) AS count,
       count(*) FILTER (WHERE eval_warnings IS NOT NULL) AS warned
FROM build_attributes
WHERE build_id = $1 AND (sqlc.narg(pattern)::text IS NULL OR attr ILIKE sqlc.narg(pattern))
GROUP BY status;

-- name: WebAttributePage :many
SELECT a.* FROM build_attributes a
WHERE a.build_id = $1 AND a.status = ANY(sqlc.arg(statuses)::text[])
  AND (sqlc.narg(pattern)::text IS NULL OR a.attr ILIKE sqlc.narg(pattern))
ORDER BY (a.eval_warnings IS NULL), a.attr
LIMIT sqlc.arg(limit_)::bigint OFFSET sqlc.arg(offset_)::bigint;

-- name: WebAttributeHistory :many
SELECT a.*, b.number AS build_number, b.branch, b.commit_sha,
       b.created_at AS build_created_at
FROM build_attributes a
JOIN builds b ON b.id = a.build_id
WHERE b.project_id = $1 AND a.attr = $2
ORDER BY b.number DESC LIMIT sqlc.arg(limit_)::bigint;

-- name: WebAttributeNeighborNumbers :one
SELECT (max(b.number) FILTER (WHERE b.number < sqlc.arg(build_number)))::bigint AS prev,
       (min(b.number) FILTER (WHERE b.number > sqlc.arg(build_number)))::bigint AS next
FROM build_attributes a
JOIN builds b ON b.id = a.build_id
WHERE b.project_id = $1 AND a.attr = $2;

-- name: WebQueue :many
-- queue_position numbers the GLOBAL queue of pending builds: computed
-- before any visibility filter so every viewer sees the same
-- position, and NULL for already-running builds. Ordered by id, so a
-- restarted old build sorts first although it queued last.
SELECT b.*, p.owner, p.name AS project_name, p.forge, p.url,
       q.queue_position
FROM builds b
JOIN projects p ON p.id = b.project_id
LEFT JOIN (
    SELECT id, row_number() OVER (ORDER BY id) AS queue_position
    FROM builds WHERE status = 'pending'
) q ON q.id = b.id
WHERE b.status IN ('pending', 'evaluating', 'building')
  AND (sqlc.narg(project_ids)::bigint[] IS NULL OR p.id = ANY(sqlc.narg(project_ids)))
-- Active builds first; queue_position stays FIFO.
ORDER BY b.status = 'pending', b.id;

-- name: AttributeStatus :one
SELECT status, eval_wall_ms, eval_alloc_bytes FROM build_attributes
WHERE build_id = $1 AND attr = $2;

-- name: AttributeError :one
SELECT error FROM build_attributes WHERE build_id = $1 AND attr = $2;

-- name: MetricsBuildCounts :many
SELECT status, count(*) AS count FROM builds GROUP BY status;

-- name: MetricsAttributeCounts :many
SELECT status, count(*) AS count FROM build_attributes GROUP BY status;

-- name: MetricsQueueDepth :one
SELECT count(*) AS count FROM builds
WHERE status IN ('pending', 'evaluating', 'building');

-- name: MetricsBuildDuration :one
SELECT
    coalesce(sum(extract(epoch FROM finished_at - started_at)), 0)::float AS total,
    count(*) AS count
FROM builds
WHERE started_at IS NOT NULL AND finished_at IS NOT NULL;

-- name: MetricsProjects :one
SELECT count(*) FILTER (WHERE enabled) AS enabled, count(*) AS total
FROM projects;

-- name: MetricsEvalDuration :one
SELECT coalesce(sum(eval_duration_ms), 0)::float / 1000 AS total, count(*) AS count
FROM builds WHERE eval_duration_ms IS NOT NULL;

-- name: MetricsUploadQueue :many
SELECT
    uploader,
    count(*) AS depth,
    count(*) FILTER (WHERE attempts > 0) AS retrying,
    coalesce(extract(epoch FROM now() - min(created_at)), 0)::float AS oldest_age
FROM upload_queue GROUP BY uploader;

-- name: MetricsWorkQueueCounts :many
SELECT kind, status, count(*) AS count FROM work_queue GROUP BY kind, status;

-- name: MetricsWorkQueueOldest :many
SELECT kind, status, extract(epoch FROM now() - min(created_at))::float AS age
FROM work_queue WHERE status IN ('pending', 'running') GROUP BY kind, status;

-- name: MetricsEffectCheckWork :many
-- Include every pending check, even if not due or held by queue dependencies.
-- Names are used only for service-side lane matching, never metric labels.
SELECT coalesce(payload->>'name', '')::text AS name, status,
       count(*) AS count,
       greatest(extract(epoch FROM now() - min(created_at)), 0)::float AS age
FROM work_queue
WHERE kind = 'effect' AND payload->>'kind' = 'check'
  AND status IN ('pending', 'running')
GROUP BY payload->>'name', status;

-- name: MetricsEffectCheckReadyWork :many
-- Ready checks exclude not-yet-due items and every per-key FIFO/running hold.
-- The legacy claim's push-dependency and change/stack holds cannot apply to
-- effect items with payload kind 'check'. This is a read-only diagnostic.
SELECT coalesce(w.payload->>'name', '')::text AS name, count(*) AS count,
       greatest(extract(epoch FROM now() - min(greatest(w.created_at,
           coalesce(w.not_before, w.created_at)))), 0)::float AS age
FROM work_queue w
WHERE w.kind = 'effect' AND w.payload->>'kind' = 'check'
  AND w.status = 'pending'
  AND (w.not_before IS NULL OR w.not_before <= now())
  AND NOT EXISTS (
    SELECT 1 FROM work_queue r
    WHERE r.dedup_key = w.dedup_key
      AND (r.status = 'running'
           OR (r.status = 'pending'
               AND (r.created_at, r.id) < (w.created_at, w.id)))
  )
GROUP BY w.payload->>'name';

-- name: MetricsBuildOldestActive :one
SELECT coalesce(extract(epoch FROM now() - min(created_at)), 0)::float AS age
FROM builds WHERE status IN ('pending', 'evaluating', 'building');

-- name: MetricsEffectCounts :many
SELECT owner, status, count(*) AS count FROM effect_runs GROUP BY owner, status;

-- name: MetricsEffectOldestRunning :many
SELECT owner, extract(epoch FROM now() - min(started_at))::float AS age
FROM effect_runs WHERE status IN ('pending', 'running') GROUP BY owner;

-- name: MetricsEffectCheckCounts :many
SELECT status, count(*) AS count FROM effect_runs WHERE kind = 'check' GROUP BY status;

-- name: MetricsEffectCheckOldestRunning :one
SELECT coalesce(extract(epoch FROM now() - min(started_at)), 0)::float AS age
FROM effect_runs WHERE kind = 'check' AND status IN ('pending', 'running');

-- name: MetricsEffectCheckAges :one
SELECT greatest(coalesce(extract(epoch FROM now() - min(started_at)
           FILTER (WHERE status = 'running')), 0), 0)::float AS active_age,
       greatest(coalesce(extract(epoch FROM now() - min(started_at)
           FILTER (WHERE status = 'pending')), 0), 0)::float AS pending_age
FROM effect_runs WHERE kind = 'check' AND status IN ('pending', 'running');

-- name: MetricsScheduleLag :one
-- Coarse scheduler liveness: time since any schedule last fired.
SELECT count(*) AS schedules,
       coalesce(extract(epoch FROM now() - max(last_run)), 0)::float AS lag
FROM scheduled_effects JOIN projects p ON p.id = project_id WHERE p.enabled;

-- name: WebEvalStats :many
-- Attributes with eval stats, most expensive first.
SELECT attr, status, eval_wall_ms, eval_alloc_bytes FROM build_attributes
WHERE build_id = $1 AND eval_wall_ms IS NOT NULL
ORDER BY CASE WHEN sqlc.arg(by_alloc)::boolean
    THEN eval_alloc_bytes ELSE eval_wall_ms END DESC, attr
LIMIT sqlc.arg(limit_)::bigint;

-- name: WebProjectEffects :many
-- Every effect run of a project, newest first, cursor on id. trigger is
-- one of push, check, schedule, tag, event; NULL filters match all.
SELECT e.*, b.number AS build_number, b.commit_sha, b.branch
FROM effect_runs e LEFT JOIN builds b ON b.id = e.build_id
WHERE e.project_id = sqlc.arg(project_id)
  AND (sqlc.narg(statuses)::text[] IS NULL OR e.status = ANY(sqlc.narg(statuses)))
  AND (sqlc.narg(trigger)::text IS NULL
       OR e.kind = sqlc.narg(trigger)
       OR (sqlc.narg(trigger) = 'tag' AND e.kind LIKE 'tag:%')
       OR (sqlc.narg(trigger) = 'event'
           AND e.kind NOT IN ('push', 'check', 'schedule')
           AND e.kind NOT LIKE 'tag:%'))
  AND (sqlc.narg(effect)::text IS NULL OR e.name = sqlc.narg(effect))
  AND (sqlc.narg(schedule)::text IS NULL OR e.schedule_name = sqlc.narg(schedule))
  AND (sqlc.narg(before)::bigint IS NULL OR e.id < sqlc.narg(before))
ORDER BY e.id DESC LIMIT sqlc.arg(limit_)::bigint;

-- name: WebProjectEffectCounts :many
-- Runs per status under the same filters as WebProjectEffects, minus
-- status and cursor, for the filter chips.
SELECT e.status, count(*) AS count
FROM effect_runs e
WHERE e.project_id = sqlc.arg(project_id)
  AND (sqlc.narg(trigger)::text IS NULL
       OR e.kind = sqlc.narg(trigger)
       OR (sqlc.narg(trigger) = 'tag' AND e.kind LIKE 'tag:%')
       OR (sqlc.narg(trigger) = 'event'
           AND e.kind NOT IN ('push', 'check', 'schedule')
           AND e.kind NOT LIKE 'tag:%'))
  AND (sqlc.narg(effect)::text IS NULL OR e.name = sqlc.narg(effect))
  AND (sqlc.narg(schedule)::text IS NULL OR e.schedule_name = sqlc.narg(schedule))
GROUP BY e.status;

-- name: WebProjectFailingEffects :one
-- Effects whose latest run failed. An effect is its name under one
-- trigger; every tag counts as the trigger "tag", so a later tag that
-- succeeds clears an earlier tag's failure.
SELECT count(*) AS count FROM (
    SELECT DISTINCT ON (
        CASE WHEN kind LIKE 'tag:%' THEN 'tag' ELSE kind END,
        name, schedule_name
    ) status
    FROM effect_runs
    WHERE project_id = $1
    ORDER BY CASE WHEN kind LIKE 'tag:%' THEN 'tag' ELSE kind END,
             name, schedule_name, id DESC
) latest
WHERE status IN ('failed', 'dependency_failed');

-- name: WebLatestBuildStatus :one
SELECT status FROM builds WHERE project_id = $1 ORDER BY number DESC LIMIT 1;
