BEGIN;

-- #385: one whole-package report per round and result attempt. The completion transaction creates it; a backfill of a
-- round that ended before package reports finds the existing one instead of a second.
CREATE UNIQUE INDEX IF NOT EXISTS package_report_unique
    ON engine.jobs (audit_round_id, (payload->>'result_attempt'))
    WHERE kind = 'package_report_pdf';

-- The Worker freezes the package report in the completion transaction: the task number and the re-audit chain that
-- numbers a Web task's rounds, and the original facts confirmed by then, as the Feishu Project opinion reads them.
GRANT SELECT (predecessor_id, task_day, task_sequence) ON product.audit_drafts TO ppap_worker;
GRANT SELECT (round_id, revision, receipt) ON product.original_fact_answers TO ppap_worker;

INSERT INTO product.schema_migrations (version) VALUES ('0114_package_reports.sql') ON CONFLICT DO NOTHING;

COMMIT;
