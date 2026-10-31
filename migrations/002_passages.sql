CREATE EXTENSION IF NOT EXISTS vector;

-- Retrieval index: one row per ~70-word transcript window. `model` records which embedding model made the
-- vector, because vectors from different models must never be compared with each other.
CREATE TABLE passages (
    job_id    TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    idx       INT  NOT NULL,
    start_s   REAL NOT NULL,
    end_s     REAL NOT NULL,
    text      TEXT NOT NULL,
    segs      JSONB NOT NULL,
    model     TEXT NOT NULL,
    embedding vector(384) NOT NULL,
    tsv       tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
    PRIMARY KEY (job_id, idx)
);
CREATE INDEX idx_passages_tsv ON passages USING gin (tsv);
