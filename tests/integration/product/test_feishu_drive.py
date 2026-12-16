"""Feishu imports through real PostgreSQL/Core, with controlled HTTP and guest OS boundaries."""

from __future__ import annotations

import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from api import create_app
from fastapi.testclient import TestClient
from product.feishu import UserTokens
from product.feishu_drive import (
    Attempt,
    FeishuExportError,
    FeishuGrantMissing,
    FetchMode,
    FetchPlan,
    PermanentFailure,
    import_drive_material,
    retry,
)
from product.identity import SESSION_COOKIE
from product.settings import Settings
from worker import process_claimed


def _clean_env(**extra: str):
    keep = {key: value for key, value in os.environ.items() if not key.startswith(("PPAP_", "FEISHU_"))}
    keep.update(extra)
    return patch.dict(os.environ, keep, clear=True)


class FetchPlanTests(unittest.TestCase):
    def test_each_doc_type_uses_only_its_fetch_mode(self):
        modes = {kind: FetchPlan.for_doc_type(kind).mode for kind in ("file", "sheet", "doc", "docx")}
        self.assertEqual(modes, {"file": FetchMode.DRIVE_FILE, "sheet": FetchMode.EXPORT, "doc": FetchMode.EXPORT, "docx": FetchMode.EXPORT_WITH_DOCX_LINKS})

    def test_missing_meta_type_is_rejected_instead_of_guessing_a_download(self):
        with self.assertRaises(ValueError):
            FetchPlan.for_doc_type("")
        with self.assertRaises(ValueError):
            FetchPlan.for_doc_type(None)
        with self.assertRaises(ValueError):
            FetchPlan.for_doc_type("folder")


