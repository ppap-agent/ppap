BEGIN;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM product.schema_migrations WHERE version = '0124_meego_enterprise_points.sql') THEN
        RETURN;
    END IF;

    LOCK TABLE product.meego_submissions IN ACCESS EXCLUSIVE MODE;
    -- An earlier request did not consent to direct charging. Only a new submission may start an audit.
    UPDATE product.audit_drafts d SET task_completion_reason = 'replaced', updated_at = now()
      FROM product.meego_submissions s
     WHERE s.state IN ('preparing', 'waiting') AND d.id = s.draft_id AND d.tenant_id = s.tenant_id
       AND d.status = 'open' AND d.task_completion_reason IS NULL
       AND NOT EXISTS (SELECT 1 FROM product.audit_rounds r WHERE r.source_draft_id = d.id);
    UPDATE product.meego_submissions
       SET state = 'blocked', reason_code = 'submission_changed', reason = NULL, closed_at = now()
     WHERE state IN ('preparing', 'waiting', 'replaced');

    DROP INDEX IF EXISTS product.meego_submissions_open;
    DROP INDEX IF EXISTS product.meego_submissions_waiting;
    ALTER TABLE product.meego_submissions
        DROP CONSTRAINT IF EXISTS meego_submission_open,
        DROP CONSTRAINT IF EXISTS meego_submission_prepared,
        DROP CONSTRAINT IF EXISTS meego_submission_blocked_reason,
        DROP CONSTRAINT IF EXISTS meego_submissions_state_check,
        DROP COLUMN IF EXISTS approval_id,
        DROP COLUMN IF EXISTS annual_contract_id,
        DROP COLUMN IF EXISTS intended_contract_id,
        DROP COLUMN IF EXISTS direct_points,
        DROP COLUMN IF EXISTS work_item_name,
        DROP COLUMN IF EXISTS void_cause;
    ALTER TABLE product.meego_submissions
        ADD CONSTRAINT meego_submissions_state_check CHECK (state IN ('preparing', 'accepted', 'blocked')),
        ADD CONSTRAINT meego_submission_open CHECK ((state = 'preparing') = (closed_at IS NULL)),
        ADD CONSTRAINT meego_submission_round CHECK ((state = 'accepted') = (round_id IS NOT NULL)),
        ADD CONSTRAINT meego_submission_prepared CHECK (state <> 'accepted' OR
            (draft_id IS NOT NULL AND input_revision IS NOT NULL AND confirmation_basis_digest IS NOT NULL AND target_count IS NOT NULL)),
        ADD CONSTRAINT meego_submission_blocked_reason CHECK (state <> 'blocked' OR reason_code IS NOT NULL);
    CREATE UNIQUE INDEX meego_submissions_open ON product.meego_submissions (tenant_id, object_ref) WHERE state = 'preparing';

    ALTER TABLE product.meego_spaces
        DROP COLUMN IF EXISTS direct_points,
        DROP COLUMN IF EXISTS points_changed_by,
        DROP COLUMN IF EXISTS points_changed_at;
    ALTER TABLE product.meego_space_settings
        DROP COLUMN IF EXISTS required_types,
        DROP COLUMN IF EXISTS approval_field_key,
        DROP COLUMN IF EXISTS approved_option,
        DROP COLUMN IF EXISTS conditional_option,
        DROP COLUMN IF EXISTS rejected_option,
        DROP COLUMN IF EXISTS category_field_key,
        DROP COLUMN IF EXISTS deadline_field_key,
        DROP COLUMN IF EXISTS list_field_key;
    DELETE FROM product.meego_space_settings WHERE NOT enabled AND revision = 0 AND outputs IS NULL;
    DROP TABLE IF EXISTS product.meego_approvals, product.meego_annual_contracts, product.meego_sqe_answers, product.meego_reviews;
    DROP TABLE IF EXISTS product.meego_ai_nodes, product.meego_connect_tickets;

    -- A linked Web identity must never become a space member by dropping its authorization reference.
    IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'product.meego_bindings'::regclass
               AND attname = 'provider_authorization_id' AND NOT attisdropped) THEN
        DELETE FROM product.sessions s USING product.meego_bindings b
         WHERE s.meego_binding_id = b.id AND s.channel = 'meego' AND b.provider_authorization_id IS NOT NULL;
        DELETE FROM product.meego_bindings WHERE provider_authorization_id IS NOT NULL;
        ALTER TABLE product.meego_bindings DROP COLUMN provider_authorization_id;
    END IF;

    DELETE FROM engine.attempts a USING engine.jobs j WHERE a.job_id = j.id AND j.kind = 'meego_approval_notification';
    DELETE FROM engine.jobs WHERE kind = 'meego_approval_notification';
    DROP INDEX IF EXISTS engine.meego_approval_notification_latest;
    UPDATE engine.jobs SET payload = payload - 'preferred' WHERE kind = 'meego_writeback' AND payload ? 'preferred';
    UPDATE engine.jobs SET lease_until = NULL
     WHERE kind = 'meego_writeback' AND status = 'queued' AND result->>'state' = 'waiting_writer';
END $$;

INSERT INTO product.schema_migrations (version) VALUES ('0124_meego_enterprise_points.sql') ON CONFLICT DO NOTHING;
COMMIT;
