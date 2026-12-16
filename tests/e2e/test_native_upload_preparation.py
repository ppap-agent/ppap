"""Native Web at its public HTTP boundary; not a database or delivery proof."""

import copy
import re
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import pymupdf
import pytest
from documents.precheck_pdf import render_precheck_pdf
from openpyxl import Workbook
from playwright.sync_api import expect, sync_playwright
from product.precheck import precheck_task, run_task_content_precheck

from .conftest import TASK, WEB, frozen_pdf, pick_audit_files, route_api_address

# Recognition progress on the confirm-rules page.
RECOGNIZING = re.compile(r"^识别中 \d+/\d+$")
# Every task names a registered customer; the register the picker lists.
CUSTOMERS = [
    {"customer_id": "uaes", "name": "UAES", "key": "UAES", "coverage": None},
    {"customer_id": "li", "name": "理想", "key": "理想", "coverage": None},
    {"customer_id": "nio", "name": "蔚来", "key": "蔚来", "coverage": None},
]


class PreparationHTTP:
    def __init__(self, lose_prepare_reply=False, lose_task_reply=False):
        self.customer_default = {"customer_preference": "UAES", "revision": 0}
        self.default_writes = []
        self.lose_default_reply = False
        self.lose_prepare_reply = lose_prepare_reply
        self.lose_task_reply = lose_task_reply
        self.fail_draft_read = False
        self.allow_resume = False
        self.draft = None
        self.versions = {}
        self.validation_ids = {}
        self.creates = []
        self.blobs = []
        self.reads = []
        self.preparation_creates = []
        self.task_commands = []
        self.task = None
        self.allow_receipts = False

    def install(self, page):
        route_api_address(page)
        page.route("**/api/**", self.respond)

    def respond(self, route):
        path = urlsplit(route.request.url).path.removeprefix("/api")
        method = route.request.method
        body = route.request.post_data_json if method in ("POST", "PUT") and path != "/files" and not path.endswith("/blob") else None
        if path == "/public-config":
            route.fulfill(json={"profile": "production", "login": "feishu", "api_url": WEB + "/api", "personal_drive_upload": False})
        elif path == "/me":
            route.fulfill(
                json={
                    "user_id": "owner",
                    "tenant_id": "tenant",
                    "membership": "member",
                    "display_name": "上传准备测试",
                    "identity": {"provider": "feishu", "app_id": "app", "tenant_key": "tenant", "subject": "owner"},
                }
            )
        elif path == "/audit-customers/default":
            if method == "PUT":
                self.default_writes.append(copy.deepcopy(body))
                assert body["confirmed"] is True
                if body["expected_revision"] != self.customer_default["revision"]:
                    route.fulfill(status=409, json={"error": "customer_default_conflict"})
                    return
                self.customer_default = {"customer_preference": body["customer_preference"], "revision": body["expected_revision"] + 1}
                if self.lose_default_reply:
                    route.abort("failed")
                    return
            route.fulfill(json=self.customer_default)
        elif path == "/audit-customers":
            route.fulfill(json={"customers": CUSTOMERS, "unregistered": [], "type_names": {}})
        elif path == "/drafts" and method == "POST":
            self.preparation_creates.append(copy.deepcopy(body))
            self.draft = {
                "id": body["request_id"],
                "status": "open",
                "task_id": None,
                "upload_preparation": body["upload_preparation"],
                "preparation_revision": 0,
                "items": [],
                "predecessor_id": None,
                "case_context": {},
                "writeback": {"available": False},
                "updated_at": "2026-10-22T00:00:00Z",
            }
            if self.lose_prepare_reply:
                self.lose_prepare_reply = False
                route.abort("failed")
            else:
                route.fulfill(status=201, json=self.draft)
        elif self.draft and path == f"/drafts/{self.draft['id']}/recognition":
            matches = [
                {"file_version_id": item["file_version_id"], "state": "matched", "document_type": "控制计划"}
                for item in self.draft["upload_preparation"]["files"]
                if item["validation_id"] and item["selection"] == "selected"
            ]
            route.fulfill(status=202, json=matches)
        elif self.draft and path == f"/drafts/{self.draft['id']}":
            if method == "GET" and self.fail_draft_read:
                route.fulfill(status=503, json={"error": "test_read_unavailable"})
                return
            if method == "PUT":
                if self.draft["task_id"]:
                    assert body["task_revision"] == self.task["input_revision"]
                    self.draft["task_revision"] = body["task_revision"]
                    self.task.update(pending_upload_revision=body["expected_revision"] + 1, confirmation_scope=None, confirmation_basis_digest=None)
                else:
                    assert "task_revision" not in body
                assert body["expected_revision"] == (self.draft["preparation_revision"] or 0)
                self.draft.update(upload_preparation=body["upload_preparation"], preparation_revision=body["expected_revision"] + 1)
            snapshot = copy.deepcopy(self.draft)
            snapshot["items"] = [
                {
                    "file_id": self.versions[row["file_version_id"]]["file_id"],
                    "file_version_id": row["file_version_id"],
                    "original_filename": self.versions[row["file_version_id"]]["original_filename"],
                    "role": "reference",
                    "rule": None,
                    "rule_version_id": None,
                    "status": "ready",
                }
                for row in snapshot["upload_preparation"]["files"]
            ]
            route.fulfill(json=snapshot)
        elif path == "/audit-tasks" and method == "GET":
            route.fulfill(json={"tasks": [], "next_offset": None})
        elif path == "/files" and method == "POST":
            body = route.request.post_data_json
            assert self.draft is not None
            prepared = self.draft["upload_preparation"]["uploads"]
            assert any(row["request_id"] == body["request_id"] and row["sha256"] == body["sha256"] for row in prepared)
            original = next(row for row in prepared if row["request_id"] == body["request_id"])
            assert body["original_filename"] == original["name"] and body["content_type"] == original["content_type"]
            self.creates.append(body)
            version = {
                "id": body["request_id"],
                "file_id": "file-" + body["request_id"],
                "original_filename": body["original_filename"],
                "status": "staging",
                "sha256": None,
                "content_type": body["content_type"],
                "byte_size": body["byte_size"],
            }
            self.versions[version["id"]] = version
            route.fulfill(status=201, json=version)
        elif path.startswith("/files/") and path.endswith("/blob"):
            version = self.versions[path.split("/")[-2]]
            self.blobs.append(version["id"])
            version.update(status="ready", sha256=next(row["sha256"] for row in self.creates if row["request_id"] == version["id"]))
            if version["original_filename"] == "待核对.xlsx" and not self.allow_receipts:
                route.abort("failed")
            else:
                route.fulfill(json=version)
        elif path.startswith("/file-uploads/"):
            request_id = path.rsplit("/", 1)[-1]
            self.reads.append(request_id)
            version = self.versions[request_id]
            ready = self.allow_receipts or version["original_filename"] != "待核对.xlsx"
            route.fulfill(
                json={
                    "request_id": request_id,
                    "state": "ready" if ready else "uploading" if self.allow_resume else "unknown",
                    "file": version if ready else None,
                    "reason": None if ready else "尚未取得原上传结果。",
                    "retry_allowed": False,
                    "resume_allowed": self.allow_resume and not ready,
                }
            )
        elif path.startswith("/files/") and path.endswith("/validation"):
            version = self.versions[path.split("/")[-2]]
            key = self.validation_ids.setdefault(version["id"], "validation-" + version["id"])
            route.fulfill(json={"validation": self.validation(key, version)})
        elif path.startswith("/file-validations/"):
            key = path.rsplit("/", 1)[-1]
            version = next(row for version_id, row in self.versions.items() if self.validation_ids.get(version_id) == key)
            route.fulfill(json=self.validation(key, version))
        elif path.startswith("/files/") and method == "GET":
            route.fulfill(json=self.versions[path.rsplit("/", 1)[-1]])
        elif path == "/audit-tasks" and method == "POST":
            assert body["source_draft_id"] == self.draft["id"]
            assert body["expected_draft_revision"] == self.draft["preparation_revision"]
            self.task_commands.append(body)
            self.task = {
                "id": self.draft["id"],
                "number": "PPAP-恢复-001",
                "creator": {"name": "示例用户", "mine": True},
                "state": "matching",
                "confirmation_basis_digest": None,
                "confirmation_scope": None,
                "customer_preference": body["customer_preference"],
                "source_draft_id": self.draft["id"],
                "round_id": None,
                "completion_reason": None,
                "estimated_points": None,
                "created_at": "2026-10-22T00:00:00Z",
                "updated_at": "2026-10-22T00:00:00Z",
                "input_revision": 0,
                "recognition_request_id": body["request_id"],
                "files": [
                    {
                        "file": self.versions[row["file_version_id"]],
                        "selection": row["selection"],
                        "removal_reason": row["removal_reason"],
                        "validation_id": row["validation_id"],
                        "validation": {"state": "valid", "reasons": []},
                        **({"reference_only": True} if row.get("reference_only") else {}),
                        "match": None,
                    }
                    for row in body["files"]
                ],
            }
            self.draft.update(task_id=self.draft["id"], preparation_revision=None)
            if self.lose_task_reply:
                self.lose_task_reply = False
                route.abort("failed")
            else:
                route.fulfill(json=self.task)
        elif self.task and path == f"/audit-tasks/{self.task['id']}/recognitions/{self.task['recognition_request_id']}":
            route.fulfill(json={"task_id": self.task["id"], "request_id": self.task["recognition_request_id"], "state": "accepted", "input_revision": 0, "task": self.task})
        elif self.task and path == f"/audit-tasks/{self.task['id']}":
            route.fulfill(json=self.task)
        elif self.task and path == f"/audit-tasks/{self.task['id']}/precheck":
            route.fulfill(json=precheck_task(self.task))
        else:
            route.fulfill(status=404, json={"error": "unexpected_test_request"})

    @staticmethod
    def validation(key, version):
        return {"id": key, "source_file_id": version["file_id"], "source_file_version_id": version["id"], "status": "completed", "result": {"state": "valid", "reasons": []}}


