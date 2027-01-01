-- Released schemas identify a mutable live session by name. Keep that lookup
-- unique for live rows and give every retained version its own identity.
ALTER TABLE {schema}.session
    ADD COLUMN session_uuid UUID NOT NULL DEFAULT gen_random_uuid(),
    ADD COLUMN capture_digest BYTEA UNIQUE,
    ADD COLUMN document_digest BYTEA,
    ADD COLUMN summary JSON,
    ADD COLUMN otlp_envelope JSON,
    ADD CONSTRAINT session_capture_complete CHECK (
        capture_digest IS NULL OR (
            summary IS NOT NULL AND otlp_envelope IS NOT NULL AND document_digest IS NOT NULL
        )
    );

ALTER TABLE {schema}.session_event ADD COLUMN session_uuid UUID;
UPDATE {schema}.session_event e SET session_uuid = s.session_uuid
    FROM {schema}.session s WHERE e.session_id = s.session_id;
-- Fail before removing the original link if any event did not match.
ALTER TABLE {schema}.session_event ALTER COLUMN session_uuid SET NOT NULL;
ALTER TABLE {schema}.session_event DROP COLUMN session_id;

ALTER TABLE {schema}.session DROP CONSTRAINT session_pkey, ADD PRIMARY KEY (session_uuid);
CREATE UNIQUE INDEX session_live_name ON {schema}.session(session_id) WHERE capture_digest IS NULL;
-- Queue membership checks search both live and retained sessions by name or trace.
CREATE INDEX session_name_idx ON {schema}.session(session_id);
CREATE INDEX session_trace_id_idx ON {schema}.session(trace_id);
ALTER TABLE {schema}.session_event ADD FOREIGN KEY (session_uuid)
    REFERENCES {schema}.session(session_uuid) ON DELETE CASCADE;
CREATE INDEX session_event_session_uuid_idx ON {schema}.session_event(session_uuid, event_id);

CREATE TABLE IF NOT EXISTS {schema}.annotation_queue (
    queue_id   UUID        PRIMARY KEY,
    name       TEXT        NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS {schema}.annotation_queue_item (
    item_id      UUID        PRIMARY KEY,
    queue_id     UUID        NOT NULL REFERENCES {schema}.annotation_queue(queue_id) ON DELETE CASCADE,
    session_uuid UUID        NOT NULL REFERENCES {schema}.session(session_uuid) ON DELETE RESTRICT,
    label        TEXT        CHECK (label IN ('looks_correct', 'doesnt_look_correct')),
    comment      TEXT        NOT NULL DEFAULT '',
    annotated_at TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT annotation_queue_item_annotated CHECK ((label IS NULL) = (annotated_at IS NULL)),
    CONSTRAINT annotation_queue_item_session UNIQUE (queue_id, session_uuid)
);

CREATE INDEX annotation_queue_item_session_uuid_idx ON {schema}.annotation_queue_item(session_uuid);
CREATE INDEX annotation_queue_item_page_idx ON {schema}.annotation_queue_item(queue_id, created_at, item_id);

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
