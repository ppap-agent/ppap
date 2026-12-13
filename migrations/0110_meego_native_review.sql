BEGIN;

DROP TABLE IF EXISTS product.meego_reviews;

ALTER TABLE product.meego_space_settings
    DROP COLUMN IF EXISTS approved_option,
    DROP COLUMN IF EXISTS conditional_option,
    DROP COLUMN IF EXISTS rejected_option,
    DROP COLUMN IF EXISTS category_field_key,
    DROP COLUMN IF EXISTS deadline_field_key,
    DROP COLUMN IF EXISTS list_field_key;

UPDATE product.meego_submissions SET void_cause = 'reopened' WHERE void_cause = 'returned';
ALTER TABLE product.meego_submissions DROP CONSTRAINT IF EXISTS meego_submission_void;
ALTER TABLE product.meego_submissions ADD CONSTRAINT meego_submission_void CHECK (
    (voided_at IS NULL) = (void_cause IS NULL)
    AND (void_cause IS NULL OR void_cause IN ('materials', 'reopened')));

INSERT INTO product.schema_migrations (version) VALUES ('0110_meego_native_review.sql') ON CONFLICT DO NOTHING;
COMMIT;
