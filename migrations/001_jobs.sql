CREATE TABLE jobs (
    id            TEXT PRIMARY KEY,
    state         TEXT NOT NULL DEFAULT 'queued'
                  CHECK (state IN ('queued','running','done','done_partial','failed')),
    stage         TEXT,
    params        JSONB NOT NULL DEFAULT '{}',
    content_hash  TEXT,
    attempts      INT NOT NULL DEFAULT 0,
    locked_until  TIMESTAMPTZ,
    error_code    TEXT,
    error_message TEXT,
    next_step     TEXT,
    partial       BOOLEAN NOT NULL DEFAULT FALSE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at    TIMESTAMPTZ
);
CREATE INDEX idx_jobs_claim ON jobs (state, created_at);
CREATE INDEX idx_jobs_hash ON jobs (content_hash);

-- One row per finished stage (key = '' ) or per finished unit inside a stage (key = chunk index).
CREATE TABLE stage_results (
    job_id     TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    stage      TEXT NOT NULL,
    key        TEXT NOT NULL DEFAULT '',
    payload    JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, stage, key)
);
