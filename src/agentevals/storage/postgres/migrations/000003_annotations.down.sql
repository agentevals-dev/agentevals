-- A downgrade cannot represent retained versions, queues or historical labels.
LOCK TABLE {schema}.annotation_queue, {schema}.annotation_queue_item, {schema}.run_annotation,
    {schema}.session_capture IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT FROM {schema}.session_capture)
       OR EXISTS (SELECT FROM {schema}.annotation_queue)
       OR EXISTS (SELECT FROM {schema}.run_annotation) THEN
        RAISE EXCEPTION 'Cannot downgrade with retained sessions, queues or run annotations'
            USING ERRCODE = 'AE003';
    END IF;
END $$;

DROP TABLE IF EXISTS {schema}.run_annotation;
DROP TABLE IF EXISTS {schema}.annotation_queue_item;
DROP TABLE IF EXISTS {schema}.annotation_queue;
DROP TABLE IF EXISTS {schema}.session_capture;
