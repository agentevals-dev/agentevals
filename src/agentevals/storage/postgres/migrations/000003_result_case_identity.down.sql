ALTER TABLE {schema}.result
    DROP COLUMN IF EXISTS turn_refs,
    DROP COLUMN IF EXISTS per_invocation_statuses,
    DROP COLUMN IF EXISTS eval_case_match,
    DROP COLUMN IF EXISTS eval_case_id;
