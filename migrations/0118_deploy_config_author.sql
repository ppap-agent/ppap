BEGIN;

-- System authors of configuration revisions besides the import: the release that moved the admission list into the
-- revisions, and a release pausing or resuming intake from the command line (`python -m product.intake`).
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'config_revision_author' AND conrelid = 'product.config_revisions'::regclass
          AND pg_get_constraintdef(oid) LIKE '%部署%'
    ) THEN
        ALTER TABLE product.config_revisions DROP CONSTRAINT IF EXISTS config_revision_author;
        ALTER TABLE product.config_revisions ADD CONSTRAINT config_revision_author CHECK (
            (author_tenant_key IS NULL) = (author_subject IS NULL)
            AND (id <> 1 OR author_tenant_key IS NULL)
            AND (id = 1 OR author_tenant_key IS NOT NULL OR author_name IN ('上线迁移', '部署'))
        );
    END IF;
END $$;

INSERT INTO product.schema_migrations (version) VALUES ('0118_deploy_config_author.sql') ON CONFLICT DO NOTHING;
COMMIT;
