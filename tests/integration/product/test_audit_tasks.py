"""Recognition tasks survive browser loss without accepting or charging an audit."""

import io
import json
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
import pytest
from api import create_app
from api import web_contract as wc
from documents.ai import AIResult
from fastapi.testclient import TestClient
from openpyxl import Workbook
from product import build_product_store
from product.feishu import UserTokens
from product.fixtures import TENANT_B, USER_CAROL
from product.identity import SESSION_COOKIE, Principal
from product.settings import Settings
from product.store.store import AuthStore
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter
from worker import process_claimed, run_core_round

# Uploaded rules in this module stand for rules with a generated program.


@pytest.fixture
def task_system(auth_store_factory, core_system):
    settings = Settings(usage_charge_enabled=False, git_sha="a" * 40)
    store = auth_store_factory(settings)
    store.seed_isolated_dev()
    core_system.install(store)
    worker = build_product_store(settings, objects=store.objects, role="worker")
    api = build_product_store(settings, objects=store.objects, role="api")
    client = TestClient(create_app(settings, auth_store=api))
    assert client.post("/isolated-dev/sessions", json={"subject": "alice"}).status_code == 200
    yield client, worker
    client.close()


def rounds_of(store, client):
    """The rounds the client's signed-in enterprise has, read back with the API's database role."""
    api = build_product_store(store.settings, objects=store.objects, role="api")
    return api.list_rounds(api.load_session(client.cookies.get(SESSION_COOKIE)).principal)


def usage_of(store, client):
    """The usage events the client's signed-in enterprise has, read back with the API's database role."""
    api = build_product_store(store.settings, objects=store.objects, role="api")
    return api.list_usage_events(api.load_session(client.cookies.get(SESSION_COOKIE)).principal)


def checked_file(client, worker, name="控制计划.xlsx", document_type="控制计划", *, content=None):
    if content is None:
        stream = io.BytesIO()
        book = Workbook()
        book.active.append([document_type, "测试客户", "零件号 P-1"])
        # Each upload is its own file; identical content is rejected as a duplicate.
        book.properties.identifier = str(uuid.uuid4())
        book.save(stream)
        book.close()
        content = stream.getvalue()
    version = client.post("/files", json={"original_filename": name, "byte_size": len(content)}).json()
    path = f"/files/{version['file_id']}/versions/{version['id']}"
    assert client.put(path + "/blob", content=content).status_code == 200
    assert client.post(path + "/finalize").status_code == 200
    validation_id = str(uuid.uuid4())
    assert client.post("/file-validations", json={"request_id": validation_id, "source_file_id": version["file_id"], "source_file_version_id": version["id"]}).status_code == 202
    process_claimed(worker, worker.claim_job("file-validation"), "file-validation")
    return {"file_version_id": version["id"], "validation_id": validation_id, "selection": "selected", "removal_reason": None}


def finish_package_report(worker, name="package-report"):
    """Make the round's package report (#385): it is queued after the round's file reports, and the task ends with it."""
    job = worker.claim_job(name)
    assert job is not None and job.kind == "package_report_pdf", job
    process_claimed(worker, job, name)


def finish_reports(worker, name):
    """Make every report the round's end queued: each file's, then the package report."""
    kinds = []
    while (job := worker.claim_job(name)) is not None:
        kinds.append(job.kind)
        process_claimed(worker, job, name)
    assert kinds[-1:] == ["package_report_pdf"] and set(kinds[:-1]) <= {"report_pdf"}, kinds
    return kinds


def confirmation_command(client, path, expected_revision):
    """Read the displayed basis once; reuse this command for retries."""
    response = client.get(path)
    assert response.status_code == 200, response.text
    task = response.json()
    assert task["state"] == "pending_confirm"
    assert task["input_revision"] == expected_revision
    digest = task["confirmation_basis_digest"]
    assert isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
    return {"request_id": str(uuid.uuid4()), "expected_revision": expected_revision, "expected_confirmation_basis_digest": digest}


def upload_preparation(files=()):
    return {"version": 1, "customer_preference": "理想", "predecessor_id": None, "uploads": [], "files": list(files)}


def test_preparation_writeback_target_uses_the_same_revision_and_promotion_lock(task_system):
    client, worker = task_system
    file = checked_file(client, worker)
    preparation = upload_preparation([file])
    draft_id = str(uuid.uuid4())
    assert client.post("/drafts", json={"request_id": draft_id, "upload_preparation": preparation}).status_code == 201
    path = f"/drafts/{draft_id}"
    targets = [{"provider": "feishu", "object_kind": "docx", "object_ref": "document-" + suffix} for suffix in ("a", "b", "c")]

    def stored_target():
        api = build_product_store(worker.settings, objects=worker.objects, role="api")
        with api._conn() as conn:
            return api.draft_writeback(conn, draft_id)

    def save(target, revision):
        return client.put(path, json={"expected_revision": revision, "upload_preparation": preparation, "writeback_target": target})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda target: save(target, 0), targets[:2]))
    assert sorted(response.status_code for response in results) == [200, 409]
    winner = targets[next(index for index, response in enumerate(results) if response.status_code == 200)]
    assert stored_target() == winner
    assert client.get(path).json()["preparation_revision"] == 1
    request = {"request_id": str(uuid.uuid4()), "source_draft_id": draft_id, "expected_draft_revision": 1, "customer_preference": "理想", "files": [file]}
    with ThreadPoolExecutor(max_workers=2) as pool:
        saving = pool.submit(save, targets[2], 1)
        promoting = pool.submit(client.post, "/audit-tasks", json=request)
        saved, promoted = saving.result(), promoting.result()
    assert sorted([saved.status_code, promoted.status_code]) in ([200, 409], [202, 409])
    if saved.status_code == 200:
        winner = targets[2]
        assert promoted.json()["error"] == "draft_revision_conflict"
        request = {**request, "request_id": str(uuid.uuid4()), "expected_draft_revision": 2}
        promoted = client.post("/audit-tasks", json=request)
    else:
        assert saved.json()["error"] == "task_input_locked"
    assert promoted.status_code == 202 and promoted.json()["id"] == draft_id
    assert promoted.json()["round_id"] is None
    assert stored_target() == winner
    assert save(targets[0], 2).json()["error"] == "task_input_locked"
    assert client.post("/audit-tasks", json=request).status_code == 202
    assert stored_target() == winner
    assert usage_of(worker, client) == []


def test_writeback_target_given_at_creation_is_fixed_with_the_first_inputs(task_system):
    client, worker = task_system
    file = checked_file(client, worker)
    target = {"provider": "feishu", "object_kind": "docx", "object_ref": "document-at-creation"}
    request = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file], "writeback_target": target}
    created = client.post("/audit-tasks", json=request)
    assert created.status_code == 202, created.text
    task_id = created.json()["id"]
    api = build_product_store(worker.settings, objects=worker.objects, role="api")
    with api._conn() as conn:
        assert api.draft_writeback(conn, task_id) == target
    # The same request replays; another target under the same request is a different request.
    assert client.post("/audit-tasks", json=request).json()["id"] == task_id
    assert client.post("/audit-tasks", json={**request, "writeback_target": {**target, "object_ref": "other"}}).json()["error"] == "idempotency_conflict"
    # Revising the inputs keeps the target it was created with; a new one is refused.
    revision = {"request_id": str(uuid.uuid4()), "task_id": task_id, "expected_revision": 0, "customer_preference": "理想", "files": [file]}
    assert client.post("/audit-tasks", json={**revision, "writeback_target": {**target, "object_ref": "other"}}).json()["error"] == "writeback_target_conflict"
    with api._conn() as conn:
        assert api.draft_writeback(conn, task_id) == target


def test_unknown_native_upload_is_a_draft_not_a_task_and_survives_a_new_client(task_system):
    client, worker = task_system
    draft_id, upload_id = str(uuid.uuid4()), str(uuid.uuid4())
    preparation = upload_preparation()
    empty = client.post("/drafts", json={"request_id": str(uuid.uuid4()), "upload_preparation": preparation})
    assert empty.status_code == 201
    preparation["uploads"] = [{"request_id": upload_id, "kind": "local", "name": "上传结果未知.xlsx", "byte_size": 16, "sha256": "a" * 64, "removed": False}]
    body = {"request_id": draft_id, "upload_preparation": preparation}
    created = client.post("/drafts", json=body)
    assert created.status_code == 201, created.text
    saved = created.json()
    assert saved["items"] == [] and saved["task_id"] is None and saved["preparation_revision"] == 0
    assert client.post("/drafts", json=body).json() == saved
    assert saved["case_context"] == {}
    assert client.get("/audit-tasks").json()["tasks"] == []
    assert rounds_of(worker, client) == []
    assert usage_of(worker, client) == []
    assert worker.claim_job("no-recognition-before-start") is None
    # A fresh HTTP client/session can read the original unknown request by its id without
    # transmitting bytes or inventing an upload/Task result.
    api = build_product_store(worker.settings, objects=worker.objects, role="api")
    restored = TestClient(create_app(worker.settings, auth_store=api))
    try:
        assert restored.post("/isolated-dev/sessions", json={"subject": "alice"}).status_code == 200
        assert restored.get(f"/drafts/{draft_id}").json() == saved
        receipt = restored.get(f"/file-uploads/{upload_id}").json()
        assert receipt["state"] == "unknown" and receipt["file"] is None and not receipt["retry_allowed"]
        read = restored.get(f"/audit-tasks/{draft_id}/recognitions/{str(uuid.uuid4())}")
        assert read.status_code == 200 and read.json()["state"] == "unknown" and read.json()["task"] is None
    finally:
        restored.close()


def test_native_preparation_saves_ready_selection_and_removal_with_compare_and_swap(task_system):
    client, worker = task_system
    first, second = checked_file(client, worker), checked_file(client, worker, "第二份控制计划.xlsx")
    preparation = upload_preparation([first, second])
    upload = {"request_id": str(uuid.uuid4()), "kind": "local", "name": "未读到回执.xlsx", "byte_size": 16, "sha256": "a" * 64, "removed": False}
    preparation["uploads"] = [upload]
    created = client.post("/drafts", json={"request_id": str(uuid.uuid4()), "upload_preparation": preparation}).json()
    path = f"/drafts/{created['id']}"
    choices = [
        {**preparation, "files": [{**first, "selection": "removed", "removal_reason": "用户移除"}, second], "uploads": [{**upload, "removed": True}]},
        {**preparation, "files": [first, {**second, "selection": "unselected"}]},
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda value: client.put(path, json={"expected_revision": 0, "upload_preparation": value}), choices))
    assert sorted(reply.status_code for reply in replies) == [200, 409]
    saved = next(reply.json() for reply in replies if reply.status_code == 200)
    assert saved["preparation_revision"] == 1
    assert {row["file_version_id"] for row in saved["items"]} == {first["file_version_id"], second["file_version_id"]}
    assert saved["upload_preparation"] in choices
    assert client.get(path).json() == saved
    for invalid in ({**saved["upload_preparation"], "uploads": []}, {**saved["upload_preparation"], "files": [first]}):
        reply = client.put(path, json={"expected_revision": 1, "upload_preparation": invalid})
        assert reply.status_code == 409 and reply.json()["error"] == "upload_preparation_identity_conflict"
    assert client.get(path).json() == saved
    assert client.put(path, json={"items": []}).status_code == 400
    assert rounds_of(worker, client) == []
    assert worker.claim_job("still-not-a-task") is None


def test_mixed_draft_recognizes_valid_file_but_requires_exclusion_before_admission(task_system, released_control_plan):
    import fitz

    client, worker = task_system
    good = checked_file(client, worker)
    bad = {"request_id": str(uuid.uuid4()), "kind": "local", "name": "bad.rar", "removed": False, "byte_size": 8, "failure_stage": "selection", "reason": "请先解压"}
    preparation = {**upload_preparation([good]), "uploads": [bad]}
    draft_id = str(uuid.uuid4())
    path = f"/drafts/{draft_id}"
    assert client.post("/drafts", json={"request_id": draft_id, "upload_preparation": preparation}).status_code == 201
    for _ in range(2):
        response = client.post(path + "/recognition?revision=0")
        assert response.status_code == 202 and response.json()[0]["state"] == "matching"
    process_claimed(worker, worker.claim_job("draft"), "draft", rule_ai=MetadataAI())
    assert worker.claim_job("draft") is None
    saved = client.get(path).json()
    assert saved["matches"][0]["state"] == "matched"
    assert not rounds_of(worker, client) and not usage_of(worker, client)
    body = {"request_id": str(uuid.uuid4()), "source_draft_id": draft_id, "expected_draft_revision": 0, "customer_preference": "理想", "files": [good]}
    assert client.post("/audit-tasks", json=body).status_code == 409
    bad["removed"] = True
    updated = client.put(path, json={"expected_revision": 0, "upload_preparation": preparation}).json()
    assert updated["matches"] == saved["matches"]
    assert client.post(path + "/recognition?revision=0").status_code == 409
    body["expected_draft_revision"] = 1
    assert client.post("/audit-tasks", json=body).status_code == 202

    def no_repeat(*args, **kwargs):
        pytest.fail("unchanged file was analyzed again")

    process_claimed(worker, worker.claim_job("promote"), "promote", rule_ai=no_repeat)
    task_path = f"/audit-tasks/{draft_id}"
    late = {**bad, "request_id": str(uuid.uuid4()), "name": "more.zip", "removed": False}
    revise = {"request_id": str(uuid.uuid4()), "task_id": draft_id, "expected_revision": 0, "customer_preference": "理想", "files": [good], "added_uploads": [late]}
    assert client.post("/audit-tasks", json=revise).status_code == 409
    stale = confirmation_command(client, task_path, 0)
    change = {**upload_preparation([good]), "uploads": [late]}
    save = {"task_revision": 0, "expected_revision": 0, "upload_preparation": change}
    assert client.put(path, json=save).status_code == 200
    restored = client.get(path).json()
    assert restored["task_id"] == draft_id and restored["task_revision"] == 0
    assert restored["preparation_revision"] == 1 and restored["upload_preparation"] == change
    assert client.put(path, json=save).status_code == 409
    pending = client.get(task_path).json()
    assert pending["pending_upload_revision"] == 1 and pending["confirmation_basis_digest"] is None
    assert client.post(task_path + "/confirm", json=stale).status_code == 409
    assert client.get(task_path, params={"request_id": stale["request_id"]}).json()["acceptance"]["state"] == "rejected"
    for suffix in ("/precheck", "/precheck/report"):
        assert client.get(task_path + suffix).status_code == 409
    assert not rounds_of(worker, client) and not usage_of(worker, client)
    del revise["added_uploads"]
    assert client.post("/audit-tasks", json=revise).status_code == 409
    revise["expected_upload_revision"] = 1
    assert client.post("/audit-tasks", json=revise).status_code == 409
    late["removed"] = True
    assert client.put(path, json={**save, "expected_revision": 1}).status_code == 200
    assert client.post("/audit-tasks", json=revise).status_code == 409
    revise["expected_upload_revision"] = 2
    for _ in range(2):
        assert client.post("/audit-tasks", json=revise).status_code == 202
    assert client.put(path, json={**save, "expected_revision": 2}).status_code == 409
    assert client.get(path).json()["preparation_revision"] is None
    process_claimed(worker, worker.claim_job("revise"), "revise", rule_ai=no_repeat)
    command = confirmation_command(client, task_path, 1)
    worker.settings.feishu_free_trial_quota_points = 500
    charged, http, _calls = billing_client(worker, {"enabled": True, "user_quota": 0, "ai_package_purchased": False})
    try:
        for _ in range(2):
            assert charged.post(task_path + "/confirm", json=command).status_code == 201
    finally:
        charged.close()
        http.close()
    assert len(rounds_of(worker, client)) == 1
    process_claimed(worker, worker.claim_job("mixed-audit"), "mixed-audit")
    finish_reports(worker, "mixed-report")
    task = client.get(task_path).json()
    assert task["excluded_transfers"] == [{"name": item["name"], "request_id": item["request_id"], "reason": "请先解压", "stage": "selection"} for item in (bad, late)]
    assert len(task["files"]) == 1
    audit = task["files"][0]["audit"]
    report = audit["report"]
    params = {"round_id": task["round_id"], "file_version_id": good["file_version_id"], "result_attempt": audit["result_attempt"], "artifact_id": report["artifact"]["artifact_id"]}
    pdf = client.get(task_path + f"/reports/{report['report_id']}/pdf", params=params)
    with fitz.open(stream=pdf.content, filetype="pdf") as doc:
        text = "".join("".join(page.get_text().split()) for page in doc)
    assert "bad.rar" in text and "more.zip" in text and "请先解压" in text and "控制计划.xlsx" in text
    package = task["package_report"]
    params = {"round_id": task["round_id"], "scope": "package", "result_attempt": audit["result_attempt"], "artifact_id": package["artifact"]["artifact_id"]}
    pdf = client.get(task_path + f"/reports/{package['report_id']}/pdf", params=params)
    with fitz.open(stream=pdf.content, filetype="pdf") as doc:
        text = "".join("".join(page.get_text().split()) for page in doc)
    assert "送审1份" in text and "未送审的文件：2份（未传输2份）" in text
    assert "bad.rar未传输请先解压" in text and "more.zip未传输请先解压" in text
    assert [(row["file_version_id"], row["consumed_points"]) for row in usage_of(worker, client)] == [(good["file_version_id"], 500)]


def test_native_preparation_promotes_the_same_draft_once_and_late_writes_cannot_replace_it(task_system):
    client, worker = task_system
    file = checked_file(client, worker)
    preparation = upload_preparation([file])
    draft_id, request_id = str(uuid.uuid4()), str(uuid.uuid4())
    assert client.post("/drafts", json={"request_id": draft_id, "upload_preparation": preparation}).status_code == 201
    body = {"request_id": request_id, "source_draft_id": draft_id, "expected_draft_revision": 0, "customer_preference": "理想", "files": [file]}
    assert client.post("/audit-tasks", json={**body, "files": [{**file, "selection": "unselected"}, file]}).status_code == 409
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: client.post("/audit-tasks", json=body), range(2)))
    assert [reply.status_code for reply in replies] == [202, 202]
    assert replies[0].json() == replies[1].json()
    task = replies[0].json()
    assert task["id"] == draft_id and task["recognition_request_id"] == request_id and task["input_revision"] == 0
    assert task["round_id"] is None
    draft = client.get(f"/drafts/{draft_id}").json()
    assert draft["task_id"] == draft_id and draft["preparation_revision"] is None
    assert draft["upload_preparation"] == preparation
    assert [row["id"] for row in client.get("/audit-tasks").json()["tasks"]] == [draft_id]
    for old_body in ({"items": []}, {"expected_revision": 0, "upload_preparation": preparation}):
        assert client.put(f"/drafts/{draft_id}", json=old_body).json() == {"error": "task_input_locked"}
    assert client.post("/audit-tasks", json={**body, "request_id": str(uuid.uuid4())}).status_code == 409
    read = client.get(f"/audit-tasks/{draft_id}/recognitions/{request_id}").json()
    assert read["state"] == "accepted" and read["task"]["id"] == draft_id and read["input_revision"] == 0
    assert client.get(f"/audit-tasks/{draft_id}/recognitions/{draft_id}").json()["state"] == "unknown"
    assert client.get(f"/audit-tasks/{draft_id}/recognitions/{str(uuid.uuid4())}").json()["state"] == "unknown"
    job = worker.claim_job("one-recognition")
    assert job.kind == "file_analysis" and job.id == request_id and job.payload["task_id"] == draft_id
    assert worker.claim_job("no-duplicate-recognition") is None
    assert rounds_of(worker, client) == [] and usage_of(worker, client) == []


