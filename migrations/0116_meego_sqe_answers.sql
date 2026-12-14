BEGIN;

-- Only these work-item-authorized facts can affect delivery. Enterprise-level answers cannot grant release.
CREATE TABLE IF NOT EXISTS product.meego_sqe_answers (
    operation_id uuid PRIMARY KEY,
    submission_id uuid NOT NULL REFERENCES product.meego_submissions(id),
    round_id uuid NOT NULL,
    file_version_id uuid NOT NULL,
    field text NOT NULL CHECK (length(field) BETWEEN 1 AND 256),
    revision integer NOT NULL CHECK (revision > 0),
    request jsonb NOT NULL,
    receipt jsonb NOT NULL,
    opinion jsonb NOT NULL,
    reviewed_by uuid NOT NULL REFERENCES product.users(id),
    FOREIGN KEY (round_id,file_version_id) REFERENCES product.round_inputs(round_id,file_version_id),
    UNIQUE (round_id,file_version_id,field),
    UNIQUE (round_id,revision),
    CHECK (jsonb_typeof(request) = 'object' AND jsonb_typeof(receipt) = 'object' AND jsonb_typeof(opinion) = 'object')
);
REVOKE UPDATE, DELETE ON product.meego_sqe_answers FROM ppap_api;
GRANT SELECT, INSERT ON product.meego_sqe_answers TO ppap_api;

INSERT INTO product.schema_migrations(version) VALUES ('0116_meego_sqe_answers.sql') ON CONFLICT DO NOTHING;
COMMIT;
