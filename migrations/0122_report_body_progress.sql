BEGIN;
-- NULL for deliveries whose acknowledged prefix is not known. Never infer it from a title.
ALTER TABLE product.report_exports
    ADD COLUMN IF NOT EXISTS confirmed_blocks integer CHECK (confirmed_blocks >= 0);
INSERT INTO product.schema_migrations (version) VALUES ('0122_report_body_progress.sql') ON CONFLICT DO NOTHING;
COMMIT;