def test_native_preparation_save_and_promotion_have_one_revision_winner(task_system):
    client, worker = task_system
    file = checked_file(client, worker)
    preparation = upload_preparation([file])
    draft_id = str(uuid.uuid4())
    assert client.post("/drafts", json={"request_id": draft_id, "upload_preparation": preparation}).status_code == 201
    request = {"request_id": str(uuid.uuid4()), "source_draft_id": draft_id, "expected_draft_revision": 0, "customer_preference": "理想", "files": [file]}
    with ThreadPoolExecutor(max_workers=2) as pool:
        save = pool.submit(client.put, f"/drafts/{draft_id}", json={"expected_revision": 0, "upload_preparation": preparation})
        promote = pool.submit(client.post, "/audit-tasks", json=request)
        outcomes = save.result(), promote.result()
    assert tuple(response.status_code for response in outcomes) in {(200, 409), (409, 202)}
    restored = client.get(f"/drafts/{draft_id}").json()
    if outcomes[0].status_code == 200:
        assert restored["task_id"] is None and restored["preparation_revision"] == 1
        assert client.get("/audit-tasks").json()["tasks"] == []
    else:
        assert restored["task_id"] == draft_id
        assert len(client.get("/audit-tasks").json()["tasks"]) == 1
    assert rounds_of(worker, client) == []


def test_native_preparation_saved_removal_reason_matches_the_recognition_normalization(task_system):
    client, worker = task_system
    selected, excluded = checked_file(client, worker), checked_file(client, worker, "本次移除.xlsx")
    preparation = upload_preparation([selected, {**excluded, "selection": "unselected"}])
    draft_id = str(uuid.uuid4())
    assert client.post("/drafts", json={"request_id": draft_id, "upload_preparation": preparation}).status_code == 201
    removed = {**excluded, "selection": "removed", "removal_reason": " 用户移除 \t"}
    requested = {**preparation, "files": [selected, removed]}
    saved = client.put(f"/drafts/{draft_id}", json={"expected_revision": 0, "upload_preparation": requested})
    assert saved.status_code == 200, saved.text
    assert saved.json()["upload_preparation"]["files"][1]["removal_reason"] == "用户移除"
    assert client.get(f"/drafts/{draft_id}").json() == saved.json()
    body = {"request_id": str(uuid.uuid4()), "source_draft_id": draft_id, "expected_draft_revision": 1, "customer_preference": "理想", "files": requested["files"]}
    promoted = client.post("/audit-tasks", json=body)
    assert promoted.status_code == 202, promoted.text
    task = promoted.json()
    assert task["id"] == draft_id and task["input_revision"] == 0 and task["round_id"] is None
    by_file = {row["file"]["id"]: row for row in task["files"]}
    assert by_file[excluded["file_version_id"]]["selection"] == "removed"
    assert by_file[excluded["file_version_id"]]["removal_reason"] == "用户移除"
    assert by_file[selected["file_version_id"]]["selection"] == "selected"
    assert client.post("/audit-tasks", json=body).json() == task
    assert rounds_of(worker, client) == [] and usage_of(worker, client) == []


@pytest.mark.parametrize("subject", ["bob", "carol"])
def test_native_preparation_does_not_expand_creator_or_tenant_access(task_system, subject):
    client, worker = task_system
    preparation = upload_preparation([checked_file(client, worker)])
    draft_id = str(uuid.uuid4())
    assert client.post("/drafts", json={"request_id": draft_id, "upload_preparation": preparation}).status_code == 201
    # An upload batch not yet promoted to a task stays its creator's; no other member borrows or promotes it.
    assert client.post("/isolated-dev/sessions", json={"subject": subject}).status_code == 200
    assert client.get(f"/drafts/{draft_id}").status_code == 403
    assert client.put(f"/drafts/{draft_id}", json={"expected_revision": 0, "upload_preparation": preparation}).status_code == 403
    request = {"request_id": str(uuid.uuid4()), "source_draft_id": draft_id, "expected_draft_revision": 0, "customer_preference": "理想", "files": preparation["files"]}
    assert client.post("/audit-tasks", json=request).status_code == 403
    assert client.get(f"/audit-tasks/{draft_id}/recognitions/{request['request_id']}").status_code == 403


def assert_task_summary(summary, task):
    expected = {key: task[key] for key in ("id", "number", "state", "input_revision", "created_at", "round_id", "completion_reason")}
    expected["files"] = [{"file": row["file"], "selection": row["selection"]} for row in task["files"]]
    assert {key: summary[key] for key in expected} == expected
    if task["round_id"]:
        assert summary["execution"] in {"queued", "running", "completed", "failed"}
        assert summary["execution"] == task["execution"]
        assert summary["has_execution_error"] == task["has_execution_error"]
        assert all(value >= 0 for value in summary["result_counts"].values())
        assert summary["reviewed_count"] >= 0
    # Both projections observe input, execution and optional manual-review activity.
    assert datetime.fromisoformat(task["created_at"]) <= datetime.fromisoformat(summary["updated_at"]) <= datetime.fromisoformat(task["updated_at"])


class MetadataAI:
    def __init__(self, part_number="P-1"):
        self.part_number = part_number

    def __call__(self, operation, **request):
        if operation == "document_classification":
            return AIResult({"document_type": "控制计划"})
        return AIResult({"customer": "测试客户", "model": "M1", "part": "零件A", "part_number": self.part_number})


class UnknownTypeAI(MetadataAI):
    def __call__(self, operation, **request):
        if operation == "document_classification":
            return AIResult({"document_type": "未知"})
        return super().__call__(operation, **request)


@pytest.fixture
def matched_task(task_system, released_control_plan):
    client, worker = task_system
    worker.settings.usage_charge_enabled = False
    file = checked_file(client, worker)
    rule = released_control_plan
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}
    task = client.post("/audit-tasks", json=body).json()
    process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=MetadataAI())
    return client, worker, f"/audit-tasks/{task['id']}", body, rule


PART_NUMBER_CHECKER = """from audit.clauses import clause
from audit.proofs import FilledGrid
from audit.tools.carrier_proofs import GridLayout
from audit.kinds import PpapDocumentType

@clause("1", title="必须填写零件号", obligations=FilledGrid("理想","零件号",(("零件号",range(1,3)),),range(3,4),"all"))
def check():
    return GridLayout(PpapDocumentType.CONTROL_PLAN,("Sheet",))
"""


@pytest.fixture
def publish_control_plan_release(task_system, monkeypatch, install_workflow_checker):
    """Use a small repository release for workflow tests; don't publish through tenant heads."""
    from audit import presets
    from product.rules import install_customer_presets
    from product.seed_standard_suites import install_official_sources
    from product.store.suites import SuiteStore, repository_leaves

    client, worker = task_system
    leaves = repository_leaves()
    current = {preset.entry_id: preset for preset in presets.customer_presets()}

    def release(title="客户控制计划", requirement="必须填写零件号", *, group="L08", checker_source=PART_NUMBER_CHECKER, update_executor=True):
        commercial = leaves[f"理想:{group}"]
        clause = presets.PresetClause("1", "1", "身份", requirement, "原件:C1")
        current[group] = replace(current[group], title=title, clauses=(clause,))
        monkeypatch.setattr(presets, "customer_presets", lambda: tuple(current.values()))
        rules = {**json.loads(commercial.files["rules.json"]), **presets.preset_rule_body("理想", group), "checker_binding": {"1": "checker:check"}}
        checker = replace(commercial, files={"checker.py": checker_source.encode(), "rules.json": json.dumps(rules, ensure_ascii=False).encode()}, entrypoints=rules["checker_binding"])
        install_workflow_checker(checker, update_executor=update_executor)
        suites = SuiteStore(worker.settings, worker.objects, role="migrator")
        install_official_sources(suites, [checker])
        with suites._conn() as conn:
            install_customer_presets(conn, worker.principal_for_fixture("alice").tenant_id)
        rule = next(row for row in client.get("/rules?for_audit=true").json()["rules"] if row["customers"] == ["理想"] and row["type"] == commercial.document_type)
        detail = client.get("/rules/" + rule["id"])
        assert detail.status_code == 200
        return detail.json()

    return release


@pytest.fixture
def released_control_plan(publish_control_plan_release):
    return publish_control_plan_release()


@pytest.fixture
def executable_task(matched_task):
    return matched_task


def test_archive_summary_matches_frozen_detail_and_is_shared_by_the_enterprise(matched_task, auth_store_factory):
    client, worker, path, body, _rule = matched_task
    migrator = auth_store_factory(worker.settings, objects=worker.objects, reset=False)
    version = body["files"][0]["file_version_id"]
    migrator.save_file_source(version, "file", "archive-summary-source")
    tasks = []
    for index in range(3):
        if index:
            created = client.post("/audit-tasks", json={**body, "request_id": str(uuid.uuid4())})
            assert created.status_code == 202, created.text
            path = f"/audit-tasks/{created.json()['id']}"
            process_claimed(worker, worker.claim_job("archive-recognition"), "archive-recognition", rule_ai=MetadataAI())
        accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0))
        assert accepted.status_code == 201, accepted.text
        if index < 2:
            job = worker.claim_job("archive-audit")
            if index == 0:
                process_claimed(worker, job, "archive-audit")
                report_job = worker.claim_job("archive-pdf")
                assert report_job is not None and report_job.kind == "report_pdf"
                process_claimed(worker, report_job, "archive-pdf")
            else:
                assert worker.complete_job(job, "archive-audit", {"failure": {"code": "test_failure", "message": "受控执行失败", "retryable": False}}, "failed")
            finish_package_report(worker, "archive-package")
        tasks.append(client.get(path).json())
    response = client.get("/audit-archive")
    assert response.status_code == 200, response.text
    document = next(item for item in response.json()["documents"] if item["title"] == "控制计划.xlsx")
    history_path = f"/audit-archive/{document['document_id']}/history"
    history = client.get(history_path).json()
    assert [entry["sequence"] for entry in history["entries"]] == [3, 2, 1]
    assert history["document"] == document
    assert history["default_reference"]["task_id"] == tasks[0]["id"]
    assert document["latest_completed"]["reference"] == history["default_reference"]
    # The result filter selects by the conclusion the row shows, before paging.
    listed = {result: [item["document_id"] for item in client.get("/audit-archive", params={"result": result}).json()["documents"]] for result in ("PASS", "NG", "UNKNOWN", "none", "active")}
    # The third audit is still queued, so the row is also listed as in progress beside its conclusion.
    assert document["latest_activity"]["execution"] == "queued"
    assert [result for result, ids in listed.items() if document["document_id"] in ids] == [document["latest_completed"]["conclusion"], "active"]
    assert client.get("/audit-archive", params={"result": "MAYBE"}).status_code == 422
    for entry, task in zip(history["entries"], reversed(tasks)):
        detail = client.get(history_path + "/result", params={key: value for key, value in entry["reference"].items() if value is not None})
        assert detail.status_code == 200, detail.text
        assert detail.json()["entry"] == entry
        audit = task["files"][0]["audit"]
        assert {key: entry[key] for key in ("execution", "conclusion", "report")} == {key: audit[key] for key in ("execution", "conclusion", "report")}
        assert entry["rule_title"] == audit["rule"]["title"]
        assert entry["conclusion"] != "PASS"
        assert detail.json()["creator"]["mine"] is True
    frozen = history["entries"][-1]["reference"]
    # Every member of the enterprise reads the same history; only the creator may change it.
    assert client.post("/isolated-dev/sessions", json={"subject": "bob"}).status_code == 200
    assert [entry["reference"] for entry in client.get(history_path).json()["entries"]] == [entry["reference"] for entry in history["entries"]]
    shared = client.get(history_path + "/result", params=frozen)
    assert shared.status_code == 200, shared.text
    assert shared.json()["creator"]["mine"] is False and shared.json()["creator"]["name"] == history["entries"][-1]["initiator"]
    assert client.post("/isolated-dev/sessions", json={"subject": "carol"}).status_code == 200
    assert client.get(history_path).status_code in {403, 404}
    assert client.get(history_path + "/result", params=frozen).status_code in {403, 404}


@pytest.mark.parametrize("invalid", ["not_ready", "unmapped_cloud_file", "foreign_resource", "stale_analysis"])
def test_archive_summary_keeps_task_readiness_and_bound_metadata(matched_task, auth_store_factory, invalid):
    client, worker, path, body, _rule = matched_task
    migrator = auth_store_factory(worker.settings, objects=worker.objects, reset=False)
    version = body["files"][0]["file_version_id"]
    migrator.save_file_source(version, "file", "archive-bound-source")
    accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0))
    assert accepted.status_code == 201, accepted.text
    file = accepted.json()["files"][0]["file"]
    with migrator._conn() as conn:
        if invalid == "not_ready":
            conn.execute("UPDATE product.file_versions SET status = 'staging' WHERE id = %s", (version,))
        elif invalid == "unmapped_cloud_file":
            conn.execute(
                "UPDATE product.file_versions SET upload_request = %s WHERE id = %s",
                (Jsonb({"feishu_folder_token": "folder", "cloud_upload": {"phase": "ready", "file_token": "different-source"}}), version),
            )
        elif invalid == "foreign_resource":
            conn.execute("UPDATE product.resources SET kind = 'audit_draft' WHERE id = %s", (file["file_id"],))
        else:
            conn.execute(
                """UPDATE engine.jobs SET payload = jsonb_set(payload, '{task_revision}', %s)
                WHERE id = (SELECT analysis_job_id FROM product.draft_items WHERE draft_id = %s AND file_version_id = %s)""",
                (Jsonb(999), accepted.json()["id"], version),
            )
    task = client.get(path)
    archive = client.get("/audit-archive")
    if invalid in {"not_ready", "unmapped_cloud_file", "foreign_resource"}:
        assert archive.status_code == task.status_code
        assert archive.status_code in {400, 403, 404, 409, 422}
    else:
        assert task.status_code == archive.status_code == 200
        document = archive.json()["documents"][0]
        expected = task.json()["files"][0]
        assert document["metadata"] == expected["display_info"]["values"]
        assert document["document_type"] == expected["match"]["document_type"] is None
        assert archive.json()["customer_groups"] == []
        assert archive.json()["categories"][0]["label"] == "其他"


@pytest.fixture
def warned_task(task_system, core_system, auth_store_factory):
    from product.rules import install_customer_presets

    client, worker = task_system
    migrator = auth_store_factory(worker.settings, objects=worker.objects, reset=False)
    principal = migrator.principal_for_fixture("alice")
    core_system.adopt_standard(migrator, principal, "理想:L08")
    with migrator._conn() as conn:
        install_customer_presets(conn, principal.tenant_id)
    file = checked_file(client, worker)
    task = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}).json()
    process_claimed(worker, worker.claim_job("precheck-recognition"), "precheck-recognition", rule_ai=MetadataAI())
    return client, worker, migrator, f"/audit-tasks/{task['id']}", file["file_version_id"]


def finish_precheck(client, worker, path):
    submitted = client.get(path + "/precheck?progress=true")
    assert submitted.status_code == 202 and submitted.json()["state"] == "queued"
    job = worker.claim_job("precheck")
    assert job.kind == "precheck"
    process_claimed(worker, job, "precheck")
    shown = client.get(path + "/precheck")
    assert shown.status_code == 200, shown.json().get("error")
    return shown.json()


def frozen_precheck(migrator, task_path):
    with migrator._conn() as conn:
        return conn.execute("SELECT id, tenant_id, precheck FROM product.audit_rounds WHERE source_draft_id = %s", (task_path.rsplit("/", 1)[1],)).fetchall()


def test_stale_precheck_views_cannot_schedule_or_export_another_revision(warned_task):
    client, worker, _, path, _ = warned_task
    current = client.get(path).json()
    for params in ({"input_revision": current["input_revision"] + 1}, {"confirmation_basis_digest": "obsolete"}):
        for suffix in ("/precheck", "/precheck/report"):
            assert client.get(path + suffix, params=params).status_code == 409
        assert client.post(path + "/precheck/retry", params={**params, "attempt": 1}).status_code == 409
    assert worker.claim_job("no-stale-precheck") is None


def test_acceptance_freezes_the_precheck_and_every_later_read_uses_it(warned_task):
    client, worker, migrator, path, version = warned_task
    shown = finish_precheck(client, worker, path)
    assert shown["outline_version"] == "clause-precheck v1"
    assert any(item["file_version_id"] == version and item["code"] == "L08:1" for item in shown["warnings"])
    command = confirmation_command(client, path, 0)
    assert client.post(path + "/confirm", json=command).status_code == 201
    [(round_id, _tenant, snapshot)] = frozen_precheck(migrator, path)
    # The snapshot is what P3 showed when the audit was confirmed, with its cover values and time.
    shown_result = {key: value for key, value in shown.items() if key != "generated_at"}
    assert snapshot["precheck"] == shown_result and snapshot["recognition"]["part_number"] == "P-1" and snapshot["generated_at"]
    # Every later read is the frozen one, never a recomputation: mark the snapshot and read it back.
    with migrator._conn() as conn:
        conn.execute(
            "UPDATE product.audit_rounds SET precheck = jsonb_set(precheck, '{precheck,warnings,0,problem}', to_jsonb('冻结标记'::text)) WHERE id = %s",
            (round_id,),
        )
    marked = client.get(path + "/precheck").json()
    assert marked["warnings"][0]["problem"] == "冻结标记" and marked["generated_at"] == snapshot["generated_at"]
    marked = {key: value for key, value in marked.items() if key != "generated_at"}
    assert client.get(path + "/precheck/report").status_code == 200
    # A replayed confirmation neither creates another Round nor refreezes the snapshot.
    assert client.post(path + "/confirm", json=command).status_code == 201
    assert [(row[0], row[2]["precheck"]) for row in frozen_precheck(migrator, path)] == [(round_id, marked)]
    # The snapshot stays inside its tenant.
    api = build_product_store(worker.settings, objects=worker.objects, role="api")
    assert api.round_precheck(Principal(USER_CAROL, TENANT_B, "", "", "", "", "member"), round_id) is None
    assert client.post("/isolated-dev/sessions", json={"subject": "carol"}).status_code == 200
    assert client.get(path + "/precheck").status_code == 403
    assert client.get(path + "/precheck/report").status_code == 403
    assert client.post("/isolated-dev/sessions", json={"subject": "alice"}).status_code == 200
    # The new formal report uses the formal audit findings, with no precheck tail.
    process_claimed(worker, worker.claim_job("precheck-audit"), "precheck-audit")
    report_job = worker.claim_job("precheck-pdf")
    assert report_job.kind == "report_pdf"
    assert "precheck_warnings" not in report_job.payload["report_input"]
    process_claimed(worker, report_job, "precheck-pdf")
    assert client.get(path).json()["files"][0]["audit"]["report"]["state"] == "ready"


def test_a_round_without_a_precheck_snapshot_still_gets_its_report(warned_task):
    client, worker, migrator, path, _version = warned_task
    assert client.post(path + "/confirm", json=confirmation_command(client, path, 0)).status_code == 201
    # Rounds accepted before snapshots existed have none.
    with migrator._conn() as conn:
        conn.execute("UPDATE product.audit_rounds SET precheck = NULL WHERE source_draft_id = %s", (path.rsplit("/", 1)[1],))
    process_claimed(worker, worker.claim_job("legacy-audit"), "legacy-audit")
    report_job = worker.claim_job("legacy-pdf")
    assert report_job.kind == "report_pdf" and "precheck_warnings" not in report_job.payload["report_input"]
    process_claimed(worker, report_job, "legacy-pdf")
    finish_package_report(worker)
    assert client.get(path).json()["files"][0]["audit"]["report"]["state"] == "ready"
    # Its precheck page still reads the task as it stands, including when an older outline row is stored.
    assert finish_precheck(client, worker, path)["outline_version"] == "clause-precheck v1"
    with migrator._conn() as conn:
        conn.execute(
            "UPDATE product.audit_rounds SET precheck = %s::jsonb WHERE source_draft_id = %s",
            ('{"generated_at":"2026-01-01 00:00","precheck":{"outline_version":"older","unreviewed":[]}}', path.rsplit("/", 1)[1]),
        )
    fallback = client.get(path + "/precheck")
    assert fallback.status_code == 200 and fallback.json()["outline_version"] == "clause-precheck v1"
    assert client.get(path + "/precheck/report").status_code == 200


