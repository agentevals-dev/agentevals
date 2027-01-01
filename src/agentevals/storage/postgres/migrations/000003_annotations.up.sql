-- One immutable export per saved version. Queues share it while keeping their own labels.
CREATE TABLE IF NOT EXISTS {schema}.session_capture (
    capture_id       UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id       TEXT        NOT NULL,
    trace_id         TEXT        NOT NULL,
    capture_digest   BYTEA       NOT NULL UNIQUE,
    document_digest  BYTEA       NOT NULL,
    summary          JSON        NOT NULL,
    document         BYTEA       NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS session_capture_session_id_idx ON {schema}.session_capture(session_id);
CREATE INDEX IF NOT EXISTS session_capture_trace_id_idx ON {schema}.session_capture(trace_id);

CREATE TABLE IF NOT EXISTS {schema}.annotation_queue (
    queue_id   UUID        PRIMARY KEY,
    name       TEXT        NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS {schema}.annotation_queue_item (
    item_id      UUID        PRIMARY KEY,
    queue_id     UUID        NOT NULL REFERENCES {schema}.annotation_queue(queue_id) ON DELETE CASCADE,
    capture_id   UUID        NOT NULL REFERENCES {schema}.session_capture(capture_id) ON DELETE RESTRICT,
    label        TEXT        CHECK (label IN ('looks_correct', 'doesnt_look_correct')),
    comment      TEXT        NOT NULL DEFAULT '',
    annotated_at TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT annotation_queue_item_annotated CHECK ((label IS NULL) = (annotated_at IS NULL)),
    CONSTRAINT annotation_queue_item_capture UNIQUE (queue_id, capture_id)
);

CREATE INDEX IF NOT EXISTS annotation_queue_item_capture_id_idx ON {schema}.annotation_queue_item(capture_id);
CREATE INDEX IF NOT EXISTS annotation_queue_item_page_idx ON {schema}.annotation_queue_item(queue_id, created_at, item_id);

-- The annotations a run was scored with. A copy, so the run keeps them when its queue changes or is deleted.

CREATE TABLE IF NOT EXISTS {schema}.run_annotation (
    run_id       UUID        NOT NULL REFERENCES {schema}.run(run_id) ON DELETE CASCADE,
    trace_id     TEXT        NOT NULL,
    session_id   TEXT        NOT NULL,
    label        TEXT        NOT NULL CHECK (label IN ('looks_correct', 'doesnt_look_correct')),
    comment      TEXT        NOT NULL DEFAULT '',
    annotated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (run_id, trace_id, session_id)
);
