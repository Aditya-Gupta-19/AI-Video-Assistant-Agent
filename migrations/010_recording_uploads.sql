CREATE TABLE recording_uploads (
    id uuid PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    client_id uuid NOT NULL,
    object_key text NOT NULL UNIQUE,
    multipart_id text NOT NULL,
    mode text NOT NULL CHECK (mode IN ('report', 'chat')),
    name text NOT NULL,
    size_bytes bigint NOT NULL CHECK (size_bytes > 0),
    expires_at timestamptz NOT NULL DEFAULT (now() + interval '1 hour'),
    source_id uuid REFERENCES recording_sources(id) ON DELETE SET NULL,
    completed_at timestamptz,
    cleaned_at timestamptz,
    UNIQUE (conversation_id, client_id)
);

CREATE INDEX recording_uploads_cleanup ON recording_uploads (expires_at) WHERE cleaned_at IS NULL;