@pytest.mark.parametrize("report_state", ["pending", "ready"])
def test_round_read_view_projects_the_same_authorized_task_report_without_creating_work(executable_task, report_state):
    client, worker, path, _body, _rule = executable_task
    accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0)).json()
    audit_job = worker.claim_job("round-report-audit")
    process_claimed(worker, audit_job, "round-report-audit")
    if report_state == "ready":
        report_job = worker.claim_job("round-report-pdf")
        assert report_job.kind == "report_pdf"
        process_claimed(worker, report_job, "round-report-pdf")
        finish_package_report(worker, "round-report-package")
    task = client.get(path).json()
    expected = task["files"][0]["audit"]
    assert expected["report"]["state"] == report_state
    round_path = f"/rounds/{accepted['round_id']}"
    frozen = client.get(round_path).json()
    usage = usage_of(worker, client)
    response = client.get(round_path, params={"read_view": True})
    assert response.status_code == 200, response.text
    observed = response.json()
    TypeAdapter(wc.Round).validate_python(observed)
    view = observed["read_view"]
    assert len(view["files"]) == 1
    assert view["files"][0]["file"] == task["files"][0]["file"]
    assert view["files"][0]["audit"] == expected
    assert {key: value for key, value in observed.items() if key != "read_view"} == frozen
    assert client.get(round_path, params={"read_view": True}).json() == response.json()
    assert client.get(path).json() == task
    assert usage_of(worker, client) == usage
    assert client.get(round_path).json() == frozen
    if report_state == "ready":
        assert worker.claim_job("round-report-no-read-side-effect") is None


def test_round_report_projection_is_shared_by_the_enterprise_but_only_its_creator_regenerates(executable_task):
    client, worker, path, _body, _rule = executable_task
    accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0)).json()
    process_claimed(worker, worker.claim_job("shared-report-audit"), "shared-report-audit")
    finish_reports(worker, "shared-report-pdf")
    task = client.get(path).json()
    assert task["creator"]["mine"] is True
    audit = task["files"][0]["audit"]
    report = audit["report"]
    assert report["state"] == "ready"
    round_path = f"/rounds/{accepted['round_id']}"
    download_path = path + f"/reports/{report['report_id']}/pdf"
    reference = {"round_id": task["round_id"], "file_version_id": audit["file_version_id"], "result_attempt": audit["result_attempt"], "artifact_id": report["artifact"]["artifact_id"]}
    original_pdf = client.get(download_path, params=reference)
    assert original_pdf.status_code == 200 and original_pdf.content.startswith(b"%PDF-")

    # Another member of the enterprise reads the same task, round and report, and is told who may regenerate it.
    client.cookies.clear()
    assert client.post("/isolated-dev/sessions", json={"subject": "bob"}).status_code == 200
    shared = client.get(path)
    assert shared.status_code == 200, shared.text
    assert shared.json()["creator"] == {"name": task["creator"]["name"], "mine": False}
    response = client.get(round_path, params={"read_view": True})
    assert response.status_code == 200, response.text
    seen = TypeAdapter(wc.Round).validate_python(response.json())["read_view"]["files"][0]["audit"]["report"]
    assert {key: value for key, value in seen.items() if key != "regenerate_reason"} == {key: value for key, value in report.items() if key != "regenerate_reason"}
    assert seen["regenerate_allowed"] is False and seen["regenerate_reason"] == "只有任务发起人可以重新生成报告。"
    assert client.get(download_path, params=reference).content == original_pdf.content
    client.cookies.clear()
    assert client.post("/isolated-dev/sessions", json={"subject": "carol"}).status_code == 200
    assert client.get(round_path, params={"read_view": True}).status_code == 403
    assert client.get(path).status_code == 403
    assert client.get(download_path, params=reference).status_code == 403
    client.cookies.clear()
    assert client.get(round_path, params={"read_view": True}).status_code == 401
    assert worker.claim_job("shared-report-no-new-work") is None


def test_concurrent_task_confirmation_and_cross_task_key_reuse(matched_task):
    client, worker, path, body, _rule = matched_task
    commands = [confirmation_command(client, path, 0) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda command: client.post(path + "/confirm", json=command), commands))
    assert sorted(reply.status_code for reply in replies) == [201, 409]
    accepted = next(reply.json() for reply in replies if reply.status_code == 201)
    winning = next(command for command in commands if command["request_id"] == accepted["acceptance"]["request_id"])
    assert client.post(path + "/confirm", json=winning).json() == accepted
    other = client.post("/audit-tasks", json={**body, "request_id": str(uuid.uuid4())}).json()
    # The existing audit job is claimed, but not completed, while the other Task matches.
    audit = worker.claim_job("one-audit")
    assert audit.round_id == accepted["round_id"]
    process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=MetadataAI())
    other_path = f"/audit-tasks/{other['id']}"
    assert client.post(other_path + "/confirm", json=winning).status_code == 409
    assert client.get(other_path).json()["round_id"] is None
    assert client.get(other_path, params={"request_id": winning["request_id"]}).json()["acceptance"]["state"] == "pending"
    assert len(rounds_of(worker, client)) == 1
    assert worker.claim_job("no-second-audit") is None


def test_confirmation_requires_current_revision_and_server_quota(matched_task):
    client, worker, path, body, _rule = matched_task
    assert client.get(path, params={"request_id": str(uuid.uuid4())}).json()["acceptance"]["state"] == "pending"
    command = confirmation_command(client, path, 0)
    revised = {**body, "request_id": str(uuid.uuid4()), "task_id": body["request_id"], "expected_revision": 0}
    assert client.post("/audit-tasks", json=revised).status_code == 202
    stale = client.post(path + "/confirm", json=command)
    assert stale.status_code == 409
    assert stale.json() == {"error": "task_revision_conflict"}
    process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=MetadataAI())
    worker.settings.usage_charge_enabled = True
    denied = client.post(path + "/confirm", json=confirmation_command(client, path, 1))
    assert denied.status_code == 409
    assert denied.json() == {"error": "usage_quota_unavailable"}
    assert client.get(path).json()["state"] == "pending_confirm"
    assert rounds_of(worker, client) == []
    assert usage_of(worker, client) == []
    assert worker.claim_job("no-audit") is None


def billing_client(worker, item):
    """Replace only the external quota service, retaining the real API/store."""
    worker.settings.feishu_ai_item_id = "ai-item-test"
    worker.settings.usage_charge_enabled = True
    calls = []

    def provider(request):
        calls.append(request)
        assert request.url.path == "/open-apis/partner_ai/v1/tenant_ai_items/ai-item-test"
        assert request.headers["authorization"] == "Bearer quota-user"
        return httpx.Response(200, json={"code": 0, "data": {"tenant_ai_item": item}})

    http = httpx.Client(transport=httpx.MockTransport(provider))
    api = build_product_store(worker.settings, objects=worker.objects, role="api")
    client = TestClient(create_app(worker.settings, auth_store=api, http=http))
    now = datetime.now(timezone.utc)
    principal = api.principal_for_fixture("alice")
    session = api.create_session(principal, UserTokens("quota-user", "", now + timedelta(hours=1), now + timedelta(hours=1)))
    client.cookies.set(SESSION_COOKIE, session)
    return client, http, calls


@pytest.mark.parametrize("fault", ["unselected_not_ready", "unselected_cloud_source", "target_unselected", "result_attempt"])
def test_pdf_download_keeps_complete_task_authority(executable_task, auth_store_factory, fault):
    client, worker, path, body, _rule = executable_task
    unselected = {**checked_file(client, worker, "未选择的补充.xlsx"), "selection": "unselected"}
    revised = {**body, "request_id": str(uuid.uuid4()), "task_id": body["request_id"], "expected_revision": 0, "files": body["files"] + [unselected]}
    assert client.post("/audit-tasks", json=revised).status_code == 202
    process_claimed(worker, worker.claim_job("download-recognition"), "download-recognition", rule_ai=MetadataAI())
    accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 1))
    assert accepted.status_code == 201, accepted.text
    process_claimed(worker, worker.claim_job("download-audit"), "download-audit")
    finish_reports(worker, "download-pdf")
    task = client.get(path).json()
    target = next(file for file in task["files"] if file["audit"])
    report = target["audit"]["report"]
    assert report["state"] == "ready"
    download_path = path + f"/reports/{report['report_id']}/pdf"
    reference = {"round_id": task["round_id"], "file_version_id": target["file"]["id"], "result_attempt": target["audit"]["result_attempt"], "artifact_id": report["artifact"]["artifact_id"]}
    frozen = client.get(f"/rounds/{task['round_id']}").json()
    usage = usage_of(worker, client)
    original_pdf = client.get(download_path, params=reference)
    assert original_pdf.status_code == 200 and original_pdf.content.startswith(b"%PDF-")
    migrator = auth_store_factory(worker.settings, objects=worker.objects, reset=False)
    with migrator._conn() as conn:
        if fault == "unselected_not_ready":
            conn.execute("UPDATE product.file_versions SET status = 'failed' WHERE id = %s", (unselected["file_version_id"],))
        elif fault == "unselected_cloud_source":
            upload_request = conn.execute("SELECT upload_request FROM product.file_versions WHERE id = %s", (unselected["file_version_id"],)).fetchone()[0]
            conn.execute(
                """UPDATE product.file_versions SET upload_request = jsonb_build_object(
                'feishu_folder_token', 'test-folder', 'cloud_upload', jsonb_build_object('phase', 'ready', 'file_token', 'unmapped-token'))
                WHERE id = %s""",
                (unselected["file_version_id"],),
            )
        elif fault == "target_unselected":
            conn.execute("UPDATE product.draft_items SET selection = 'unselected' WHERE draft_id = %s AND file_version_id = %s", (task["id"], target["file"]["id"]))
        else:
            conn.execute("UPDATE product.audit_rounds SET result_attempt = result_attempt + 1 WHERE id = %s", (task["round_id"],))
    try:
        response = client.get(download_path, params=reference)
        expected = "file_not_ready" if fault in {"unselected_not_ready", "unselected_cloud_source"} else "access_denied"
        assert response.status_code == (409 if expected == "file_not_ready" else 403), response.text
        assert response.json() == {"error": expected}
    finally:
        with migrator._conn() as conn:
            if fault == "unselected_not_ready":
                conn.execute("UPDATE product.file_versions SET status = 'ready' WHERE id = %s", (unselected["file_version_id"],))
            elif fault == "unselected_cloud_source":
                conn.execute("UPDATE product.file_versions SET upload_request = %s WHERE id = %s", (Jsonb(upload_request) if upload_request is not None else None, unselected["file_version_id"]))
            elif fault == "target_unselected":
                conn.execute("UPDATE product.draft_items SET selection = 'selected' WHERE draft_id = %s AND file_version_id = %s", (task["id"], target["file"]["id"]))
            else:
                conn.execute("UPDATE product.audit_rounds SET result_attempt = %s WHERE id = %s", (reference["result_attempt"], task["round_id"]))
    assert client.get(download_path, params=reference).content == original_pdf.content
    assert client.get(f"/rounds/{task['round_id']}").json() == frozen
    assert usage_of(worker, client) == usage
    assert client.get(path).json() == task
    assert worker.claim_job("download-no-new-work") is None


@pytest.mark.parametrize("corruption", ["magic", "length", "digest"])
def test_pdf_download_still_verifies_the_frozen_object_bytes(executable_task, auth_store_factory, corruption):
    client, worker, path, _body, _rule = executable_task
    assert client.post(path + "/confirm", json=confirmation_command(client, path, 0)).status_code == 201
    process_claimed(worker, worker.claim_job("integrity-audit"), "integrity-audit")
    finish_reports(worker, "integrity-pdf")
    task = client.get(path).json()
    audit = task["files"][0]["audit"]
    report = audit["report"]
    assert report["state"] == "ready"
    download_path = path + f"/reports/{report['report_id']}/pdf"
    reference = {"round_id": task["round_id"], "file_version_id": audit["file_version_id"], "result_attempt": audit["result_attempt"], "artifact_id": report["artifact"]["artifact_id"]}
    original = client.get(download_path, params=reference)
    assert original.status_code == 200 and original.content.startswith(b"%PDF-")
    migrator = auth_store_factory(worker.settings, objects=worker.objects, reset=False)
    with migrator._conn() as conn:
        key = conn.execute("SELECT result->>'object_key' FROM engine.jobs WHERE id = %s", (report["report_id"],)).fetchone()[0]
    content = original.content
    worker.objects.data[key] = b"-----" + content[5:] if corruption == "magic" else content + b"\n" if corruption == "length" else content[:-1] + bytes([content[-1] ^ 1])
    try:
        rejected = client.get(download_path, params=reference)
        assert rejected.status_code == 409
        assert rejected.json() == {"error": "report_artifact_conflict"}
    finally:
        worker.objects.data[key] = content
    assert client.get(download_path, params=reference).content == content
    assert client.get(path).json() == task
    assert worker.claim_job("integrity-no-new-work") is None


@pytest.mark.parametrize("source_fault", ["not_ready", "changed_artifact"])
def test_zip_bulk_sources_keep_each_frozen_reference_and_reject_one_invalid_member(executable_task, auth_store_factory, source_fault):
    client, worker, path, body, _rule = executable_task
    second = checked_file(client, worker, "另一份控制计划.xlsx")
    revised = {**body, "request_id": str(uuid.uuid4()), "task_id": body["request_id"], "expected_revision": 0, "files": body["files"] + [second]}
    assert client.post("/audit-tasks", json=revised).status_code == 202
    for _ in range(2):
        process_claimed(worker, worker.claim_job("bulk-recognition"), "bulk-recognition", rule_ai=MetadataAI())
    assert client.post(path + "/confirm", json=confirmation_command(client, path, 1)).status_code == 201
    process_claimed(worker, worker.claim_job("bulk-audit"), "bulk-audit")
    assert finish_reports(worker, "bulk-pdf") == ["report_pdf", "report_pdf", "package_report_pdf"]
    task = client.get(path).json()
    assert all(file["audit"]["report"]["state"] == "ready" for file in task["files"])
    reports = [
        {
            "task_id": task["id"],
            "round_id": task["round_id"],
            "file_version_id": file["file"]["id"],
            "result_attempt": file["audit"]["result_attempt"],
            "report_id": file["audit"]["report"]["report_id"],
        }
        for file in reversed(task["files"])
    ]
    frozen = client.get(f"/rounds/{task['round_id']}").json()
    usage = usage_of(worker, client)
    invalid_members = [
        ([reports[0], {**reports[1], "report_id": str(uuid.uuid4())}], 403, "access_denied"),
        ([reports[0], {**reports[1], "report_id": reports[0]["report_id"]}], 403, "access_denied"),
        ([reports[0], {**reports[1], "result_attempt": reports[1]["result_attempt"] + 1}], 403, "access_denied"),
        ([reports[0], reports[0]], 400, "invalid_report_package"),
    ]
    for invalid, status, error in invalid_members:
        rejected = client.post("/audit-report-packages", json={"request_id": str(uuid.uuid4()), "reports": invalid})
        assert rejected.status_code == status, rejected.text
        assert rejected.json() == {"error": error}
        assert worker.claim_job("invalid-bulk-source-no-work") is None
    command = {"request_id": str(uuid.uuid4()), "reports": reports}
    accepted = client.post("/audit-report-packages", json=command)
    assert accepted.status_code == 202, accepted.text
    process_claimed(worker, worker.claim_job("bulk-zip"), "bulk-zip")
    package_path = "/audit-report-packages/" + command["request_id"]
    ready = client.get(package_path).json()
    assert ready["state"] == "ready"
    assert ready["reports"] == reports
    assert [item["reference"] for item in ready["outcomes"]] == reports
    alias = client.post("/audit-report-packages", json={"request_id": str(uuid.uuid4()), "reports": list(reversed(reports))})
    assert alias.status_code == 202, alias.text
    assert alias.json()["package_id"] == ready["package_id"]
    assert alias.json()["reports"] == list(reversed(reports))
    migrator = auth_store_factory(worker.settings, objects=worker.objects, reset=False)
    with migrator._conn() as conn:
        status, result = conn.execute("SELECT status, result FROM engine.jobs WHERE id = %s", (reports[1]["report_id"],)).fetchone()
        if source_fault == "not_ready":
            conn.execute("UPDATE engine.jobs SET status = 'queued' WHERE id = %s", (reports[1]["report_id"],))
        else:
            changed = {**result, "artifact": {**result["artifact"], "filename": "changed.pdf"}}
            conn.execute("UPDATE engine.jobs SET result = %s WHERE id = %s", (Jsonb(changed), reports[1]["report_id"]))
    try:
        rejected = client.get(package_path)
        assert rejected.status_code == 409, rejected.text
        assert rejected.json() == {"error": "report_not_ready" if source_fault == "not_ready" else "report_artifact_conflict"}
    finally:
        with migrator._conn() as conn:
            conn.execute("UPDATE engine.jobs SET status = %s, result = %s WHERE id = %s", (status, Jsonb(result), reports[1]["report_id"]))
    assert client.get(package_path).json() == ready
    assert client.get(f"/rounds/{task['round_id']}").json() == frozen
    assert usage_of(worker, client) == usage
    assert worker.claim_job("bulk-source-no-new-work") is None


@pytest.mark.parametrize(
    "status,coverage,failed,locator_only",
    [
        ("NG", "executed", False, False),
        ("ERR", "execution_error", True, False),
        (None, "execution_error", True, False),
        (None, "unsupported", False, False),
        ("NG", "execution_error", False, False),
        ("NG", "execution_error", False, True),
    ],
)
def test_task_list_and_detail_keep_execution_faults_separate_from_round_completion(matched_task, status, coverage, failed, locator_only):
    client, worker, path, _body, rule = matched_task
    response = client.post(path + "/confirm", json=confirmation_command(client, path, 0))
    assert response.status_code == 201, response.text
    task = response.json()
    version = task["files"][0]["file"]["id"]
    job = worker.claim_job("summary-fault")
    item_key = f"{version}:rule:1"
    finding = {
        "item_key": item_key,
        "classification": "身份",
        "item": "必须填写零件号",
        "priority": "P0",
        "status": status,
        "suggestions": "已记录的检查结果",
        "locator": {"file_version_id": version, "rule_item_id": "1"},
    }
    result = {
        "findings": [finding] if status else [],
        "coverage": {"rule_items": [{"file_version_id": version, "id": "1", "rule_version_id": rule["id"], "item_key": "legacy-coverage-key" if locator_only else item_key, "coverage": coverage}]},
    }
    if status == "NG":
        executed, outcome = run_core_round(worker, job, worker.round_work(job.round_id), "summary-fault")
        assert outcome == "succeeded" and executed["findings"][0]["status"] == "NG"
        result["findings"] = executed["findings"]
    # Persist a known Worker result at the real Store boundary; not checker-quality evidence.
    assert worker.complete_job(job, "summary-fault", result, "succeeded")
    finish_reports(worker, "summary-report")
    loaded = client.get(path).json()
    TypeAdapter(wc.AuditTask).validate_python(loaded)
    summary = next(row for row in client.get("/audit-tasks").json()["tasks"] if row["id"] == task["id"])
    TypeAdapter(wc.AuditTaskSummary).validate_python(summary)
    assert_task_summary(summary, loaded)
    assert loaded["state"] == loaded["execution"] == "completed"
    assert loaded["has_execution_error"] is failed
    assert loaded["files"][0]["audit"]["execution"] == ("review_failed" if failed else "completed")
    round = client.get(f"/rounds/{loaded['round_id']}").json()
    assert round["execution"] == "completed"
    historical = next(row for row in rounds_of(worker, client) if row["id"] == round["id"])
    assert historical["execution"] == "completed" and historical["has_execution_error"] is failed
    assert client.get(path).json() == loaded
    assert client.get("/audit-tasks").json()["tasks"] == [summary]
    assert usage_of(worker, client) == []
    assert worker.claim_job("summary-no-new-work") is None


