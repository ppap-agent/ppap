BEGIN;

-- #388: the approval plan names the work item of each submission as its submitter saw it when submitting.
-- The approver need not be able to read that work item in Feishu Project for the plan to say what is asked.
ALTER TABLE product.meego_submissions ADD COLUMN IF NOT EXISTS work_item_name text NOT NULL DEFAULT '';

-- A notice that submissions wait for approval is a job of its own kind; the latest one per person and space is looked up.
CREATE INDEX IF NOT EXISTS meego_approval_notification_latest ON engine.jobs
    (tenant_id, (payload->>'space'), (payload->>'user_id'), created_at DESC)
    WHERE kind = 'meego_approval_notification';

INSERT INTO product.schema_migrations (version) VALUES ('0104_meego_submission_work_item_name.sql') ON CONFLICT DO NOTHING;
COMMIT;
