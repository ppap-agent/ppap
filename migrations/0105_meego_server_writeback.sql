BEGIN;

-- #388: a finished round is written back to its Feishu Project work item by the server.
-- The Worker that finishes the round queues the writeback, so it reads which round goes to a work item.
GRANT SELECT ON product.round_writeback_targets TO ppap_worker;

-- A writeback that waits for someone who can write is found again by its work item.
CREATE INDEX IF NOT EXISTS meego_writeback_work_item ON engine.jobs
    (tenant_id, (payload->>'object_ref'))
    WHERE kind = 'meego_writeback';

-- A task prepared on a work item and never accepted is closed when another submission of that work item takes its place.
ALTER TABLE product.audit_drafts DROP CONSTRAINT IF EXISTS task_completion_known;
ALTER TABLE product.audit_drafts
    ADD CONSTRAINT task_completion_known CHECK (task_completion_reason IS NULL OR task_completion_reason IN ('no_matching_rules', 'replaced'));

INSERT INTO product.schema_migrations (version) VALUES ('0105_meego_server_writeback.sql') ON CONFLICT DO NOTHING;
COMMIT;
