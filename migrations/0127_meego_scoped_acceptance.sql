BEGIN;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM product.schema_migrations WHERE version = '0127_meego_scoped_acceptance.sql') THEN
        RETURN;
    END IF;

    ALTER TABLE product.meego_submissions
        ADD CONSTRAINT meego_submission_preparing_scope CHECK (state <> 'preparing' OR (
            contract->'scope' = '{"kind":"work_item"}'::jsonb OR (
                contract #>> '{scope,template_id}' <> '' AND contract #>> '{scope,node_id}' <> ''
                AND contract->'scope' = jsonb_build_object('kind', 'node',
                    'template_id', contract #>> '{scope,template_id}', 'node_id', contract #>> '{scope,node_id}')
            )
        ) IS TRUE);

    DROP INDEX product.meego_submissions_open;
    CREATE UNIQUE INDEX meego_submissions_open
        ON product.meego_submissions (tenant_id, object_ref, (contract->'scope')) WHERE state = 'preparing';
    CREATE UNIQUE INDEX meego_submission_round_id ON product.meego_submissions (round_id) WHERE round_id IS NOT NULL;

    -- Every Feishu Project round has a target. A submission, when present, also
    -- identifies a work item across changes of the paying enterprise.
    ALTER TABLE product.round_writeback_targets ADD COLUMN display_number bigint;
    UPDATE product.round_writeback_targets w SET display_number = (
        SELECT count(*) FROM product.audit_rounds p JOIN product.round_writeback_targets pw ON pw.round_id = p.id
        WHERE pw.provider = 'meego' AND pw.object_kind = 'work_item' AND pw.object_ref = w.object_ref
          AND (p.created_at, p.id) <= (r.created_at, r.id)
          AND (p.tenant_id = r.tenant_id OR EXISTS (
              SELECT 1 FROM product.meego_submissions prior
              WHERE prior.round_id = p.id AND prior.meego_tenant_key = s.meego_tenant_key))
    ) FROM product.audit_rounds r LEFT JOIN product.meego_submissions s ON s.round_id = r.id
    WHERE w.round_id = r.id AND w.provider = 'meego' AND w.object_kind = 'work_item';

    -- Never silently renumber a delivered opinion, row, check or frozen PDF.
    IF EXISTS (
        SELECT 1 FROM product.round_writeback_targets w
        JOIN engine.jobs j ON j.kind = 'meego_writeback' AND j.payload->>'round_id' = w.round_id::text
        CROSS JOIN LATERAL (
            SELECT j.payload #>> '{opinion,number}' AS number
            UNION ALL SELECT split_part(n #>> '{}', '-', 1) FROM jsonb_path_query(j.payload, '$.sheet.groups[*].rows[*].number') n
            UNION ALL SELECT split_part(n #>> '{}', '-', 1) FROM jsonb_path_query(j.payload, '$.sheet.checks[*].number') n
        ) receipt
        WHERE receipt.number <> w.display_number::text
        UNION ALL
        SELECT 1 FROM product.round_writeback_targets w
        JOIN engine.jobs j ON j.audit_round_id = w.round_id AND j.kind = 'package_report_pdf'
        WHERE j.payload #>> '{package_input,round_number}' <> w.display_number::text
    ) THEN
        RAISE EXCEPTION 'Reconcile conflicting Feishu Project round numbers before migrating';
    END IF;

    ALTER TABLE product.round_writeback_targets ADD CONSTRAINT meego_target_number
        CHECK ((provider = 'meego' AND object_kind = 'work_item') = (display_number IS NOT NULL) AND display_number > 0);
    CREATE INDEX meego_work_item_number ON product.round_writeback_targets (object_ref, display_number DESC)
        WHERE provider = 'meego' AND object_kind = 'work_item';
END $$;

INSERT INTO product.schema_migrations (version) VALUES ('0127_meego_scoped_acceptance.sql') ON CONFLICT DO NOTHING;
COMMIT;
