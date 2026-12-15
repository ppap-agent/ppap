BEGIN;

-- Coverage belongs to the payer and an exact installed type. Renewals have their own
-- rows, so neither a renewal nor a withdrawal can reprice an accepted submission.
CREATE TABLE IF NOT EXISTS product.meego_annual_contracts (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES product.tenants(id),
    plugin_id text NOT NULL,
    meego_tenant_key text NOT NULL,
    project_key text NOT NULL,
    work_item_type_key text NOT NULL,
    contract_ref text NOT NULL CHECK (length(btrim(contract_ref)) BETWEEN 1 AND 160),
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL CHECK (ends_at > starts_at),
    recorded_by text NOT NULL CHECK (length(btrim(recorded_by)) BETWEEN 1 AND 160),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    withdrawn_at timestamptz,
    withdrawn_by text CHECK (length(btrim(withdrawn_by)) BETWEEN 1 AND 160),
    CHECK ((withdrawn_by IS NULL) = (withdrawn_at IS NULL))
);
CREATE INDEX IF NOT EXISTS meego_annual_contracts_scope ON product.meego_annual_contracts
    (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, starts_at DESC);

ALTER TABLE product.meego_submissions
    ADD COLUMN IF NOT EXISTS intended_contract_id uuid REFERENCES product.meego_annual_contracts(id),
    ADD COLUMN IF NOT EXISTS annual_contract_id uuid REFERENCES product.meego_annual_contracts(id);

ALTER TABLE product.meego_submissions DROP CONSTRAINT IF EXISTS meego_submissions_check;
-- Replaying the migration must preserve subsequent extensions to the coverage constraint.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='product.meego_submissions'::regclass AND conname='meego_submission_coverage') THEN
        ALTER TABLE product.meego_submissions ADD CONSTRAINT meego_submission_coverage CHECK (
            (state = 'accepted') = (round_id IS NOT NULL)
            AND num_nonnulls(approval_id, annual_contract_id) = CASE WHEN state = 'accepted' THEN 1 ELSE 0 END
            AND (state <> 'accepted' OR intended_contract_id IS NOT DISTINCT FROM annual_contract_id));
    END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS meego_annual_submission_round ON product.meego_submissions (round_id)
    WHERE annual_contract_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS meego_annual_usage ON product.meego_submissions (annual_contract_id)
    WHERE annual_contract_id IS NOT NULL;
GRANT SELECT, INSERT, UPDATE (withdrawn_at, withdrawn_by) ON product.meego_annual_contracts TO ppap_api;

INSERT INTO product.schema_migrations(version) VALUES ('0115_meego_annual_contracts.sql') ON CONFLICT DO NOTHING;
COMMIT;
