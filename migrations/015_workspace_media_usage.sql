CREATE TABLE workspace_media_usage (
    job_id text PRIMARY KEY,
    owner_id text NOT NULL,
    month_start date NOT NULL,
    seconds integer NOT NULL CHECK (seconds > 0)
);

CREATE INDEX workspace_media_usage_account ON workspace_media_usage (owner_id, month_start);
CREATE INDEX workspace_media_usage_expiry ON workspace_media_usage (month_start);
