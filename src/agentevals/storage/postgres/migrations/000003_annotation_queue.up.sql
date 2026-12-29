-- Annotation queues and their items. An item owns a copy of its session, because live
-- sessions expire and their ids can be reused.

CREATE TABLE IF NOT EXISTS {schema}.annotation_queue (
    queue_id   UUID        PRIMARY KEY,
    name       TEXT        NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS {schema}.annotation_queue_item (
    item_id      UUID        PRIMARY KEY,
    queue_id     UUID        NOT NULL REFERENCES {schema}.annotation_queue(queue_id) ON DELETE CASCADE,
    session_id   TEXT        NOT NULL,
    summary      JSON        NOT NULL,
    session_gzip BYTEA       NOT NULL,
    trace_gzip   BYTEA       NOT NULL,
    label        TEXT        CHECK (label IN ('looks_correct', 'doesnt_look_correct')),
    comment      TEXT        NOT NULL DEFAULT '',
    annotated_at TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT annotation_queue_item_annotated CHECK ((label IS NULL) = (annotated_at IS NULL)),
    CONSTRAINT annotation_queue_item_session UNIQUE (queue_id, session_id)
);
