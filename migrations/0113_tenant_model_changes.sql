BEGIN;

-- #421: operators set an enterprise's own model in the back office. Each use may carry a reasoning effort ('' sends
-- none; Deep, which needs one, then runs at medium), and the key's fingerprint is kept for display.
ALTER TABLE product.tenant_model_credentials
    ADD COLUMN IF NOT EXISTS text_effort text NOT NULL DEFAULT ''
        CHECK (text_effort IN ('', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh')),
    ADD COLUMN IF NOT EXISTS vision_effort text NOT NULL DEFAULT ''
        CHECK (vision_effort IN ('', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh')),
    ADD COLUMN IF NOT EXISTS coding_effort text NOT NULL DEFAULT ''
        CHECK (coding_effort IN ('', 'low', 'medium', 'high', 'xhigh')),
    -- The first 12 hex digits of the key's SHA-256, as for the platform's secrets; '' for keys set before it was kept.
    ADD COLUMN IF NOT EXISTS key_fingerprint text NOT NULL DEFAULT ''
        CHECK (key_fingerprint ~ '^([0-9a-f]{12})?$');

-- Every set, change and removal of an enterprise's own model, by whom: endpoint, models, efforts and key fingerprint
-- before and after, never the key. Nothing is reverted from here; an old setting is entered again.
CREATE TABLE IF NOT EXISTS product.tenant_model_changes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES product.tenants (id) ON DELETE CASCADE,
    action text NOT NULL CHECK (action IN ('created', 'changed', 'deleted')),
    before jsonb,
    after jsonb,
    author_name text NOT NULL CHECK (char_length(author_name) BETWEEN 1 AND 200),
    author_tenant_key text NOT NULL,
    author_subject text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((action = 'created') = (before IS NULL)),
    CHECK ((action = 'deleted') = (after IS NULL))
);

CREATE INDEX IF NOT EXISTS tenant_model_changes_recent ON product.tenant_model_changes (created_at DESC, id DESC);

GRANT SELECT, INSERT ON product.tenant_model_changes TO ppap_api;

INSERT INTO product.schema_migrations (version) VALUES ('0113_tenant_model_changes.sql') ON CONFLICT DO NOTHING;
COMMIT;
