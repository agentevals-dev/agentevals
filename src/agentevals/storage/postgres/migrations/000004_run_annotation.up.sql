-- The annotations a run was scored with. A copy, so the run keeps them when its queue changes or is deleted.

CREATE TABLE IF NOT EXISTS {schema}.run_annotation (
    run_id       UUID        NOT NULL REFERENCES {schema}.run(run_id) ON DELETE CASCADE,
    trace_id     TEXT        NOT NULL,
    session_id   TEXT        NOT NULL,
    label        TEXT        NOT NULL CHECK (label IN ('looks_correct', 'doesnt_look_correct')),
    comment      TEXT        NOT NULL DEFAULT '',
    annotated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (run_id, trace_id)
);
