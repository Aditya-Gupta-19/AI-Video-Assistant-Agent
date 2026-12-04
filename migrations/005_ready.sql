-- Set when the summary and chat are usable (after the verify stage); the report files are built after that,
-- so the page can show the result while the job is still 'running'.
ALTER TABLE jobs ADD COLUMN ready_at TIMESTAMPTZ;
