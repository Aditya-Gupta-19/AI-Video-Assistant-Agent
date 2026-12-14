CREATE TABLE link_import_authorizations (
    id uuid PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    provider text NOT NULL CHECK (provider IN ('youtube', 'twitch')),
    media_id text NOT NULL,
    mode text NOT NULL CHECK (mode IN ('report', 'chat')),
    expires_at timestamptz NOT NULL DEFAULT (now() + interval '10 minutes')
);

CREATE INDEX link_import_expiry ON link_import_authorizations (expires_at);