class DriveDownloadTests(unittest.TestCase):
    def test_import_drive_material_retries_transient_download(self):
        drive = _DriveMock(b"original", b"")
        drive.fail_drive_times = 2
        with httpx.Client(transport=httpx.MockTransport(drive.handler)) as http:
            material = import_drive_material(http, "user-access", "xlsx-token", "file", sleeper=lambda _ms: None)
        self.assertEqual(material.data, b"original")
        self.assertEqual(drive.drive_attempts, 3)

    def test_pending_export_and_transient_reads_reuse_the_ticket_and_exported_file(self):
        drive = _DriveMock(b"", b"exported")
        polls, downloads = [], []

        def provider(request):
            if request.method == "GET" and "/export_tasks/" in request.url.path:
                if request.url.path.endswith("/download"):
                    downloads.append(request.url.path)
                    if len(downloads) == 1:
                        raise httpx.ReadTimeout("download interrupted")
                else:
                    polls.append((request.url.path, request.url.params.get("token")))
                    if len(polls) == 2:
                        return httpx.Response(503)
                    if len(polls) <= 3:
                        return httpx.Response(200, json={"code": 0, "data": {"job_status": 1}})
            return drive.handler(request)

        with httpx.Client(transport=httpx.MockTransport(provider)) as http:
            material = import_drive_material(http, "user-access", "sheet-token", "sheet", sleeper=lambda _ms: None)
        self.assertEqual(material.data, b"exported")
        self.assertEqual(sum(method == "POST" and url.endswith("/export_tasks") for method, url in drive.calls), 1)
        self.assertEqual(polls, [("/open-apis/drive/v1/export_tasks/tik-sheet-token", "sheet-token")] * 4)
        self.assertEqual(downloads, ["/open-apis/drive/v1/export_tasks/file/exp-sheet-token/download"] * 2)

    def test_lost_export_creation_receipt_does_not_resubmit(self):
        drive = _DriveMock(b"", b"exported")

        def provider(request):
            response = drive.handler(request)
            if request.url.path.endswith("/export_tasks"):
                raise httpx.ReadTimeout("ticket response lost")
            return response

        with httpx.Client(transport=httpx.MockTransport(provider)) as http, self.assertRaises(FeishuExportError):
            import_drive_material(http, "user-access", "sheet-token", "sheet", sleeper=lambda _ms: None)
        self.assertEqual(sum(method == "POST" and url.endswith("/export_tasks") for method, url in drive.calls), 1)

    def test_transient_http_then_success_completes_in_one_retry_loop(self):
        calls = {"n": 0}

        def factory(attempt):
            del attempt
            calls["n"] += 1
            if calls["n"] == 1:
                return Attempt.http(500, '{"code":500}')
            if calls["n"] == 2:
                return Attempt.http(429, "rate limit")
            return Attempt.ok("bytes")

        body = retry(factory, 3, 0, lambda _ms: None)
        self.assertEqual(body, "bytes")
        self.assertEqual(calls["n"], 3)

    def test_permanent_404_does_not_consume_later_success(self):
        calls = {"n": 0}

        def factory(attempt):
            del attempt
            calls["n"] += 1
            if calls["n"] == 1:
                return Attempt.http(404, '{"code":99912345,"msg":"not found"}')
            return Attempt.ok("should-not-run")

        with self.assertRaises(PermanentFailure) as raised:
            retry(factory, 3, 0, lambda _ms: None)
        self.assertEqual(calls["n"], 1)
        message = str(raised.exception)
        self.assertIn("HTTP 404", message)
        self.assertTrue("99912345" in message or "not found" in message)
        self.assertNotIn("所有下载方式均失败", message)

    def test_a_scope_never_granted_stops_every_import_step_without_retrying(self):
        # Feishu 99991679: only signing in again helps, so each step says so at once (the API answers
        # feishu_user_token_missing) instead of a generic download or export failure.
        denied = {"code": 99991679, "msg": "Unauthorized"}

        def meta(kind):
            return {"code": 0, "data": {"metas": [{"doc_type": kind, "title": "x", "doc_token": "t"}]}}

        for stage, calls_made in (("meta", 1), ("download", 2), ("export_create", 2), ("export_poll", 3), ("export_download", 4)):
            calls = []

            def provider(request, stage=stage, calls=calls):
                path = request.url.path
                calls.append(path)
                if path.endswith("metas/batch_query"):
                    return httpx.Response(400, json=denied) if stage == "meta" else httpx.Response(200, json=meta("file" if stage == "download" else "docx"))
                if path.endswith("/export_tasks"):
                    return httpx.Response(400, json=denied) if stage == "export_create" else httpx.Response(200, json={"code": 0, "data": {"ticket": "k"}})
                if "/export_tasks/file/" in path:
                    return httpx.Response(403, json=denied)
                if "/export_tasks/" in path:
                    ready = {"code": 0, "data": {"job_status": 0, "result": {"file_token": "e"}}}
                    return httpx.Response(400, json=denied) if stage == "export_poll" else httpx.Response(200, json=ready)
                assert path.endswith("/download")
                return httpx.Response(400, json=denied)

            with self.subTest(stage), httpx.Client(transport=httpx.MockTransport(provider)) as http:
                with self.assertRaises(FeishuGrantMissing):
                    import_drive_material(http, "token", "t", None, sleeper=lambda _ms: None)
                self.assertEqual(len(calls), calls_made)


