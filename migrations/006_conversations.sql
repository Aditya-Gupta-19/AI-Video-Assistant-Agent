CREATE TABLE conversations (
    id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    title text NOT NULL CHECK (char_length(title) BETWEEN 1 AND 120),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    notice_at timestamptz NOT NULL DEFAULT ((now() AT TIME ZONE 'UTC' + interval '5 months') AT TIME ZONE 'UTC'),
    expires_at timestamptz DEFAULT ((now() AT TIME ZONE 'UTC' + interval '6 months') AT TIME ZONE 'UTC'),
    deleted_at timestamptz
);

CREATE INDEX conversations_owner_history ON conversations (owner_id, updated_at DESC, id DESC)
    WHERE deleted_at IS NULL;
