BEGIN;

-- ADR 0003: in a Feishu Project space the attachment field a file sits in says which document type it is, a passing
-- pre-audit hands the node in, and the next node's owner confirms the result item by item. PPAP keeps no list of
-- document types that must be handed in.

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

-- Where a review's result is written in the customer's own fields. All optional: an empty key is not written.
ALTER TABLE product.meego_space_settings DROP COLUMN IF EXISTS required_types;
ALTER TABLE product.meego_space_settings
    ADD COLUMN IF NOT EXISTS approval_field_key text,
    ADD COLUMN IF NOT EXISTS approved_option text,
    ADD COLUMN IF NOT EXISTS conditional_option text,
    ADD COLUMN IF NOT EXISTS rejected_option text,
    ADD COLUMN IF NOT EXISTS category_field_key text,
    ADD COLUMN IF NOT EXISTS deadline_field_key text,
    ADD COLUMN IF NOT EXISTS list_field_key text;

-- A submission remembers the files it read, by field (materials: [{"field_key", "field_name", "uid", "name",
-- "type_code", "reference"}];
-- NULL on rows older than this change, which are never judged changed), the node it was asked from, and what became
-- of handing that node in. A conclusion stops standing ("voided") when its files change, when its node is reopened
-- by other means, or when the reviewer returns it.
-- Its required_types and material_uids columns are no longer read or written. They stay: every apply replays 0106,
-- which adds them back, so dropping them here would burn two column numbers of the table on each deploy.
ALTER TABLE product.meego_submissions
    ADD COLUMN IF NOT EXISTS materials jsonb,
    ADD COLUMN IF NOT EXISTS node_key text,
    ADD COLUMN IF NOT EXISTS handin text,
    ADD COLUMN IF NOT EXISTS handin_reason text,
    ADD COLUMN IF NOT EXISTS handin_by text,
    ADD COLUMN IF NOT EXISTS handed_at timestamptz,
    ADD COLUMN IF NOT EXISTS voided_at timestamptz,
    ADD COLUMN IF NOT EXISTS void_cause text;
ALTER TABLE product.meego_submissions DROP CONSTRAINT IF EXISTS meego_submission_handin;
ALTER TABLE product.meego_submissions
    ADD CONSTRAINT meego_submission_handin CHECK (handin IS NULL OR handin IN ('done', 'refused', 'unknown'));
ALTER TABLE product.meego_submissions DROP CONSTRAINT IF EXISTS meego_submission_void;
ALTER TABLE product.meego_submissions
    ADD CONSTRAINT meego_submission_void CHECK (
        (voided_at IS NULL) = (void_cause IS NULL)
        AND (void_cause IS NULL OR void_cause IN ('materials', 'reopened', 'returned')));

-- One confirmation of a round by the owner of the node after the hand-in node: a stance on every item, the overall
-- decision (the strictest stance), and a receipt for every step taken in Feishu Project in the reviewer's name. A
-- review whose node could not be completed stays 'node_pending' and only that step is done again.
CREATE TABLE IF NOT EXISTS product.meego_reviews (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES product.tenants (id),
    round_id uuid NOT NULL UNIQUE REFERENCES product.audit_rounds (id),
    object_ref text NOT NULL,
    node_key text NOT NULL,
    reviewer_user_id uuid NOT NULL REFERENCES product.users (id),
    reviewer_key text NOT NULL,
    decision text NOT NULL CHECK (decision IN ('approved', 'conditional', 'rejected')),
    items jsonb NOT NULL DEFAULT '[]',
    category text,
    deadline date,
    state text NOT NULL CHECK (state IN ('writing', 'node_pending', 'done', 'returned', 'failed')),
    reason_code text,
    steps jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz
);
CREATE INDEX IF NOT EXISTS meego_reviews_work_item ON product.meego_reviews (tenant_id, object_ref, created_at DESC);
GRANT SELECT, INSERT, UPDATE ON product.meego_reviews TO ppap_api;

INSERT INTO product.schema_migrations (version) VALUES ('0108_meego_type_fields_and_reviews.sql') ON CONFLICT DO NOTHING;
COMMIT;