@pytest.mark.parametrize("lose_prepare_reply", [False, True])
def test_unknown_upload_and_other_success_survive_a_fresh_page(lose_prepare_reply):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 954})
        http = PreparationHTTP(lose_prepare_reply)
        http.install(page)
        page.goto(WEB + "/tasks/new")
        pick_audit_files(page, [{"name": name, "mimeType": "application/octet-stream", "buffer": b"original " + name.encode()} for name in ("已接收.xlsx", "待核对.xlsx")])
        expect(page.get_by_role("checkbox", name="选择 已接收.xlsx", exact=True)).to_be_checked()
        expect(page.get_by_role("button", name="读取传输 待核对.xlsx", exact=True)).to_be_enabled()
        saved_url = page.url
        assert "uploadDraft=" in saved_url
        original_requests = [row["request_id"] for row in http.creates]
        assert len(original_requests) == len(http.blobs) == 2
        assert len(http.preparation_creates) == 1
        http.allow_receipts = True
        page.close()
        page = browser.new_page(viewport={"width": 1440, "height": 954})
        http.install(page)
        page.goto(saved_url)
        expect(page.get_by_role("checkbox", name="选择 已接收.xlsx", exact=True)).to_be_checked()
        expect(page.get_by_role("checkbox", name="选择 待核对.xlsx", exact=True)).to_be_checked()
        expect(page.get_by_role("button", name="核对送审范围", exact=True)).to_be_enabled()
        assert [row["request_id"] for row in http.creates] == original_requests
        assert len(http.blobs) == 2 and len(http.preparation_creates) == 1
        assert set(original_requests).issubset(http.reads)
        assert http.task_commands == []
        browser.close()


def test_interrupted_check_resumes_from_the_original_request_after_reopen():
    class Interrupted(PreparationHTTP):
        resumed = None

        def validation(self, key, version):
            receipt = super().validation(key, version)
            if version["original_filename"] == "检查中断.pdf" and not self.resumed:
                receipt.update(status="unknown", result=None, resume_attempt=2)
            return receipt

        def respond(self, route):
            if urlsplit(route.request.url).path.endswith("/file-validations") and route.request.method == "POST":
                assert not self.resumed
                self.resumed = route.request.post_data_json
                version = self.versions[self.resumed["source_file_version_id"]]
                assert version["original_filename"] == "检查中断.pdf"
                assert self.resumed == {"source_file_id": version["file_id"], "source_file_version_id": version["id"], "request_id": self.validation_ids[version["id"]], "resume_attempt": 2}
                route.abort("failed")  # The worker succeeded but the browser never received the reply.
            else:
                super().respond(route)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        http = Interrupted()
        http.install(page)
        page.goto(WEB + "/tasks/new")
        pick_audit_files(page, [{"name": name, "mimeType": "application/pdf", "buffer": name.encode()} for name in ("正常.pdf", "检查中断.pdf")])
        healthy = page.get_by_role("checkbox", name="选择 正常.pdf", exact=True)
        resume = page.get_by_role("button", name="恢复检查 检查中断.pdf", exact=True)
        expect(healthy).to_be_checked()
        expect(resume).to_be_enabled()
        page.reload()
        expect(healthy).to_be_checked()
        expect(resume).to_be_enabled()
        expect(page.get_by_text("文件检查中断，结果尚未确认。", exact=False)).to_be_visible()
        assert not http.resumed
        resume.click()
        page.get_by_role("button", name="重新读取 检查中断.pdf 检查结果", exact=True).click()
        expect(page.get_by_role("checkbox", name="选择 检查中断.pdf", exact=True)).to_be_checked()
        expect(healthy).to_be_checked()
        expect(page.get_by_role("button", name="核对送审范围", exact=True)).to_be_enabled()
        assert len(http.creates) == len(http.blobs) == 2 and not http.task_commands
        browser.close()


@pytest.mark.parametrize("lose_task_reply", [False, True])
def test_begin_recognition_promotes_and_reopens_the_same_draft_without_resubmission(lose_task_reply):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        http = PreparationHTTP(lose_task_reply=lose_task_reply)
        http.allow_receipts = True
        http.install(page)
        page.goto(WEB + "/tasks/new")
        pick_audit_files(page, {"name": "已接收.xlsx", "mimeType": "application/octet-stream", "buffer": b"original"})
        expect(page.get_by_role("button", name="核对送审范围", exact=True)).to_be_enabled()
        saved_url = page.url
        draft_id = http.draft["id"]
        page.get_by_role("button", name="核对送审范围", exact=True).click()
        # A lost reply is read once from the same request by the upload page itself; it is never sent again.
        expect(page).to_have_url(re.compile(rf"/tasks/{draft_id}(?:\?|$)"))
        # Recognition progress is shown on the confirm-rules page; reopening the address shows the same task.
        expect(page.get_by_role("heading", name="预检并匹配规则", exact=True)).to_be_visible()
        expect(page.get_by_role("status").filter(has_text=RECOGNIZING)).to_be_visible()
        assert len(http.task_commands) == 1 and http.task_commands[0]["request_id"] != draft_id
        page.goto(saved_url)
        expect(page).to_have_url(re.compile(rf"/tasks/{draft_id}(?:\?|$)"))
        expect(page.get_by_role("heading", name="预检并匹配规则", exact=True)).to_be_visible()
        expect(page.get_by_role("status").filter(has_text=RECOGNIZING)).to_be_visible()
        assert len(http.task_commands) == 1 and len(http.creates) == len(http.blobs) == 1
        browser.close()


def test_failed_preparation_read_after_back_does_not_leave_the_previous_task_active():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        http = PreparationHTTP()
        http.allow_receipts = True
        http.install(page)
        page.goto(WEB + "/tasks/new")
        pick_audit_files(page, {"name": "已接收.xlsx", "mimeType": "application/octet-stream", "buffer": b"original"})
        expect(page.get_by_role("button", name="核对送审范围", exact=True)).to_be_enabled()
        saved_url = page.url
        # Keep the prepared address in browser history, then open the promoted Task.
        page.goto(WEB + "/requirements")
        page.goto(saved_url)
        expect(page.get_by_role("button", name="核对送审范围", exact=True)).to_be_enabled()
        page.get_by_role("button", name="核对送审范围", exact=True).click()
        expect(page.get_by_role("status").filter(has_text=RECOGNIZING)).to_be_visible()
        http.fail_draft_read = True
        # Recognition first replaces the prepared address with its readback URL.
        # The earlier prepared history entry reproduces restoration from a Task.
        page.go_back()
        page.go_back()
        page.go_back()
        expect(page).to_have_url(saved_url)
        expect(page.get_by_role("button", name="读取准备记录", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="预检并匹配规则", exact=True)).to_have_count(0)
        expect(page.get_by_role("status").filter(has_text=RECOGNIZING)).to_have_count(0)
        http.fail_draft_read = False
        page.get_by_role("button", name="读取准备记录", exact=True).click()
        expect(page.get_by_role("heading", name="预检并匹配规则", exact=True)).to_be_visible()
        expect(page.get_by_role("status").filter(has_text=RECOGNIZING)).to_be_visible()
        assert len(http.task_commands) == 1
        browser.close()


