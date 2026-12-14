ALTER TABLE chat_turns ADD COLUMN coverage jsonb NOT NULL DEFAULT '[]';

CREATE TRIGGER recording_merge_available
    AFTER INSERT OR UPDATE OF payload ON stage_results FOR EACH ROW
    WHEN (NEW.key = '' AND NEW.stage = 'merge')
    EXECUTE FUNCTION notify_recording_result();
