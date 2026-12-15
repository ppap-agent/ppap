BEGIN;

-- A registered space can use its enterprise balance without a separate points approval.
ALTER TABLE product.meego_spaces
    ADD COLUMN IF NOT EXISTS direct_points boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS points_changed_by text,
    ADD COLUMN IF NOT EXISTS points_changed_at timestamptz;
ALTER TABLE product.meego_submissions ADD COLUMN IF NOT EXISTS direct_points boolean NOT NULL DEFAULT false;

-- The applicant's choice is recorded at submission and checked again at acceptance.
ALTER TABLE product.meego_submissions DROP CONSTRAINT IF EXISTS meego_submission_coverage;
ALTER TABLE product.meego_submissions ADD CONSTRAINT meego_submission_coverage CHECK (
    (state = 'accepted') = (round_id IS NOT NULL)
    AND (NOT direct_points OR (intended_contract_id IS NULL AND state <> 'waiting'))
    AND num_nonnulls(approval_id, annual_contract_id) = CASE WHEN state = 'accepted' AND NOT direct_points THEN 1 ELSE 0 END
    AND (state <> 'accepted' OR intended_contract_id IS NOT DISTINCT FROM annual_contract_id));

INSERT INTO product.schema_migrations (version) VALUES ('0120_meego_direct_points.sql') ON CONFLICT DO NOTHING;
COMMIT;
