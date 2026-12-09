-- A member of a registered Feishu Project installation acts with the Feishu Project identity alone (#388):
-- the binding then has no Feishu provider authorization. A binding made by connecting a PPAP account keeps one.
ALTER TABLE product.meego_bindings ALTER COLUMN provider_authorization_id DROP NOT NULL;

INSERT INTO product.schema_migrations (version) VALUES ('0102_meego_member_bindings.sql') ON CONFLICT DO NOTHING;
