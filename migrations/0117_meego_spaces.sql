BEGIN;

-- Feishu Project spaces PPAP serves (#430), registered and disabled in the back office. A space is served while its row
-- has no `disabled_at`. `work_item_type_keys` empty means any type, chosen by the space's administrators in the plugin.
-- `enabled_at` bounds a registration: plugin sessions opened and submissions created before it do not belong to it, and
-- the installation is checked again on each use. Spaces carried over from the static registration have none, as before.
CREATE TABLE IF NOT EXISTS product.meego_spaces (
    plugin_id text NOT NULL CHECK (char_length(plugin_id) BETWEEN 1 AND 128),
    project_key text NOT NULL CHECK (char_length(project_key) BETWEEN 1 AND 128),
    meego_tenant_key text NOT NULL CHECK (char_length(meego_tenant_key) BETWEEN 1 AND 128),
    ppap_tenant_key text NOT NULL CHECK (char_length(ppap_tenant_key) BETWEEN 1 AND 128),
    work_item_type_keys jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(work_item_type_keys) = 'array'),
    -- The limited types' names as Feishu Project gave them at registration, by key, for the back office to show.
    work_item_type_names jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(work_item_type_names) = 'object'),
    project_name text CHECK (char_length(project_name) <= 200),
    meego_tenant_name text CHECK (char_length(meego_tenant_name) <= 200),
    enabled_at timestamptz,
    disabled_at timestamptz,
    disabled_by text CHECK (disabled_by IN ('operator', 'uninstalled')),
    CHECK ((disabled_at IS NULL) = (disabled_by IS NULL)),
    PRIMARY KEY (plugin_id, project_key)
);
GRANT SELECT, INSERT, UPDATE ON product.meego_spaces TO ppap_api;

-- Each registration and disabling, by whom; an uninstall seen by PPAP is recorded without a person.
CREATE TABLE IF NOT EXISTS product.meego_space_changes (
    id bigserial PRIMARY KEY,
    plugin_id text NOT NULL,
    project_key text NOT NULL,
    ppap_tenant_key text NOT NULL,
    action text NOT NULL CHECK (action IN ('registered', 'disabled', 'uninstalled')),
    work_item_type_keys jsonb CHECK (work_item_type_keys IS NULL OR jsonb_typeof(work_item_type_keys) = 'array'),
    work_item_type_names jsonb CHECK (work_item_type_names IS NULL OR jsonb_typeof(work_item_type_names) = 'object'),
    author_name text CHECK (char_length(author_name) BETWEEN 1 AND 200),
    author_tenant_key text,
    author_subject text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((author_tenant_key IS NULL) = (author_subject IS NULL) AND (action = 'uninstalled') = (author_tenant_key IS NULL))
);
CREATE INDEX IF NOT EXISTS meego_space_changes_tenant ON product.meego_space_changes (ppap_tenant_key, created_at DESC);
GRANT SELECT, INSERT ON product.meego_space_changes TO ppap_api;
GRANT USAGE ON SEQUENCE product.meego_space_changes_id_seq TO ppap_api;

-- People who opened the plugin in a Feishu Project tenant with no registered space: the back office reads that tenant's
-- installed spaces and their names as one of them when an operator registers a space.
CREATE TABLE IF NOT EXISTS product.meego_entry_attempts (
    plugin_id text NOT NULL CHECK (char_length(plugin_id) BETWEEN 1 AND 128),
    meego_tenant_key text NOT NULL CHECK (char_length(meego_tenant_key) BETWEEN 1 AND 128),
    user_key text NOT NULL CHECK (char_length(user_key) BETWEEN 1 AND 128),
    last_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (plugin_id, meego_tenant_key, user_key)
);
GRANT SELECT, INSERT, UPDATE ON product.meego_entry_attempts TO ppap_api;

-- Feishu sign-ins refused because the enterprise is not admitted, by enterprise; never who.
CREATE TABLE IF NOT EXISTS product.tenant_access_denials (
    tenant_key text PRIMARY KEY CHECK (char_length(tenant_key) BETWEEN 1 AND 128),
    attempts bigint NOT NULL DEFAULT 1 CHECK (attempts > 0),
    first_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
GRANT SELECT, INSERT, UPDATE ON product.tenant_access_denials TO ppap_api;

-- The one system author besides the import: the release that moved the admission list into the revisions.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'config_revision_author' AND conrelid = 'product.config_revisions'::regclass
          AND pg_get_constraintdef(oid) LIKE '%上线迁移%'
    ) THEN
        ALTER TABLE product.config_revisions DROP CONSTRAINT IF EXISTS config_revision_author;
        ALTER TABLE product.config_revisions ADD CONSTRAINT config_revision_author CHECK (
            (author_tenant_key IS NULL) = (author_subject IS NULL)
            AND (id <> 1 OR author_tenant_key IS NULL)
            AND (id = 1 OR author_tenant_key IS NOT NULL OR author_name = '上线迁移')
        );
    END IF;
