BEGIN;

ALTER TABLE product.meego_submissions
    DROP COLUMN IF EXISTS required_types,
    DROP COLUMN IF EXISTS material_uids,
    DROP COLUMN IF EXISTS node_key,
    DROP COLUMN IF EXISTS handin,
    DROP COLUMN IF EXISTS handin_reason,
    DROP COLUMN IF EXISTS handin_by,
    DROP COLUMN IF EXISTS handed_at;

INSERT INTO product.schema_migrations (version) VALUES ('0123_drop_meego_handoff_columns.sql') ON CONFLICT DO NOTHING;
COMMIT;
