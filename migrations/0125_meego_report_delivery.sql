BEGIN;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM product.schema_migrations WHERE version = '0125_meego_report_delivery.sql') THEN
        RETURN;
    END IF;

    -- Serialize with delivery_lock and the writeback queue. A lost upload response
    -- can leave an attachment receipt without a UID. Reconcile it in Feishu first.
    LOCK TABLE product.meego_space_settings IN EXCLUSIVE MODE;
    LOCK TABLE product.meego_submissions, engine.jobs IN SHARE ROW EXCLUSIVE MODE;
    IF EXISTS (
        SELECT 1 FROM engine.jobs
         WHERE kind = 'meego_writeback' AND payload->>'phase' = 'report'
           AND (status = 'leased' OR payload->>'attachment' IS NOT NULL)
    ) THEN
        RAISE EXCEPTION 'Reconcile outstanding Feishu report attachments before retiring delivery';
    END IF;

    -- A receipt always refers to its actual destination, including a confirmed redelivery.
    -- Do not erase a conflicting destination and thereby give another field access.
    IF EXISTS (
        SELECT 1 FROM engine.jobs j JOIN product.meego_submissions s
          ON s.tenant_id = j.tenant_id AND s.round_id::text = j.payload->>'round_id'
         WHERE j.kind = 'meego_writeback' AND j.payload->>'phase' = 'result' AND s.contract IS NOT NULL
           AND j.payload #>> '{steps,checks,notice_field}' IS NOT NULL
           AND j.payload #>> '{steps,checks,notice_field}' IS DISTINCT FROM
               COALESCE(j.payload #>> '{delivery,outputs,checks}', s.contract #>> '{outputs,checks}')
    ) THEN
        RAISE EXCEPTION 'Reconcile check delivery fields before migrating receipts';
    END IF;
    UPDATE engine.jobs j
       SET payload = j.payload #- '{steps,checks,notice_field}' #- '{steps,opinion,notice_field}'
      FROM product.meego_submissions s
     WHERE j.kind = 'meego_writeback' AND j.payload->>'phase' = 'result'
       AND s.tenant_id = j.tenant_id AND s.round_id::text = j.payload->>'round_id' AND s.contract IS NOT NULL
       AND (j.payload #> '{steps,checks}' ? 'notice_field' OR j.payload #> '{steps,opinion}' ? 'notice_field');

    DELETE FROM engine.attempts a USING engine.jobs j
     WHERE a.job_id = j.id AND j.kind = 'meego_writeback' AND j.payload->>'phase' = 'report';
    DELETE FROM engine.jobs WHERE kind = 'meego_writeback' AND payload->>'phase' = 'report';

    -- The configured destination is mutable. A frozen submission and a confirmed
    -- redirect keep their original revisions, input identities and result receipts.
    UPDATE product.meego_space_settings
       SET outputs = outputs - 'report', revision = revision + 1, updated_at = now()
     WHERE outputs ? 'report';
    UPDATE product.meego_submissions
       SET contract = contract #- '{outputs,report}'
     WHERE contract->'outputs' ? 'report';
    UPDATE engine.jobs
       SET payload = payload #- '{delivery,outputs,report}' #- '{pending_delivery,outputs,report}'
     WHERE kind = 'meego_writeback'
       AND (payload #> '{delivery,outputs}' ? 'report' OR payload #> '{pending_delivery,outputs}' ? 'report');
END $$;

INSERT INTO product.schema_migrations (version) VALUES ('0125_meego_report_delivery.sql') ON CONFLICT DO NOTHING;
COMMIT;