@pytest.mark.parametrize("fail_resume_read", [False, True])
def test_same_bytes_can_be_reselected_without_changing_the_original_upload_identity(fail_resume_read):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        http = PreparationHTTP()
        http.allow_resume = True
        http.install(page)
        page.goto(WEB + "/tasks/new")
        pick_audit_files(page, {"name": "待核对.xlsx", "mimeType": "application/octet-stream", "buffer": b"original"})
        expect(page.get_by_role("button", name="读取传输 待核对.xlsx", exact=True)).to_be_enabled()
        saved_url = page.url
        original_request = http.creates[0]["request_id"]
        page.close()
        page = browser.new_page()
        http.install(page)
        if fail_resume_read:
            page.add_init_script("""(() => {
              const read = File.prototype.arrayBuffer;
              let fail = true;
              File.prototype.arrayBuffer = function() {
                if (fail && this.name === '待核对.xlsx') {
                  fail = false;
                  return Promise.reject(new DOMException('unreadable', 'NotReadableError'));
                }
                return read.call(this);
              };
            })();""")
        page.goto(saved_url)
        expect(page.get_by_role("button", name="重新选择原件 待核对.xlsx", exact=True)).to_be_enabled()
        page.get_by_role("button", name="重新选择原件 待核对.xlsx", exact=True).click()
        picker = page.get_by_label("重新选择当时原件", exact=True)
        expect(picker).to_have_attribute("accept", ".xlsx")
        picker.set_input_files({"name": "改名.zip", "mimeType": "application/zip", "buffer": b"original"})
        expect(page.get_by_role("alert").filter(has_text="格式不符")).to_be_visible()
        assert len(http.creates) == len(http.blobs) == 1
        page.get_by_role("button", name="重新选择原件 待核对.xlsx", exact=True).click()
        picker.set_input_files({"name": "改名.XLSX", "mimeType": "application/vnd.ms-excel", "buffer": b"changed!"})
        expect(page.get_by_role("alert").filter(has_text="所选文件与当时原件内容不同")).to_be_visible()
        assert len(http.creates) == len(http.blobs) == 1
        page.get_by_role("button", name="重新选择原件 待核对.xlsx", exact=True).click()
        page.get_by_label("重新选择当时原件", exact=True).set_input_files({"name": "改名.xlsx", "mimeType": "application/vnd.ms-excel", "buffer": b"original"})
        expect(page.get_by_role("button", name="继续传输 待核对.xlsx", exact=True)).to_be_enabled()
        assert len(http.creates) == len(http.blobs) == 1
        http.allow_receipts = True
        page.get_by_role("button", name="继续传输 待核对.xlsx", exact=True).click()
        if fail_resume_read:
            expect(page.get_by_text("未能读取本地原件，本次未继续传输。请查看原请求，不要新建上传。", exact=True)).to_be_visible()
            assert len(http.creates) == len(http.blobs) == 1
            # Read the same unresolved request, then replace only its local bytes.
            http.allow_receipts = False
            page.get_by_role("button", name="读取传输 待核对.xlsx", exact=True).click()
            expect(page.get_by_role("button", name="重新选择原件 待核对.xlsx", exact=True)).to_be_enabled()
            page.get_by_role("button", name="重新选择原件 待核对.xlsx", exact=True).click()
            page.get_by_label("重新选择当时原件", exact=True).set_input_files({"name": "改名.xlsx", "mimeType": "application/vnd.ms-excel", "buffer": b"original"})
            expect(page.get_by_role("button", name="继续传输 待核对.xlsx", exact=True)).to_be_enabled()
            http.allow_receipts = True
            page.get_by_role("button", name="继续传输 待核对.xlsx", exact=True).click()
        expect(page.get_by_role("checkbox", name="选择 待核对.xlsx", exact=True)).to_be_checked()
        assert [row["request_id"] for row in http.creates] == [original_request, original_request]
        assert len(http.blobs) == 2 and len(http.preparation_creates) == 1
        browser.close()


def test_one_unreadable_local_file_does_not_block_the_other_files_before_transfer():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        http = PreparationHTTP()
        http.allow_receipts = True
        http.install(page)
        # Control the browser file-reading boundary, not audit or upload state.
        page.add_init_script("""(() => {
          const read = File.prototype.arrayBuffer;
          File.prototype.arrayBuffer = function() {
            return this.name === '不可读取.xlsx' ? Promise.reject(new DOMException('unreadable', 'NotReadableError')) : read.call(this);
          };
        })();""")
        page.goto(WEB + "/tasks/new")
        pick_audit_files(page, [{"name": name, "mimeType": "application/octet-stream", "buffer": b"original " + name.encode()} for name in ("已接收.xlsx", "不可读取.xlsx", "另一份.xlsx")])
        expect(page.get_by_role("checkbox", name="选择 已接收.xlsx", exact=True)).to_be_checked()
        expect(page.get_by_role("checkbox", name="选择 另一份.xlsx", exact=True)).to_be_checked()
        expect(page.get_by_text("本地原件无法读取，未开始上传。请排除此文件后重新选择。", exact=True)).to_be_visible()
        assert len(http.creates) == len(http.blobs) == 2
        assert {row["original_filename"] for row in http.creates} == {"已接收.xlsx", "另一份.xlsx"}
        assert len(http.preparation_creates) == 1
        page.get_by_role("button", name="排除 不可读取.xlsx", exact=True).click()
        expect(page.get_by_role("button", name="核对送审范围", exact=True)).to_be_enabled()
        assert http.task_commands == []
        browser.close()


