"""Feishu Project retains one public sequence across scopes and payer changes."""

from uuid import uuid4

import psycopg
import pytest
from product.db import connect
from psycopg.types.json import Jsonb


def test_preparations_conflict_only_with_the_same_valid_scope(schema_database):
    with connect(schema_database, "migrator") as conn:
        tenant, user = uuid4(), uuid4()
        conn.execute("INSERT INTO product.tenants (id,provider,external_key,display_name) VALUES (%s,'feishu',%s,'Test')", (tenant, str(tenant)))
        conn.execute("INSERT INTO product.users (id) VALUES (%s)", (user,))

        def prepare(scope):
            conn.execute(
                """INSERT INTO product.meego_submissions (id,tenant_id,submitted_by,plugin_id,meego_tenant_key,user_key,object_ref,state,contract)
                   VALUES (gen_random_uuid(),%s,%s,'plugin','company','user','project/part/1','preparing',%s)""",
                (tenant, user, Jsonb({"scope": scope}) if scope is not None else None),
            )

        supplier = {"kind": "node", "template_id": "template", "node_id": "supplier"}
        prepare(supplier)
        prepare(dict(supplier, node_id="internal"))
        with pytest.raises(psycopg.errors.UniqueViolation):
            prepare(supplier)
        for invalid in (None, {}, dict(supplier, node_id=""), dict(supplier, extra="another")):
            with pytest.raises(psycopg.errors.CheckViolation):
                prepare(invalid)


def test_upgrade_verifies_delivered_numbers_and_keeps_them_across_payers(schema_tools):
    schema = schema_tools
    schema.require_postgres()
    database = "ppap_schema_numbers_" + uuid4().hex[:8]
    admin = (schema.bootstrap_user(), schema.bootstrap_password(), "postgres", "-c")
    migration = schema.MIGRATIONS / "0127_meego_scoped_acceptance.sql"

    def run(*args):
        return schema.psql(schema.migrator_user(), schema.migrator_password(), database, *args)

    schema.require(schema.psql(*admin, f"CREATE DATABASE {database} OWNER {schema.migrator_user()}"), "create test database")
    try:
        earlier = [arg for path in schema.migration_files() if path < migration for arg in ("-f", str(path))]
        schema.require(run(*earlier), "create previous schema")
        seed = """
            DO $$
            DECLARE payer uuid; author uuid; draft uuid; audit uuid;
            BEGIN
                FOR n IN 1..5 LOOP
                    IF n <= 2 THEN
                        payer := gen_random_uuid();
                        INSERT INTO product.tenants (id,provider,external_key,display_name) VALUES (payer,'feishu',payer::text,'Test');
                    END IF;
                    author := gen_random_uuid(); draft := gen_random_uuid(); audit := gen_random_uuid();
                    INSERT INTO product.users (id) VALUES (author);
                    INSERT INTO product.resources (id,tenant_id,kind) VALUES (draft,payer,'audit_draft'), (audit,payer,'audit_round');
                    INSERT INTO product.audit_drafts (id,tenant_id,created_by,status) VALUES (draft,payer,author,'accepted');
                    INSERT INTO product.audit_rounds (id,tenant_id,created_by,source_draft_id,idempotency_key,request_fingerprint,execution,result_attempt,created_at)
                        VALUES (audit,payer,author,draft,n::text,'fingerprint','completed',1,now() + n * interval '1 minute');
                    IF n > 2 THEN
                        INSERT INTO product.round_writeback_targets VALUES (audit,CASE WHEN n < 5 THEN 'meego' ELSE 'other' END,'work_item','project/part/2');
                        CONTINUE;
                    END IF;
                    INSERT INTO product.round_writeback_targets VALUES (audit,'meego','work_item','project/part/1');
                    INSERT INTO product.meego_submissions
                        (id,tenant_id,draft_id,submitted_by,plugin_id,meego_tenant_key,user_key,object_ref,input_revision,
                         confirmation_basis_digest,target_count,state,round_id,closed_at)
                        VALUES (gen_random_uuid(),payer,draft,author,'plugin','company','user','project/part/1',1,'basis',1,'accepted',audit,now());
                    INSERT INTO engine.jobs (id,tenant_id,kind,payload,status)
                        VALUES (gen_random_uuid(),payer,'meego_writeback',jsonb_build_object('round_id',audit,'opinion',jsonb_build_object('number',n)),'succeeded');
                    INSERT INTO engine.jobs (id,tenant_id,audit_round_id,kind,payload,status)
                        VALUES (gen_random_uuid(),payer,audit,'package_report_pdf','{"package_input":{"round_number":1}}','succeeded');
                END LOOP;
            END $$;
        """
        schema.require(run("-c", seed), "seed work item under two payers")
        refused = run("-f", str(migration))
        assert refused.returncode != 0 and b"Reconcile conflicting Feishu Project round numbers" in refused.stderr
        schema.require(
            run(
                "-c",
                """UPDATE engine.jobs SET payload = '{"package_input":{"round_number":2}}' WHERE kind='package_report_pdf'
                         AND audit_round_id=(SELECT id FROM product.audit_rounds WHERE idempotency_key='2')""",
            ),
            "reconcile the conflicting test receipt",
        )
        schema.require(run("-f", str(migration), "-f", str(migration)), "migrate and replay")
        result = run(
            "-Atc",
            """SELECT w.display_number, s.round_id IS NOT NULL FROM product.round_writeback_targets w
               JOIN product.audit_rounds r ON r.id=w.round_id LEFT JOIN product.meego_submissions s ON s.round_id=w.round_id ORDER BY r.created_at""",
        )
        schema.require(result, "read permanent numbers")
        assert result.stdout.splitlines() == [b"1|t", b"2|t", b"1|f", b"2|f", b"|f"]
    finally:
        schema.require(schema.psql(*admin, f"DROP DATABASE {database} WITH (FORCE)"), "drop test database")
