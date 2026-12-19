-- Keyset traversal for gated admission hints ordered by (created_at, id).
CREATE INDEX work_queue_admission_idx
    ON work_queue (created_at, id) WHERE status = 'pending';