class _DriveMock:
    def __init__(self, target: bytes, reference: bytes):
        self.calls: list[tuple[str, str]] = []
        self.drive_attempts = 0
        self.fail_drive_times = 0
        self.meta_by_token = {
            "xlsx-token": {"doc_type": "file", "title": "report.xlsx"},
            "sheet-token": {"doc_type": "sheet", "title": "cloud-sheet"},
            "folder-token": {"doc_type": "folder", "title": "a-folder"},
        }
        self.drive_bytes = {"xlsx-token": target}
        self.export_bytes = {"sheet-token": reference}

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        method = request.method.upper()
        self.calls.append((method, url))
        auth = request.headers.get("authorization", "")
        if auth != "Bearer user-access":
            return httpx.Response(401, json={"code": 99991663, "msg": "unauthorized"})
        if method == "POST" and url.endswith("/drive/v1/metas/batch_query"):
            body = json.loads(request.content.decode())
            doc = body["request_docs"][0]
            token = doc["doc_token"]
            requested = doc["doc_type"]
            meta = self.meta_by_token.get(token)
            if meta is None or meta["doc_type"] != requested:
                return httpx.Response(
                    200,
                    json={"code": 0, "data": {"metas": [], "failed_list": [{"doc_token": token}]}},
                )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "metas": [
                            {
                                "doc_token": token,
                                "doc_type": meta["doc_type"],
                                "title": meta["title"],
                            }
                        ]
                    },
                },
            )
        if method == "GET" and "/drive/v1/files/" in url and url.endswith("/download"):
            token = url.rsplit("/files/", 1)[1].split("/download", 1)[0]
            self.drive_attempts += 1
            if self.drive_attempts <= self.fail_drive_times:
                return httpx.Response(500, json={"code": 500})
            data = self.drive_bytes.get(token)
            if data is None:
                return httpx.Response(404, json={"code": 99912345, "msg": "not found"})
            return httpx.Response(
                200,
                content=data,
                headers={
                    "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "Content-Disposition": 'attachment; filename="report.xlsx"',
                },
            )
        if method == "POST" and url.endswith("/drive/v1/export_tasks"):
            body = json.loads(request.content.decode())
            token = body["token"]
            if token not in self.export_bytes:
                return httpx.Response(200, json={"code": 1, "msg": "cannot export"})
            return httpx.Response(200, json={"code": 0, "data": {"ticket": "tik-" + token}})
        if method == "GET" and "/drive/v1/export_tasks/" in url and "token=" in url:
            token = url.split("token=", 1)[1]
            return httpx.Response(
                200,
                json={"code": 0, "data": {"job_status": 0, "result": {"file_token": "exp-" + token}}},
            )
        if method == "GET" and "/drive/v1/export_tasks/file/" in url and url.endswith("/download"):
            exported = url.rsplit("/file/", 1)[1].split("/download", 1)[0]
            original = exported.removeprefix("exp-")
            data = self.export_bytes.get(original)
            if data is None:
                return httpx.Response(404, json={"code": 1, "msg": "missing export"})
            return httpx.Response(
                200,
                content=data,
                headers={
                    "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "Content-Disposition": "attachment; filename*=UTF-8''cloud-sheet.xlsx",
                },
            )
        return httpx.Response(404, json={"code": 1, "msg": "unmocked " + url})


