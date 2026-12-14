"""Bounded cleanup for completed, cancelled and abandoned S3 uploads."""

import logging

from app.config import settings
from app.db.pool import get_pool
from app.ingest import object_store

log = logging.getLogger(__name__)


def cleanup(limit: int = 12) -> int:
    if not settings.workspace_s3_bucket:
        return 0
    count = 0
    for _ in range(limit):
        with get_pool().connection() as conn:
            row = conn.execute(
                "SELECT u.id, u.object_key, u.multipart_id, u.completed_at FROM recording_uploads u "
                "JOIN conversations c ON c.id = u.conversation_id "
                "LEFT JOIN recording_sources s ON s.id = u.source_id LEFT JOIN jobs j ON j.id = s.job_id "
                "WHERE u.cleaned_at IS NULL AND ("
                "(u.completed_at IS NULL AND (u.expires_at <= now() OR c.deleted_at IS NOT NULL)) OR "
                "(u.completed_at IS NOT NULL AND (j.id IS NULL OR j.state IN ('done','done_partial','failed')))) "
                "ORDER BY u.expires_at, u.id FOR UPDATE OF u SKIP LOCKED LIMIT 1",
            ).fetchone()
            if row is None:
                return count
            try:
                storage = object_store.store()
                if row["completed_at"] is None:
                    storage.abort(row["object_key"], row["multipart_id"])
                storage.delete(row["object_key"])
            except object_store.StoreError:
                log.warning("Workspace object cleanup paused until the next sweep")
                return count
            conn.execute("UPDATE recording_uploads SET cleaned_at = now() WHERE id = %s", (row["id"],))
            count += 1
    return count