def test_charged_confirmation_records_a_split_file_once_and_replay_needs_no_quota(matched_task):
    _client, worker, path, body, _rule = matched_task
    worker.settings.feishu_free_trial_quota_points = 1
    # The trial pays 1 point; the person's Feishu quota must pay the other 499, all of it.
    item = {"enabled": True, "user_quota": 498, "ai_package_purchased": True}
    client, http, calls = billing_client(worker, item)
    try:
        short = client.post(path + "/confirm", json=confirmation_command(client, path, 0))
        assert short.status_code == 409 and short.json() == {"error": "usage_balance_empty"}
        assert usage_of(worker, client) == []
        item["user_quota"] = 499
        calls.clear()
        command = confirmation_command(client, path, 0)
        accepted = client.post(path + "/confirm", json=command)
        assert accepted.status_code == 201, accepted.text
        usage = usage_of(worker, client)
        assert sorted((row["consumed_points"], row["is_free_trial"], row["external_status"]) for row in usage) == [(1, True, "none"), (499, False, "pending")]
        assert {row["round_id"] for row in usage} == {accepted.json()["round_id"]}
        assert {row["file_version_id"] for row in usage} == {body["files"][0]["file_version_id"]}
        assert len(calls) == 1
        item["enabled"] = False
        assert client.post(path + "/confirm", json=command).json() == accepted.json()
        assert len(usage_of(worker, client)) == 2
        assert len(calls) == 1
        job = worker.claim_job("charged-audit")
        assert job.round_id == accepted.json()["round_id"]
        assert worker.claim_job("no-duplicate-charged-audit") is None
    finally:
        client.close()
        http.close()


def test_a_tenant_with_its_own_trial_amount_is_charged_from_it(matched_task):
    _client, worker, path, _body, _rule = matched_task
    # The shared trial is empty; this tenant has its own 500 points.
    worker.settings.feishu_free_trial_quota_points = 0
    with worker._conn() as conn:
        keys = [str(row[0]) for row in conn.execute("SELECT external_key FROM product.tenants WHERE provider = 'feishu'").fetchall()]
    worker.settings.feishu_trial_quota_overrides = dict.fromkeys(keys, 500)
    item = {"enabled": True, "user_quota": 0, "ai_package_purchased": False}
    client, http, _calls = billing_client(worker, item)
    try:
        accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0))
        assert accepted.status_code == 201, accepted.text
        usage = usage_of(worker, client)
        assert [(row["consumed_points"], row["is_free_trial"]) for row in usage] == [(500, True)]
    finally:
        worker.settings.feishu_trial_quota_overrides = {}
        client.close()
        http.close()


@pytest.mark.parametrize("item", [{"enabled": False, "user_quota": 1000, "ai_package_purchased": True}, {"enabled": True, "user_quota": 0, "ai_package_purchased": True}])
def test_charging_policy_is_not_client_authority_and_rejection_preserves_task(matched_task, item):
    _client, worker, path, body, _rule = matched_task
    worker.settings.feishu_free_trial_quota_points = 0
    client, http, _calls = billing_client(worker, item)
    try:
        blocked = client.post(path + "/confirm", json=confirmation_command(client, path, 0))
        assert blocked.status_code == 409
        assert blocked.json()["error"] in {"usage_ai_disabled", "usage_balance_empty"}
        assert client.get(path).json()["state"] == "pending_confirm"
        assert usage_of(worker, client) == []
        assert rounds_of(worker, client) == []
        new = client.post("/audit-tasks", json={**body, "request_id": str(uuid.uuid4())})
        assert new.status_code == 409
        assert new.json() == blocked.json()
        # Creation replay observes the original task even if authorization changes.
        assert client.post("/audit-tasks", json=body).json()["id"] == body["request_id"]
        assert worker.claim_job("no-charge-rejected-job") is None
    finally:
        client.close()
        http.close()


def test_two_confirmations_cannot_both_spend_the_last_free_allocation(matched_task):
    client, worker, first_path, body, _rule = matched_task
    second = client.post("/audit-tasks", json={**body, "request_id": str(uuid.uuid4())}).json()
    process_claimed(worker, worker.claim_job("second-recognition"), "second-recognition", rule_ai=MetadataAI())
    worker.settings.feishu_free_trial_quota_points = 500
    charged, http, _calls = billing_client(worker, {"enabled": True, "user_quota": 0, "ai_package_purchased": False})
    try:
        paths = [first_path, f"/audit-tasks/{second['id']}"]
        commands = [(path, confirmation_command(charged, path, 0)) for path in paths]
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda item: charged.post(item[0] + "/confirm", json=item[1]), commands))
        assert sorted(row.status_code for row in replies) == [201, 409]
        assert next(row for row in replies if row.status_code == 409).json() == {"error": "usage_balance_empty"}
        usage = usage_of(worker, charged)
        assert len(usage) == 1
        assert usage[0]["is_free_trial"] is True
        assert usage[0]["consumed_points"] == 500
    finally:
        charged.close()
        http.close()


def test_direct_confirmation_rejects_same_part_versions_and_charges_once_after_removal(task_system, released_control_plan, monkeypatch):
    client, worker = task_system
    files, parts = [], {}
    for index, part in enumerate(("P-1", "P-1", "P-2")):
        book = Workbook()
        book.active.append(["控制计划", "零件号", part, "版本", index])
        stream = io.BytesIO()
        book.save(stream)
        book.close()
        file = checked_file(client, worker, content=stream.getvalue())
        files.append(file)
        parts[file["file_version_id"]] = part

    def recognize(**change):
        response = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": files, **change})
        assert response.status_code == 202, response.text
        for file in files:
            if file["selection"] == "selected":
                job = worker.claim_job("recognition")
                process_claimed(worker, job, "recognition", rule_ai=MetadataAI(parts[job.payload["source_file_version_id"]]))
        return response.json()["id"]

    task_id = recognize()
    path = f"/audit-tasks/{task_id}"
    charged, http, _ = billing_client(worker, {"enabled": True, "user_quota": 2000, "ai_package_purchased": True})
    try:
        # Direct confirmation must enforce the file gate even when clause precheck is unavailable.
        def interrupted(*_args):
            raise TimeoutError

        command = confirmation_command(charged, path, 0)
        with monkeypatch.context() as interrupted_content:
            interrupted_content.setattr("product.precheck_snapshot.run_task_content_precheck", interrupted)
            refused = charged.post(path + "/confirm", json=command)
        assert refused.status_code == 409 and refused.json() == {"error": "duplicate_target_name"}
        receipt = charged.get(path, params={"request_id": command["request_id"]}).json()["acceptance"]
        assert receipt["state"] == "rejected" and "同名" in receipt["reason"]
        blocks = finish_precheck(charged, worker, path)["blocks"]
        assert {(block["code"], block["file_version_id"]) for block in blocks} == {("B02", file["file_version_id"]) for file in files[:2]}
        assert charged.post(path + "/confirm", json={**command, "request_id": str(uuid.uuid4())}).status_code == 409
        assert rounds_of(worker, charged) == [] and usage_of(worker, charged) == []
        assert worker.claim_job("no-audit") is None

        files[1].update(selection="removed", removal_reason="保留一个版本")
        assert recognize(task_id=task_id, expected_revision=0) == task_id
        command = confirmation_command(charged, path, 1)
        accepted = charged.post(path + "/confirm", json=command)
        assert accepted.status_code == 201, accepted.text
        assert charged.post(path + "/confirm", json=command).json()["round_id"] == accepted.json()["round_id"]
        assert len(rounds_of(worker, charged)) == 1
        ledger = usage_of(worker, charged)
        assert {row["file_version_id"] for row in ledger} == {files[0]["file_version_id"], files[2]["file_version_id"]}
        assert sum(row["consumed_points"] for row in ledger) == 1000
    finally:
        charged.close()
        http.close()


def test_charged_task_allocates_only_matched_selected_files_and_p8_counts_files(task_system, released_control_plan):
    client, worker = task_system
    files = [checked_file(client, worker, name) for name in ("控制计划一.xlsx", "控制计划二.xlsx", "未选择.xlsx")]
    files[-1]["selection"] = "unselected"
    files.append(checked_file(client, worker, "说明附件.xlsx", "说明附件"))
    task = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": files}).json()
    for _ in range(3):
        process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=UnknownTypeAI())
    worker.settings.feishu_free_trial_quota_points = 750
    charged, http, _calls = billing_client(worker, {"enabled": True, "user_quota": 250, "ai_package_purchased": True})
    try:
        accepted = charged.post(f"/audit-tasks/{task['id']}/confirm", json=confirmation_command(charged, f"/audit-tasks/{task['id']}", 0))
        assert accepted.status_code == 201, accepted.text
        ledger = usage_of(worker, charged)
        assert len(ledger) == 3
        for source in files[:2]:
            assert sum(row["consumed_points"] for row in ledger if row["file_version_id"] == source["file_version_id"]) == 500
        assert {row["file_version_id"] for row in ledger} == {source["file_version_id"] for source in files[:2]}
        usage = charged.get("/audit-usage").json()
        assert usage["total"] == 2
        assert usage["summary"]["consumption_count"]["value"] == 2
        assert usage["summary"]["charged_points"]["value"] == 750
        assert usage["summary"]["pending_points"]["value"] == 250
        states = ("charged", "pending", "processing", "unknown", "trial")
        assert sum(charged.get("/audit-usage", params={"settlement": state}).json()["total"] for state in states) == 2
        assert charged.get("/audit-usage", params={"settlement": "paid"}).status_code == 400
        exported = charged.get("/audit-usage/export")
        assert exported.status_code == 200, exported.text
        assert exported.headers["content-type"].startswith("text/csv")
        assert exported.content.startswith(b"\xef\xbb\xbf")
        lines = exported.content.decode("utf-8-sig").splitlines()
        assert lines[0] == "时间,订单号,文档名称,扣费状态,发起人,扣费点数" and len(lines) == 3
    finally:
        charged.close()
        http.close()


def test_charged_report_and_zip_recovery_check_quota_without_new_audit_fees(matched_task):
    client, worker, path, body, _rule = matched_task
    second = checked_file(client, worker, "控制计划补充.xlsx")
    revised = {**body, "request_id": str(uuid.uuid4()), "task_id": body["request_id"], "expected_revision": 0, "files": body["files"] + [second]}
    assert client.post("/audit-tasks", json=revised).status_code == 202
    for _ in range(2):
        process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=MetadataAI())
    accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 1)).json()
    audit_job = worker.claim_job("audit")
    process_claimed(worker, audit_job, "audit")
    failed_report = worker.claim_job("failed-pdf")
    assert failed_report.kind == "report_pdf"
    assert worker.complete_job(failed_report, "failed-pdf", {"error": "test-pdf-failure"}, "failed")
    other_report = worker.claim_job("ready-pdf")
    process_claimed(worker, other_report, "ready-pdf")
    finish_package_report(worker)
    task = client.get(path).json()
    source_id = failed_report.payload["source_file_version_id"]
    original = next(source["audit"] for source in task["files"] if source["file"]["id"] == source_id)
    reference = {
        "task_id": task["id"],
        "round_id": accepted["round_id"],
        "file_version_id": source_id,
        "result_attempt": original["result_attempt"],
        "report_id": failed_report.id,
    }
    # Another member of the enterprise sees the failed report but cannot regenerate it.
    client.cookies.clear()
    assert client.post("/isolated-dev/sessions", json={"subject": "bob"}).status_code == 200
    seen = next(source["audit"]["report"] for source in client.get(path).json()["files"] if source["file"]["id"] == source_id)
    assert seen["state"] == "failed" and seen["regenerate_allowed"] is False
    refused = client.post(path + f"/reports/{failed_report.id}/regenerations", json={"request_id": str(uuid.uuid4()), "reference": reference})
    assert refused.status_code == 403, refused.text
    client.cookies.clear()
    assert client.post("/isolated-dev/sessions", json={"subject": "alice"}).status_code == 200
    worker.settings.feishu_free_trial_quota_points = 0
    item = {"enabled": True, "user_quota": 0, "ai_package_purchased": True}
    charged, http, calls = billing_client(worker, item)
    try:
        pdf_path = path + f"/reports/{failed_report.id}"
        request = {"request_id": str(uuid.uuid4()), "reference": reference}
        assert original["report"]["regenerate_allowed"] is True
        blocked = charged.post(pdf_path + "/regenerations", json=request)
        assert blocked.status_code == 409 and blocked.json() == {"error": "usage_balance_empty"}
        item["user_quota"] = 1
        assert charged.post(pdf_path + "/regenerations", json=request).status_code == 201
        count = len(calls)
        item["user_quota"] = 0
        assert charged.post(pdf_path + "/regenerations", json=request).status_code == 201
        assert len(calls) == count
        retried = worker.claim_job("retry-pdf")
        assert retried.id == failed_report.id and retried.attempt == 2
        process_claimed(worker, retried, "retry-pdf")
        ready = next(source["audit"] for source in charged.get(path).json()["files"] if source["file"]["id"] == source_id)
        assert ready["checks"] == original["checks"]
        assert ready["conclusion"] == original["conclusion"]
        artifact = ready["report"]["artifact"]
        download = charged.get(pdf_path + "/pdf", params={**{key: reference[key] for key in ("round_id", "file_version_id", "result_attempt")}, "artifact_id": artifact["artifact_id"]})
        assert download.status_code == 200 and download.content.startswith(b"%PDF-")
        other_reference = {**reference, "file_version_id": other_report.payload["source_file_version_id"], "report_id": other_report.id}
        package_response = charged.post("/audit-report-packages", json={"request_id": str(uuid.uuid4()), "reports": [reference, other_reference]})
        assert package_response.status_code == 202, package_response.text
        package = package_response.json()
        zip_job = worker.claim_job("failed-zip")
        assert zip_job.kind == "report_zip"
        assert worker.complete_job(zip_job, "failed-zip", {"error": "test-zip-failure"}, "failed")
        package_path = "/audit-report-packages/" + package["receipt"]["request_id"]
        package = charged.get(package_path).json()
        assert package["retry_allowed"] is True
        retry = {"request_id": str(uuid.uuid4()), "package_id": zip_job.id, "expected_attempt": zip_job.attempt}
        assert charged.post(package_path + "/retries", json=retry).json() == {"error": "usage_balance_empty"}
        item["user_quota"] = 1
        assert charged.post(package_path + "/retries", json=retry).status_code == 202
        count = len(calls)
        item["user_quota"] = 0
        assert charged.post(package_path + "/retries", json=retry).status_code == 202
        assert len(calls) == count
        assert usage_of(worker, charged) == []
        assert len(rounds_of(worker, charged)) == 1
    finally:
        charged.close()
        http.close()


def test_superseded_candidate_requires_explicit_rematching_before_confirmation(matched_task, publish_control_plan_release):
    client, worker, path, body, _old = matched_task
    command = confirmation_command(client, path, 0)
    new = publish_control_plan_release("修订要求", "必须填写可追溯的零件号")
    response = client.post(path + "/confirm", json=command)
    assert response.status_code == 409 and response.json() == {"error": "task_not_ready"}
    stale = client.get(path).json()
    assert stale["round_id"] is None and stale["confirmation_basis_digest"] is None
    assert "rule_candidate_expired" in stale["files"][0]["match"]["gaps"]
    assert rounds_of(worker, client) == [] and usage_of(worker, client) == []
    assert worker.claim_job("no-audit-after-refusal") is None
    revised = {**body, "request_id": str(uuid.uuid4()), "task_id": body["request_id"], "expected_revision": 0}
    assert client.post("/audit-tasks", json=revised).status_code == 202
    process_claimed(worker, worker.claim_job("rematching"), "rematching", rule_ai=MetadataAI())
    accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 1))
    assert accepted.status_code == 201
    assert accepted.json()["files"][0]["match"]["rule"]["id"] == new["id"]


def test_confirmation_and_rematching_serialize_on_the_same_task_revision(matched_task):
    client, _worker, path, body, _rule = matched_task
    revision = {**body, "request_id": str(uuid.uuid4()), "task_id": body["request_id"], "expected_revision": 0}
    command = confirmation_command(client, path, 0)
    with ThreadPoolExecutor(max_workers=2) as pool:
        confirmation = pool.submit(client.post, path + "/confirm", json=command)
        recognition = pool.submit(client.post, "/audit-tasks", json=revision)
        accepted, revised = confirmation.result(), recognition.result()
    current = client.get(path).json()
    if accepted.status_code == 201:
        assert revised.status_code == 409
        assert revised.json() == {"error": "task_input_locked"}
        assert current["input_revision"] == 0
        assert current["round_id"] == accepted.json()["round_id"]
    else:
        assert accepted.status_code == 409
        assert accepted.json() == {"error": "task_revision_conflict"}
        assert revised.status_code == 202
        assert current["input_revision"] == 1
        assert current["round_id"] is None


def test_removed_file_needs_no_file_validation_or_hidden_matching_work(task_system):
    client, worker = task_system
    file = checked_file(client, worker)
    excluded = client.post("/files", json={"original_filename": "已排除.xlsx", "byte_size": 3}).json()
    source = f"/files/{excluded['file_id']}/versions/{excluded['id']}"
    assert client.put(source + "/blob", content=b"bad").status_code == 200
    assert client.post(source + "/finalize").status_code == 200
    response = client.post(
        "/audit-tasks",
        json={
            "request_id": str(uuid.uuid4()),
            "customer_preference": "理想",
            "files": [file, {"file_version_id": excluded["id"], "validation_id": None, "selection": "removed", "removal_reason": "上传后已排除"}],
        },
    )
    assert response.status_code == 202, response.text
    removed = response.json()["files"][1]
    assert removed["selection"] == "removed"
    assert removed["match"] is None
    assert removed.get("validation_id") is None
    assert worker.claim_job("only-selected").payload["source_file_version_id"] == file["file_version_id"]
    assert worker.claim_job("no-excluded-work") is None


def test_confirmation_excludes_unmatched_and_unselected_files_from_the_frozen_round(task_system, released_control_plan):
    client, worker = task_system
    worker.settings.usage_charge_enabled = False
    selected = checked_file(client, worker)
    unmatched = checked_file(client, worker, "说明附件.xlsx", "说明附件")
    unselected = {**checked_file(client, worker, "另一份控制计划.xlsx"), "selection": "unselected"}
    rule = released_control_plan
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [selected, unmatched, unselected]}
    task = client.post("/audit-tasks", json=body).json()
    for _ in range(2):
        process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=UnknownTypeAI())
    response = client.post(f"/audit-tasks/{task['id']}/confirm", json=confirmation_command(client, f"/audit-tasks/{task['id']}", 0))
    assert response.status_code == 201, response.text
    accepted = response.json()
    assert [row["selection"] for row in accepted["files"]] == ["selected", "removed", "unselected"]
    assert accepted["files"][1]["removal_reason"]
    assert all(row.get("audit") is None for row in accepted["files"][1:])
    round = client.get(f"/rounds/{accepted['round_id']}").json()
    assert [(row["file_version_id"], row["rule_version_id"], row["role"]) for row in round["inputs"]] == [(selected["file_version_id"], rule["id"], "target")]


def test_changed_capacity_is_visible_and_checked_before_acceptance(matched_task, monkeypatch):
    client, worker, path, _, _ = matched_task
    command = confirmation_command(client, path, 0)
    # The server must also reject a stale confirmation, before queuing work or billing.
    monkeypatch.setattr("product.store.store.MAX_INPUT_FILES", 0)
    current = client.get(path).json()
    assert "合计 1 份，每轮最多 0 份" in current["confirmation_scope"]["capacity_error"]
    stale = client.post(path + "/confirm", json=command)
    assert stale.status_code == 409 and stale.json()["error"] == "task_confirmation_changed"
    refused = client.post(path + "/confirm", json=confirmation_command(client, path, 0))
    assert refused.status_code == 409 and refused.json()["error"] == "audit_input_count_exceeded"
    assert rounds_of(worker, client) == [] and usage_of(worker, client) == []
    assert worker.claim_job("no-oversized-work") is None


