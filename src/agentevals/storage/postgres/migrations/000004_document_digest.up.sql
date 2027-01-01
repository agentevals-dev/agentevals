-- Older captures remain readable without rewriting their events during upgrade.
ALTER TABLE {schema}.session ADD COLUMN document_digest BYTEA;
