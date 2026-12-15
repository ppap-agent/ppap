-- Only the audit controller may reuse an execution's work. One immutable row per
-- finished step and per provider request, shared by all controller replicas.
CREATE TABLE IF NOT EXISTS engine.audit_checkpoints (
    job_id uuid NOT NULL REFERENCES engine.jobs(id) ON DELETE CASCADE,
    execution_id uuid NOT NULL,
    attempt integer NOT NULL CHECK (attempt > 0),
    slot text NOT NULL CHECK (octet_length(slot) BETWEEN 1 AND 96),
    request_id uuid UNIQUE,
    state text NOT NULL CHECK (state IN ('saved', 'unknown', 'confirmed', 'not_sent')),
    payload bytea,
    input_tokens bigint,
    output_tokens bigint,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (job_id, slot),
    CHECK ((state = 'saved') = (request_id IS NULL))
);
GRANT SELECT, INSERT, UPDATE ON engine.audit_checkpoints TO ppap_worker;

-- The accepted result and normal call records own the history after settlement.
-- Retain only request ids and accounting for reconciliation, never a second
-- permanent copy of model answers or findings.
CREATE OR REPLACE FUNCTION engine.clear_audit_checkpoint_data() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    UPDATE engine.audit_checkpoints SET payload = NULL WHERE job_id = NEW.id AND payload IS NOT NULL;
    RETURN NULL;
END;
$$;
REVOKE EXECUTE ON FUNCTION engine.clear_audit_checkpoint_data() FROM PUBLIC;
DROP TRIGGER IF EXISTS clear_audit_checkpoint_data ON engine.jobs;
CREATE TRIGGER clear_audit_checkpoint_data AFTER UPDATE OF status ON engine.jobs
    FOR EACH ROW WHEN (NEW.kind = 'audit' AND NEW.status IN ('succeeded','failed','cancelled'))
    EXECUTE FUNCTION engine.clear_audit_checkpoint_data();

INSERT INTO product.schema_migrations (version) VALUES ('0121_engine_audit_checkpoints.sql') ON CONFLICT DO NOTHING;
