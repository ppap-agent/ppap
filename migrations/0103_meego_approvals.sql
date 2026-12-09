BEGIN;

-- #388: in a registered Feishu Project installation a member submits, and the enterprise that pays approves.
--
-- An approval is the enterprise's decision, recorded with the person who made it. It covers one submission,
-- one work item, or the whole space, optionally up to a number of audits. Anyone of the enterprise who may
-- approve may also withdraw it; replacing an approval withdraws the one it replaces.
CREATE TABLE IF NOT EXISTS product.meego_approvals (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES product.tenants (id),
    plugin_id text NOT NULL,
    meego_tenant_key text NOT NULL,
    project_key text NOT NULL,
    scope text NOT NULL CHECK (scope IN ('space', 'work_item', 'submission')),
    -- What the scope names: '' for the space, the work item's reference, or the submission's id.
    target text NOT NULL DEFAULT '',
    max_audits integer CHECK (max_audits IS NULL OR max_audits > 0),
    approved_by uuid NOT NULL REFERENCES product.users (id),
    approved_at timestamptz NOT NULL DEFAULT now(),
    withdrawn_by uuid REFERENCES product.users (id),
    withdrawn_at timestamptz,
    CHECK ((scope = 'space') = (target = '')),
    CHECK ((withdrawn_by IS NULL) = (withdrawn_at IS NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS meego_approvals_active
    ON product.meego_approvals (tenant_id, plugin_id, meego_tenant_key, project_key, scope, target)
    WHERE withdrawn_at IS NULL;

-- A submission is one person's request to audit the task they prepared on a work item. Its id is the
-- confirmation request's id. It waits until an approval covers it; a work item has one waiting at a time.
-- Accepted, it names the approval it was accepted under and the round it became: the round's usage
-- belongs to that approval's approver.
CREATE TABLE IF NOT EXISTS product.meego_submissions (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES product.tenants (id),
    draft_id uuid NOT NULL REFERENCES product.audit_drafts (id),
    submitted_by uuid NOT NULL REFERENCES product.users (id),
    plugin_id text NOT NULL,
    meego_tenant_key text NOT NULL,
    user_key text NOT NULL,
    object_ref text NOT NULL,
    input_revision bigint NOT NULL,
    confirmation_basis_digest text NOT NULL,
    target_count integer NOT NULL CHECK (target_count > 0),
    state text NOT NULL CHECK (state IN ('waiting', 'accepted', 'replaced', 'rejected')),
    reason text,
    approval_id uuid REFERENCES product.meego_approvals (id),
    round_id uuid REFERENCES product.audit_rounds (id),
    created_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    CHECK ((state = 'accepted') = (approval_id IS NOT NULL AND round_id IS NOT NULL)),
    CHECK ((state = 'waiting') = (closed_at IS NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS meego_submissions_waiting
    ON product.meego_submissions (tenant_id, object_ref)
    WHERE state = 'waiting';
CREATE INDEX IF NOT EXISTS meego_submissions_approval ON product.meego_submissions (approval_id) WHERE approval_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS meego_submissions_draft ON product.meego_submissions (draft_id, created_at DESC);

GRANT SELECT, INSERT, UPDATE ON product.meego_approvals, product.meego_submissions TO ppap_api;
-- The task view names a task's submission wherever it is read, the worker included.
GRANT SELECT ON product.meego_submissions TO ppap_worker;

INSERT INTO product.schema_migrations (version) VALUES ('0103_meego_approvals.sql') ON CONFLICT DO NOTHING;
COMMIT;
