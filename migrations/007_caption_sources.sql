CREATE TABLE caption_sources (
    id uuid PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
    name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 120),
    created_at timestamptz NOT NULL DEFAULT now(),
    segments jsonb NOT NULL,
    end_ms integer NOT NULL CHECK (end_ms > 0),
    content_hash text NOT NULL,
    UNIQUE (conversation_id, content_hash)
);

CREATE TABLE caption_report_previews (
    source_id uuid PRIMARY KEY REFERENCES caption_sources (id) ON DELETE CASCADE,
    highlights jsonb NOT NULL,
    coverage_start_ms integer NOT NULL,
    coverage_end_ms integer NOT NULL,
    CHECK (coverage_start_ms >= 0 AND coverage_end_ms > coverage_start_ms)
);
