ALTER TABLE recording_uploads DROP CONSTRAINT recording_uploads_mode_check,
    ADD CHECK (mode IN ('report', 'chat', 'teach', 'interview'));
ALTER TABLE link_import_authorizations DROP CONSTRAINT link_import_authorizations_mode_check,
    ADD CHECK (mode IN ('report', 'chat', 'teach', 'interview'));

CREATE TABLE learning_sessions (
    conversation_id uuid NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    mode text NOT NULL CHECK (mode IN ('teach', 'interview')),
    id uuid NOT NULL,
    source_ids uuid[] NOT NULL,
    goal text NOT NULL,
    request_count integer NOT NULL,
    items jsonb NOT NULL,
    coverage jsonb NOT NULL,
    responses jsonb NOT NULL DEFAULT '[]',
    position integer NOT NULL DEFAULT 0,
    opened_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    deadline_at timestamptz,
    PRIMARY KEY (conversation_id, mode)
);
