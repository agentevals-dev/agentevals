-- A downgrade cannot represent retained versions, queues or historical labels.
LOCK TABLE {schema}.annotation_queue, {schema}.annotation_queue_item, {schema}.run_annotation,
    {schema}.session, {schema}.session_event IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT FROM {schema}.session WHERE capture_digest IS NOT NULL)
       OR EXISTS (SELECT FROM {schema}.annotation_queue)
       OR EXISTS (SELECT FROM {schema}.run_annotation) THEN
        RAISE EXCEPTION 'Cannot downgrade with retained sessions, queues or run annotations'
            USING ERRCODE = 'AE003';
    END IF;
END $$;

DROP TABLE IF EXISTS {schema}.run_annotation;
DROP TABLE IF EXISTS {schema}.annotation_queue_item;
DROP TABLE IF EXISTS {schema}.annotation_queue;
DROP INDEX IF EXISTS {schema}.session_trace_id_idx, {schema}.session_name_idx;

ALTER TABLE {schema}.session_event ADD COLUMN session_id TEXT;
UPDATE {schema}.session_event e SET session_id = s.session_id
    FROM {schema}.session s WHERE e.session_uuid = s.session_uuid;
ALTER TABLE {schema}.session_event ALTER COLUMN session_id SET NOT NULL;
ALTER TABLE {schema}.session_event DROP COLUMN session_uuid;
ALTER TABLE {schema}.session DROP COLUMN session_uuid, DROP COLUMN capture_digest, DROP COLUMN document_digest,
    DROP COLUMN summary, DROP COLUMN otlp_envelope, ADD PRIMARY KEY (session_id);
ALTER TABLE {schema}.session_event ADD FOREIGN KEY (session_id)
    REFERENCES {schema}.session(session_id) ON DELETE CASCADE;
CREATE INDEX session_event_session_id_idx ON {schema}.session_event(session_id, event_id);