def test_prepared_ordinary_task_resolves_an_explicit_candidate_in_the_same_task():
    """UI request binding only; actual matching/freeze is owned by PG tests."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        http = PreparationHTTP()
        http.allow_receipts = True
        http.install(page)
        rules = [{"id": "rule-" + key, "title": "规则 " + key.upper(), "body": {"kind": "presence"}} for key in ("a", "b")]
        confirms, errors = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def rematch(route):
            if route.request.method != "POST" or not http.task:
                route.fallback()
                return
            value = route.request.post_data_json
            assert value["task_id"] == http.task["id"] and value["expected_revision"] == 0
            assert value["files"][0]["preferred_rule_version_id"] == rules[1]["id"]
            assert "source_draft_id" not in value
            http.task_commands.append(value)
            http.task.update(state="matching", input_revision=1, recognition_request_id=value["request_id"])
            http.task["files"][0].update(preferred_rule_version_id=rules[1]["id"], match=None)
            route.fulfill(status=202, json=http.task)

        def confirm(route):
            value = route.request.post_data_json
            assert value["expected_revision"] == 1
            assert value["expected_confirmation_basis_digest"] == http.task["confirmation_basis_digest"] == "a" * 64
            assert http.task["files"][0]["match"]["rule"]["id"] == rules[1]["id"]
            confirms.append(value)
            http.task.update(
                state="reviewing", confirmation_basis_digest=None, round_id="accepted-round", acceptance={"request_id": value["request_id"], "state": "accepted"}, progress={"completed": 0, "total": 1}
            )
            route.fulfill(json=http.task)

        page.route("**/api/audit-tasks", rematch)
        page.route("**/api/audit-tasks/*/confirm", confirm)
        page.goto(WEB + "/tasks/new")
        pick_audit_files(page, {"name": "已接收.xlsx", "mimeType": "application/octet-stream", "buffer": b"original"})
        expect(page.get_by_role("button", name="核对送审范围", exact=True)).to_be_enabled()
        page.get_by_role("button", name="核对送审范围", exact=True).click()
        expect(page.get_by_role("status").filter(has_text=RECOGNIZING)).to_be_visible()
        original_id = http.task["id"]
        metadata = {"customer": None, "model": None, "part": None, "part_number": None}
        http.task.update(state="pending_confirm")
        http.task["files"][0]["match"] = {"state": "failed", "metadata": metadata, "document_type": "控制计划", "rule": None, "candidates": rules, "gaps": ["ambiguous_available_rules"]}
        page.reload()
        expect(page.get_by_role("button", name="开始审核", exact=True)).to_be_disabled()
        page.get_by_role("combobox", name="已接收.xlsx 的适用规则", exact=True).click()
        page.get_by_role("option", name="规则 B", exact=True).click()
        expect(page.get_by_role("heading", name="预检并匹配规则", exact=True)).to_be_visible()
        expect(page.get_by_role("combobox", name="已接收.xlsx 的适用规则", exact=True)).to_contain_text("规则 B")
        expect(page.get_by_role("status").filter(has_text="文件或规则选择已有变更，请重新识别后再开始审核。")).to_be_visible()
        expect(page.get_by_role("button", name="开始审核", exact=True)).to_be_disabled()
        assert http.task["id"] == original_id and len(http.task_commands) == 1
        page.get_by_role("button", name="按所选规则重新识别", exact=True).click()
        expect(page.get_by_role("status").filter(has_text=RECOGNIZING)).to_be_visible()
        http.task.update(
            state="pending_confirm",
            estimated_points=500,
            confirmation_basis_digest="a" * 64,
            confirmation_scope={"target_file_version_ids": [http.task["files"][0]["file"]["id"]], "reference_file_version_ids": [], "excluded_files": []},
        )
        numbers = [f"PART-2026-1234567-{n}" for n in range(30)]
        names = [f"零件名称-{n}" for n in range(41)]
        metadata["part_number"] = "\n".join(numbers)
        metadata["part"] = "\n".join(names)
        http.task["files"][0]["match"] = {"state": "matched", "metadata": metadata, "document_type": "控制计划", "rule": rules[1], "gaps": ["metadata_part_list_unconfirmed"]}
        page.reload()
        expect(page.get_by_text("规则 B", exact=True)).to_be_visible()
        expect(page.get_by_text("部分零件号或名称未能确认", exact=False)).to_be_visible()
        for label, values in (("零件号", numbers), ("零件名称", names)):
            toggle = page.get_by_role("button", name=label, exact=True)
            expect(toggle).to_have_accessible_description(f"{len(values)} 项")
            toggle.press("Enter")
            items = page.get_by_role("list", name=label + "清单")
            expect(items.get_by_role("listitem")).to_have_text(values)
            toggle.click()
            expect(items).to_be_hidden()
        page.get_by_role("button", name="开始审核", exact=True).click()
        expect(page.get_by_role("button", name="开始审核", exact=True)).to_have_count(0)
        assert http.task["id"] == original_id and len(confirms) == 1
        assert len(http.task_commands) == 2 and len(http.preparation_creates) == 1
        assert http.task_commands[0]["request_id"] != http.task_commands[1]["request_id"]
        assert len(http.creates) == len(http.blobs) == 1 and errors == []
        browser.close()


def test_customer_mode_keeps_task_selection_separate_from_confirmed_default():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 954})
        server = PreparationHTTP()
        server.customer_default = {"customer_preference": "UAES", "revision": 2}
        server.install(page)
        page.goto(WEB + "/tasks/new")
        choice = page.get_by_role("combobox", name="审核客户", exact=True)
        expect(choice).to_contain_text("UAES")
        choice.click()
        page.get_by_role("option", name="理想", exact=True).click()
        expect(choice).to_contain_text("理想")
        assert server.default_writes == []
        page.get_by_role("button", name="设为企业默认", exact=True).click()
        dialog = page.get_by_role("dialog", name="更改企业默认客户？")
        expect(dialog).to_contain_text("仅影响本企业以后新建的任务")
        dialog.get_by_role("button", name="取消", exact=True).click()
        assert server.default_writes == []
        expect(choice).to_contain_text("理想")
        page.get_by_role("button", name="设为企业默认", exact=True).click()
        page.get_by_role("button", name="确认更改", exact=True).click()
        expect(page.get_by_role("status")).to_contain_text("已保存企业默认")
        assert server.default_writes == [{"customer_preference": "理想", "expected_revision": 2, "confirmed": True}]
        choice.click()
        page.get_by_role("option", name="蔚来", exact=True).click()
        server.lose_default_reply = True
        page.get_by_role("button", name="设为企业默认", exact=True).click()
        page.get_by_role("button", name="确认更改", exact=True).click()
        expect(page.get_by_role("status")).to_contain_text("保存结果待确认")
        expect(page.get_by_text("企业默认：蔚来", exact=True)).to_have_count(0)
        assert len(server.default_writes) == 2
        choice.click()
        page.get_by_role("option", name="理想", exact=True).click()
        expect(page.get_by_text("企业默认：蔚来", exact=True)).to_be_visible()
        page.get_by_role("button", name="重新读取企业默认", exact=True).click()
        expect(choice).to_contain_text("理想")
        assert len(server.default_writes) == 2
        browser.close()


def test_pending_default_cannot_silently_create_an_upload_without_its_customer():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        server = PreparationHTTP()
        server.customer_default = {"customer_preference": "UAES", "revision": 0}
        server.install(page)
        pending = []
        page.route("**/api/audit-customers/default", lambda route: pending.append(route))
        page.goto(WEB + "/tasks/new")
        expect(page.get_by_role("button", name="选择本地文件", exact=True)).to_be_disabled()
        expect(page.get_by_label("选择审核文件", exact=True)).to_be_disabled()
        assert server.preparation_creates == []
        pending.pop().fulfill(json=server.customer_default)
        expect(page.get_by_role("combobox", name="审核客户", exact=True)).to_contain_text("UAES")
        expect(page.get_by_role("button", name="选择本地文件", exact=True)).to_be_enabled()
        pick_audit_files(page, {"name": "资料.xlsx", "mimeType": "application/octet-stream", "buffer": b"original"})
        expect(page.get_by_role("checkbox", name="选择 资料.xlsx", exact=True)).to_be_checked()
        assert server.preparation_creates[0]["upload_preparation"]["customer_preference"] == "UAES"
        browser.close()


def test_an_explicit_customer_choice_can_continue_while_default_read_is_pending():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        server = PreparationHTTP()
        server.install(page)
        pending = []
        page.route("**/api/audit-customers/default", lambda route: pending.append(route))
        page.goto(WEB + "/tasks/new")
        choice = page.get_by_role("combobox", name="审核客户", exact=True)
        expect(choice).to_contain_text("请选择审核客户")
        choice.click()
        page.get_by_role("option", name="理想", exact=True).click()
        expect(page.get_by_role("button", name="选择本地文件", exact=True)).to_be_enabled()
        expect(choice).to_contain_text("理想")
        pending.pop().fulfill(json={"customer_preference": "UAES", "revision": 3})
        expect(page.get_by_text("企业默认：UAES", exact=True)).to_be_visible()
        expect(choice).to_contain_text("理想")
        assert server.default_writes == []
        browser.close()


def test_v4_reference_choice_reaches_preparation_and_recognition():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        server = PreparationHTTP()
        server.customer_default = {"customer_preference": "蔚来", "revision": 0}
        server.install(page)
        page.goto(WEB + "/tasks/new")
        expect(page.get_by_role("combobox", name="审核客户", exact=True)).to_contain_text("蔚来")
        pick_audit_files(page, {"name": "特殊特性清单.xlsx", "mimeType": "application/octet-stream", "buffer": b"original"})
        role = page.get_by_role("combobox", name="特殊特性清单.xlsx 本轮用途", exact=True)
        role.click()
        reference = page.get_by_role("option", name="比对资料", exact=True)
        expect(reference).to_have_accessible_description("不单独审核或收费")
        reference.click()
        expect(role).to_contain_text("比对资料")
        page.get_by_role("button", name="核对送审范围", exact=True).click()
        expect(page.get_by_role("status").filter(has_text=RECOGNIZING)).to_be_visible()
        assert server.task_commands[0]["files"][0]["reference_only"] is True
        assert server.draft["upload_preparation"]["files"][0]["reference_only"] is True
        browser.close()


class PhotoHTTP(PreparationHTTP):
    def __init__(self):
        super().__init__()
        self.customer_default = {"customer_preference": "UAES", "revision": 0}
        self.photo_commands = []
        self.photo_reads = []
        self.photo_job = None

    def respond(self, route):
        path = urlsplit(route.request.url).path.removeprefix("/api")
        if path == "/file-validations" and route.request.method == "POST":
            body = route.request.post_data_json
            assert body["scope"] == {"customer_preference": "UAES", "preset_key": "U13"}
            self.photo_commands.append(copy.deepcopy(body))
            version = self.versions[body["source_file_version_id"]]
            self.photo_job = {**self.validation(body["request_id"], version), "scope": body["scope"]}
            route.abort("failed")
        elif self.photo_job and path == "/file-validations/" + self.photo_job["id"]:
            self.photo_reads.append(self.photo_job["id"])
            route.fulfill(json=self.photo_job)
        else:
            super().respond(route)

    @staticmethod
    def validation(key, version):
        value = PreparationHTTP.validation(key, version)
        if version["original_filename"].endswith(".png"):
            value["result"] = {"state": "invalid", "reasons": ["普通审核类型不支持图片。"]}
        return value


def test_photo_purpose_is_explicit_and_lost_reply_reads_same_scope():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 954})
        http = PhotoHTTP()
        http.install(page)
        page.goto(WEB + "/tasks/new")
        expect(page.get_by_label("选择审核文件", exact=True)).to_have_attribute("accept", re.compile(r"\.png"))
        pick_audit_files(page, {"name": "样品.png", "mimeType": "image/png", "buffer": b"controlled-original"})
        purpose = page.get_by_role("button", name="作为生产件样品照片检查", exact=True)
        expect(purpose).to_be_visible()
        assert http.photo_commands == []
        purpose.click()
        expect(page.get_by_role("button", name="重新读取 样品.png 检查结果", exact=True)).to_be_visible()
        assert len(http.photo_commands) == 1
        # Replace the controlled receipt with its actual scoped decoding result.
        http.photo_job["result"] = {"state": "valid", "reasons": []}
        page.get_by_role("button", name="重新读取 样品.png 检查结果", exact=True).click()
        expect(page.get_by_role("checkbox", name="选择 样品.png", exact=True)).to_be_checked()
        expect(page.get_by_text("本轮用途：生产件样品照片；内容仍需人工确认", exact=True)).to_be_visible()
        assert len(http.photo_commands) == 1 and http.photo_reads == [http.photo_commands[0]["request_id"]]
        page.get_by_role("combobox", name="审核客户", exact=True).click()
        page.get_by_role("option", name="理想", exact=True).click()
        expect(page.get_by_label("选择审核文件", exact=True)).not_to_have_attribute("accept", re.compile(r"\.png"))
        expect(page.get_by_text("普通审核类型不支持图片。", exact=True)).to_be_visible()
        expect(page.get_by_role("checkbox", name="选择 样品.png", exact=True)).to_have_count(0)
        expect(page.get_by_role("button", name="作为生产件样品照片检查", exact=True)).to_have_count(0)
        assert len(http.photo_commands) == 1
        browser.close()


def test_mixed_batch_does_not_send_archives_and_restores_explicit_exclusions():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        server = PreparationHTTP()
        server.install(page)
        page.goto(WEB + "/tasks/new")
        pick_audit_files(
            page, [{"name": name, "buffer": data, "mimeType": "application/octet-stream"} for name, data in (("ok.PDF", b"document"), ("bad.rar", b"rar"), ("bad.zip", b"zip"), ("empty.pdf", b""))]
        )
        expect(page.get_by_text("识别类型 · 控制计划")).to_be_visible()
        expect(page.get_by_text("不支持压缩包", exact=False)).to_have_count(2)
        expect(page.get_by_text("原件为 0 字节", exact=False)).to_be_visible()
        assert [item["original_filename"] for item in server.creates] == ["ok.PDF"]
        start = page.get_by_role("button", name="核对送审范围", exact=True)
        expect(start).to_be_disabled()
        for name in ("bad.zip", "bad.rar", "empty.pdf"):
            page.get_by_role("button", name="排除 " + name, exact=True).click()
        expect(start).to_be_enabled()
        expect(page.get_by_text("识别类型 · 控制计划")).to_be_visible()
        page.reload()
        expect(start).to_be_enabled()
        expect(page.get_by_role("region", name="已移除文件").get_by_text("已排除", exact=True)).to_have_count(3)
        assert len(server.creates) == 1 and server.task_commands == []
        browser.close()


def test_cloud_twins_retain_both_requests_and_only_one_file_after_reload():
    class Cloud(PreparationHTTP):
        def respond(self, route):
            path = urlsplit(route.request.url).path
            if path.endswith("/feishu/files"):
                return route.fulfill(json={"files": [{"token": name, "name": name, "type": "file"} for name in ("a.pdf", "b.pdf")], "next_page_token": None})
            if path.endswith("/feishu/files/import"):
                data = route.request.post_data_json
                key = data["request_id"]
                version = {"id": key, "file_id": "v-" + key, "sha256": "a" * 64, "byte_size": 40, "original_filename": data["file_token"], "status": "ready", "content_type": "application/pdf"}
                self.versions[key] = version
                return route.fulfill(json=version)
            return super().respond(route)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        server = Cloud()
        server.install(page)
        page.goto(WEB + "/tasks/new")
        page.get_by_role("button", name="从飞书云文档选择").click()
        for name in ("a.pdf", "b.pdf"):
            page.get_by_role("checkbox", name="选择飞书文件 " + name).check()
        page.get_by_role("button", name="添加 2 份文件").click()
        expect(page.get_by_text("已跳过（重复）")).to_be_visible()
        expect(page.get_by_text("识别类型 · 控制计划")).to_be_visible()
        uploads = server.draft["upload_preparation"]["uploads"]
        assert len(uploads) == 2 and sum(row["removed"] for row in uploads) == 1
        assert {row["request_id"] for row in uploads} == set(server.versions)
        page.reload()
        expect(page.get_by_role("checkbox", name=re.compile(r"选择 [ab].pdf"))).to_have_count(1)
        expect(page.get_by_role("button", name="核对送审范围", exact=True)).to_be_enabled()
        assert len(server.versions) == 2
        browser.close()


def test_switching_a_photo_pdf_back_to_document_retains_its_original():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        server = PhotoHTTP()
        server.install(page)
        page.goto(WEB + "/tasks/new")
        pick_audit_files(page, {"name": "scan.pdf", "mimeType": "application/pdf", "buffer": b"scanned report"})
        expect(page.get_by_role("checkbox", name="选择 scan.pdf")).to_be_checked()
        page.get_by_role("button", name="作为生产件样品照片检查").click()
        expect(page.get_by_role("button", name="重新读取 scan.pdf 检查结果")).to_be_visible()
        page.get_by_role("button", name="改回普通文档并重新检查").click()
        expect(page.get_by_text("识别类型 · 控制计划")).to_be_visible()
        page.reload()
        expect(page.get_by_role("checkbox", name="选择 scan.pdf")).to_be_checked()
        expect(page.get_by_text("当前为普通文档", exact=False)).to_be_visible()
        assert len(server.creates) == len(server.blobs) == len(server.photo_commands) == 1
        browser.close()


@pytest.mark.parametrize("source", ["local", "cloud"])
def test_returning_to_a_matched_task_keeps_the_pdf_purpose_change_and_requires_rematching(source):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 954})
        server = PhotoHTTP()
        server.install(page)
        imports = []
        if source == "cloud":
            page.set_viewport_size({"width": 390, "height": 844})

        def cloud_import(route):
            key = route.request.post_data_json["request_id"]
            imports.append(key)
            server.versions[key] = {"id": key, "file_id": "v-" + key, "sha256": "a" * 64, "byte_size": 40, "original_filename": "scan.pdf", "status": "ready", "content_type": "application/pdf"}
            route.fulfill(json=server.versions[key])

        page.goto(WEB + "/tasks/new")
        if source == "cloud":
            page.route(re.compile(r"/feishu/files(?:\?.*)?$"), lambda route: route.fulfill(json={"files": [{"token": "scan", "name": "scan.pdf", "type": "file"}], "next_page_token": None}))
            page.route("**/feishu/files/import", cloud_import)
            page.get_by_role("button", name="从飞书云文档选择").click()
            page.get_by_role("checkbox", name="选择飞书文件 scan.pdf").check()
            page.get_by_role("button", name="添加 1 份文件").click()
        else:
            pick_audit_files(page, {"name": "scan.pdf", "mimeType": "application/pdf", "buffer": b"scanned report"})
        selected = page.get_by_role("checkbox", name="选择 scan.pdf", exact=True)
        review = page.get_by_role("button", name="核对送审范围", exact=True)
        expect(selected).to_be_checked()
        page.get_by_role("button", name="作为生产件样品照片检查", exact=True).click()
        page.get_by_role("button", name="重新读取 scan.pdf 检查结果", exact=True).click()
        review.click()
        expect(page.get_by_role("status").filter(has_text=RECOGNIZING)).to_be_visible()
        task = server.task
        row = task["files"][0]
        version_id = row["file"]["id"]
        assert row["validation_id"] == server.photo_job["id"]
        task.update(
            state="pending_confirm",
            estimated_points=500,
            confirmation_basis_digest="a" * 64,
            confirmation_scope={"target_file_version_ids": [version_id], "reference_file_version_ids": [], "excluded_files": []},
        )
        row.update(
            validation_scope=server.photo_job["scope"],
            match={
                "state": "matched",
                "document_type": "U13",
                "metadata": {"customer": "UAES", "model": None, "part": None, "part_number": None},
                "rule": {"id": "photo-rule", "title": "生产件样品照片", "body": {"kind": "presence"}},
                "gaps": [],
            },
        )
        page.reload()
        expect(page.get_by_role("button", name="开始审核", exact=True)).to_be_enabled()
        page.get_by_role("button", name="上一步", exact=True).click()
        page.get_by_role("button", name="改回普通文档并重新检查", exact=True).click()
        expect(review).to_be_enabled()
        page.reload()
        expect(page.get_by_text("当前为普通文档", exact=False)).to_be_visible()
        expect(review).to_be_enabled()
        assert task["pending_upload_revision"] > 0
        with page.expect_response(
            lambda response: response.request.method == "PUT" and response.url.endswith("/drafts/" + task["id"]) and response.request.post_data_json["upload_preparation"]["uploads"]
        ):
            pick_audit_files(page, {"name": "extra.rar", "mimeType": "application/octet-stream", "buffer": b"rar"})
        page.reload()
        expect(page.get_by_text("不支持压缩包", exact=False)).to_be_visible()
        expect(review).to_be_disabled()
        expect(page.get_by_role("button", name="开始审核", exact=True)).to_have_count(0)
        page.get_by_role("button", name="排除 extra.rar", exact=True).click()
        expect(review).to_be_enabled()
        page.goto(f"{WEB}/tasks/{task['id']}")
        expect(page.get_by_role("region", name="已移除文件").get_by_text("已排除", exact=True)).to_be_visible()
        expect(review).to_be_enabled()

        page.set_viewport_size({"width": 1440, "height": 954})
        page.get_by_role("button", name="展开审核任务", exact=True).click()
        page.get_by_role("button", name="新建审核任务", exact=True).click()
        expect(page.get_by_role("heading", name="新建审核", exact=True)).to_be_visible()
        page.go_back()
        expect(page).to_have_url(re.compile(rf"/tasks/{task['id']}(?:\?|$)"))
        expect(selected).to_be_checked()
        expect(page.get_by_text("当前为普通文档", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="查看识别结果", exact=True)).to_have_count(0)
        expect(review).to_be_enabled()

        def rematch(route):
            if route.request.method != "POST":
                route.fallback()
                return
            command = route.request.post_data_json
            server.task_commands.append(command)
            assert command["expected_upload_revision"] == task.pop("pending_upload_revision")
            assert "added_uploads" not in command
            task.update(state="matching", input_revision=1, recognition_request_id=command["request_id"])
            row.pop("validation_scope")
            row.update(validation_id=command["files"][0]["validation_id"], match=None)
            route.fulfill(status=202, json=task)

        page.route("**/api/audit-tasks", rematch)
        review.click()
        expect(page.get_by_role("status").filter(has_text=RECOGNIZING)).to_be_visible()
        _, command = server.task_commands
        assert command["task_id"] == task["id"] and command["expected_revision"] == 0
        assert [(item["file_version_id"], item["validation_id"]) for item in command["files"]] == [(version_id, server.validation_ids[version_id])]
        assert len(server.creates) == len(server.blobs) == int(source == "local")
        assert len(imports) == int(source == "cloud") and len(server.photo_commands) == 1
        browser.close()


def test_after_a_lost_put_reopening_finalizes_an_existing_object_without_reselecting_or_resending():
    class Interrupted(PreparationHTTP):
        finalizations = 0

        def respond(self, route):
            path = urlsplit(route.request.url).path
            if path.endswith("/finalize"):
                assert self.reads[-1] == self.creates[0]["request_id"]
                assert route.request.post_data_json == {"sha256": self.creates[0]["sha256"]}
                self.finalizations += 1
                self.allow_receipts = True
                return route.fulfill(json=self.versions[self.reads[-1]])
            if "/file-uploads/" in path and not self.allow_receipts:
                key = path.split("/")[-1]
                self.reads.append(key)
                return route.fulfill(
                    json={"request_id": key, "state": "uploading", "file": {**self.versions[key], "status": "staging", "sha256": None}, "resume_allowed": True, "retry_allowed": False, "reason": None}
                )
            return super().respond(route)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        server = Interrupted()
        server.install(page)
        page.goto(WEB + "/tasks/new")
        pick_audit_files(page, {"name": "待核对.xlsx", "mimeType": "application/octet-stream", "buffer": b"original"})
        expect(page.get_by_text("等待恢复", exact=True)).to_be_visible()
        page.reload()
        expect(page.get_by_role("checkbox", name="选择 待核对.xlsx")).to_be_checked()
        assert len(server.creates) == len(server.blobs) == server.finalizations == 1
        browser.close()


def test_a_draft_revision_conflict_can_preserve_local_and_remote_selections_without_reupload():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        server = PreparationHTTP()
        server.install(page)
        page.goto(WEB + "/tasks/new")
        pick_audit_files(page, {"name": "计划.xlsx", "mimeType": "application/octet-stream", "buffer": b"original"})
        expect(page.get_by_text("识别类型 · 控制计划")).to_be_visible()
        remote = server.draft
        remote["preparation_revision"] += 1
        remote["upload_preparation"]["customer_preference"] = "理想"
        page.route("**/api/drafts/" + remote["id"], lambda route: route.fulfill(status=409, json={"error": "draft_revision_conflict"}) if route.request.method == "PUT" else route.fallback())
        page.get_by_role("checkbox", name="选择 计划.xlsx").uncheck()
        page.get_by_role("button", name="读取准备记录").click()
        expect(page.get_by_text("审核客户不同", exact=False)).to_be_visible()
        page.get_by_role("button", name="另存为新草稿").click()
        expect(page).not_to_have_url(re.compile(remote["id"]))
        expect(page.get_by_role("checkbox", name="选择 计划.xlsx")).not_to_be_checked()
        expect(page.get_by_text("正在保存上传准备…")).to_have_count(0)
        assert remote["upload_preparation"]["files"][0]["selection"] == "selected"
        assert server.draft["id"] != remote["id"]
        assert server.draft["upload_preparation"]["files"][0]["selection"] == "unselected"
        assert len(server.creates) == len(server.blobs) == 1
        browser.close()


def precheck_input(mode):
    def item(version, name, state, kind):
        return {
            "file": {"id": version, "file_id": "file-" + version, "original_filename": name, "status": "ready", "byte_size": 1024, "content_type": "application/pdf", "sha256": None},
            "selection": "selected",
            "removal_reason": None,
            "validation_id": "validation-" + version,
            "validation": {"state": "valid", "reasons": []},
            "match": {"state": state, "document_type": kind, "metadata": {"customer": None, "part": None, "part_number": None, "model": None}, "rule": None, "gaps": []},
        }

    def excel_bytes(rows, title):
        with BytesIO() as stream:
            book = Workbook()
            book.active.title = title
            for row in rows:
                book.active.append(row)
            book.save(stream)
            book.close()
            return stream.getvalue()

    files = []
    bodies = {}
    if mode == "quick":
        plan = item("plan", "控制计划.xlsx", "matched", "控制计划")
        plan["match"]["rule"] = {"id": "R1", "title": "控制计划", "body": {"kind": "engine", "rules": [], "customers": ["理想"], "preset_key": "L08", "suite_key": "理想:L08"}}
        plan["file"]["content_type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        warrant = item("psw", "零件提交保证书.pdf", "matched", "零件提交保证书")
        warrant["match"]["rule"] = {"id": "R2", "title": "零件提交保证书", "body": {"kind": "engine", "rules": [], "customers": ["理想"], "preset_key": "L17", "suite_key": "理想:L17"}}
        files.extend((plan, warrant))
        bodies["plan"] = excel_bytes([["控制计划", "零件号 P-1"]], "Sheet")
        with pymupdf.open() as document:
            document.new_page()
            bodies["psw"] = document.tobytes()
    if mode == "mismatch":
        msl = item("msl", "分供清单.xlsx", "matched", "T04")
        msl["match"]["rule"] = {"id": "R-U04", "title": "装配件材料及分供方清单", "body": {"kind": "engine", "rules": [], "customers": ["UAES"], "preset_key": "U04", "suite_key": "UAES:U04"}}
        msl["file"]["content_type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        drawing = item("drawing", "图纸.xlsx", "reference", "图纸")
        drawing["file"]["content_type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        files.extend((msl, drawing))
        bodies["msl"] = excel_bytes(
            [["UAES项目编号：\nUAES Project No.:", "P75"], ["零件名称:\nPart Name:", "衬套"], ["零件号:\nPart No:", "b75-X"]],
            "装配件 材料及分供方清单",
        )
        bodies["drawing"] = excel_bytes([["图纸"], ["项目", "P75"], ["零件号", "B75-X"], ["名称", "衬套"]], "原图")
    if mode in {"mixed", "reference"}:
        files.append(item("peer", "质量计划.pdf", "reference", "E12"))
    if mode in {"mixed", "unmatched"}:
        files.append(item("other", "其他.pdf", "unmatched", "检具验收报告"))
    if mode == "failed":
        target = item("failed", "待处理.pdf", "failed", None)
        target["match"]["gaps"] = ["rule_matching_failed"]
        files.append(target)
    if mode == "conflict":
        for version, digest in (("old", "a"), ("new", "b")):
            plan = item(version, "计划.xlsx", "matched", "控制计划")
            plan["file"]["sha256"] = digest * 64
            plan["match"]["metadata"]["part_number"] = "A-01"
            plan["match"]["rule"] = {"id": "R1", "title": "控制计划", "body": {"kind": "engine", "rules": []}}
            files.append(plan)
    if mode in {"cancel", "cancel_on_upload"}:
        target = item("plan", "计划.pdf", "matched", "控制计划")
        target["match"]["rule"] = {"id": "R1", "title": "控制计划", "body": {"kind": "engine", "rules": []}}
        files.append(target)
    http = PreparationHTTP()
    http.task = {
        "id": TASK,
        "number": "PPAP-20261214-001",
        "creator": {"name": "示例用户", "mine": True},
        "state": "pending_confirm",
        "created_at": "2026-12-14T00:00:00Z",
        "updated_at": "2026-12-14T00:00:00Z",
        "input_revision": 0,
        "recognition_request_id": TASK,
        "confirmation_basis_digest": "a" * 64 if mode in {"quick", "mismatch", "conflict"} else None,
        "round_id": None,
        "customer_preference": "理想" if mode == "quick" else "UAES",
        "completion_reason": None,
        "estimated_points": 2 if mode in {"quick", "conflict"} else 1 if mode in {"cancel", "cancel_on_upload", "mismatch"} else 0,
        "confirmation_scope": {
            "target_file_version_ids": [row["file"]["id"] for row in files if row["match"]["state"] == "matched"],
            "reference_file_version_ids": ["drawing"] if mode == "mismatch" else ["peer"] if mode in {"mixed", "reference"} else [],
            "excluded_files": [{"file_version_id": "other", "reason": "未匹配到生效规则"}] if mode in {"mixed", "unmatched"} else [],
        },
        "files": files,
    }
    return http, bodies


@pytest.mark.parametrize(
    "width, mode",
    [
        (1366, "mixed"),
        (390, "mixed"),
        (1366, "reference"),
        (390, "unmatched"),
        (1366, "cancel"),
        (390, "cancel"),
        (1366, "cancel_on_upload"),
        (390, "failed"),
        (1366, "failed"),
        (1366, "quick"),
        (390, "quick"),
        (1366, "mismatch"),
        (1366, "conflict"),
        (390, "conflict"),
    ],
)
def test_precheck_reports_readiness_and_supports_preview_and_download(width, mode):
    http, bodies = precheck_input(mode)
    files = http.task["files"]
    generated = "2026-12-14 08:00"
    posts = []
    quick = run_task_content_precheck(http.task, lambda row: bodies[row["file"]["id"]]) if mode in {"quick", "mismatch"} else None
    chapters = ["封面", "一、结论摘要与文件集", "二、文件级受理阻断", "三、快速预审发现的问题", "四、待正式审核核实范围与说明"]

    def report_pdf(route):
        content = render_precheck_pdf(
            {"task_number": http.task["number"], "generated_at": generated, "precheck": precheck_task(http.task, quick), "type_names": {"E12": "采购件质量计划", "T04": "装配件材料及分供方清单"}}
        )
        route.fulfill(body=content, content_type="application/pdf")

    def end(route):
        if mode in {"cancel", "cancel_on_upload"}:
            assert route.request.post_data_json["unselected_file_version_ids"] == ["plan"]
            files[0]["selection"] = "unselected"
            if mode == "cancel_on_upload":
                assert route.request.post_data_json["expected_upload_revision"] == http.task.pop("pending_upload_revision")
            else:
                http.task["confirmation_scope"]["target_file_version_ids"] = []
        http.task.update(state="completed", completion_reason="no_matching_rules", estimated_points=0)
        route.fulfill(json=http.task)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 844})
        http.install(page)
        page.on("request", lambda request: posts.append(request.url) if request.method == "POST" and "/audit-tasks/" in request.url else None)
        path = f"{WEB}/api/audit-tasks/{TASK}"
        page.route(path + "/end", end)
        precheck_path = re.compile(re.escape(path) + r"/precheck(?:\?.*)?$")
        page.route(precheck_path, lambda route: route.fulfill(json={**precheck_task(http.task, quick), "generated_at": generated}))
        page.route(re.compile(re.escape(path) + r"/precheck/report(?:\?.*)?$"), report_pdf)
        if mode == "conflict":
            held = []
            page.route(precheck_path, lambda route: held.append(route), times=1)
        page.goto(f"{WEB}/tasks/{TASK}")
        report = page.get_by_role("region", name="预检报告", exact=True)
        if mode == "conflict":
            start = page.get_by_role("button", name="开始审核", exact=True)
            expect(page.get_by_text("计划.xlsx", exact=True).first).to_be_visible()
            expect(start).to_be_disabled()
            held.pop().fulfill(status=503, json={"error": "unavailable"})
            retry = page.get_by_role("button", name="重新读取预检")
            expect(retry).to_be_visible()
            expect(page.get_by_text("可送审", exact=False)).to_have_count(0)
            expect(start).to_be_disabled()
            retry.click()
            expect(page.get_by_role("region", name="文件级阻断")).to_contain_text("计划.xlsx")
            expect(page.get_by_text("只保留一份有效文件", exact=False).first).to_be_visible()
            expect(start).to_be_disabled()
            assert posts == []
            expect(page.get_by_role("link", name="下载第 1 份原件")).to_have_attribute("href", re.compile("/files/file-old/versions/old/download$"))
            expect(page.get_by_role("link", name="下载第 2 份原件")).to_have_attribute("href", re.compile("/files/file-new/versions/new/download$"))

            def rematch(route):
                value = route.request.post_data_json
                assert [(row["file_version_id"], row["selection"]) for row in value["files"]] == [("old", "removed"), ("new", "selected")]
                assert "同名" in value["files"][0]["removal_reason"]
                files[0].update(selection="removed", removal_reason=value["files"][0]["removal_reason"], match=None)
                http.task.update(input_revision=1, recognition_request_id=value["request_id"], confirmation_basis_digest="b" * 64, estimated_points=1)
                http.task["confirmation_scope"]["target_file_version_ids"] = ["new"]
                http.task["confirmation_scope"]["excluded_files"] = [{"file_version_id": "old", "reason": files[0]["removal_reason"]}]
                route.fulfill(status=202, json=http.task)

            page.route(f"{WEB}/api/audit-tasks", rematch)
            page.get_by_role("button", name="移除第 1 份 计划.xlsx").click()
            expect(start).to_be_disabled()
            expect(page.get_by_role("region", name="文件级阻断")).to_have_count(0)
            expect(page.get_by_text("移除此版本")).to_have_count(0)
            expect(page.get_by_role("region", name="已匹配")).to_contain_text("待重新识别")
            expect(page.get_by_text("预计 2 点")).to_have_count(0)
            page.get_by_role("button", name="重新识别", exact=True).click()
            expect(start).to_be_enabled()
            expect(page.get_by_text("预计 1 点")).to_be_visible()
            expect(page.get_by_role("region", name="已移除文件")).to_contain_text("排除同一零件的同名版本")
            expect(page.get_by_role("region", name="文件级阻断")).to_have_count(0)
            assert posts == []
            browser.close()
            return
        if mode == "mismatch":
            expect(page.get_by_role("region", name="有预审提示", exact=True)).to_be_visible()
            expect(page.get_by_text("图纸.xlsx", exact=False).first).to_be_visible()
            expect(page.get_by_role("list", name="预检发现")).to_have_count(0)
            with page.expect_download() as downloaded:
                report.get_by_role("button", name="下载预检报告(PDF)").click()
            with pymupdf.open(downloaded.value.path()) as document:
                pdf_text = "\n".join(sheet.get_text() for sheet in document)
                assert "MSL:3" in pdf_text and "B75-X" in pdf_text
            assert posts == []
            browser.close()
            return
        if mode == "quick":
            expect(page.get_by_role("button", name="开始审核", exact=True)).to_be_enabled()
            expect(page.get_by_role("region", name="有预审提示", exact=True)).to_be_visible()
            expect(page.get_by_role("region", name="可送审", exact=True)).to_be_visible()
            expect(page.get_by_text("合规文件")).to_have_count(0)
            expect(page.get_by_text("警告级")).to_have_count(0)
            expect(page.get_by_role("list", name="预检发现").first).to_contain_text("L08:1")
            expect(page.get_by_role("list", name="预检发现").first).to_contain_text("填写控制计划类型")
            expect(report).to_contain_text("待正式审核核实")
            expect(report.get_by_role("heading")).not_to_contain_text("通过")
            expect(page.get_by_role("region", name="可送审", exact=True)).to_contain_text("待正式审核核实")
            expect(report.get_by_role("list", name="预检报告目录").get_by_role("button")).to_have_text(chapters)
            report.get_by_role("button", name=chapters[3]).click()
            dialog = page.get_by_role("dialog")
            dialog.get_by_role("textbox", name="查找内容").fill("填写控制计划类型")
            dialog.get_by_role("button", name="查找下一处").click()
            expect(dialog.get_by_role("search")).to_contain_text(re.compile(r"在第 \d+ 页"))
            page.keyboard.press("Escape")
            with page.expect_download() as downloaded:
                report.get_by_role("button", name="下载预检报告(PDF)").click()
            with pymupdf.open(downloaded.value.path()) as document:
                assert [title for _level, title, _page in document.get_toc()] == chapters
            assert posts == []
            browser.close()
            return
        if mode == "cancel_on_upload":
            expect(report).to_contain_text("可以进入正式审核")
            http.draft = {"id": TASK, "task_id": TASK, "preparation_revision": None, "status": "open"}
            http.versions["plan"] = files[0]["file"]
            http.validation_ids["plan"] = files[0]["validation_id"]
            page.get_by_role("button", name="上一步", exact=True).click()
            with page.expect_response(lambda response: response.request.method == "PUT" and response.url.endswith("/drafts/" + TASK)):
                page.get_by_role("checkbox", name="选择 计划.pdf").uncheck()
            page.reload()
            expect(page.get_by_role("checkbox", name="选择 计划.pdf")).not_to_be_checked()
            page.get_by_role("button", name="查看识别结果").click()
            expect(page.get_by_text("本批无送审文件。", exact=False).first).to_be_visible()
        elif mode == "cancel":
            expect(report).to_contain_text("可以进入正式审核")
            page.get_by_role("checkbox", name="送审 计划.pdf").click()
            expect(page.get_by_text("本批无送审文件。", exact=False).first).to_be_visible()
        else:
            expect(report).to_contain_text("无送审文件")
        expect(page.get_by_text("可以进入正式审核", exact=False)).to_have_count(0)
        if mode == "failed":
            expect(report).to_contain_text("识别失败")
            expect(report).not_to_contain_text("识别尚未完成")
            expect(page.get_by_role("button", name="开始审核", exact=True)).to_be_disabled()
            expect(page.get_by_role("button", name="重新识别", exact=True)).to_be_enabled()
        else:
            page.get_by_role("button", name="开始审核", exact=True).click()
            expect(page.get_by_role("heading", name="本次任务无送审文件")).to_be_visible()
        expect(page.get_by_text("审核完成", exact=True)).to_have_count(0)
        expect(report).to_contain_text("无送审文件")
        report.get_by_role("button", name="预览预检报告").click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text("无送审文件")
        dialog.get_by_role("textbox", name="查找内容").fill("无送审文件")
        dialog.get_by_role("button", name="查找下一处").click()
        expect(dialog.get_by_role("search")).to_contain_text(re.compile(r"在第 \d+ 页"))
        page.keyboard.press("Escape")
        with page.expect_download() as downloaded:
            report.get_by_role("button", name="下载预检报告(PDF)").click()
        with pymupdf.open(downloaded.value.path()) as document:
            assert "能否进入正式审核：否" in "".join(document[2].get_text().split())
            if mode == "failed":
                assert "重新识别" in "".join(document[2].get_text().split())
        if mode == "failed":
            assert posts == []

            def retry(route):
                if route.request.method != "POST":
                    route.fallback()
                    return
                command = route.request.post_data_json
                http.task_commands.append(command)
                http.task.update(state="matching", input_revision=1, recognition_request_id=command["request_id"])
                files[0]["match"] = None
                route.fulfill(status=202, json=http.task)

            page.route("**/api/audit-tasks", retry)
            page.get_by_role("button", name="重新识别", exact=True).click()
            expect(page.get_by_role("status").filter(has_text=RECOGNIZING)).to_be_visible()
            (command,) = http.task_commands
            assert command["task_id"] == TASK and command["expected_revision"] == 0
            assert [item["file_version_id"] for item in command["files"]] == ["failed"]
            assert posts == []
        else:
            page.get_by_role("button", name="返回上传新文件").click()
            expect(page).to_have_url(WEB + "/tasks/new")
            assert posts == [path + "/end"]
        browser.close()


def test_long_precheck_resumes_after_reopen_and_retries_only_the_failed_attempt():
    http, _ = precheck_input("quick")
    path = f"{WEB}/api/audit-tasks/{TASK}/precheck"
    pending = {"state": "queued", "attempt": 0, "completed": 0, "total": 2, "job_id": "original-job"}
    retries, downloads, reads = [], [], []
    preparing_report, changed = True, False

    def serve(route):
        nonlocal preparing_report
        url = urlsplit(route.request.url)
        query = parse_qs(url.query)
        assert query["input_revision"] == ["0"] and query["confirmation_basis_digest"] == ["a" * 64]
        if route.request.method == "GET":
            assert query["progress"] == ["true"]
            if url.path.endswith("/report"):
                assert "job_id" not in query
            else:
                reads.append(query.get("job_id"))
        if changed:
            route.fulfill(status=409, json={"error": "task_revision_conflict"})
        elif url.path.endswith("/retry"):
            assert route.request.method == "POST" and "job_id" not in query and "progress" not in query
            retries.append(query["attempt"])
            pending.update(state="queued", completed=0, job_id="retried-job")
            pending.pop("error")
            # A missing reply leaves only a status read safe, never a second automatic retry.
            route.abort("failed")
        elif url.path.endswith("/report"):
            if preparing_report:
                preparing_report = False
                route.fulfill(status=202, json={"state": "running", "attempt": 2, "completed": 2, "total": 2, "job_id": "report-job"})
            else:
                route.fulfill(body=frozen_pdf("Current precheck"), content_type="application/pdf")
        elif pending:
            route.fulfill(status=202, json=pending)
        else:
            route.fulfill(json={**precheck_task(http.task), "generated_at": "2026-12-14 08:00"})

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.clock.install()
        http.install(page)
        page.route(path + "**", serve)
        page.on("download", lambda download: downloads.append(download))
        page.goto(f"{WEB}/tasks/{TASK}")
        start = page.get_by_role("button", name="开始审核", exact=True)
        report = page.get_by_role("region", name="预检报告", exact=True)
        expect(page.get_by_text("预检排队中", exact=False)).to_be_visible()
        expect(start).to_be_disabled()
        pending.update(state="running", attempt=1, completed=1)
        page.clock.fast_forward(60_000)
        expect(page.get_by_text("1 / 2 份", exact=False)).to_be_visible()
        assert reads[0] is None and ["original-job"] in reads
        reads.clear()
        page.reload()
        expect(page.get_by_text("1 / 2 份", exact=False)).to_be_visible()
        assert reads[0] is None
        expect(start).to_be_disabled()
        expect(report).to_have_count(0)
        pending.update(state="failed", error="resource_exhausted")
        expect(page.get_by_role("alert")).to_contain_text("计算资源不足")
        expect(start).to_be_disabled()
        assert retries == []
        page.get_by_role("button", name="重新预检").click()
        expect(page.get_by_role("alert")).to_contain_text("网络")
        page.get_by_role("button", name="重新读取预检").click()
        expect(page.get_by_text("预检排队中", exact=False)).to_be_visible()
        pending.clear()
        expect(start).to_be_enabled()
        report.get_by_role("button", name="预览预检报告").click()
        expect(page.get_by_text("2 / 2 份", exact=False)).to_be_visible()
        expect(start).to_be_disabled()
        expect(page.get_by_role("dialog").get_by_role("textbox", name="查找内容")).to_be_visible()
        page.keyboard.press("Escape")
        # Another tab changes the file selection after preview. The cached PDF is now stale.
        changed = True
        report.get_by_role("button", name="下载预检报告(PDF)").click()
        expect(page.get_by_role("button", name="读取当前任务")).to_be_visible()
        expect(start).to_be_disabled()
        expect(report).to_have_count(0)
        assert ["retried-job"] in reads and ["report-job"] in reads
        assert retries == [["1"]] and downloads == []
        browser.close()