END $$;

-- Once: the static registration in the current revision becomes rows, checked against it in this transaction. The
-- static entry and the old table stay for versions that still read them (deploy/tke/README.md, 回滚兼容项).
CREATE TABLE IF NOT EXISTS product.meego_space_migration (
    done boolean PRIMARY KEY DEFAULT true CHECK (done),
    spaces integer NOT NULL,
    migrated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

DO $$
DECLARE
    found_values jsonb;
    static jsonb;
    expected integer;
    differing integer;
BEGIN
    IF EXISTS (SELECT 1 FROM product.meego_space_migration) THEN
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM product.meego_installations) THEN
        RAISE EXCEPTION 'product.meego_installations has rows; they are not carried over';
    END IF;
    SELECT config_values INTO found_values FROM product.config_revisions ORDER BY id DESC LIMIT 1;
    static := COALESCE(NULLIF(btrim(found_values->>'PPAP_MEEGO_CONFIGURATION_INSTALLATIONS'), ''), '{}')::jsonb;
    INSERT INTO product.meego_spaces (plugin_id, project_key, meego_tenant_key, ppap_tenant_key, work_item_type_keys)
    SELECT btrim(plugin.key), btrim(space->>'project_key'), btrim(space->>'meego_tenant_key'), btrim(space->>'ppap_tenant_key'),
           COALESCE(space->'work_item_type_keys', '[]'::jsonb)
    FROM jsonb_each(static) AS plugin, jsonb_array_elements(plugin.value) AS space;
    SELECT count(*) INTO expected FROM jsonb_each(static) AS plugin, jsonb_array_elements(plugin.value);
    SELECT count(*) INTO differing FROM (
        (SELECT btrim(plugin.key), btrim(space->>'project_key'), btrim(space->>'meego_tenant_key'), btrim(space->>'ppap_tenant_key'),
                COALESCE(space->'work_item_type_keys', '[]'::jsonb)
         FROM jsonb_each(static) AS plugin, jsonb_array_elements(plugin.value) AS space
         EXCEPT
         SELECT plugin_id, project_key, meego_tenant_key, ppap_tenant_key, work_item_type_keys FROM product.meego_spaces
         WHERE enabled_at IS NULL AND disabled_at IS NULL)
        UNION ALL
        (SELECT plugin_id, project_key, meego_tenant_key, ppap_tenant_key, work_item_type_keys FROM product.meego_spaces
         EXCEPT
         SELECT btrim(plugin.key), btrim(space->>'project_key'), btrim(space->>'meego_tenant_key'), btrim(space->>'ppap_tenant_key'),
                COALESCE(space->'work_item_type_keys', '[]'::jsonb)
         FROM jsonb_each(static) AS plugin, jsonb_array_elements(plugin.value) AS space)
    ) AS mismatch;
    IF differing <> 0 OR (SELECT count(*) FROM product.meego_spaces) <> expected THEN
        RAISE EXCEPTION 'carried-over spaces differ from the static registration';
    END IF;
    INSERT INTO product.meego_space_migration (spaces) VALUES (expected);
END $$;

-- Each release: a current revision without the admission list takes the deployment's (passed by apply.sh). With no
-- revision yet, the API imports the list with the rest of the deployment.
DO $$
DECLARE
    latest product.config_revisions%ROWTYPE;
    admitted text := btrim(current_setting('ppap.allowlist', true));
BEGIN
    SELECT * INTO latest FROM product.config_revisions ORDER BY id DESC LIMIT 1;
    IF NOT FOUND OR latest.config_values ? 'PPAP_CURRENT_TENANT_ALLOWLIST' OR COALESCE(admitted, '') = '' THEN
        RETURN;
    END IF;
    INSERT INTO product.config_revisions (id, config_values, config_secrets, api_secrets, changes, author_name)
    VALUES (
        latest.id + 1,
        latest.config_values || jsonb_build_object('PPAP_CURRENT_TENANT_ALLOWLIST', admitted),
        latest.config_secrets,
        latest.api_secrets,
        jsonb_build_array(jsonb_build_object('name', 'PPAP_CURRENT_TENANT_ALLOWLIST', 'secret', false, 'before', NULL, 'after', admitted)),
        '上线迁移'
    );
END $$;

INSERT INTO product.schema_migrations (version) VALUES ('0117_meego_spaces.sql') ON CONFLICT DO NOTHING;
COMMIT;
