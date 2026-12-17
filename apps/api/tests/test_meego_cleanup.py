"""Reclaim only the copies from the closed request, even when another uses the same attachment."""

from uuid import UUID, uuid4

import pytest
from product.meego_cleanup import cleanup

from apps.api.tests.test_meego import ITEM, FieldDefinitionHost, NativeSpace


def test_changed_materials_close_the_real_draft_even_if_its_creation_reply_was_lost(auth_store_factory, monkeypatch):
    with NativeSpace(auth_store_factory, monkeypatch) as space, space.seed._conn() as conn:
        space.configure()
        request = uuid4()
        space.submit(space.enter(space.supplier_key), str(request)).raise_for_status()
        create = space.api.create_audit_task

        def lose_reply(*args, **kwargs):
            create(*args, **kwargs)
            raise TimeoutError

        with monkeypatch.context() as patch:
            patch.setattr(space.api, "create_audit_task", lose_reply)
            space.prepare(until_matched=True)
        assert space.submission(str(request)) == ("preparing", None, None)
        space.host.files[0]["uid"] = "replacement"
        space.prepare()
        assert space.submission(str(request))[:2] == ("blocked", "meego_material_changed")
        assert space.charged() == (0, [])

        # A draft can be reclaimed after its daily task number has expired.
        [(draft,)] = conn.execute("UPDATE product.audit_drafts SET task_day=task_day-1 WHERE tenant_id=%s RETURNING id::text", (space.tenant_id,)).fetchall()
        conn.execute("UPDATE engine.jobs SET status='cancelled' WHERE kind='feishu_notification' AND status='queued' AND payload->>'task_id'=%s", (draft,))
        assert cleanup(conn, space.seed.objects, UUID(str(space.tenant_id)), request)["drafts"] == 1


def test_closed_submission_can_be_reclaimed_and_replayed_after_interrupted_object_deletion(auth_store_factory, monkeypatch):
    with NativeSpace(auth_store_factory, monkeypatch, feishu_trial_quota_overrides={FieldDefinitionHost().enterprise: 0}) as space, space.seed._conn() as conn:
        space.configure()
        supplier = space.enter(space.supplier_key)
        objects = space.seed.objects
        tenant = UUID(str(space.tenant_id))
        old, current = uuid4(), uuid4()
        command = space.submit_command(supplier, str(old))
        space.client.post(ITEM + "/submissions", headers=supplier, json=command).raise_for_status()
        with pytest.raises(ValueError, match="not_closed_unaccepted"):
            cleanup(conn, objects, tenant, old, apply=True)
        space.prepare()
        space.submit(supplier, str(current)).raise_for_status()
        space.prepare()
        old_draft = space.submission(str(old))[2]
        receipt = space.client.get(ITEM + f"/submissions/{old}", headers=supplier).raise_for_status().json()["submission"]
        assert receipt["state"] == "blocked" and receipt["required_points"] == 500
        with pytest.raises(ValueError, match="not_closed_unaccepted"):
            cleanup(conn, objects, uuid4(), old, apply=True)
        with pytest.raises(ValueError, match="number_still_current"):
            cleanup(conn, objects, tenant, old, apply=True)
        conn.execute("UPDATE product.audit_drafts SET task_day=task_day-1 WHERE id=%s", (old_draft,))
        conn.execute("UPDATE engine.jobs SET status='cancelled' WHERE kind='feishu_notification' AND status='queued' AND payload->>'task_id'=%s", (old_draft,))
        before = dict(objects.data)
        key, vid = conn.execute("SELECT v.object_key,v.id FROM product.draft_items i JOIN product.file_versions v ON v.id=i.file_version_id WHERE i.draft_id=%s", (old_draft,)).fetchone()
        assert cleanup(conn, objects, tenant, old)["files"] == 1
        assert before == objects.data and space.submission(str(old))[2] == old_draft
        current_draft = space.submission(str(current))[2]
        conn.execute("INSERT INTO product.draft_items (draft_id, file_version_id, role) VALUES (%s,%s,'reference')", (current_draft, vid))
        with pytest.raises(ValueError, match="referenced_input"):
            cleanup(conn, objects, tenant, old, apply=True)
        assert objects.data == before
        conn.execute("DELETE FROM product.draft_items WHERE draft_id=%s AND file_version_id=%s", (current_draft, vid))

        def lost_reply(k):
            objects.data.pop(k)
            raise TimeoutError

        monkeypatch.setattr(objects, "delete", lost_reply)
        with pytest.raises(TimeoutError):
            cleanup(conn, objects, tenant, old, apply=True)
        assert conn.execute("SELECT status FROM product.file_versions WHERE id=%s", (vid,)).fetchone() != ("ready",)
        assert cleanup(conn, objects, tenant, old, apply=True)["files"] == 1
        assert not any(cleanup(conn, objects, tenant, old, apply=True).values())
        before.pop(key)
        assert objects.data == before
        assert not conn.execute("SELECT 1 FROM product.file_versions WHERE id=%s", (vid,)).fetchone()
        assert not conn.execute("SELECT 1 FROM product.audit_drafts WHERE id=%s", (old_draft,)).fetchone()
        assert space.client.post(ITEM + "/submissions", headers=supplier, json=command).raise_for_status().json()["submission"] == receipt
        assert space.submission(str(current))[0] == "blocked"
        assert space.charged() == (0, [])


def test_reclaim_before_a_draft_exists_keeps_blocked_receipt_and_respects_file_visibility(auth_store_factory, monkeypatch):
    with NativeSpace(auth_store_factory, monkeypatch) as space, space.seed._conn() as conn:
        space.configure()
        supplier = space.enter(space.supplier_key)
        request = uuid4()
        space.contents[space.host.files[0]["uid"]] = b"invalid workbook"
        objects = space.seed.objects
        before = dict(objects.data)
        command = space.submit_command(supplier, str(request))
        space.client.post(ITEM + "/submissions", headers=supplier, json=command).raise_for_status()
        space.prepare()
        receipt = space.client.get(ITEM + f"/submissions/{request}", headers=supplier).raise_for_status().json()["submission"]
        assert receipt["state"] == "blocked" and receipt["reason_code"] == "file_not_auditable"
        assert space.submission(str(request))[2] is None and objects.data != before
        cleanup(conn, objects, UUID(str(space.tenant_id)), request, apply=True)
        assert objects.data == before
        assert space.client.post(ITEM + "/submissions", headers=supplier, json=command).raise_for_status().json()["submission"] == receipt
        assert space.client.get(ITEM + "/summary", headers=supplier).raise_for_status().json()["submission"] == receipt
        space.host.hidden[space.supplier_key] = {"field_files"}
        hidden = space.client.get(ITEM + f"/submissions/{request}", headers=supplier).raise_for_status().json()["submission"]
        assert hidden["reason"] != receipt["reason"] and space.host.files[0]["name"] not in hidden["reason"]
        assert space.charged() == (0, [])