def test_queue_insert_failure_rolls_back_the_task_round_and_frozen_inputs(matched_task, auth_store_factory):
    client, worker, path, _body, _rule = matched_task
    migrator = auth_store_factory(worker.settings, objects=worker.objects, reset=False)
    with migrator._conn() as conn:
        conn.execute(
            """CREATE FUNCTION engine.reject_test_audit_insert() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF NEW.kind = 'audit' THEN RAISE EXCEPTION 'test_queue_unavailable'; END IF; RETURN NEW; END $$"""
        )
        conn.execute("CREATE TRIGGER reject_test_audit_insert BEFORE INSERT ON engine.jobs FOR EACH ROW EXECUTE FUNCTION engine.reject_test_audit_insert()")
    command = confirmation_command(client, path, 0)
    try:
        with pytest.raises(psycopg.errors.RaiseException, match="test_queue_unavailable"):
            client.post(path + "/confirm", json=command)
        restored = client.get(path).json()
        assert restored["round_id"] is None
        assert restored["state"] == "pending_confirm"
        assert rounds_of(worker, client) == []
        assert usage_of(worker, client) == []
        assert worker.claim_job("no-orphan-job") is None
    finally:
        with migrator._conn() as conn:
            conn.execute("DROP TRIGGER reject_test_audit_insert ON engine.jobs")
            conn.execute("DROP FUNCTION engine.reject_test_audit_insert()")
    assert client.post(path + "/confirm", json=command).status_code == 201


def test_recognition_is_persistent_and_zero_match_ends_without_an_audit(task_system):
    client, worker = task_system
    file = checked_file(client, worker, "说明附件.xlsx", "说明附件")
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}
    response = client.post("/audit-tasks", json=body)
    assert response.status_code == 202
    task = response.json()
    assert task["id"] == body["request_id"]
    assert re.fullmatch(r"PPAP-\d{8}-\d{3,}", task["number"])
    assert task["state"] == "matching"
    assert task["round_id"] is None
    assert task["files"][0]["match"]["state"] == "pending"
    assert client.post("/audit-tasks", json=body).json() == task
    assert client.post(f"/audit-tasks/{task['id']}/end", json={"expected_revision": 0}).status_code == 409
    process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=UnknownTypeAI())
    # New HTTP session reads server facts, not the original browser's memory.
    client.cookies.clear()
    assert client.post("/isolated-dev/sessions", json={"subject": "alice"}).status_code == 200
    recovered = client.get(f"/audit-tasks/{task['id']}").json()
    assert recovered["number"] == task["number"]
    assert recovered["state"] == "pending_confirm"
    assert recovered["files"][0]["match"]["state"] == "unmatched"
    assert recovered["estimated_points"] == 0
    summaries = client.get("/audit-tasks").json()["tasks"]
    assert len(summaries) == 1
    assert_task_summary(summaries[0], recovered)
    ended = client.post(f"/audit-tasks/{task['id']}/end", json={"expected_revision": 0})
    assert ended.status_code == 200
    assert ended.json()["state"] == "completed"
    assert ended.json()["completion_reason"] == "no_matching_rules"
    assert client.post(f"/audit-tasks/{task['id']}/end", json={"expected_revision": 0}).json() == ended.json()
    changed_end = client.post(f"/audit-tasks/{task['id']}/end", json={"expected_revision": 0, "removals": [{"file_version_id": file["file_version_id"], "removal_reason": "结束后修改"}]})
    assert changed_end.status_code == 409
    assert client.get(f"/audit-tasks/{task['id']}").json() == ended.json()
    summaries = client.get("/audit-tasks", params={"state": "completed", "q": "说明附件"}).json()["tasks"]
    assert len(summaries) == 1
    assert_task_summary(summaries[0], ended.json())
    assert client.get("/audit-tasks", params={"state": "matching"}).json()["tasks"] == []
    assert client.get("/audit-tasks", params={"q": "不存在的文件"}).json()["tasks"] == []
    assert rounds_of(worker, client) == []
    assert usage_of(worker, client) == []
    assert worker.claim_job("unexpected-audit") is None


def test_a_task_without_a_chosen_customer_is_recognized_again_under_one_before_it_starts(task_system, released_control_plan):
    """A task from before every task named its customer (stored without one) is kept as is, but neither starts nor ends
    until a person chooses a customer and its files are recognized again under that customer's rules."""
    client, worker = task_system
    worker.settings.usage_charge_enabled = False
    file = checked_file(client, worker)
    rule = released_control_plan

    class CustomerUnknownAI(MetadataAI):
        def __call__(self, operation, **request):
            return AIResult({}) if operation == "document_metadata_extraction" else super().__call__(operation, **request)

    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}
    task = client.post("/audit-tasks", json=body).json()
    path = f"/audit-tasks/{task['id']}"
    process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=CustomerUnknownAI())
    api = build_product_store(worker.settings, objects=worker.objects, role="api")
    with api._conn() as conn:
        conn.execute("UPDATE product.audit_drafts SET customer_preference = NULL WHERE id = %s", (task["id"],))
    legacy = client.get(path).json()
    assert legacy["customer_preference"] is None and legacy["state"] == "pending_confirm"
    refused = client.post(path + "/confirm", json={"request_id": str(uuid.uuid4()), "expected_revision": 0, "expected_confirmation_basis_digest": "a" * 64})
    assert (refused.status_code, refused.json()) == (400, {"error": "customer_required"})
    assert client.post(path + "/end", json={"expected_revision": 0}).json() == {"error": "customer_required"}
    assert client.get(path).json() == legacy
    assert rounds_of(worker, client) == []
    assert usage_of(worker, client) == []

    unchosen = {**body, "request_id": str(uuid.uuid4()), "task_id": task["id"], "expected_revision": 0, "customer_preference": None}
    assert client.post("/audit-tasks", json=unchosen).json() == {"error": "customer_required"}
    revised = {**unchosen, "request_id": str(uuid.uuid4()), "customer_preference": "理想"}
    assert client.post("/audit-tasks", json=revised).status_code == 202
    process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=CustomerUnknownAI())
    matched = client.get(path).json()
    assert matched["input_revision"] == 1
    assert matched["customer_preference"] == "理想"
    assert matched["files"][0]["file"]["id"] == file["file_version_id"]
    assert matched["files"][0]["match"]["rule"]["id"] == rule["id"]
    assert matched["files"][0]["match"]["metadata"]["customer"] is None

    command = confirmation_command(client, path, 1)
    accepted = client.post(path + "/confirm", json=command)
    assert accepted.status_code == 201
    round_id = accepted.json()["round_id"]
    assert client.post(path + "/confirm", json=command).json()["round_id"] == round_id
    process_claimed(worker, worker.claim_job("audit"), "audit")
    client.cookies.clear()
    assert client.post("/isolated-dev/sessions", json={"subject": "alice"}).status_code == 200
    reporting = client.get(path).json()
    assert reporting["state"] == "reviewing"
    assert reporting["files"][0]["audit"]["checks"][0]["finding"]["status"] == "NG"
    assert reporting["files"][0]["audit"]["report"]["state"] == "pending"
    report_job = worker.claim_job("file-report")
    assert report_job.kind == "report_pdf"
    process_claimed(worker, report_job, "file-report")
    finish_package_report(worker)
    finished = client.get(path).json()
    assert (finished["id"], finished["round_id"], finished["state"], finished["completion_reason"]) == (task["id"], round_id, "completed", "processed")
    assert finished["files"][0]["audit"]["report"]["state"] == "ready"
    assert finished["files"][0]["file"]["id"] == file["file_version_id"]
    assert len(rounds_of(worker, client)) == 1
    assert usage_of(worker, client) == []


def test_two_selected_files_with_the_same_content_are_not_accepted(task_system):
    client, worker = task_system
    stream = io.BytesIO()
    book = Workbook()
    book.active.append(["控制计划", "测试客户", "零件号 P-1"])
    book.save(stream)
    book.close()
    first = checked_file(client, worker, content=stream.getvalue())
    copy = checked_file(client, worker, "改名后的同一份.xlsx", content=stream.getvalue())
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [first, copy]}
    refused = client.post("/audit-tasks", json=body)
    assert refused.status_code == 400
    assert refused.json() == {"error": "duplicate_file_content"}
    # Leaving the copy out of this audit is allowed: only selected files are audited and charged.
    accepted = client.post("/audit-tasks", json={**body, "request_id": str(uuid.uuid4()), "files": [first, {**copy, "selection": "unselected"}]})
    assert accepted.status_code == 202, accepted.text


def test_draft_writes_cannot_replace_a_recognition_task(task_system):
    client, worker = task_system
    file = checked_file(client, worker)
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}
    task = client.post("/audit-tasks", json=body).json()
    draft = task["source_draft_id"]
    replaced = client.put(f"/drafts/{draft}", json={"expected_revision": 0, "upload_preparation": upload_preparation([file])})
    assert replaced.status_code == 409
    assert replaced.json() == {"error": "task_input_locked"}
    assert client.get(f"/audit-tasks/{task['id']}").json() == task
    assert rounds_of(worker, client) == []


@pytest.mark.parametrize("rule_choice", ["original", "current", "auto"])
def test_reaudit_replacement_uses_current_release(matched_task, publish_control_plan_release, rule_choice):
    client, worker, path, body, old = matched_task
    accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0)).json()
    assert client.get(f"/rounds/{accepted['round_id']}/reaudit-inputs").status_code == 409
    job = worker.claim_job("old")
    worker.complete_job(job, "old", {"failure": {"code": "test", "message": "受控失败", "retryable": False}}, outcome="failed")
    finish_package_report(worker)
    original_round = client.get(f"/rounds/{accepted['round_id']}").json()
    newer = publish_control_plan_release("修订要求", "必须填写可追溯的零件号")
    expected_rule = old["id"] if rule_choice == "original" else newer["id"]
    replacement = checked_file(client, worker, "补件.xlsx")
    original = body["files"][0]
    command = {
        **body,
        "request_id": str(uuid.uuid4()),
        "predecessor_id": accepted["round_id"],
        "files": [
            {**original, "selection": "removed", "removal_reason": "本次补件替换"},
            {**replacement, "replacement_of_file_version_id": original["file_version_id"], **({"preferred_rule_version_id": expected_rule} if rule_choice != "auto" else {})},
        ],
    }
    # A fabricated relation cannot authorize a replacement, even with current rules.
    forged = {**command, "files": [command["files"][0], {**command["files"][1], "replacement_of_file_version_id": str(uuid.uuid4())}]}
    assert client.post("/audit-tasks", json=forged).status_code == 400
    task = client.post("/audit-tasks", json=command)
    if rule_choice == "original":
        assert task.status_code == 409 and task.json() == {"error": "rule_candidate_expired"}
        return
    assert task.status_code == 202, task.text
    process_claimed(worker, worker.claim_job("replacement"), "replacement", rule_ai=MetadataAI())
    next_path = f"/audit-tasks/{task.json()['id']}"
    current = client.get(next_path).json()
    actual = current["files"][1]
    assert actual["replacement_of_file_version_id"] == original["file_version_id"]
    assert actual["match"]["rule"]["id"] == expected_rule
    assert actual.get("preferred_rule_version_id") == (expected_rule if rule_choice != "auto" else None)
    assert {row["id"] for row in actual["rule_options"]} == {old["id"]}
    result = client.post(next_path + "/confirm", json=confirmation_command(client, next_path, 0))
    assert result.status_code == 201, result.text
    frozen = client.get(f"/rounds/{result.json()['round_id']}").json()
    assert [(row["file_version_id"], row["rule_version_id"]) for row in frozen["inputs"]] == [(replacement["file_version_id"], expected_rule)]
    with worker._conn() as conn:
        executed = {
            str(rid): execution["suite_revision_id"]
            for rid, execution in conn.execute(
                "SELECT round_id,rule_execution FROM product.round_inputs WHERE round_id=ANY(%s::uuid[]) AND role='target'", ([accepted["round_id"], frozen["id"]],)
            ).fetchall()
        }
    assert executed[frozen["id"]] != executed[accepted["round_id"]]
    assert client.get(path).json()["files"][0]["file"]["id"] == original["file_version_id"]
    assert client.get(f"/rounds/{accepted['round_id']}").json() == original_round


@pytest.mark.parametrize("selection", ["unselected", "removed"])
def test_excluded_reaudit_replacement_retains_its_binding_across_readback_and_rematching(matched_task, selection):
    client, worker, path, body, old = matched_task
    accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0)).json()
    worker.complete_job(worker.claim_job("old"), "old", {"failure": {"code": "test", "message": "受控失败", "retryable": False}}, outcome="failed")
    finish_package_report(worker)
    original_round = client.get(f"/rounds/{accepted['round_id']}").json()
    usage = usage_of(worker, client)
    replacement = checked_file(client, worker, "暂不选择的补件.xlsx")
    original = {**body["files"][0], "preferred_rule_version_id": old["id"]}
    excluded = {
        **replacement,
        "selection": selection,
        "removal_reason": "本次手动移除" if selection == "removed" else None,
        "replacement_of_file_version_id": original["file_version_id"],
        "preferred_rule_version_id": old["id"],
    }
    command = {**body, "request_id": str(uuid.uuid4()), "predecessor_id": accepted["round_id"], "files": [excluded, original]}
    forged = {**command, "files": [{**excluded, "replacement_of_file_version_id": str(uuid.uuid4())}, original]}
    assert client.post("/audit-tasks", json=forged).status_code == 400
    response = client.post("/audit-tasks", json=command)
    assert response.status_code == 202, response.text
    next_path = f"/audit-tasks/{response.json()['id']}"
    # Exclusion is not authority to create another classification job.
    process_claimed(worker, worker.claim_job("unchanged-original"), "unchanged-original", rule_ai=MetadataAI())
    assert worker.claim_job("no-excluded-analysis") is None
    current = client.get(next_path).json()
    assert current["files"][0]["replacement_of_file_version_id"] == original["file_version_id"]
    assert current["files"][0]["selection"] == selection
    assert current["files"][0]["removal_reason"] == excluded["removal_reason"]
    assert {rule["id"] for rule in current["files"][0]["rule_options"]} == {old["id"]}
    selected = {**excluded, "selection": "selected", "removal_reason": None}
    removed = {**original, "selection": "removed", "removal_reason": "本次使用补件替换"}
    revise = {**command, "request_id": str(uuid.uuid4()), "task_id": current["id"], "expected_revision": 0, "files": [removed, selected]}
    changed = client.post("/audit-tasks", json=revise)
    assert changed.status_code == 202, changed.text
    process_claimed(worker, worker.claim_job("selected-replacement"), "selected-replacement", rule_ai=MetadataAI())
    actual = client.get(next_path).json()["files"][1]
    assert actual["replacement_of_file_version_id"] == original["file_version_id"]
    assert actual["match"]["rule"]["id"] == old["id"]
    assert client.get(f"/rounds/{accepted['round_id']}").json() == original_round
    assert usage_of(worker, client) == usage


def test_excluded_replacement_survives_removal_of_its_receipt_anchor_at_acceptance(matched_task):
    client, worker, path, body, old = matched_task
    accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0)).json()
    worker.complete_job(worker.claim_job("old"), "old", {"failure": {"code": "test", "message": "受控失败", "retryable": False}}, outcome="failed")
    finish_package_report(worker)
    original_round = client.get(f"/rounds/{accepted['round_id']}").json()
    anchor = checked_file(client, worker, "未匹配文件.xlsx")
    replacement = checked_file(client, worker, "未选补件.xlsx")
    original = {**body["files"][0], "preferred_rule_version_id": old["id"]}
    excluded = {**replacement, "selection": "unselected", "replacement_of_file_version_id": original["file_version_id"], "preferred_rule_version_id": old["id"]}
    command = {**body, "request_id": str(uuid.uuid4()), "predecessor_id": accepted["round_id"], "files": [anchor, original, excluded]}
    response = client.post("/audit-tasks", json=command)
    assert response.status_code == 202, response.text
    next_path = f"/audit-tasks/{response.json()['id']}"
    job = worker.claim_job("unmatched-anchor")
    assert job.payload["source_file_version_id"] == anchor["file_version_id"]
    assert worker.complete_job(job, "unmatched-anchor", {"source_file_version_id": anchor["file_version_id"], "matching_status": "unmatched"})
    process_claimed(worker, worker.claim_job("original"), "original", rule_ai=MetadataAI())
    assert worker.claim_job("no-excluded-analysis") is None
    next_round = client.post(next_path + "/confirm", json=confirmation_command(client, next_path, 0))
    assert next_round.status_code == 201, next_round.text
    current = client.get(next_path).json()
    assert current["files"][0]["selection"] == "removed"
    assert current["files"][2]["selection"] == "unselected"
    assert current["files"][2]["replacement_of_file_version_id"] == original["file_version_id"]
    assert [item["file_version_id"] for item in client.get(f"/rounds/{next_round.json()['round_id']}").json()["inputs"]] == [original["file_version_id"]]
    assert client.get(f"/rounds/{accepted['round_id']}").json() == original_round


@pytest.mark.parametrize("subject", ["bob", "carol"])
def test_reaudit_source_authorization_and_scope_cannot_be_bypassed(matched_task, subject):
    client, worker, path, body, old = matched_task
    accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0)).json()
    worker.complete_job(worker.claim_job("old"), "old", {"failure": {"code": "test", "message": "受控失败", "retryable": False}}, outcome="failed")
    original = client.get(path).json()
    command = {
        **body,
        "request_id": str(uuid.uuid4()),
        "predecessor_id": accepted["round_id"],
        "customer_preference": "蔚来",
        "files": [{**body["files"][0], "preferred_rule_version_id": old["id"]}],
    }
    assert client.post("/audit-tasks", json=command).status_code == 409
    assert client.get(path).json() == original
    assert client.post("/isolated-dev/sessions", json={"subject": subject}).status_code == 200
    if subject == "bob":
        # Another member of the enterprise may re-audit the round as their own task, under the same scope rules.
        assert client.get(f"/rounds/{accepted['round_id']}/reaudit-inputs").status_code == 200
        assert client.post("/audit-tasks", json=command).status_code == 409
        assert [row["id"] for row in client.get("/audit-tasks").json()["tasks"]] == [original["id"]]
    else:
        denied_read = client.get(f"/rounds/{accepted['round_id']}/reaudit-inputs")
        denied_create = client.post("/audit-tasks", json=command)
        for response in (denied_read, denied_create):
            assert response.status_code == 403
            assert response.json() == {"error": "access_denied"}
        assert client.get("/audit-tasks").json()["tasks"] == []
    assert client.post("/isolated-dev/sessions", json={"subject": "alice"}).status_code == 200
    assert client.get(path).json() == original
    assert [row["id"] for row in client.get("/audit-tasks").json()["tasks"]] == [original["id"]]


def test_unrelated_task_cannot_pin_a_superseded_rule(matched_task, publish_control_plan_release):
    client, worker, _path, body, old = matched_task
    publish_control_plan_release("修订要求", "必须填写可追溯的零件号")
    command = {**body, "request_id": str(uuid.uuid4()), "files": [{**body["files"][0], "preferred_rule_version_id": old["id"]}]}
    denied = client.post("/audit-tasks", json=command)
    assert denied.status_code == 409
    assert denied.json() == {"error": "rule_candidate_expired"}
    assert rounds_of(worker, client) == []


def test_only_the_released_rule_can_be_selected_explicitly(task_system, released_control_plan):
    client, worker = task_system
    file = checked_file(client, worker)
    authored = historical_rule(worker, title="开发中的规则")
    request = {"request_id": str(uuid.uuid4()), "customer_preference": "理想"}
    refused = client.post("/audit-tasks", json={**request, "files": [{**file, "preferred_rule_version_id": authored["id"]}]})
    assert refused.status_code == 409 and refused.json() == {"error": "rule_candidate_expired"}
    task = client.post("/audit-tasks", json={**request, "files": [{**file, "preferred_rule_version_id": released_control_plan["id"]}]})
    assert task.status_code == 202
    process_claimed(worker, worker.claim_job("explicit"), "explicit", rule_ai=MetadataAI())
    current = client.get(f"/audit-tasks/{task.json()['id']}").json()
    assert current["files"][0]["match"]["rule"]["id"] == released_control_plan["id"]


