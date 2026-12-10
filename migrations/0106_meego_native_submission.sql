BEGIN;

-- #389/#388: in a registered Feishu Project space a supplier only asks for a pre-audit; the server reads the work
-- item's attachments, prepares the task and confirms it through the space's approvals.
--
-- A submission now exists from the moment it is asked for: it is 'preparing' while the server prepares it, and it
-- ends 'blocked' (with the reason) when it cannot be accepted as asked. Until it waits or is accepted it has no task
-- revision of its own yet. Submissions closed as 'rejected' before this change read as 'blocked'.
ALTER TABLE product.meego_submissions
    ALTER COLUMN draft_id DROP NOT NULL,
    ALTER COLUMN input_revision DROP NOT NULL,
    ALTER COLUMN confirmation_basis_digest DROP NOT NULL,
    ALTER COLUMN target_count DROP NOT NULL;
ALTER TABLE product.meego_submissions ADD COLUMN IF NOT EXISTS reason_code text;
-- The space settings the submission was asked under: the customer and the document types it must hand in.
ALTER TABLE product.meego_submissions ADD COLUMN IF NOT EXISTS customer text;
ALTER TABLE product.meego_submissions ADD COLUMN IF NOT EXISTS required_types text[] NOT NULL DEFAULT '{}';
-- The attachments 「PPAP 资料」 held (by attachment uid) when preparing read them: what the round audits. When the
-- work item's attachments differ from these, the round's conclusion no longer speaks for its materials.
ALTER TABLE product.meego_submissions ADD COLUMN IF NOT EXISTS material_uids text[];

ALTER TABLE product.meego_submissions DROP CONSTRAINT IF EXISTS meego_submissions_state_check;
ALTER TABLE product.meego_submissions DROP CONSTRAINT IF EXISTS meego_submissions_check1;
ALTER TABLE product.meego_submissions DROP CONSTRAINT IF EXISTS meego_submission_open;
ALTER TABLE product.meego_submissions DROP CONSTRAINT IF EXISTS meego_submission_prepared;
ALTER TABLE product.meego_submissions DROP CONSTRAINT IF EXISTS meego_submission_blocked_reason;

UPDATE product.meego_submissions SET state = 'blocked', reason_code = COALESCE(reason_code, reason, 'rejected'), reason = NULL WHERE state = 'rejected';

ALTER TABLE product.meego_submissions
    ADD CONSTRAINT meego_submissions_state_check CHECK (state IN ('preparing', 'waiting', 'accepted', 'blocked', 'replaced'));
ALTER TABLE product.meego_submissions
    ADD CONSTRAINT meego_submission_open CHECK ((state IN ('preparing', 'waiting')) = (closed_at IS NULL));
ALTER TABLE product.meego_submissions
    ADD CONSTRAINT meego_submission_prepared CHECK (
        state NOT IN ('waiting', 'accepted')
        OR (draft_id IS NOT NULL AND input_revision IS NOT NULL AND confirmation_basis_digest IS NOT NULL AND target_count IS NOT NULL));
ALTER TABLE product.meego_submissions
    ADD CONSTRAINT meego_submission_blocked_reason CHECK (state <> 'blocked' OR reason_code IS NOT NULL);

-- A work item has one submission in hand at a time, preparing or waiting.
DROP INDEX IF EXISTS product.meego_submissions_waiting;
CREATE UNIQUE INDEX IF NOT EXISTS meego_submissions_open
    ON product.meego_submissions (tenant_id, object_ref)
    WHERE state IN ('preparing', 'waiting');
CREATE INDEX IF NOT EXISTS meego_submissions_work_item ON product.meego_submissions (tenant_id, object_ref, created_at DESC);

-- What a space administrator chose for one work item type of the space: the customer (rule group) whose rules audit
-- it and the document types a supplier must hand in, a subset of that customer's type set.
CREATE TABLE IF NOT EXISTS product.meego_space_settings (
    tenant_id uuid NOT NULL REFERENCES product.tenants (id),
    plugin_id text NOT NULL,
    meego_tenant_key text NOT NULL,
    project_key text NOT NULL,
    work_item_type_key text NOT NULL,
    customer text NOT NULL,
    required_types text[] NOT NULL DEFAULT '{}',
    updated_by uuid NOT NULL REFERENCES product.users (id),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key)
);

-- The space administrators Feishu Project confirmed when they used the approval plan (approved, withdrew or opened
-- it). The server writes a round's result back in one of their names; Feishu Project still decides each write.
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

-- Waiting submissions are no longer announced in Feishu: what was still to be sent is dropped.
UPDATE engine.jobs SET status = 'cancelled', lease_owner = NULL, lease_until = NULL, updated_at = now(),
       result = '{"state":"suppressed","reason":"retired"}'::jsonb
 WHERE kind = 'meego_approval_notification' AND status IN ('queued', 'leased');
DROP INDEX IF EXISTS engine.meego_approval_notification_latest;

INSERT INTO product.schema_migrations (version) VALUES ('0106_meego_native_submission.sql') ON CONFLICT DO NOTHING;
COMMIT;
