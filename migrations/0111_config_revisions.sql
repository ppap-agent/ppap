BEGIN;

-- Live configuration (#390): each change stores a whole revision; the highest number is current.
-- `config_values` holds non-secret values in the clear. `config_secrets` holds, per secret, its fingerprint
-- (first 12 hex of SHA-256) and the value encrypted with PPAP_MODEL_CREDENTIAL_ENCRYPTION_KEY, bound to its name.
-- Secrets only the API reads (Feishu Project plugin keys, clause reviewers) sit apart in `api_secrets`, a column the
-- Worker role cannot read, although its containers hold the encryption key for the model keys.
-- A name absent from all three is not set. `changes` lists what this revision changed: values before and after,
-- secrets as fingerprints only. Revision 1 is imported from the deployment and has no author identity.
CREATE TABLE IF NOT EXISTS product.config_revisions (
    id bigint PRIMARY KEY CHECK (id > 0),
    config_values jsonb NOT NULL CHECK (jsonb_typeof(config_values) = 'object'),
    config_secrets jsonb NOT NULL CHECK (jsonb_typeof(config_secrets) = 'object'),
    api_secrets jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(api_secrets) = 'object'),
    changes jsonb NOT NULL CHECK (jsonb_typeof(changes) = 'array'),
    author_name text NOT NULL CHECK (char_length(author_name) BETWEEN 1 AND 200),
    author_tenant_key text,
    author_subject text,
    reverted_to bigint REFERENCES product.config_revisions (id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT config_revision_author CHECK ((author_tenant_key IS NULL) = (author_subject IS NULL) AND (id = 1) = (author_tenant_key IS NULL))
);
GRANT SELECT, INSERT ON product.config_revisions TO ppap_api;
GRANT SELECT (id, config_values, config_secrets, changes, author_name, author_tenant_key, author_subject, reverted_to, created_at)
    ON product.config_revisions TO ppap_worker;

-- What each running container has loaded, as it last reported.
CREATE TABLE IF NOT EXISTS product.config_loads (
    pod text NOT NULL CHECK (char_length(pod) BETWEEN 1 AND 253),
    container text NOT NULL CHECK (char_length(container) BETWEEN 1 AND 63),
    revision bigint NOT NULL REFERENCES product.config_revisions (id),
    failure text CHECK (failure IS NULL OR char_length(failure) BETWEEN 1 AND 200),
    started_at timestamptz NOT NULL,
    reported_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (pod, container)
);
GRANT SELECT, INSERT, UPDATE, DELETE ON product.config_loads TO ppap_api;
GRANT SELECT, INSERT, UPDATE ON product.config_loads TO ppap_worker;

INSERT INTO product.schema_migrations (version) VALUES ('0111_config_revisions.sql') ON CONFLICT DO NOTHING;
COMMIT;
