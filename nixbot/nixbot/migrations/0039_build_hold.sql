-- Why a pull request's build stops after its evaluation: 'approval'
-- (outside contributor) or 'draft'. NULL builds.
ALTER TABLE builds ADD COLUMN IF NOT EXISTS hold TEXT;
