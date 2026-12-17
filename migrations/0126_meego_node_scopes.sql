BEGIN;

DO $$
DECLARE
    parent_fk text;
BEGIN
    IF EXISTS (SELECT 1 FROM product.schema_migrations WHERE version = '0126_meego_node_scopes.sql') THEN
        RETURN;
    END IF;

    -- Display the name as submitted on the report. Renaming a node does not invalidate its audit.
    ALTER TABLE product.meego_submissions ADD COLUMN node_name text;
    LOCK TABLE product.meego_space_settings, product.meego_type_fields IN ACCESS EXCLUSIVE MODE;
    SELECT conname INTO STRICT parent_fk FROM pg_constraint
     WHERE conrelid = 'product.meego_type_fields'::regclass
       AND confrelid = 'product.meego_space_settings'::regclass AND contype = 'f';
    EXECUTE format('ALTER TABLE product.meego_type_fields DROP CONSTRAINT %I', parent_fk);

    ALTER TABLE product.meego_space_settings DROP CONSTRAINT meego_config_scope;
    UPDATE product.meego_space_settings SET node_id = '' WHERE node_id IS NULL;
    ALTER TABLE product.meego_space_settings
        ALTER COLUMN node_id SET DEFAULT '',
        DROP CONSTRAINT meego_space_settings_pkey,
        ADD PRIMARY KEY (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id, node_id),
        ADD CONSTRAINT meego_config_scope CHECK ((template_id = '') = (node_id = ''));

    -- Only active bindings claim fields. Accepted rounds keep their own frozen contract.
    ALTER TABLE product.meego_type_fields ADD COLUMN node_id text NOT NULL DEFAULT '';
    DELETE FROM product.meego_type_fields f USING product.meego_space_settings cfg
     WHERE (f.tenant_id, f.plugin_id, f.meego_tenant_key, f.project_key, f.work_item_type_key, f.template_id) =
           (cfg.tenant_id, cfg.plugin_id, cfg.meego_tenant_key, cfg.project_key, cfg.work_item_type_key, cfg.template_id)
       AND NOT cfg.enabled;
    UPDATE product.meego_type_fields f SET node_id = cfg.node_id
      FROM product.meego_space_settings cfg
     WHERE (f.tenant_id, f.plugin_id, f.meego_tenant_key, f.project_key, f.work_item_type_key, f.template_id) =
           (cfg.tenant_id, cfg.plugin_id, cfg.meego_tenant_key, cfg.project_key, cfg.work_item_type_key, cfg.template_id)
       AND cfg.node_id <> '';
    ALTER TABLE product.meego_type_fields
        DROP CONSTRAINT meego_type_fields_pkey,
        ADD PRIMARY KEY (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id, node_id, field_key),
        ADD FOREIGN KEY (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id, node_id)
            REFERENCES product.meego_space_settings ON DELETE CASCADE;
    DROP INDEX product.meego_type_fields_type;
    CREATE UNIQUE INDEX meego_type_fields_type
        ON product.meego_type_fields (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id, node_id, type_code)
        WHERE NOT reference;
    CREATE UNIQUE INDEX meego_type_fields_target
        ON product.meego_type_fields (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id, field_key)
        WHERE NOT reference;
END $$;

INSERT INTO product.schema_migrations (version) VALUES ('0126_meego_node_scopes.sql') ON CONFLICT DO NOTHING;
COMMIT;
