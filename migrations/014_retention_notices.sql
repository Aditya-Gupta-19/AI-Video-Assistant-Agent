ALTER TABLE conversations ADD COLUMN notice_acknowledged_at timestamptz;

CREATE INDEX conversation_retention_notices ON conversations (owner_id, notice_at, id)
    WHERE deleted_at IS NULL AND expires_at IS NOT NULL AND notice_acknowledged_at IS NULL;
