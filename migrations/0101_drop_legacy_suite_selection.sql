-- New audits use only the repository release a deployment installs (docs/rules.md「部署标准」).
-- No code reads or writes the old selection layer: official/enterprise head pointers, publications,
-- validation receipts and revision facts. Frozen rounds keep their own snapshots and suite_revisions.
DROP TABLE IF EXISTS product.tenant_suite_heads;
DROP TABLE IF EXISTS product.official_suite_heads;
DROP TABLE IF EXISTS product.suite_publications;
DROP TABLE IF EXISTS product.suite_validations;
DROP TABLE IF EXISTS product.suite_revision_facts;
DROP FUNCTION IF EXISTS product.validate_suite_release_scope();
DROP FUNCTION IF EXISTS product.validate_official_suite_head();
DROP FUNCTION IF EXISTS product.immutable_suite_publication();
DROP FUNCTION IF EXISTS product.check_suite_revision_facts();

INSERT INTO product.schema_migrations (version) VALUES ('0101_drop_legacy_suite_selection.sql') ON CONFLICT DO NOTHING;
