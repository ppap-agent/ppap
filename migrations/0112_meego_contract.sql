BEGIN;

-- A nonempty template identifies one node form. The empty key is reserved
-- for an explicit work-item form. Save and disable serialize on the space.
-- Rows with no confirmed output bindings must never activate on upgrade.
DO $$
DECLARE
    parent_fk text;
BEGIN
    IF EXISTS (SELECT 1 FROM product.schema_migrations WHERE version = '0112_meego_contract.sql') THEN
        RETURN;
    END IF;

    SELECT conname INTO STRICT parent_fk FROM pg_constraint
     WHERE conrelid = 'product.meego_type_fields'::regclass
       AND confrelid = 'product.meego_space_settings'::regclass AND contype = 'f';
    EXECUTE format('ALTER TABLE product.meego_type_fields DROP CONSTRAINT %I', parent_fk);

    ALTER TABLE product.meego_space_settings
        DROP CONSTRAINT meego_space_settings_pkey,
        ADD COLUMN template_id text NOT NULL DEFAULT '',
        ADD COLUMN node_id text,
        ADD COLUMN revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
        ADD COLUMN enabled boolean NOT NULL DEFAULT false,
        ADD COLUMN outputs jsonb,
        ADD CONSTRAINT meego_config_scope CHECK (
            (template_id = '' AND node_id IS NULL) OR
            (template_id <> '' AND node_id IS NOT NULL AND node_id <> '')),
        ADD CONSTRAINT meego_config_enabled CHECK (
            NOT enabled OR (revision > 0 AND outputs IS NOT NULL AND jsonb_typeof(outputs) = 'object')),
        ADD PRIMARY KEY (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id);

    ALTER TABLE product.meego_type_fields
        DROP CONSTRAINT meego_type_fields_pkey,
        ADD COLUMN template_id text NOT NULL DEFAULT '',
        ADD PRIMARY KEY (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id, field_key),
        ADD FOREIGN KEY (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id)
            REFERENCES product.meego_space_settings ON DELETE CASCADE;
    DROP INDEX product.meego_type_fields_type;
    CREATE UNIQUE INDEX meego_type_fields_type
        ON product.meego_type_fields (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id, type_code)
        WHERE NOT reference;
END $$;

ALTER TABLE product.meego_submissions ADD COLUMN IF NOT EXISTS contract jsonb;

INSERT INTO product.schema_migrations (version) VALUES ('0112_meego_contract.sql') ON CONFLICT DO NOTHING;
COMMIT;
