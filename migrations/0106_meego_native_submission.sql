BEGIN;

CREATE TABLE IF NOT EXISTS product.meego_submissions (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES product.tenants (id),
    draft_id uuid REFERENCES product.audit_drafts (id),
    submitted_by uuid NOT NULL REFERENCES product.users (id),
    plugin_id text NOT NULL,
    meego_tenant_key text NOT NULL,
    user_key text NOT NULL,
    object_ref text NOT NULL,
    input_revision bigint,
    confirmation_basis_digest text,
    target_count integer CHECK (target_count > 0),
    state text NOT NULL,
    reason text,
    round_id uuid REFERENCES product.audit_rounds (id),
    created_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz
);

CREATE INDEX IF NOT EXISTS meego_submissions_draft ON product.meego_submissions (draft_id, created_at DESC);

GRANT SELECT, INSERT, UPDATE ON product.meego_submissions TO ppap_api;
GRANT SELECT ON product.meego_submissions TO ppap_worker;

ALTER TABLE product.meego_submissions ADD COLUMN IF NOT EXISTS reason_code text;
ALTER TABLE product.meego_submissions ADD COLUMN IF NOT EXISTS customer text;

CREATE INDEX IF NOT EXISTS meego_submissions_work_item ON product.meego_submissions (tenant_id, object_ref, created_at DESC);

CREATE TABLE IF NOT EXISTS product.meego_space_settings (
    tenant_id uuid NOT NULL REFERENCES product.tenants (id),
    plugin_id text NOT NULL,
    meego_tenant_key text NOT NULL,
    project_key text NOT NULL,
    work_item_type_key text NOT NULL,
    customer text NOT NULL,
    updated_by uuid NOT NULL REFERENCES product.users (id),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key)
);

-- Feishu Project confirms the administrator at configuration time and checks each write.
CREATE TABLE IF NOT EXISTS product.meego_space_admins (
    tenant_id uuid NOT NULL REFERENCES product.tenants (id),
    plugin_id text NOT NULL,
    meego_tenant_key text NOT NULL,
    project_key text NOT NULL,
    user_key text NOT NULL,
    user_id uuid NOT NULL REFERENCES product.users (id),
    verified_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, plugin_id, meego_tenant_key, project_key, user_key)
);

GRANT SELECT, INSERT, UPDATE ON product.meego_space_settings, product.meego_space_admins TO ppap_api;

-- Feishu Project events already taken, by the plugin that received them and the event's own key: an event delivered
-- again, or replayed, is not acted on twice. Kept for a few days; the event's signature is only good for minutes.
CREATE TABLE IF NOT EXISTS product.meego_events (
    plugin_id text NOT NULL,
    idempotent_key text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (plugin_id, idempotent_key)
);
CREATE INDEX IF NOT EXISTS meego_events_received ON product.meego_events (received_at);
GRANT SELECT, INSERT, DELETE ON product.meego_events TO ppap_api;

-- What each attachment field of one work item type holds. A field is read either as the files of one document type
-- of the space's customer (one field a type), or only to compare against ("reference": a drawing, a purchased-part
-- quality plan, a deviation list - its type_code says which). Fields not listed are not read.
CREATE TABLE IF NOT EXISTS product.meego_type_fields (
    tenant_id uuid NOT NULL,
    plugin_id text NOT NULL,
    meego_tenant_key text NOT NULL,
    project_key text NOT NULL,
    work_item_type_key text NOT NULL,
    field_key text NOT NULL,
    type_code text NOT NULL,
    reference boolean NOT NULL DEFAULT false,
    updated_by uuid NOT NULL REFERENCES product.users (id),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, field_key),
    FOREIGN KEY (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key)
        REFERENCES product.meego_space_settings ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS meego_type_fields_type
    ON product.meego_type_fields (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, type_code)
    WHERE NOT reference;
GRANT SELECT, INSERT, UPDATE, DELETE ON product.meego_type_fields TO ppap_api;

ALTER TABLE product.meego_submissions
    ADD COLUMN IF NOT EXISTS materials jsonb,
    ADD COLUMN IF NOT EXISTS voided_at timestamptz;

INSERT INTO product.schema_migrations (version) VALUES ('0106_meego_native_submission.sql') ON CONFLICT DO NOTHING;
COMMIT;
