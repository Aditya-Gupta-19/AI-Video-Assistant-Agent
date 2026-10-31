-- Who submitted a job (salted hash of the IP, never the address itself), for per-client caps.
ALTER TABLE jobs ADD COLUMN client TEXT;
CREATE INDEX idx_jobs_client ON jobs (client, state);