def test_native_preparation_freezes_the_released_rule_after_an_explicit_rematch(task_system, released_control_plan):
    client, worker = task_system
    file = checked_file(client, worker)
    first = historical_rule(worker, title="规则 A")
    chosen = released_control_plan
    preparation = upload_preparation([file])
    draft_id = str(uuid.uuid4())
    draft_path = f"/drafts/{draft_id}"
    assert client.post("/drafts", json={"request_id": draft_id, "upload_preparation": preparation}).status_code == 201
    saved = client.put(draft_path, json={"expected_revision": 0, "upload_preparation": preparation})
    assert saved.status_code == 200 and saved.json()["preparation_revision"] == 1
    original_objects = dict(worker.objects.data)
    promoted = client.post(
        "/audit-tasks",
        json={"request_id": str(uuid.uuid4()), "source_draft_id": draft_id, "expected_draft_revision": 1, "customer_preference": "理想", "files": [file]},
    )
    assert promoted.status_code == 202, promoted.text
    task = promoted.json()
    assert task["id"] == draft_id and task["source_draft_id"] == draft_id and task["input_revision"] == 0
    path = f"/audit-tasks/{draft_id}"
    process_claimed(worker, worker.claim_job("ambiguous-recognition"), "ambiguous-recognition", rule_ai=MetadataAI())
    preview = client.get(path).json()
    assert preview["files"][0]["match"]["rule"]["id"] == chosen["id"] != first["id"]
    assert rounds_of(worker, client) == []

    rematch = {
        "request_id": str(uuid.uuid4()),
        "task_id": draft_id,
        "expected_revision": 0,
        "customer_preference": "理想",
        "files": [{**file, "preferred_rule_version_id": chosen["id"]}],
    }
    changed = client.post("/audit-tasks", json=rematch)
    assert changed.status_code == 202, changed.text
    assert changed.json()["id"] == draft_id and changed.json()["input_revision"] == 1
    process_claimed(worker, worker.claim_job("chosen-recognition"), "chosen-recognition", rule_ai=MetadataAI())
    matched = client.get(path).json()
    assert matched["files"][0]["match"]["state"] == "matched"
    assert matched["files"][0]["match"]["rule"]["id"] == chosen["id"]
    confirmation = confirmation_command(client, path, 1)
    accepted = client.post(path + "/confirm", json=confirmation)
    assert accepted.status_code == 201, accepted.text
    result = accepted.json()
    frozen = client.get(f"/rounds/{result['round_id']}").json()
    assert result["id"] == draft_id and result["source_draft_id"] == draft_id
    assert frozen["source_draft_id"] == draft_id
    assert len(frozen["inputs"]) == 1
    source = frozen["inputs"][0]
    assert source["file_version_id"] == file["file_version_id"] and source["role"] == "target"
    assert source["rule_version_id"] == chosen["id"] != first["id"]
    assert source["rule"]["id"] == chosen["id"]
    assert source["rule"]["body"]["rules"] == chosen["body"]["rules"]
    assert source["rule"]["body"]["checker_binding"] == {"1": "checker:check"}
    assert client.post(path + "/confirm", json=confirmation).json()["round_id"] == frozen["id"]
    restored = client.get(draft_path).json()
    assert restored["id"] == draft_id and restored["task_id"] == draft_id
    assert restored["upload_preparation"] == preparation
    assert [row["id"] for row in client.get("/audit-tasks").json()["tasks"]] == [draft_id]
    assert [row["id"] for row in rounds_of(worker, client)] == [frozen["id"]]
    assert usage_of(worker, client) == []
    assert worker.objects.data == original_objects
    assert worker.claim_job("one-audit").round_id == frozen["id"]
    assert worker.claim_job("no-extra-recognition-or-audit") is None


@pytest.mark.parametrize("customer", [None, "", "uaes"])
def test_a_new_task_names_a_registered_customer(task_system, customer):
    client, worker = task_system
    file = checked_file(client, worker)
    body = {"request_id": str(uuid.uuid4()), "files": [file], **({} if customer is None else {"customer_preference": customer})}
    response = client.post("/audit-tasks", json=body)
    assert (response.status_code, response.json()) == (400, {"error": "customer_required"})
    assert client.get("/audit-tasks").json()["tasks"] == []
    assert worker.claim_job("none") is None


def test_concurrent_creation_coalesces_and_changed_inputs_cannot_replace_it(task_system):
    client, worker = task_system
    file = checked_file(client, worker)
    other = checked_file(client, worker, "另一份控制计划.xlsx")
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: client.post("/audit-tasks", json=body), range(2)))
    assert [response.status_code for response in responses] == [202, 202]
    assert responses[0].json() == responses[1].json()
    conflict = client.post("/audit-tasks", json={**body, "files": [other]})
    assert conflict.status_code == 409
    assert conflict.json() == {"error": "idempotency_conflict"}
    assert client.post("/audit-tasks", json={**body, "customer_preference": "蔚来"}).status_code == 409
    task = responses[0].json()
    assert client.get(f"/audit-tasks/{task['id']}").json() == task
    assert worker.claim_job("one-recognition").payload["task_id"] == task["id"]
    assert worker.claim_job("duplicate-recognition") is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        additional = list(pool.map(lambda _: client.post("/audit-tasks", json={**body, "request_id": str(uuid.uuid4())}), range(2)))
    assert [response.status_code for response in additional] == [202, 202]
    assert {int(response.json()["number"].rsplit("-", 1)[1]) for response in additional} == {2, 3}
    page = client.get("/audit-tasks", params={"limit": 1}).json()
    assert len(page["tasks"]) == 1
    assert page["next_offset"] == 1
    assert len(client.get("/audit-tasks", params={"offset": page["next_offset"]}).json()["tasks"]) == 2


def test_rematching_keeps_the_task_and_ignores_a_previous_revision_result(task_system):
    client, worker = task_system
    first = checked_file(client, worker, "附件.xlsx", "说明附件")
    replacement = checked_file(client, worker, "新版说明.xlsx", "说明附件")
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [first, replacement]}
    task = client.post("/audit-tasks", json=body).json()
    old_jobs = [worker.claim_job("old") for _ in range(2)]
    revised = {**body, "request_id": str(uuid.uuid4()), "task_id": task["id"], "expected_revision": 0, "files": [{**first, "selection": "removed", "removal_reason": "由新版替换"}, replacement]}
    response = client.post("/audit-tasks", json=revised)
    assert response.status_code == 202
    current = response.json()
    assert current["id"] == task["id"]
    assert current["number"] == task["number"]
    assert current["input_revision"] == 1
    assert current["recognition_request_id"] == revised["request_id"]
    assert current["files"][0]["match"] is None
    assert current["files"][1]["validation_id"] == replacement["validation_id"]
    for job in old_jobs:
        assert worker.complete_job(job, "old", {"source_file_version_id": job.payload["source_file_version_id"], "matching_status": "unmatched"})
    path = f"/audit-tasks/{task['id']}"
    assert client.get(path).json() == current
    process_claimed(worker, worker.claim_job("new"), "new", rule_ai=UnknownTypeAI())
    recovered = client.get(path).json()
    assert recovered["state"] == "pending_confirm"
    assert recovered["files"][1]["match"]["state"] == "unmatched"
    assert client.post("/audit-tasks", json=revised).json() == recovered
    assert client.post("/audit-tasks", json=body).json() == recovered
    assert len(client.get("/audit-tasks").json()["tasks"]) == 1
    assert rounds_of(worker, client) == []
    assert usage_of(worker, client) == []


def test_recognition_receipts_survive_lost_responses_and_keep_their_original_revision(task_system):
    client, worker = task_system
    file = checked_file(client, worker)
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}
    task = client.post("/audit-tasks", json=body).json()
    request_id = str(uuid.uuid4())
    path = f"/audit-tasks/{task['id']}/recognitions/"
    assert client.get(path + request_id).json() == {"request_id": request_id, "task_id": task["id"], "state": "unknown", "input_revision": None, "task": None}
    revised = {**body, "request_id": request_id, "task_id": task["id"], "expected_revision": 0, "customer_preference": "蔚来"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: client.post("/audit-tasks", json=revised), range(2)))
    assert [reply.status_code for reply in replies] == [202, 202]
    current = replies[0].json()
    assert replies[1].json() == current
    assert client.get(path + request_id).json() == {"request_id": request_id, "task_id": task["id"], "state": "accepted", "input_revision": 1, "task": current}
    assert client.get(path + body["request_id"]).json() == {"request_id": body["request_id"], "task_id": task["id"], "state": "accepted", "input_revision": 0, "task": current}
    conflict = client.post("/audit-tasks", json={**revised, "customer_preference": "UAES"})
    assert conflict.status_code == 409
    assert conflict.json() == {"error": "idempotency_conflict"}
    recreated = client.post("/audit-tasks", json={**body, "request_id": request_id})
    assert recreated.status_code == 409
    assert recreated.json() == {"error": "idempotency_conflict"}
    assert len(client.get("/audit-tasks").json()["tasks"]) == 1


def test_competing_revisions_and_stale_zero_match_end_cannot_replace_current_input(task_system):
    client, worker = task_system
    file = checked_file(client, worker, "附件.xlsx", "说明附件")
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}
    task = client.post("/audit-tasks", json=body).json()
    process_claimed(worker, worker.claim_job("initial"), "initial", rule_ai=UnknownTypeAI())
    revisions = [{**body, "task_id": task["id"], "expected_revision": 0, "request_id": str(uuid.uuid4()), "customer_preference": customer} for customer in ("UAES", "蔚来")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda item: client.post("/audit-tasks", json=item), revisions))
    assert sorted(reply.status_code for reply in replies) == [202, 409]
    loser = next(reply for reply in replies if reply.status_code == 409)
    assert loser.json() == {"error": "task_revision_conflict"}
    process_claimed(worker, worker.claim_job("current"), "current", rule_ai=UnknownTypeAI())
    path = f"/audit-tasks/{task['id']}"
    current = client.get(path).json()
    assert current["input_revision"] == 1
    assert current["files"][0]["match"]["state"] == "unmatched"
    stale = client.post(path + "/end", json={"expected_revision": 0})
    assert stale.status_code == 409
    assert stale.json() == {"error": "task_revision_conflict"}
    assert client.get(path).json() == current
    ended = client.post(path + "/end", json={"expected_revision": 1, "removals": [{"file_version_id": file["file_version_id"], "removal_reason": "无可用规则"}]})
    assert ended.status_code == 200
    assert ended.json()["state"] == "completed"
    assert ended.json()["files"][0]["selection"] == "removed"
    assert ended.json()["files"][0]["removal_reason"] == "无可用规则"
    assert client.post(path + "/end", json={"expected_revision": 1, "removals": [{"file_version_id": file["file_version_id"], "removal_reason": "无可用规则"}]}).json() == ended.json()


def test_superseded_queued_recognition_does_not_read_the_file_or_call_the_model(task_system):
    client, worker = task_system
    file = checked_file(client, worker)
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}
    task = client.post("/audit-tasks", json=body).json()
    revised = {**body, "request_id": str(uuid.uuid4()), "task_id": task["id"], "expected_revision": 0}
    assert client.post("/audit-tasks", json=revised).status_code == 202
    old = worker.claim_job("superseded")

    class MustNotCallAI:
        def __call__(self, *_args, **_request):
            pytest.fail("superseded recognition must not start model work")

    assert process_claimed(worker, old, "superseded", rule_ai=MustNotCallAI()) == {"error": "recognition_superseded"}
    current = worker.claim_job("current")
    process_claimed(worker, current, "current", rule_ai=MetadataAI())
    assert client.get(f"/audit-tasks/{task['id']}").json()["state"] == "pending_confirm"


def test_rematching_requires_retained_file_provenance_and_exact_file_validations(task_system):
    client, worker = task_system
    first, second = checked_file(client, worker), checked_file(client, worker, "另一份.xlsx")
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [first, second]}
    task = client.post("/audit-tasks", json=body).json()
    revise = {**body, "request_id": str(uuid.uuid4()), "task_id": task["id"], "expected_revision": 0}
    assert client.post("/audit-tasks", json={**revise, "files": [second]}).json() == {"error": "task_file_provenance_required"}
    wrong_receipt = [{**first, "validation_id": second["validation_id"]}, second]
    assert client.post("/audit-tasks", json={**revise, "files": wrong_receipt}).json() == {"error": "file_validation_required"}
    assert client.get(f"/audit-tasks/{task['id']}").json() == task
    unknown_id = str(uuid.uuid4())
    assert client.get(f"/audit-tasks/{unknown_id}/recognitions/{unknown_id}").json()["state"] == "unknown"


def test_recognition_request_collision_does_not_expose_another_tenants_job(task_system):
    client, worker = task_system
    file = checked_file(client, worker)
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}
    task = client.post("/audit-tasks", json=body).json()
    assert worker.claim_job("held-original") is not None
    task = client.get(f"/audit-tasks/{task['id']}").json()
    client.cookies.clear()
    assert client.post("/isolated-dev/sessions", json={"subject": "carol"}).status_code == 200
    foreign = checked_file(client, worker)
    client.cookies.clear()
    assert client.post("/isolated-dev/sessions", json={"subject": "alice"}).status_code == 200
    revise = {**body, "task_id": task["id"], "expected_revision": 0, "request_id": foreign["validation_id"]}
    assert client.post("/audit-tasks", json=revise).status_code == 403
    assert client.get(f"/audit-tasks/{task['id']}").json() == task


def test_unselected_and_removed_files_keep_provenance_without_recognition(task_system):
    client, worker = task_system
    files = [checked_file(client, worker, name) for name in ("说明附件.xlsx", "未选择.xlsx", "已移除.xlsx")]
    files[1]["selection"] = "unselected"
    files[2].update(selection="removed", removal_reason="本次不审核")
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": files}
    task = client.post("/audit-tasks", json=body).json()
    assert [row["selection"] for row in task["files"]] == ["selected", "unselected", "removed"]
    assert [row["file"]["id"] for row in task["files"]] == [row["file_version_id"] for row in files]
    assert task["files"][1]["match"] is None
    assert task["files"][2]["removal_reason"] == "本次不审核"
    job = worker.claim_job("recognition")
    assert job.payload["source_file_version_id"] == files[0]["file_version_id"]
    assert worker.claim_job("not-selected") is None
    process_claimed(worker, job, "recognition", rule_ai=UnknownTypeAI())
    path = f"/audit-tasks/{task['id']}"
    assert client.get(path).json()["estimated_points"] == 0
    assert client.post(path + "/end", json={"expected_revision": 0}).status_code == 200


def historical_rule(worker, *, title="客户控制计划", customers=("理想",), case_context=None):
    """A rule row an enterprise authored before rules came only from the repository release."""
    from product.db import connect
    from product.fixtures import TENANT_A

    rule = {
        "id": str(uuid.uuid4()),
        "title": title,
        "body": {
            "kind": "engine",
            "type": "控制计划",
            "rule_profile": "v3",
            "customers": list(customers),
            "models": [],
            "parts": [],
            "rules": [{"id": "1", "category": "身份", "priority": None, "rule_to_check": "必须填写零件号", "type_of_rule": "table"}],
        },
    }
    with connect(worker.settings, "migrator") as conn:
        conn.execute(
            "INSERT INTO product.rule_versions (id,tenant_id,title,body,case_context) VALUES (%s,%s,%s,%s,%s)",
            (rule["id"], TENANT_A, title, Jsonb(rule["body"]), Jsonb(case_context or {})),
        )
    return rule


def test_authoring_scope_is_retained_but_only_released_rules_enter_the_round(task_system, released_control_plan):
    client, worker = task_system
    worker.settings.usage_charge_enabled = False
    target = checked_file(client, worker)
    reference = checked_file(client, worker, "特殊特性清单.xlsx", "过程特殊特性清单")
    reference["reference_only"] = True
    legacy = historical_rule(worker, customers=(), case_context={"customer_scope": "all"})
    listed = {row["id"]: row for row in client.get("/rules").json()["rules"]}
    assert listed[legacy["id"]]["customer_scope"] == "all"
    task = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [target, reference]}).json()
    for _ in range(2):
        process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=MetadataAI())
    path = f"/audit-tasks/{task['id']}"
    matched = client.get(path).json()
    assert [row["match"]["state"] for row in matched["files"]] == ["matched", "reference"]
    assert matched["files"][0]["match"]["rule"]["id"] == released_control_plan["id"]
    assert matched["estimated_points"] == 500
    command = confirmation_command(client, path, 0)
    response = client.post(path + "/confirm", json=command)
    assert response.status_code == 201, response.text
    accepted = response.json()
    assert accepted["progress"] == {"completed": 0, "total": 1}
    assert [row["selection"] for row in accepted["files"]] == ["selected", "selected"]
    assert accepted["files"][1]["audit"] is None
    assert client.post(path + "/confirm", json=command).json() == accepted
    round = client.get(f"/rounds/{accepted['round_id']}").json()
    assert {row["file_version_id"]: (row["role"], (row["rule"] or {}).get("id")) for row in round["inputs"]} == {
        target["file_version_id"]: ("target", released_control_plan["id"]),
        reference["file_version_id"]: ("reference", None),
    }
    assert usage_of(worker, client) == []
    audit = worker.claim_job("reference-test")
    assert worker.complete_job(
        audit, "reference-test", {"findings": [], "coverage": {"rule_items": [{"file_version_id": target["file_version_id"], "id": "1", "coverage": "unsupported"}]}}, "succeeded"
    )
    finish_package_report(worker)
    finished = client.get(path).json()
    assert (finished["state"], finished["progress"]) == ("completed", {"completed": 1, "total": 1})
    assert finished["files"][1]["match"]["state"] == "reference"
    assert finished["files"][1]["audit"] is None
    assert client.get(f"/rules/{legacy['id']}").json()["body"] == legacy["body"]


def test_two_tasks_do_not_silently_change_a_previous_matching_receipt(task_system, publish_control_plan_release):
    client, worker = task_system
    file = checked_file(client, worker)
    publish_control_plan_release()
    body = {"customer_preference": "理想", "files": [file]}
    first = client.post("/audit-tasks", json={**body, "request_id": str(uuid.uuid4())}).json()
    new = publish_control_plan_release("客户控制计划第二版", "必须填写可追溯的零件号")
    second = client.post("/audit-tasks", json={**body, "request_id": str(uuid.uuid4())}).json()
    first_job = worker.claim_job("first")
    second_job = worker.claim_job("second")
    process_claimed(worker, second_job, "second", rule_ai=MetadataAI())
    first_path, second_path = f"/audit-tasks/{first['id']}", f"/audit-tasks/{second['id']}"
    assert client.get(first_path).json()["state"] == "matching"
    second_result = client.get(second_path).json()
    assert second_result["files"][0]["match"]["rule"]["id"] == new["id"]
    process_claimed(worker, first_job, "first", rule_ai=MetadataAI())
    first_result = client.get(first_path).json()
    assert "rule_candidate_expired" in first_result["files"][0]["match"]["gaps"]
    assert first_result["files"][0]["match"]["metadata"]["part_number"] == "P-1"
    assert first_result["estimated_points"] is None
    assert client.get(second_path).json() == second_result
    assert client.post(first_path + "/end", json={"expected_revision": 0}).status_code == 409
    assert client.get(first_path).json() == first_result
    assert client.get(first_path.upper().replace("/AUDIT-TASKS/", "/audit-tasks/")).json() == first_result


def test_three_document_types_match_their_own_rules_without_accepting_an_audit(task_system, publish_control_plan_release):
    client, worker = task_system
    files, rules = [], []
    for document_type, group in (("PFMEA", "L07"), ("控制计划", "L08"), ("过程流程图", "L11")):
        file = checked_file(client, worker, document_type + ".xlsx", document_type)
        files.append(file)
        rules.append(publish_control_plan_release("客户" + document_type, group=group))
    response = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": files})
    assert response.status_code == 202
    task = response.json()
    for _ in files:
        process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=MetadataAI())
    recovered = client.get(f"/audit-tasks/{task['id']}").json()
    assert recovered["state"] == "pending_confirm"
    assert [row["match"]["rule"]["id"] for row in recovered["files"]] == [rule["id"] for rule in rules]
    assert [row["match"]["document_type"] for row in recovered["files"]] == [rule["body"]["type"] for rule in rules]
    assert recovered["estimated_points"] == 1500
    assert recovered["round_id"] is None
    assert rounds_of(worker, client) == []
    assert usage_of(worker, client) == []


