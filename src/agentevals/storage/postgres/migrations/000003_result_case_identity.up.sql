-- Preserve eval-case identity and per-turn evaluator state on saved Results
-- (issue #248). Old rows round-trip with empty / NULL for the new fields; the
-- API layer reads them as EVAL_STATUS_UNSPECIFIED and absent case identity.

ALTER TABLE {schema}.result
    ADD COLUMN IF NOT EXISTS eval_case_id             TEXT,
    ADD COLUMN IF NOT EXISTS eval_case_match          TEXT,
    ADD COLUMN IF NOT EXISTS per_invocation_statuses  TEXT[] NOT NULL DEFAULT '{{}}',
    ADD COLUMN IF NOT EXISTS turn_refs                JSONB  NOT NULL DEFAULT '[]';
