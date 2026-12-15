BEGIN;

-- Feishu Project spaces are registered in product.meego_spaces only (0117 carried the earlier registration over); no
-- version reads the old registration table any more.
DROP TABLE IF EXISTS product.meego_installations;

INSERT INTO product.schema_migrations (version) VALUES ('0119_drop_meego_installations.sql') ON CONFLICT DO NOTHING;
COMMIT;
