"""Aggregate workspace activity without returning tenant identifiers or content."""

from app.db.pool import get_pool


def overview() -> dict:
    with get_pool().connection() as conn:
        return conn.execute(
            """
            WITH visible AS (
                SELECT id, owner_id FROM conversations
                WHERE deleted_at IS NULL AND (expires_at IS NULL OR expires_at > now())
            ), recording_jobs AS (
                SELECT j.state, j.params->>'workspace_mode' AS mode, count(*) AS recordings
                FROM jobs j JOIN recording_sources s ON s.job_id=j.id JOIN visible v ON v.id=s.conversation_id
                GROUP BY j.state, j.params->>'workspace_mode'
            )
            SELECT statement_timestamp() AS measured_at,
                   (SELECT count(DISTINCT owner_id) FROM visible) AS customers_with_saved_conversations,
                   (SELECT count(*) FROM visible) AS saved_conversations,
                   (SELECT count(*) FROM chat_turns t JOIN visible v ON v.id=t.conversation_id) AS saved_chat_turns,
                   (SELECT count(*) FROM learning_sessions l JOIN visible v ON v.id=l.conversation_id
                    WHERE l.mode='teach') AS saved_lessons,
                   (SELECT count(*) FROM learning_sessions l JOIN visible v ON v.id=l.conversation_id
                    WHERE l.mode='interview') AS saved_interviews,
                   (SELECT coalesce(jsonb_agg(to_jsonb(j) ORDER BY j.mode, j.state), '[]')
                    FROM recording_jobs j) AS recordings_by_mode_and_state,
                   (SELECT extract(epoch FROM now()-min(j.created_at))::bigint
                    FROM jobs j JOIN recording_sources s ON s.job_id=j.id JOIN visible v ON v.id=s.conversation_id
                    WHERE j.state='queued') AS oldest_queued_seconds
            """
        ).fetchone()
