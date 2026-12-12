BEGIN;

CREATE TABLE IF NOT EXISTS product.meego_installations (
    plugin_id text NOT NULL,
    project_key text NOT NULL,
    meego_tenant_key text NOT NULL,
    ppap_tenant_key text NOT NULL,
    review_paths jsonb NOT NULL CHECK (jsonb_typeof(review_paths) = 'array'),
    enabled_at timestamptz NOT NULL DEFAULT now(),
    disabled_at timestamptz,
    PRIMARY KEY (plugin_id, project_key)
);
GRANT SELECT, INSERT, UPDATE ON product.meego_installations TO ppap_api;

INSERT INTO product.schema_migrations (version) VALUES ('0109_meego_installations.sql') ON CONFLICT DO NOTHING;
COMMIT;
