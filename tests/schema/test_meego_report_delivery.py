"""Removing native PDF copies must not change the accepted audit or its downloadable reports."""

from uuid import uuid4

from product.db import connect
from psycopg.types.json import Jsonb


def test_native_report_delivery_requires_reconciliation_and_preserves_audit(schema_database, schema_tools):
    migration = schema_tools.MIGRATIONS / "0125_meego_report_delivery.sql"

    def apply():
        return schema_tools.psql(schema_tools.migrator_user(), schema_tools.migrator_password(), schema_database.pg_database, "-f", str(migration))

    tenant, user, draft, audit, upload = (uuid4() for _ in range(5))
    outputs = {"checks": "checks", "opinion": "opinion", "conclusion": {"field_key": "decision"}, "feedback": {"report": "note"}}
    old = {**outputs, "report": "native_pdf"}
    contract = {"scope": {"kind": "work_item"}, "revision": 2, "outputs": old}
    materials = [{"uid": "original", "field_key": "report"}]
    delivery = {"revision": 4, "confirmed_by": str(user), "outputs": old}
    result = {
        "phase": "result",
        "round_id": str(audit),
        "sheet": {"checks": [{"number": "1-S1"}]},
        "steps": {"checks": {"digest": "verified"}},
        "delivery": delivery,
        "pending_delivery": None,
    }

    pending = {**result, "steps": {"checks": {"digest": "verified", "notice_field": "checks"}}}
    with connect(schema_database, "migrator") as conn:
        # This data-only migration runs against a disposable clone of the application schema.
        conn.execute("DELETE FROM product.schema_migrations WHERE version=%s", (migration.name,))
        conn.execute("INSERT INTO product.tenants (id,provider,external_key,display_name) VALUES (%s,'feishu',%s,'Test')", (tenant, str(tenant)))
        conn.execute("INSERT INTO product.users (id) VALUES (%s)", (user,))
        conn.execute("INSERT INTO product.resources (id,tenant_id,kind) VALUES (%s,%s,'audit_draft'),(%s,%s,'audit_round')", (draft, tenant, audit, tenant))
        conn.execute("INSERT INTO product.audit_drafts (id,tenant_id,created_by,status) VALUES (%s,%s,%s,'accepted')", (draft, tenant, user))
        conn.execute(
            """INSERT INTO product.audit_rounds (id,tenant_id,created_by,source_draft_id,idempotency_key,request_fingerprint,execution,result_attempt)
               VALUES (%s,%s,%s,%s,'audit','fingerprint','completed',1)""",
            (audit, tenant, user, draft),
        )
        conn.execute(
            """INSERT INTO product.meego_space_settings (tenant_id,plugin_id,meego_tenant_key,project_key,work_item_type_key,customer,updated_by,revision,enabled,outputs)
               VALUES (%s,'plugin','company','project','part','uaes',%s,4,true,%s), (%s,'plugin','company','project','other','uaes',%s,7,true,%s)""",
            (tenant, user, Jsonb(old), tenant, user, Jsonb(outputs)),
        )
        conn.execute(
            """INSERT INTO product.meego_submissions (id,tenant_id,draft_id,submitted_by,plugin_id,meego_tenant_key,user_key,object_ref,
                   input_revision,confirmation_basis_digest,target_count,state,round_id,closed_at,contract,materials)
               VALUES (gen_random_uuid(),%s,%s,%s,'plugin','company','user','project/part/1',1,'basis',1,'accepted',%s,now(),%s,%s)""",
            (tenant, draft, user, audit, Jsonb(contract), Jsonb(materials)),
        )
        conn.execute(
            """INSERT INTO engine.jobs (id,tenant_id,kind,payload,status)
               VALUES (%s,%s,'meego_writeback','{"phase":"report"}','leased'),
                      (gen_random_uuid(),%s,'meego_writeback',%s,'succeeded'),
                      (gen_random_uuid(),%s,'package_report_pdf','{"task_id":"package"}','succeeded'),
                      (gen_random_uuid(),%s,'report_pdf','{"task_id":"file"}','succeeded')""",
            (upload, tenant, tenant, Jsonb(pending), tenant, tenant),
        )
        conn.execute("INSERT INTO engine.attempts (id,job_id,attempt,worker_id) VALUES (gen_random_uuid(),%s,1,'api')", (upload,))
        assert apply().returncode != 0
        # Even an unknown upload outcome (no UID yet) can mean a real attachment exists.
        conn.execute("""UPDATE engine.jobs SET status='queued',payload=payload || '{"attachment":{"name":"audit.pdf"}}' WHERE id=%s""", (upload,))
        assert apply().returncode != 0
        assert conn.execute("SELECT outputs FROM product.meego_space_settings WHERE tenant_id=%s AND work_item_type_key='part'", (tenant,)).fetchone() == (old,)
        assert conn.execute("SELECT count(*) FROM engine.attempts WHERE job_id=%s", (upload,)).fetchone() == (1,)

        conn.execute("""UPDATE engine.jobs SET payload=payload || '{"attachment":null}' WHERE id=%s""", (upload,))
        schema_tools.require(apply(), "retire reconciled deliveries")
        schema_tools.require(apply(), "re-apply")
        assert conn.execute("SELECT revision,outputs FROM product.meego_space_settings WHERE tenant_id=%s ORDER BY revision", (tenant,)).fetchall() == [(5, outputs), (7, outputs)]
        assert conn.execute("SELECT round_id,confirmation_basis_digest,materials,contract FROM product.meego_submissions WHERE tenant_id=%s", (tenant,)).fetchone() == (
            audit,
            "basis",
            materials,
            {**contract, "outputs": outputs},
        )
        jobs = conn.execute("SELECT kind,status,payload FROM engine.jobs WHERE tenant_id=%s ORDER BY kind", (tenant,)).fetchall()
        assert jobs == [
            ("meego_writeback", "succeeded", {**result, "delivery": {**delivery, "outputs": outputs}}),
            ("package_report_pdf", "succeeded", {"task_id": "package"}),
            ("report_pdf", "succeeded", {"task_id": "file"}),
        ]