class FeishuImportTests(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def _owner_store(self, auth_store_factory, core_system, audit_round):
        self.core_system = core_system
        self.auth_store = auth_store_factory
        self.audit_round = audit_round

    def setUp(self):
        self._env = _clean_env(FEISHU_APP_ID="cli_test", FEISHU_APP_SECRET="secret", PPAP_BUILD_SHA="a" * 40)
        self._env.start()
        self.settings = Settings(usage_charge_enabled=False)
        self.store = self.auth_store(self.settings)
        self.store.seed_isolated_dev()
        self.core_system.install(self.store)
        self.released_rule = self.core_system.release_presence(self.store)
        self.feishu = _DriveMock(self.core_system.workbook("target"), self.core_system.workbook("reference"))
        self.http = httpx.Client(transport=httpx.MockTransport(self.feishu.handler))
        self.client = self._client(self.store)

    def _client(self, store):
        return TestClient(
            create_app(
                self.settings,
                lambda _s: {"state": "ok"},
                lambda _s: {"state": "ok"},
                store,
                self.http,
            )
        )

    def tearDown(self):
        self.http.close()
        self._env.stop()

    def _login_fixture(self, subject: str) -> None:
        self.client.cookies.clear()
        response = self.client.post("/isolated-dev/sessions", json={"subject": subject})
        self.assertEqual(response.status_code, 200)

    def _login_feishu_user(self, subject: str = "alice") -> None:
        self.client.cookies.clear()
        principal = self.store.principal_for_fixture(subject)
        now = datetime.now(timezone.utc)
        tokens = UserTokens(
            "user-access",
            "user-refresh",
            now + timedelta(hours=1),
            now + timedelta(days=7),
        )
        raw = self.store.create_session(principal, tokens)
        self.client.cookies.set(SESSION_COOKIE, raw)

    def test_fixture_session_cannot_import_without_user_token(self):
        self._login_fixture("alice")
        response = self.client.post("/integrations/feishu/files/import", json={"file_token": "xlsx-token", "doc_type": "file"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "feishu_user_token_missing")

    def test_unauthenticated_import_rejected(self):
        self.client.cookies.clear()
        response = self.client.post("/integrations/feishu/files/import", json={"file_token": "xlsx-token"})
        self.assertEqual(response.status_code, 401)

    def test_folder_meta_is_rejected(self):
        self._login_feishu_user()
        response = self.client.post("/integrations/feishu/files/import", json={"file_token": "folder-token", "doc_type": "folder"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "unsupported_doc_type")

    def test_empty_drive_response_is_a_known_failure_and_can_be_retrieved_again(self):
        self._login_feishu_user("alice")
        request_id = str(uuid4())
        body = {"file_token": "xlsx-token", "doc_type": "file", "request_id": request_id}
        original = self.feishu.drive_bytes["xlsx-token"]
        self.feishu.drive_bytes["xlsx-token"] = b""
        response = self.client.post("/integrations/feishu/files/import", json=body)
        self.assertEqual(response.status_code, 422)
        receipt = self.client.get("/file-uploads/" + request_id).json()
        self.assertEqual(receipt["state"], "failed")
        self.assertTrue(receipt["retry_allowed"])
        self.assertIsNone(receipt["file"])
        self.feishu.drive_bytes["xlsx-token"] = original
        recovered = self.client.post("/integrations/feishu/files/import", json={**body, "request_id": str(uuid4())})
        self.assertEqual(recovered.json()["byte_size"], len(original))

    def test_drive_file_import_becomes_common_version_and_round(self):
        self._login_feishu_user("alice")
        imported = self.client.post("/integrations/feishu/files/import", json={"file_token": "xlsx-token", "doc_type": "file"})
        self.assertEqual(imported.status_code, 201)
        version = imported.json()
        self.assertEqual(version["status"], "ready")
        self.assertEqual(version["original_filename"], "report.xlsx")
        self.assertEqual(version["byte_size"], len(self.feishu.drive_bytes["xlsx-token"]))
        self.assertEqual(self.store.file_source(version["id"])["object_ref"], "xlsx-token")
        self.assertTrue(version["origin"]["available"])
        self.assertEqual(version["origin"]["object_kind"], "file")
        self.assertNotIn("object_ref", json.dumps(version))
        self.assertNotIn("xlsx-token", json.dumps(version))
        gotten = self.client.get(f"/files/{version['file_id']}/versions/{version['id']}")
        self.assertEqual(gotten.status_code, 200)
        self.assertTrue(gotten.json()["origin"]["available"])
        self.assertNotIn("xlsx-token", json.dumps(gotten.json()))
        self.assertTrue(any("/drive/v1/files/xlsx-token/download" in url for _method, url in self.feishu.calls))
        self.assertFalse(any("export_tasks" in url for _method, url in self.feishu.calls))
        accepted = self.audit_round(self.store, self.store.principal_for_fixture("alice"), {version["id"]: self.released_rule})
        claimed = self.store.claim_job("test-worker")
        self.assertIsNotNone(claimed)
        guest_calls = self.core_system.calls
        process_claimed(self.store, claimed, "test-worker")
        self.assertEqual(self.core_system.calls, guest_calls + 1)
        round_id = accepted["id"]
        body = self.client.get(f"/rounds/{round_id}").json()
        self.assertEqual(body["execution"], "completed")
        original = body["findings"][0]
        download = self.client.get(f"/rounds/{round_id}/files/{original['locator']['file_id']}/versions/{original['locator']['file_version_id']}/download")
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content, self.feishu.drive_bytes["xlsx-token"])
        self._login_fixture("carol")
        denied = self.client.get(f"/files/{version['file_id']}/versions/{version['id']}/download")
        self.assertEqual(denied.status_code, 403)

    def test_sheet_export_import(self):
        self._login_feishu_user("alice")
        imported = self.client.post("/integrations/feishu/files/import", json={"file_token": "sheet-token", "doc_type": "sheet"})
        self.assertEqual(imported.status_code, 201)
        version = imported.json()
        self.assertEqual(version["original_filename"], "cloud-sheet.xlsx")
        self.assertEqual(version["byte_size"], len(self.feishu.export_bytes["sheet-token"]))
        self.assertTrue(any(method == "POST" and url.endswith("/drive/v1/export_tasks") for method, url in self.feishu.calls))
        self.assertFalse(any("/files/sheet-token/download" in url for _method, url in self.feishu.calls))
        downloaded = self.client.get(f"/files/{version['file_id']}/versions/{version['id']}/download")
        self.assertEqual(downloaded.content, self.feishu.export_bytes["sheet-token"])

    def test_export_resumes_from_saved_ticket_after_interruption(self):
        self._login_feishu_user()
        request_id = str(uuid4())
        body = {"file_token": "sheet-token", "request_id": request_id}
        path = "/integrations/feishu/files/import"
        with patch("product.feishu_drive.poll_export_task", side_effect=FeishuExportError("interrupted")):
            self.assertEqual(self.client.post(path, json=body).status_code, 502)
        self.client = self._client(self.auth_store(self.settings, reset=False))
        self._login_feishu_user()
        receipt = self.client.get("/file-uploads/" + request_id)
        self.assertTrue(receipt.json()["resume_allowed"])
        self.assertNotIn("tik-sheet-token", receipt.text)
        self.assertEqual(self.client.post(path, json={**body, "file_token": "xlsx-token"}).status_code, 409)
        imported = self.client.post(path, json=body)
        self.assertEqual(imported.status_code, 201)
        self.assertEqual(imported.json()["id"], request_id)
        self.assertEqual(imported.json()["byte_size"], len(self.feishu.export_bytes["sheet-token"]))
        self.assertEqual(sum(method == "POST" and url.endswith("/export_tasks") for method, url in self.feishu.calls), 1)
        self.assertTrue(any(method == "GET" and url.endswith("/export_tasks/tik-sheet-token?token=sheet-token") for method, url in self.feishu.calls))

    def test_unknown_export_creation_is_not_reposted_for_same_upload(self):
        self._login_feishu_user()
        request_id = str(uuid4())
        body = {"file_token": "sheet-token", "doc_type": "sheet", "request_id": request_id}
        path = "/integrations/feishu/files/import"
        post = self.http.post

        def lose_ticket(url, **kwargs):
            response = post(url, **kwargs)
            if url.endswith("/export_tasks"):
                raise httpx.ReadTimeout("ticket response lost")
            return response

        with patch.object(self.http, "post", side_effect=lose_ticket):
            self.assertEqual(self.client.post(path, json=body).status_code, 502)
        self.client = self._client(self.auth_store(self.settings, reset=False))
        self._login_feishu_user()
        receipt = self.client.get("/file-uploads/" + request_id).json()
        self.assertEqual(receipt["state"], "unknown")
        self.assertFalse(receipt["resume_allowed"] or receipt["retry_allowed"])
        self.assertEqual(self.client.post(path, json=body).status_code, 502)
        self.assertEqual(sum(method == "POST" and url.endswith("/export_tasks") for method, url in self.feishu.calls), 1)

    def test_imported_targets_and_references_are_audited_from_their_imported_bytes(self):
        self._login_feishu_user("alice")
        target_import = self.client.post("/integrations/feishu/files/import", json={"file_token": "xlsx-token", "doc_type": "file"})
        reference_import = self.client.post("/integrations/feishu/files/import", json={"file_token": "sheet-token", "doc_type": "sheet"})
        self.assertEqual(target_import.status_code, 201)
        self.assertEqual(reference_import.status_code, 201)
        body = self.audit_round(self.store, self.store.principal_for_fixture("alice"), {target_import.json()["id"]: self.released_rule, reference_import.json()["id"]: None})
        roles = {row["role"]: row["original_filename"] for row in body["inputs"]}
        self.assertEqual(roles["target"], "report.xlsx")
        self.assertEqual(roles["reference"], "cloud-sheet.xlsx")
        self.assertTrue(any(row["role"] == "target" for row in body["inputs"]))
        export_posts = sum(1 for method, url in self.feishu.calls if method == "POST" and url.endswith("/drive/v1/export_tasks"))
        self.assertEqual(export_posts, 1)
        claimed = self.store.claim_job("test-worker")
        self.assertIsNotNone(claimed)
        guest_calls = self.core_system.calls
        process_claimed(self.store, claimed, "test-worker")
        self.assertEqual(self.core_system.calls, guest_calls + 1)
        round_id = body["id"]
        done = self.client.get(f"/rounds/{round_id}").json()
        self.assertEqual(done["execution"], "completed")
        target = next(row for row in done["inputs"] if row["role"] == "target")
        original = self.client.get(f"/rounds/{round_id}/files/{target['file_id']}/versions/{target['file_version_id']}/download")
        self.assertEqual(original.content, self.feishu.drive_bytes["xlsx-token"])
        self._login_fixture("carol")
        denied = self.client.get(f"/rounds/{round_id}")
        self.assertEqual(denied.status_code, 403)


if __name__ == "__main__":
    unittest.main()