@pytest.mark.parametrize("source_missing", [False, True], ids=["readable-ng", "source-read-error"])
def test_confirmation_freezes_three_matched_targets_once_and_restores_the_same_round(task_system, source_missing, publish_control_plan_release):
    client, worker = task_system
    worker.settings.usage_charge_enabled = False
    files, rules = [], []
    for document_type, group in (("PFMEA", "L07"), ("控制计划", "L08"), ("过程流程图", "L11")):
        file = checked_file(client, worker, document_type + ".xlsx", document_type)
        files.append(file)
        rules.append(publish_control_plan_release("客户" + document_type, group=group))
    task = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": files}).json()
    for _ in files:
        process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=MetadataAI())
    path = f"/audit-tasks/{task['id']}"
    command = confirmation_command(client, path, 0)
    response = client.post(path + "/confirm", json=command)
    assert response.status_code == 201, response.text
    accepted = response.json()
    assert accepted["state"] == "reviewing"
    assert accepted["acceptance"] == {"request_id": command["request_id"], "state": "accepted", "reason": None}
    assert accepted["progress"] == {"completed": 0, "total": 3}
    round = client.get(f"/rounds/{accepted['round_id']}").json()
    assert round["source_draft_id"] == task["id"]
    assert {row["file_version_id"]: row["rule_version_id"] for row in round["inputs"]} == {file["file_version_id"]: rule["id"] for file, rule in zip(files, rules)}
    assert all(row["role"] == "target" for row in round["inputs"])
    assert all(row["audit"]["round_id"] == accepted["round_id"] for row in accepted["files"])
    # The admitted round still runs on the executor built for its original release.
    publish_control_plan_release(group="L07", update_executor=False, checker_source=PART_NUMBER_CHECKER + "\n# New immutable program after admission\n")
    assert client.post(path + "/confirm", json=command).json() == accepted
    client.cookies.clear()
    assert client.post("/isolated-dev/sessions", json={"subject": "alice"}).status_code == 200
    assert client.get(path, params={"request_id": command["request_id"]}).json() == accepted
    summaries = client.get("/audit-tasks", params={"state": "reviewing"}).json()["tasks"]
    assert len(summaries) == 1
    assert_task_summary(summaries[0], accepted)
    assert len(rounds_of(worker, client)) == 1
    assert usage_of(worker, client) == []
    job = worker.claim_job("one-audit")
    assert job.round_id == accepted["round_id"]
    assert worker.claim_job("no-second-audit") is None
    if source_missing:
        # Fail the existing object-storage boundary, not an internal checker.
        key = next(key for key in worker.objects.data if key.endswith("/versions/" + files[1]["file_version_id"]))
        worker.objects.delete(key)
    process_claimed(worker, job, "one-audit")
    reporting = client.get(path).json()
    assert reporting["state"] == "reviewing"
    assert [row["audit"]["report"]["state"] for row in reporting["files"]] == (["pending", "not_eligible", "pending"] if source_missing else ["pending", "pending", "pending"])
    for _ in range(2 if source_missing else 3):
        report_job = worker.claim_job("file-report")
        assert report_job.kind == "report_pdf"
        process_claimed(worker, report_job, "file-report")
    finish_package_report(worker)
    finished = client.get(path).json()
    assert finished["state"] == "completed"
    assert finished["completion_reason"] == "processed"
    assert finished["progress"] == {"completed": 3, "total": 3}
    assert [row["audit"]["execution"] for row in finished["files"]] == (["completed", "review_failed", "completed"] if source_missing else ["completed", "completed", "completed"])
    assert [row["audit"]["checks"][0]["coverage"] for row in finished["files"]] == ["executed", "executed", "executed"]
    assert [row["audit"]["checks"][0]["finding"]["status"] for row in finished["files"]] == (["NG", "ERR", "NG"] if source_missing else ["NG", "NG", "NG"])
    assert [row["audit"]["conclusion"] for row in finished["files"]] == (["NG", "UNKNOWN", "NG"] if source_missing else ["NG", "NG", "NG"])
    assert [row["audit"]["report"]["state"] for row in finished["files"]] == (["ready", "not_eligible", "ready"] if source_missing else ["ready", "ready", "ready"])
    summaries = client.get("/audit-tasks", params={"state": "completed"}).json()["tasks"]
    assert len(summaries) == 1
    assert_task_summary(summaries[0], finished)


def test_tenant_peer_reads_the_task_round_and_original_but_cannot_change_them(task_system, released_control_plan):
    client, worker = task_system
    worker.settings.usage_charge_enabled = False
    file = checked_file(client, worker)
    task = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}).json()
    process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=MetadataAI())
    path = f"/audit-tasks/{task['id']}"
    command = confirmation_command(client, path, 0)
    accepted = client.post(path + "/confirm", json=command).json()
    version = accepted["files"][0]["file"]
    round_path = f"/rounds/{accepted['round_id']}"
    client.cookies.clear()
    assert client.post("/isolated-dev/sessions", json={"subject": "bob"}).status_code == 200
    shared = client.get(path)
    assert shared.status_code == 200, shared.text
    assert shared.json()["creator"]["mine"] is False
    assert client.post(path + "/confirm", json=command).status_code == 403
    assert client.get(round_path).status_code == 200
    assert [row["id"] for row in rounds_of(worker, client)] == [accepted["round_id"]]
    source = f"/files/{version['file_id']}/versions/{version['id']}"
    assert client.get(round_path + source + "/download").status_code == 200
    assert client.put(round_path + "/reviews", json={"item_key": "1", "judgment": "confirm", "rationale": "peer", "next_step": "", "version": 0}).status_code == 403
    client.cookies.clear()
    assert client.post("/isolated-dev/sessions", json={"subject": "carol"}).status_code == 200
    assert client.get(path).status_code == 403
    assert client.get(round_path).status_code == 403
    assert rounds_of(worker, client) == []
    assert client.get(round_path + source + "/download").status_code == 403
    assert client.get(round_path + source + "/preview").status_code == 403
    assert client.get(source + "/office", params={"round_id": accepted["round_id"]}).status_code == 403


def test_task_creation_requires_the_exact_completed_file_validation_receipt(task_system):
    client, worker = task_system
    first = checked_file(client, worker)
    other = checked_file(client, worker, "另一份.xlsx")
    request = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [{**first, "validation_id": other["validation_id"]}]}
    assert client.post("/audit-tasks", json=request).status_code == 409
    assert client.get("/audit-tasks").json()["tasks"] == []
    assert worker.claim_job("not-accepted") is None
    # Upload readiness alone is not a content check. A queued receipt cannot qualify.
    version = client.get(f"/file-validations/{first['validation_id']}").json()
    queued = {"request_id": str(uuid.uuid4()), "source_file_id": version["source_file_id"], "source_file_version_id": first["file_version_id"]}
    assert client.post("/file-validations", json=queued).status_code == 202
    assert client.post("/audit-tasks", json={**request, "files": [{**first, "validation_id": queued["request_id"]}]}).status_code == 409
    assert client.get("/audit-tasks").json()["tasks"] == []


def test_authoring_duplicates_do_not_make_released_matching_ambiguous(task_system, released_control_plan):
    client, worker = task_system
    file = checked_file(client, worker)
    historical_rule(worker)
    historical_rule(worker, title="另一套草稿控制计划")
    task = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}).json()
    process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=MetadataAI())
    path = f"/audit-tasks/{task['id']}"
    recovered = client.get(path).json()
    assert recovered["files"][0]["match"]["state"] == "matched"
    assert recovered["files"][0]["match"]["rule"]["id"] == released_control_plan["id"]
    assert client.post(path + "/end", json={"expected_revision": 0}).status_code == 409
    assert rounds_of(worker, client) == []


def test_reference_only_task_can_end_without_a_round_report_or_charge(task_system):
    client, worker = task_system
    file = checked_file(client, worker, "特殊特性清单.xlsx", "过程特殊特性清单")
    file["reference_only"] = True
    task = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}).json()
    process_claimed(worker, worker.claim_job("reference-only"), "reference-only", rule_ai=MetadataAI())
    path = "/audit-tasks/" + task["id"]
    recognized = client.get(path).json()
    assert recognized["files"][0]["match"]["state"] == "reference"
    assert recognized["estimated_points"] == 0
    assert recognized["confirmation_basis_digest"] is None
    invalid = {"request_id": str(uuid.uuid4()), "expected_revision": 0, "expected_confirmation_basis_digest": recognized["confirmation_basis_digest"]}
    refused = client.post(path + "/confirm", json=invalid)
    assert refused.status_code == 400 and refused.json() == {"error": "invalid_task_confirmation"}
    ended = client.post(path + "/end", json={"expected_revision": 0})
    assert ended.status_code == 200, ended.text
    assert ended.json()["state"] == "completed"
    assert ended.json()["round_id"] is None
    assert ended.json()["files"][0]["selection"] == "selected"
    assert usage_of(worker, client) == []
    assert rounds_of(worker, client) == []


def test_task_is_read_by_the_enterprise_and_changed_only_by_its_creator(task_system):
    client, worker = task_system
    file = checked_file(client, worker)
    source_id = client.get(f"/file-validations/{file['validation_id']}").json()["source_file_id"]
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}
    task = client.post("/audit-tasks", json=body).json()
    worker.claim_job("recognition")
    for subject in ("bob", "carol"):
        client.cookies.clear()
        assert client.post("/isolated-dev/sessions", json={"subject": subject}).status_code == 200
        if subject == "bob":
            # Same enterprise: the task, its file and its listing are visible, marked as someone else's.
            assert client.get(f"/files/{source_id}/versions/{file['file_version_id']}").status_code == 200
            assert [(row["id"], row["creator"]["mine"]) for row in client.get("/audit-tasks").json()["tasks"]] == [(task["id"], False)]
            shared = client.get(f"/audit-tasks/{task['id']}")
            assert shared.status_code == 200, shared.text
            assert shared.json()["creator"]["mine"] is False
        else:
            assert client.get(f"/files/{source_id}/versions/{file['file_version_id']}").status_code == 403
            assert client.get("/audit-tasks").json()["tasks"] == []
            assert client.get(f"/audit-tasks/{task['id']}").status_code == 403
        assert client.get(f"/audit-tasks/{task['id']}/recognitions/{task['id']}").status_code == 403
        assert client.post(f"/audit-tasks/{task['id']}/end", json={"expected_revision": 0}).status_code == 403
        assert client.post("/audit-tasks", json=body).status_code == 403
    client.cookies.clear()
    assert client.get(f"/audit-tasks/{task['id']}").status_code == 401


def test_failed_and_unknown_recognition_are_not_definitive_zero_matches(task_system):
    client, worker = task_system
    file = checked_file(client, worker)
    task = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}).json()
    job = worker.claim_job("original")
    # Inject a lost heartbeat through the database boundary; no replacement worker.
    with worker._conn() as conn:
        conn.execute("UPDATE engine.jobs SET lease_until = now() - interval '1 second' WHERE id = %s", (job.id,))
    path = f"/audit-tasks/{task['id']}"
    unknown = client.get(path).json()
    assert unknown["state"] == "matching"
    assert unknown["files"][0]["match"]["gaps"] == ["matching_result_unknown"]
    assert client.post(path + "/end", json={"expected_revision": 0}).status_code == 409
    assert worker.claim_job("replacement") is None
    assert not worker.complete_job(job, "replacement", {"matching_status": "unmatched"})

    class UnavailableAI:
        def __call__(self, *_args, **_request):
            raise RuntimeError("private provider failure")

    process_claimed(worker, job, "original", rule_ai=UnavailableAI())
    failed = client.get(path).json()
    assert failed["state"] == "pending_confirm"
    assert failed["files"][0]["match"]["state"] == "failed"
    assert failed["estimated_points"] is None
    assert "private provider" not in json.dumps(failed)
    assert client.post(path + "/end", json={"expected_revision": 0}).status_code == 409
    assert rounds_of(worker, client) == []


@pytest.mark.parametrize("saved", [False, True])
def test_user_can_end_after_unselecting_all_matched_targets(task_system, released_control_plan, saved):
    client, worker = task_system
    file = checked_file(client, worker)
    task = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}).json()
    process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=MetadataAI())
    path = f"/audit-tasks/{task['id']}"
    assert client.get(path).json()["files"][0]["match"]["state"] == "matched"
    confirmation = confirmation_command(client, path, 0)
    assert client.post(path + "/end", json={"expected_revision": 0}).status_code == 409
    command = {"expected_revision": 0, "unselected_file_version_ids": [file["file_version_id"]]}
    if saved:
        preparation = upload_preparation([{**file, "selection": "unselected"}])
        change = {"task_revision": 0, "expected_revision": 0, "upload_preparation": preparation}
        assert client.put("/drafts/" + task["id"], json=change).status_code == 200
        assert client.post(path + "/end", json=command).status_code == 409
        assert client.post(path + "/end", json={"expected_revision": 0, "expected_upload_revision": 1}).status_code == 409
        command["expected_upload_revision"] = 1
    ended = client.post(path + "/end", json=command)
    assert ended.status_code == 200, ended.text
    assert ended.json()["state"] == "completed"
    assert ended.json()["files"][0]["selection"] == "unselected"
    assert ended.json()["round_id"] is None
    assert ended.json()["estimated_points"] == 0
    report = finish_precheck(client, worker, path)
    assert report["conclusion"] == "not_run" and "未勾选" in report["no_target_reason"]
    import pymupdf

    with pymupdf.open(stream=client.get(path + "/precheck/report").content, filetype="pdf") as document:
        summary = "".join(document[2].get_text().split())
    assert "能否进入正式审核：否" in summary and "未勾选" in summary
    assert client.post(path + "/end", json=command).json() == ended.json()
    assert client.post(path + "/confirm", json=confirmation).status_code == 409
    assert rounds_of(worker, client) == []
    assert usage_of(worker, client) == []


def test_editing_a_direct_task_keeps_the_initial_receipt_and_inactive_reference_intent(task_system):
    client, worker = task_system
    first = checked_file(client, worker)
    second = checked_file(client, worker, "比对资料.xlsx")
    key = str(uuid.uuid4())
    command = {"request_id": key, "customer_preference": "理想", "files": [first, second]}
    assert client.post("/audit-tasks", json=command).status_code == 202
    for _ in command["files"]:
        process_claimed(worker, worker.claim_job("identify"), "identify", rule_ai=MetadataAI())
    changed = [first, {**second, "selection": "unselected", "reference_only": True}]
    preparation = upload_preparation(changed)
    save = {"task_revision": 0, "expected_revision": 0, "upload_preparation": preparation}
    assert client.put("/drafts/" + key, json=save).status_code == 200
    revise = {"task_id": key, "expected_revision": 0, "expected_upload_revision": 1, "request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": changed}
    result = client.post("/audit-tasks", json=revise)
    assert result.status_code == 202, result.text
    assert result.json()["files"][1]["reference_only"] is True
    initial = client.get(f"/audit-tasks/{key}/recognitions/{key}").json()
    assert initial["state"] == "accepted" and initial["input_revision"] == 0
    assert initial["task"]["files"][1]["selection"] == "unselected" and initial["task"]["files"][1]["reference_only"] is True


def test_zero_target_end_rejects_foreign_or_stale_selection_intent(task_system, released_control_plan):
    client, worker = task_system
    file = checked_file(client, worker)
    task = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [file]}).json()
    process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=MetadataAI())
    path = f"/audit-tasks/{task['id']}"
    for ids in ([str(uuid.uuid4())], [file["file_version_id"], file["file_version_id"]], "not-a-list"):
        rejected = client.post(path + "/end", json={"expected_revision": 0, "unselected_file_version_ids": ids})
        assert rejected.status_code in {400, 409}
    assert client.post(path + "/end", json={"expected_revision": 1, "unselected_file_version_ids": [file["file_version_id"]]}).status_code == 409
    assert client.get(path).json()["files"][0]["selection"] == "selected"
    assert client.get(path).json()["state"] == "pending_confirm"


def test_v4_t12_explicit_reference_remains_free_and_restores_its_role(auth_store_factory):
    settings = Settings(usage_charge_enabled=False, feishu_app_id="v4-preset-task", git_sha="a" * 40)
    store = auth_store_factory(settings)
    principal = store.upsert_feishu_identity("v4-" + uuid.uuid4().hex, "owner")
    client = TestClient(create_app(settings, auth_store=store))
    client.cookies.set(SESSION_COOKIE, store.create_session(principal))
    worker = build_product_store(settings, objects=store.objects, role="worker")
    file = checked_file(client, worker, "特殊特性清单.xlsx", "过程特殊特性清单")
    command = {"request_id": str(uuid.uuid4()), "customer_preference": "蔚来", "files": [{**file, "reference_only": True}]}
    response = client.post("/audit-tasks", json=command)
    assert response.status_code == 202, response.text
    process_claimed(worker, worker.claim_job("v4-reference"), "v4-reference", rule_ai=MetadataAI())
    path = "/audit-tasks/" + response.json()["id"]
    task = client.get(path).json()
    assert task["files"][0]["match"]["state"] == "reference"
    assert task["files"][0]["reference_only"] is True
    assert task["estimated_points"] == 0
    assert task["confirmation_basis_digest"] is None
    invalid = {"request_id": str(uuid.uuid4()), "expected_revision": 0, "expected_confirmation_basis_digest": task["confirmation_basis_digest"]}
    refused = client.post(path + "/confirm", json=invalid)
    assert refused.status_code == 400 and refused.json() == {"error": "invalid_task_confirmation"}
    assert client.post(path + "/end", json={"expected_revision": 0}).status_code == 200
    assert rounds_of(worker, client) == []
    assert usage_of(worker, client) == []
    client.close()


# Task-level deep mode: choice, acceptance, per-file fallback and billing. The controlled
# Core guest has no model, so the deep review fails and the Suite programs' results stand.
# Every mode bills 500 per target file at acceptance; a committed deep result adds nothing.


@pytest.fixture
def deep_offered(monkeypatch):
    # The deep runtime and the tenant's coding model are deployment facts; this
    # test fixes them as available. test_deep_mode_is_refused_when_unavailable keeps the real check.
    monkeypatch.setattr(AuthStore, "_deep_mode_option", lambda self, conn, tenant_id: {"available": True, "reason": None})


def choose_deep(client, path, revision=0):
    response = client.put(path + "/deep-mode", json={"deep_mode": True, "expected_revision": revision})
    assert response.status_code == 200, response.text
    return response.json()


def test_deep_mode_is_chosen_before_acceptance_frozen_on_the_round_and_estimated_at_500_per_file(matched_task, deep_offered):
    client, worker, path, _body, _rule = matched_task
    task = client.get(path).json()
    assert task["deep_mode"] is False and task["estimated_points"] == 500
    assert task["deep_mode_option"] == {"available": True, "reason": None}
    standard = confirmation_command(client, path, 0)

    deep = choose_deep(client, path)
    TypeAdapter(wc.AuditTask).validate_python(deep)
    assert deep["deep_mode"] is True and deep["estimated_points"] == 500
    assert deep["input_revision"] == 0
    assert deep["confirmation_basis_digest"] not in {None, standard["expected_confirmation_basis_digest"]}
    conflict = client.put(path + "/deep-mode", json={"deep_mode": False, "expected_revision": 1})
    assert conflict.status_code == 409 and conflict.json()["error"] == "task_revision_conflict"
    # A confirmation made against the standard basis cannot start a deep audit.
    stale = client.post(path + "/confirm", json=standard)
    assert stale.status_code == 409 and stale.json()["error"] == "task_confirmation_changed"

    accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0))
    assert accepted.status_code == 201, accepted.text
    assert accepted.json()["deep_mode"] is True
    round_id = accepted.json()["round_id"]
    with worker._conn() as conn:
        assert conn.execute("SELECT deep_mode FROM product.audit_rounds WHERE id=%s", (round_id,)).fetchone() == (True,)
        payload = conn.execute("SELECT payload FROM engine.jobs WHERE audit_round_id=%s AND kind='audit'", (round_id,)).fetchone()[0]
    assert payload["analysis_mode"] == "deep"
    assert client.get(f"/rounds/{round_id}").json()["deep_mode"] is True
    summary = next(row for row in client.get("/audit-tasks").json()["tasks"] if row["id"] == accepted.json()["id"])
    assert summary["deep_mode"] is True
    locked = client.put(path + "/deep-mode", json={"deep_mode": False, "expected_revision": 0})
    assert locked.status_code == 409


