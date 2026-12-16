-- Build store holding the path, or '' for the local store.
ALTER TABLE upload_queue ADD COLUMN store TEXT NOT NULL DEFAULT '';
