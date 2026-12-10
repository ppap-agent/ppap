BEGIN;

-- 2026-12-10: an approval in a Feishu Project space is limited by PPAP points (500 a file), not by a number of audits.
-- What it used is what its accepted submissions cost, counted by the application from their target counts.
ALTER TABLE product.meego_approvals
    ADD COLUMN IF NOT EXISTS max_points integer CHECK (max_points IS NULL OR max_points > 0);

-- An older limit becomes points as audits x 500 x the most files one submission under it had (at least one), never
-- more than the largest limit an approval may have. No limit stays no limit.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'product' AND table_name = 'meego_approvals' AND column_name = 'max_audits') THEN
        UPDATE product.meego_approvals a
           SET max_points = LEAST(100000000, a.max_audits::bigint * 500 * GREATEST(1, COALESCE(
                   (SELECT MAX(s.target_count) FROM product.meego_submissions s WHERE s.approval_id = a.id), 1)))::integer
         WHERE a.max_audits IS NOT NULL AND a.max_points IS NULL;
        ALTER TABLE product.meego_approvals DROP COLUMN max_audits;
    END IF;
END $$;

INSERT INTO product.schema_migrations (version) VALUES ('0107_meego_approval_points.sql') ON CONFLICT DO NOTHING;
COMMIT;