def test_deep_mode_is_refused_when_unavailable(matched_task):
    client, worker, path, _body, _rule = matched_task
    # Without the deep runtime the switch is off with a reason; acceptance never falls back silently.
    socket, worker.settings.deep_controller_socket = worker.settings.deep_controller_socket, ""
    task = client.get(path).json()
    assert task["deep_mode_option"] == {"available": False, "reason": "深度审核运行环境暂不可用。"}
    refused = client.put(path + "/deep-mode", json={"deep_mode": True, "expected_revision": 0})
    assert refused.status_code == 409 and refused.json()["error"] == "deep_mode_unavailable"
    assert client.get(path).json()["deep_mode"] is False
    # A deep choice saved while the runtime was available is not accepted as standard after it goes away.
    worker.settings.deep_controller_socket = socket
    if client.get(path).json()["deep_mode_option"]["available"]:
        choose_deep(client, path)
        worker.settings.deep_controller_socket = ""
        rejected = client.post(path + "/confirm", json=confirmation_command(client, path, 0))
        assert rejected.status_code == 409 and rejected.json()["error"] == "deep_mode_unavailable"
        with worker._conn() as conn:
            assert conn.execute("SELECT count(*) FROM product.audit_rounds WHERE source_draft_id = %s", (task["id"],)).fetchone() == (0,)


def test_a_file_whose_deep_review_did_not_complete_keeps_the_standard_result_at_500(executable_task, core_system, deep_offered):
    _client, worker, path, body, _rule = executable_task
    worker.settings.feishu_free_trial_quota_points = 10_000
    client, http, _calls = billing_client(worker, {"enabled": True, "user_quota": 0, "ai_package_purchased": False})
    try:
        choose_deep(client, path)
        accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0))
        assert accepted.status_code == 201, accepted.text
        # The controlled guest has no model, so the deep review fails and the Suite programs' results stand.
        process_claimed(worker, worker.claim_job("deep-audit"), "deep-audit")
        task = client.get(path).json()
        TypeAdapter(wc.AuditTask).validate_python(task)
        target = next(row for row in task["files"] if row["file"]["id"] == body["files"][0]["file_version_id"])
        assert task["deep_mode"] is True and target["audit"]["execution"] == "completed"
        assert target["deep_review"] == {"state": "degraded", "reason": "deep_review_failed"}
        events = usage_of(worker, client)
        assert [row["consumed_points"] for row in events] == [500]
        assert [row["points"] for row in client.get("/audit-usage").json()["entries"]] == [500]
        assert core_system.audit_jobs[-1].analysis_mode == "deep"
    finally:
        client.close()
        http.close()


@pytest.mark.parametrize("state", ["completed", "degraded"])
def test_a_committed_deep_result_adds_no_charge(matched_task, deep_offered, state):
    _client, worker, path, body, _rule = matched_task
    worker.settings.feishu_free_trial_quota_points = 600
    client, http, _calls = billing_client(worker, {"enabled": True, "user_quota": 10_000, "ai_package_purchased": True})
    try:
        choose_deep(client, path)
        accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0))
        assert accepted.status_code == 201, accepted.text
        version = body["files"][0]["file_version_id"]
        claimed = worker.claim_job("deep-commit")
        review = {"state": "completed"} if state == "completed" else {"state": "degraded", "reason": "deep_review_failed"}
        result = {"findings": [], "coverage": {"checker_execution": {"analysis_mode": "deep", "targets": [{"file_version_id": version, "deep_review": review}]}}}
        assert worker.complete_job(claimed, "deep-commit", result, "succeeded") is True
        round_input = next(row for row in client.get(f"/rounds/{accepted.json()['round_id']}").json()["inputs"] if row["file_version_id"] == version)
        assert round_input["deep_review"] == review
        assert [row["consumed_points"] for row in usage_of(worker, client)] == [500]
        assert [row["points"] for row in client.get("/audit-usage").json()["entries"]] == [500]
    finally:
        client.close()
        http.close()


@pytest.mark.parametrize("deep", [False, True], ids=["standard", "deep"])
def test_leased_proof_controls_published_scope_and_counts(matched_task, deep_offered, deep):
    from audit.models import EvidenceSource, ExcelCell
    from audit.proofs import ClauseProof, Met, ReadScope

    client, worker, path, _body, rule = matched_task
    if deep:
        choose_deep(client, path)
    accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0))
    assert accepted.status_code == 201, accepted.text
    version = accepted.json()["files"][0]["file"]["id"]
    job = worker.claim_job("scope-commit")
    position = ExcelCell(sheet="Sheet", cell="C1")
    label, part = (EvidenceSource(file_version_id=version, kind="structure", locator=position, excerpt=value) for value in ("零件号", "P-1"))
    proof = ClauseProof(
        outcomes=(Met(witnesses=(label,), summary="原件标出零件号字段"), Met(witnesses=(part,), summary="零件号填写为 P-1")),
        scope=ReadScope(total=1, checked=1, searched_sources=(label, part)),
    )
    semantic = {
        "rule_version_id": rule["id"],
        "clause_id": "1",
        "diagnostic_schema_version": "2",
        "verification_scope": "checker_execution",
        "clause_proof": proof.model_dump(mode="json"),
        "sources": [source.model_dump(mode="json") for source in (label, part)],
        "checks_performed": 0,
        "assertions_performed": 99,
        "scope": {"total": 10, "checked": 0, "unknown": 10},
        "empty_scope_basis": "本文件不需要核对零件号",
        "deep_review": {"decision": "corrected", "status": "PASS", "program_status": "UNABLE", "program_reason": "原件字段待核实", "reason": "复核了原件字段"},
    }
    finding = {
        "item_key": f"{version}:rule:1",
        "classification": "身份",
        "item": "必须填写零件号",
        "priority": "P0",
        "status": "PASS",
        "suggestions": "原件没有零件号，请供应商补填。",
        "locator": {"file_version_id": version, "rule_item_id": "1", "semantic": semantic},
    }
    coverage = {"rule_items": [{"item_key": finding["item_key"], "file_version_id": version, "id": "1", "status": "PASS", "coverage": "executed"}]}
    assert worker.complete_job(job, "scope-commit", {"findings": [finding], "coverage": coverage}, "succeeded")
    with worker._conn() as conn:
        saved = conn.execute("SELECT locator FROM product.findings WHERE round_id = %s", (job.round_id,)).fetchone()[0]["semantic"]
    assert (saved["checks_performed"], saved["assertions_performed"]) == (2, 2) and "empty_scope_basis" not in saved
    check = client.get(path).json()["files"][0]["audit"]["checks"][0]
    assert check["finding"]["status"] == "PASS" and check["scope"] == {"total": 1, "checked": 1, "unknown": 0}
    expected = "深度复核订正（程序原结论 无法判断：原件字段待核实）：" if deep else ""
    assert check["finding"]["suggestions"] == expected + proof.derive_reason()
    assert ("deep_review" in check["finding"]["locator"]["semantic"]) == deep
    assert check["scope_notice"] is None


@pytest.mark.parametrize("case", ["legacy", "v1", "wrong_rule", "malformed_proof"])
def test_leased_audit_result_cannot_publish_unverified_remediation(matched_task, case):
    client, worker, path, _body, rule = matched_task
    accepted = client.post(path + "/confirm", json=confirmation_command(client, path, 0))
    assert accepted.status_code == 201, accepted.text
    task = accepted.json()
    version = task["files"][0]["file"]["id"]
    job = worker.claim_job("diagnostic-commit")
    anchor = {"kind": "structure", "file_version_id": version, "locator": {"kind": "xlsx_cell", "sheet": "控制计划", "cell": "B2"}, "excerpt": ""}
    point = {"kind": "missing_required_field", "point_id": "part", "field": "零件号", "sources": [anchor]}
    semantic = {
        "rule_version_id": rule["id"],
        "clause_id": "1",
        "rule_text": "该值应从冻结条文读取，不从结果取得",
        "sources": [anchor],
        "supply": {"kind": "missing", "document": "不应出现的旧补件动作"},
    }
    if case == "v1":
        semantic.update(
            diagnostic_schema_version="1",
            diagnostic_complete=True,
            diagnostic_points=[point, {**point, "point_id": "foreign", "sources": [{**anchor, "file_version_id": str(uuid.uuid4())}]}, {"kind": "invented", "sources": []}],
        )
    if case == "malformed_proof":
        semantic.update(diagnostic_schema_version="2", clause_proof={"outcomes": []})
    if case == "wrong_rule":
        defect = {"kind": "target_defect", "point_id": "part", "field": "零件号", "source": anchor, "actual": "", "expect": {"kind": "non_empty"}, "rule_quote": "必须填写零件号"}
        semantic.update(rule_version_id=str(uuid.uuid4()), diagnostic_schema_version="2", clause_proof={"outcomes": [{"kind": "violated", "defect": defect}]})
    finding = {
        "item_key": f"{version}:rule:1",
        "classification": "身份",
        "item": "必须填写零件号",
        "priority": "P0",
        "status": "NG",
        "suggestions": "原判保留；不能从这句文字生成整改。",
        "locator": {"file_version_id": version, "rule_item_id": "1", "semantic": semantic},
    }
    coverage = {"rule_items": [{"item_key": finding["item_key"], "file_version_id": version, "id": "1", "status": "NG", "coverage": "executed"}]}
    assert worker.complete_job(job, "diagnostic-commit", {"findings": [finding], "coverage": coverage}, "succeeded")
    with worker._conn() as conn:
        stored = conn.execute("SELECT status, suggestions, locator FROM product.findings WHERE round_id = %s", (job.round_id,)).fetchone()
        saved_item = conn.execute("SELECT coverage FROM product.audit_rounds WHERE id = %s", (job.round_id,)).fetchone()[0]["rule_items"][0]
    assert saved_item["coverage"] == "execution_error" and saved_item["status"] == stored[0] == "ERR"
    assert stored[1] == "检查程序产出的证明未通过宿主核验。"
    saved = stored[2]["semantic"]
    assert saved["diagnostic_schema_version"] == "2" and saved["sources"] == []
    assert "supply" not in saved and "diagnostic_points" not in saved
    check = client.get(path).json()["files"][0]["audit"]["checks"][0]
    assert check["execution"] == "failed" and check["evidence"] == []
    assert [row["action_kind"] for row in check["diagnostic_actions"]] == ["reread"]


def test_old_tabs_cannot_confuse_progress_with_a_report_and_polls_skip_object_storage(warned_task, monkeypatch):
    client, worker, _, path, _ = warned_task
    url = path + "/precheck"
    for suffix in ("", "/report"):
        response = client.get(url + suffix)
        assert response.status_code == 503 and response.headers["Retry-After"]
    queued = client.get(url, params={"progress": True}).json()
    poll = {"progress": True, "job_id": queued["job_id"], "input_revision": 0}

    def unavailable(*args, **kwargs):
        raise AssertionError("progress reads must not fetch any rule or original")

    with monkeypatch.context() as patch:
        patch.setattr(worker.objects, "get", unavailable)
        assert client.get(url, params=poll).json() == queued
        job = worker.claim_job("one-job")
        assert job.kind == "precheck" and client.get(url, params=poll).json()["state"] == "running"
        assert client.post("/isolated-dev/sessions", json={"subject": "carol"}).status_code == 200
        assert client.get(url, params=poll).status_code == 403
    assert client.post("/isolated-dev/sessions", json={"subject": "alice"}).status_code == 200
    process_claimed(worker, job, "one-job")
    assert client.get(url, params=poll).json()["conclusion"] == "pass"
    assert client.get(url + "/report").headers["Content-Type"].startswith("application/pdf")


def test_precheck_is_shared_across_readers_and_worker_restarts(warned_task):
    client, worker, migrator, path, version = warned_task
    with ThreadPoolExecutor(max_workers=4) as pool:
        reads = list(pool.map(lambda _: client.get(path + "/precheck?progress=true"), range(4)))
    assert [read.status_code for read in reads] == [202] * 4
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(worker.claim_job, ("worker-a", "worker-b")))
    [(owner, first)] = [(owner, job) for owner, job in zip(("worker-a", "worker-b"), claims) if job is not None]
    assert first.kind == "precheck"
    assert client.post("/isolated-dev/sessions", json={"subject": "carol"}).status_code == 200
    assert client.get(path + "/precheck/report?progress=true").status_code == 403
    assert client.post("/isolated-dev/sessions", json={"subject": "bob"}).status_code == 200
    assert client.get(path + "/precheck/report?progress=true").json()["state"] == "running"
    with migrator._conn() as conn:
        conn.execute("UPDATE engine.jobs SET lease_until = now() - interval '1 minute' WHERE id = %s", (first.id,))
    assert not worker.renew_job_lease(first, owner)
    assert not worker.complete_job(first, owner, {"error": "timeout"}, "failed")
    recovered = worker.claim_job("replacement")
    assert recovered and recovered.id == first.id and recovered.attempt > first.attempt
    assert not worker.audit_progress(first, owner, {"completed": 1, "total": 1})
    process_claimed(worker, recovered, "replacement")
    shown = client.get(path + "/precheck?progress=true")
    assert shown.status_code == 200, shown.text
    assert any(item["file_version_id"] == version and item["code"] == "L08:1" for item in shown.json()["warnings"])
    with migrator._conn() as conn:
        progress = conn.execute("SELECT diagnostic->'progress' FROM engine.attempts WHERE job_id = %s AND attempt = %s", (recovered.id, recovered.attempt)).fetchone()[0]
        assert progress["completed"] == progress["total"] == 1
    assert worker.claim_job("other-reader") is None
    assert rounds_of(worker, client) == usage_of(worker, client) == []


def test_one_precheck_slot_across_workers_still_allows_ordinary_jobs(warned_task):
    client, worker, _, path, _version = warned_task
    other = checked_file(client, worker)
    second = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "理想", "files": [other]}).json()
    process_claimed(worker, worker.claim_job("recognition"), "recognition", rule_ai=MetadataAI())
    for target in (path, f"/audit-tasks/{second['id']}"):
        assert client.get(target + "/precheck?progress=true").json()["state"] == "queued"
    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = list(pool.map(worker.claim_job, ("first", "second")))
    [job] = [row for row in claimed if row]
    assert job.kind == "precheck"
    assert worker.claim_job("another-worker") is None
    # A validation, submitted after the second precheck, must be able to proceed immediately.
    validation = checked_file(client, worker)["validation_id"]
    assert client.get(f"/file-validations/{validation}").json()["status"] == "succeeded"


def test_stalled_precheck_download_releases_the_slot_and_can_be_retried(warned_task, monkeypatch):
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from types import SimpleNamespace

    from worker import precheck

    client, worker, _, path, _ = warned_task
    url = path + "/precheck"
    assert client.get(url, params={"progress": True}).json()["state"] == "queued"
    started, closed = threading.Event(), threading.Event()

    class Stalled(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"x")
            started.set()
            self.connection.settimeout(10)
            if not self.connection.recv(1):
                closed.set()

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Stalled) as server, monkeypatch.context() as patch:
        server.timeout = 20
        serving = threading.Thread(target=server.handle_request, daemon=True)
        serving.start()
        remote = build_product_store(worker.settings.model_copy(update={"s3_endpoint": f"http://127.0.0.1:{server.server_port}"}), role="worker")
        # Advance the worker's clock only once the real object client is blocked mid-body.
        patch.setattr(precheck, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + (precheck.MAX_SECONDS + 1 if started.is_set() else 0)))
        job = remote.claim_job("stalled")
        assert process_claimed(remote, job, "stalled") == {"error": "timeout"}
        assert started.is_set() and closed.wait(3)
        serving.join(timeout=3)
    assert client.post(url + "/retry", params={"attempt": job.attempt}).json()["state"] == "queued"
    process_claimed(worker, worker.claim_job("retry"), "retry")
    assert client.get(url).json()["conclusion"] == "pass"


def test_precheck_retries_only_the_seen_failure(warned_task):
    client, worker, _migrator, path, version = warned_task
    source = next(key for key in worker.objects.data if key.endswith("/versions/" + version))
    worker.objects.delete(source)
    url = path + "/precheck"
    assert client.get(url, params={"progress": True}).json()["state"] == "queued"
    first = worker.claim_job("first")
    process_claimed(worker, first, "first")
    failed = client.get(url, params={"progress": True}).json()
    assert failed["state"] == "failed" and failed["error"] == "source_unavailable"
    assert client.get(url + "/report?progress=true").json() == failed
    assert worker.claim_job("no-implicit-retry") is None
    retry = url + f"/retry?attempt={failed['attempt']}"
    with ThreadPoolExecutor(max_workers=2) as pool:
        retries = list(pool.map(lambda _: client.post(retry), range(2)))
    assert all(response.json()["state"] == "queued" for response in retries)
    second = worker.claim_job("second")
    assert second.id == first.id and second.attempt > first.attempt
    process_claimed(worker, second, "second")
    assert client.post(retry).json()["state"] == "failed"
    assert worker.claim_job("no-third-attempt") is None
    assert rounds_of(worker, client) == usage_of(worker, client) == []


def test_precheck_repeated_worker_loss_stops_and_can_be_retried(warned_task):
    client, worker, migrator, path, _version = warned_task
    url = path + "/precheck"
    assert client.get(url, params={"progress": True}).json()["state"] == "queued"
    for attempt in (1, 2, 3):
        job = worker.claim_job("interrupted")
        assert job and job.attempt == attempt
        with migrator._conn() as conn:
            conn.execute("UPDATE engine.jobs SET lease_until = now() - interval '1 minute' WHERE id = %s", (job.id,))
    assert worker.claim_job("no-infinite-restart") is None
    failed = client.get(url, params={"progress": True}).json()
    assert failed["state"] == "failed" and failed["error"] == "worker_lost"
    assert client.post(url + "/retry", params={"attempt": failed["attempt"]}).json()["state"] == "queued"
    retry = worker.claim_job("manual")
    assert retry and retry.id == job.id and retry.attempt > job.attempt


def test_precheck_is_bound_to_the_worker_release_and_the_current_inputs(warned_task):
    client, worker, _, path, version = warned_task
    url = path + "/precheck"
    assert client.get(url, params={"progress": True}).json()["state"] == "queued"
    previous = build_product_store(worker.settings.model_copy(update={"git_sha": "b" * 40}), objects=worker.objects, role="worker")
    assert previous.claim_job("previous-release") is None
    old = worker.claim_job("original")
    task = client.get(path).json()
    file = {"file_version_id": version, "validation_id": task["files"][0]["validation_id"], "selection": "selected", "reference_only": True}
    revised = {"request_id": str(uuid.uuid4()), "task_id": task["id"], "expected_revision": 0, "customer_preference": "理想", "files": [file]}
    assert client.post("/audit-tasks", json=revised).status_code == 202
    process_claimed(worker, worker.claim_job("recheck"), "recheck", rule_ai=MetadataAI())
    # Even a late completion from a still-valid lease must not become the revised task's precheck.
    assert worker.complete_job(old, "original", {"precheck": {"conclusion": "pass"}, "generated_at": "earlier"})
    current = client.get(url, params={"progress": True})
    assert current.status_code == 202 and current.json()["total"] == 0
    assert worker.claim_job("current").id != old.id


def test_retired_prechecks_do_not_wait_forever_or_block_a_rollback(warned_task):
    client, worker, migrator, path, _version = warned_task
    url = path + "/precheck"
    assert client.get(url, params={"progress": True}).json()["state"] == "queued"
    newer = build_product_store(worker.settings.model_copy(update={"git_sha": "f" * 40}), objects=worker.objects, role="worker")
    with migrator._conn() as conn:
        conn.execute("UPDATE engine.jobs SET updated_at = now() - interval '1 day' WHERE kind = 'precheck'")
    assert newer.claim_job("newer-release") is None
    # Rollback alone must not execute obsolete work. Reopening the matching task can request it again.
    assert worker.claim_job("rolled-back") is None
    assert client.get(url, params={"progress": True}).json()["state"] == "queued"
    assert worker.claim_job("rolled-back").kind == "precheck"
