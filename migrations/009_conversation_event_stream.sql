CREATE TABLE conversation_event_heads (
    conversation_id uuid PRIMARY KEY REFERENCES conversations (id) ON DELETE CASCADE,
    last_sequence bigint NOT NULL CHECK (last_sequence > 0),
    closed boolean NOT NULL DEFAULT false
);

CREATE TABLE conversation_events (
    conversation_id uuid NOT NULL REFERENCES conversation_event_heads (conversation_id) ON DELETE CASCADE,
    sequence bigint NOT NULL CHECK (sequence > 0),
    PRIMARY KEY (conversation_id, sequence)
);

-- A per-conversation row lock keeps cursor allocation in commit order.
-- Events carry no private content. Clients refresh the authorized source snapshot.
CREATE FUNCTION append_conversation_event(target_id uuid) RETURNS void LANGUAGE plpgsql AS $$
DECLARE next_sequence bigint;
BEGIN
    INSERT INTO conversation_event_heads (conversation_id, last_sequence)
        VALUES (target_id, 1)
        ON CONFLICT (conversation_id) DO UPDATE
        SET last_sequence = conversation_event_heads.last_sequence + 1
        WHERE NOT conversation_event_heads.closed
        RETURNING last_sequence INTO next_sequence;
    IF NOT FOUND THEN
        RETURN;
    END IF;
    INSERT INTO conversation_events (conversation_id, sequence) VALUES (target_id, next_sequence);
    DELETE FROM conversation_events WHERE conversation_id = target_id AND sequence <= next_sequence - 256;
END;
$$;

CREATE FUNCTION notify_recording_remap() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM append_conversation_event(NEW.conversation_id);
    RETURN NEW;
END;
$$;

CREATE TRIGGER recording_added_to_conversation
    AFTER INSERT ON recording_sources FOR EACH ROW EXECUTE FUNCTION notify_recording_remap();

CREATE FUNCTION notify_recording_job() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target_id uuid;
BEGIN
    SELECT conversation_id INTO target_id FROM recording_sources WHERE job_id = NEW.id;
    IF FOUND THEN
        PERFORM append_conversation_event(target_id);
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER recording_job_changed
    AFTER UPDATE OF state, stage ON jobs FOR EACH ROW
    WHEN (OLD.state IS DISTINCT FROM NEW.state OR OLD.stage IS DISTINCT FROM NEW.stage)
    EXECUTE FUNCTION notify_recording_job();

CREATE FUNCTION notify_recording_result() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target_id uuid;
BEGIN
    SELECT conversation_id INTO target_id FROM recording_sources WHERE job_id = NEW.job_id;
    IF FOUND THEN
        PERFORM append_conversation_event(target_id);
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER recording_result_available
    AFTER INSERT OR UPDATE OF payload ON stage_results FOR EACH ROW
    WHEN (NEW.key = '' AND NEW.stage IN ('workspace_preview', 'verify', 'workspace_topics'))
    EXECUTE FUNCTION notify_recording_result();

CREATE FUNCTION notify_caption_preview() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target_id uuid;
BEGIN
    SELECT conversation_id INTO target_id FROM caption_sources WHERE id = NEW.source_id;
    IF FOUND THEN
        PERFORM append_conversation_event(target_id);
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER caption_preview_available
    AFTER INSERT ON caption_report_previews FOR EACH ROW EXECUTE FUNCTION notify_caption_preview();
