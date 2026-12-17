"""Audit inputs and results in the selected native attachment node."""

import json
from email import policy
from email.parser import BytesParser
from io import BytesIO
from urllib.parse import unquote
from zipfile import ZipFile

import httpx
import pytest

from apps.api.tests.test_meego import EVENTS, ITEM, WrittenSpace, materials_event, workbook_bytes


class NodeSpace(WrittenSpace):
    explanation = ""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.host.definitions.append({"field_key": "explanation", "field_type_key": "text", "field_name": "变更说明"})

    def configure(self, type_fields=None, **options):
        return super().configure(type_fields, scope={"kind": "node", "template_id": "10", "node_id": "submit"}, **options)

    def route(self, request):
        path = request.url.path
        if path == "/open_api/A/template_list/story":
            return httpx.Response(200, json={"data": [{"template_id": "10", "template_name": "零件", "is_disabled": 2}]})
        if path == "/open_api/A/template_detail/10":
            fields = [{"field_key": "field_files"}, {"field_key": "explanation", "is_required": 2}]
            return httpx.Response(200, json={"data": {"template_id": 10, "work_item_type_key": "story", "workflow_confs": [{"state_key": "submit", "fields": fields}]}})
        response = super().route(request)
        if path.endswith("/work_item/story/query") and response.status_code == 200:
            payload = response.json()
            for item in payload.get("data") or []:
                form = [f for f in item["fields"] if f["field_key"] == "field_files"]
                form.append({"field_key": "explanation", "field_value": self.explanation})
                item.update(template_id=10, workflow_infos={"workflow_nodes": [{"id": "submit", "state_key": "submit", "status": 2, "fields": form}]})
            return httpx.Response(200, json=payload)
        return response


class ReportSpace(NodeSpace):
    """A native output outside the submission node. Upload appends a file but returns no attachment ID."""

    lose_upload_receipt = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.host.definitions.append({"field_key": "field_report", "field_type_key": "multi_file", "field_name": "审核交付"})
        self.reports = self.host.attachments["field_report"] = []
        self.uploads = 0

    def route(self, request):
        path = request.url.path
        if path in ("/open_api/A/work_item/story/42/file/upload", "/open_api/file/delete"):
            assert request.headers["X-User-Key"] == self.admin_key
            if refused := self.host.locked_among(["field_report"]) or self.host.write(request, "field_report"):
                return refused
            if path.endswith("/upload"):
                message = BytesParser(policy=policy.default).parsebytes(b"Content-Type: " + request.headers["Content-Type"].encode() + b"\r\n\r\n" + request.content)
                parts = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
                assert parts["field_key"].get_content() == "field_report"
                part = parts["file"]
                data = part.get_content()
                self.uploads += 1
                uid = f"receipt-{self.uploads}"
                self.contents[uid] = data
                self.reports.append({"uid": uid, "name": part.get_filename(), "size": len(data), "type": part.get_content_type()})
                if self.lose_upload_receipt:
                    self.lose_upload_receipt = False
                    raise httpx.ReadTimeout("upload succeeded but reply lost", request=request)
            else:
                body = json.loads(request.content)
                assert (body["project_key"], body["work_item_id"], body["field_key"]) == ("A", "42", "field_report")
                self.reports[:] = [f for f in self.reports if f["uid"] not in body["uuids"]]
            return httpx.Response(200, json={"err_code": 0})

        response = super().route(request)
        if path.endswith("/work_item/story/query") and not self.reports and response.status_code == 200:
            data = response.json()
            for item in data["data"]:
                item["fields"] = [field for field in item["fields"] if field["field_key"] != "field_report"]
            return httpx.Response(200, json=data)
        return response

    def package(self, rid):
        self.acting(self.supplier_key)
        response = self.client.get(ITEM + "/report", params={"round_id": rid}, headers=self.supplier)
        assert response.status_code == 200 and response.content.startswith(b"%PDF-")
        return response.content


def test_audit_uses_node_attachments_without_needing_a_completed_form(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        # The node has a mandatory blank text field and this installation offers no transition API.
        space.host.definitions.append({"field_key": "elsewhere", "field_type_key": "multi_file", "field_name": "其他节点"})
        space.host.attachments["elsewhere"] = [{"uid": "other", "name": "另一份计划.xlsx"}]
        shown = space.summary()
        assert shown["can_submit"] and not shown["unaudited_fields"]
        assert set(shown["watch_field_keys"]) == {"field_files"}
        rid = space.written_round(passed=True)
        assert "other" not in space.downloaded
        assert space.host.values["field_ppap"] == "701"
        space.explanation = "稍后补填的说明"
        shown = space.summary()
        assert shown["items_round"] == rid and shown["audit_conclusion"] == "符合" and not shown["can_submit"]
        assert space.charged()[0] == 1


def test_same_named_node_attachments_match_the_opinion_even_after_reordering(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        files = space.host.files
        name = files[0]["name"]
        files.append({**files[0], "uid": "copy"})
        files.insert(0, {"uid": "other", "name": "补充资料.xlsx"})
        before = space.summary()["materials"]["entries"]
        assert before[0]["name"] == "补充资料.xlsx" and "display_name" not in before[0]
        assert len({entry["display_name"] for entry in before[1:]}) == 2
        assert all(entry["name"] == name and "提交时" not in entry["display_name"] for entry in before[1:])
        assert not space.downloaded

        # Both originals have the same size and content. Only the first gets an opinion.
        files.pop(0)
        space.contents[files[0]["uid"]] = space.contents["copy"] = workbook_bytes()
        space.written_round(ng=1)
        entries = space.summary()["materials"]["entries"]
        first, second = [entry["display_name"] for entry in entries]
        assert first != second and all(entry["name"] == name for entry in entries)
        assert entries[0]["result"]["ng"] == 1 and entries[0]["report_state"] == "failed"
        assert "result" not in entries[1] and entries[1]["report_state"] == "unavailable"
        assert {group["file"] for group in space.items()["groups"] if group["kind"] == "file"} == {first}
        files.reverse()
        assert space.summary()["materials"]["entries"] == entries[::-1]
        files[0]["uid"] = "replacement"
        changed = space.summary()
        assert not changed["items_round"]
        assert all(entry["display_name"] not in (first, second) for entry in changed["materials"]["entries"])
        rounds, charges = space.charged()
        assert rounds == 1 and [charge[1] for charge in charges] == [500]


@pytest.mark.parametrize("size", ["", "2048"])
def test_identical_attachment_and_field_names_use_the_same_field_keys_as_configuration(size):
    from product.customers import find
    from product.files import FileVersion
    from product.meego_feedback import attachment_entries, identify_originals

    fields = {"field_plan": "T11", "field_material": "T04"}
    files = [{"name": "原件.xlsx", "size": size, "uid": f"private-{code}", "field_name": "资料", "field_key": key, "type_code": code, "reference": False} for key, code in fields.items()]
    standard = find("uaes")
    visible = attachment_entries(files, None, standard)
    assert [entry["purpose"] for entry in visible] == ["控制计划（CP）", "材料、产品及分供方清单"]
    frozen = [dict(file) for file in files]
    versions = {file["uid"]: FileVersion(file["type_code"], "file", "tenant", file["name"], "", 2048, "object", "ready") for file in files}
    identify_originals(frozen, versions)
    for entries in (visible, frozen):
        labels = [entry["display_name"] for entry in entries]
        assert len(set(labels)) == 2
        assert all(key in label and "private-" not in label for key, label in zip(fields, labels, strict=True))
    after = attachment_entries(files[::-1], frozen, standard)
    assert [entry["display_name"] for entry in after] == [file["display_name"] for file in frozen[::-1]]


def test_node_report_is_bound_to_the_work_item_inputs_and_native_checks(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        rid = space.written_round(ng=1, unable=1, reports=True)
        shown = space.summary()
        assert shown["report_available"] and shown["bundle_available"]
        assert (shown["customer_pending"], shown["technical_pending"]) == (1, 0)
        [entry] = shown["materials"]["entries"]
        assert entry["result"]["conclusion"] == "NG" and entry["result"]["pending"] == 1
        path = ITEM + "/report?round_id=" + rid
        downloads = (path, path + "&report_id=" + entry["report_id"], path + "&report_id=bundle")
        received = space.client.get(path, headers=space.supplier)
        assert received.status_code == 200 and received.content.startswith(b"%PDF-")
        assert "no-store" in received.headers["cache-control"]
        assert space.client.get(path + "3", headers=space.supplier).status_code == 409
        assert space.client.get(path + "&report_id=" + rid, headers=space.supplier).status_code == 403
        space.unread_fields.add("field_checks")
        hidden = space.summary()
        assert not hidden["report_available"] and not hidden["bundle_available"]
        assert "report_id" not in hidden["materials"]["entries"][0]
        for url in downloads:
            assert space.client.get(url, headers=space.supplier).status_code == 403
        space.unread_fields.clear()
        space.host.files[0]["uid"] = "replacement"
        changed = space.summary()
        assert "file_counts" not in changed and "result" not in changed["materials"]["entries"][0]
        for url in downloads:
            assert space.client.get(url, headers=space.supplier).status_code == 403


def test_native_report_survives_lost_receipt_then_retires_only_its_own_file_on_replacement(auth_store_factory, monkeypatch):
    with ReportSpace(auth_store_factory, monkeypatch) as space:
        space.configure(report="field_report")
        space.lose_upload_receipt = True
        first = space.written_round(ng=1, reports=True)
        [file] = space.reports
        assert space.uploads == 1 and space.contents[file["uid"]] == space.package(first)
        charged = space.charged()

        # A person's copy has the same title and content. No open plugin is needed to withdraw our upload.
        manual = {**file, "uid": "manual"}
        space.contents["manual"] = space.contents[file["uid"]]
        space.reports.append(manual)
        space.host.files[0]["uid"] = "replacement"
        space.contents["replacement"] = workbook_bytes(part="P-2")
        assert space.client.post(EVENTS, json=materials_event("replaced")).status_code == 200
        space.write_all()
        assert space.reports == [manual] and not space.host.values.get("field_ppap")
        assert space.client.get(ITEM + "/report", params={"round_id": first}, headers=space.supplier).status_code in {403, 409}
        assert space.charged() == charged

        space.reports.remove(manual)
        second = space.written_round(passed=True, reports=True)
        [current] = space.reports
        assert current["uid"] != file["uid"] and space.contents[current["uid"]] == space.package(second)
        assert space.uploads == 2 and space.charged()[0] == 2


@pytest.mark.parametrize("replaced", [False, True])
def test_native_report_waits_for_the_pdf_and_skips_a_round_replaced_while_rendering(auth_store_factory, monkeypatch, replaced):
    with ReportSpace(auth_store_factory, monkeypatch) as space:
        space.configure(report="field_report")
        space.submit_round()
        space.write_all()
        rid = space.finish_round(unable=1, reports=None)
        charged = space.charged()
        # The independent attachment delivery may wait. Do not fast-forward every retry before the PDF exists.
        for _ in range(4):
            if not space.writeback():
                break
        assert space.host.values["field_ppap"] == "703" and space.summary()["report_pending"]
        assert not space.uploads
        if replaced:
            space.host.files[0]["uid"] = "replacement"
        space.finish_reports(render=True)
        space.write_all()
        if replaced:
            assert not space.uploads
        else:
            [file] = space.reports
            assert space.contents[file["uid"]] == space.package(rid)
        assert space.charged() == charged


def test_native_report_backfill_and_unbinding_reuse_only_the_current_result(auth_store_factory, monkeypatch):
    with ReportSpace(auth_store_factory, monkeypatch) as space:
        rid = space.written_round(passed=True, reports=True)
        package, charged = space.package(rid), space.charged()
        assert not space.uploads
        space.configure(report="field_report", confirm_delivery=True)
        space.write_all()
        [file] = space.reports
        assert space.contents[file["uid"]] == package
        space.configure(report=None, confirm_delivery=True)
        space.write_all()
        assert not space.reports and space.package(rid) == package
        assert space.host.values["field_ppap"] == "701" and space.charged() == charged


def test_native_report_withdrawal_resumes_after_permission_is_restored(auth_store_factory, monkeypatch):
    with ReportSpace(auth_store_factory, monkeypatch) as space:
        space.configure(report="field_report")
        rid = space.written_round(passed=True, reports=True)
        charged = space.charged()
        space.host.reject_requests["field_report"] = (10301, "Check Token Perm Failed")
        space.host.files[0]["uid"] = "changed"
        assert space.client.post(EVENTS, json=materials_event("changed")).status_code == 200
        for _ in range(4):
            space.writeback()
        assert len(space.reports) == 1 and not space.host.values.get("field_ppap")
        assert space.client.get(ITEM + "/report", params={"round_id": rid}, headers=space.supplier).status_code in {403, 409}
        space.host.reject_requests.clear()
        space.write_all()
        assert not space.reports and space.uploads == 1 and space.charged() == charged


def test_report_can_finish_after_delivery_only_for_the_authorized_round(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        rid = space.written_round(unable=1, reports=None)
        charged = space.charged()
        shown = space.summary()
        assert shown["writeback"] == "done" and not shown["report_available"] and shown.get("report_pending")
        assert shown["materials"]["entries"][0]["report_state"] == "pending" and not shown["bundle_available"]
        path = ITEM + "/report?round_id=" + rid
        assert space.client.get(path, headers=space.supplier).status_code == 403
        space.unread_fields.add("field_checks")
        assert not space.summary().get("report_pending")
        space.unread_fields.clear()
        space.finish_reports(render=True)
        shown = space.summary()
        assert shown["report_available"] and not shown.get("report_pending")
        report_id = shown["materials"]["entries"][0]["report_id"]
        assert shown["bundle_available"]
        assert space.client.get(path, headers=space.supplier).content.startswith(b"%PDF-")
        # A valid artifact for the same file and task is insufficient when it belongs to a different attempt.
        with space.seed._conn() as conn:
            conn.execute("UPDATE engine.jobs SET payload=jsonb_set(payload,'{result_attempt}',to_jsonb((payload->>'result_attempt')::int + 1)) WHERE id=%s", (report_id,))
        stale = space.summary()
        assert stale["report_available"] and not stale["bundle_available"]
        assert stale["materials"]["entries"][0]["report_state"] == "unavailable"
        for requested in (report_id, "bundle"):
            assert space.client.get(path + "&report_id=" + requested, headers=space.supplier).status_code == 403
        assert space.charged() == charged


def test_bundle_waits_for_every_expected_pdf_and_keeps_a_failed_one_out_of_downloads(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        rid = space.written_round(passed=True, reports=None)
        single = space.worker.claim_job("test-worker")
        assert single and single.kind == "report_pdf"
        space.finish_reports(render=True)
        path = ITEM + "/report?round_id=" + rid
        for state in ("pending", "failed"):
            shown = space.summary()
            assert shown["report_available"] and not shown["bundle_available"]
            assert shown["report_pending"] == (state == "pending")
            [entry] = shown["materials"]["entries"]
            assert entry["report_state"] == state and "report_id" not in entry
            assert space.client.get(path + "&report_id=bundle", headers=space.supplier).status_code == 403
            if state == "pending":
                assert space.worker.complete_job(single, "test-worker", {"error": "report_pdf_failed"}, "failed")


def test_incomplete_round_keeps_verified_file_results_but_offers_no_download(auth_store_factory, monkeypatch):
    with ReportSpace(auth_store_factory, monkeypatch) as space:
        space.configure(report="field_report")
        files = space.host.files
        files.append({**files[0], "uid": "other", "name": "另一份计划.xlsx"})
        space.contents["other"] = workbook_bytes(part="P-2")
        complete = space.worker.complete_job

        def interrupted(claimed, worker_ident, result, outcome="succeeded"):
            if claimed.kind == "audit":
                result["coverage"]["rule_items"][0]["execution_gap"] = "第二页读取超时"
            return complete(claimed, worker_ident, result, outcome)

        monkeypatch.setattr(space.worker, "complete_job", interrupted)
        rid = space.written_round(passed=True, reports=True)
        shown = space.summary()
        assert shown["round"]["outcome"] == "incomplete" and not shown.get("audit_conclusion")
        assert shown["can_submit"] and shown["items_round"] == rid
        assert (shown["customer_pending"], shown["technical_pending"]) == (0, 1)
        assert not space.host.values.get("field_ppap")
        opinion, checks = space.host.values["field_opinion"], space.host.values["field_checks"]
        assert all(part in opinion for part in ("第 1 轮", "送审 2 份", "未取得完整结果 1 份", "PPAP 审核"))
        assert "技术原因未完成 1 项" in checks and "1 项待判断" not in checks
        [row] = [row for group in space.items(rid)["check_groups"] for row in group["rows"]]
        assert row["category"] == "technical" and row["check"] not in checks
        assert shown["file_counts"] == {"passed": 1, "failed": 0, "conditional": 0, "pending": 0, "incomplete": 1}
        assert {entry["result"]["conclusion"] for entry in shown["materials"]["entries"]} == {"PASS", "未取得完整结果"}
        assert not shown["report_available"] and not shown["bundle_available"] and not shown["report_pending"]
        assert not space.uploads
        assert all("report_id" not in entry for entry in shown["materials"]["entries"])
        assert space.client.get(ITEM + "/report?round_id=" + rid + "&report_id=bundle", headers=space.supplier).status_code == 409


def test_archive_feedback_is_scoped_to_visible_audit_inputs(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        for filename in ("资料.rar", "替换.zip"):
            space.host.files[0]["name"] = filename
            shown = space.summary()
            assert not shown["can_submit"]
            assert all(part in shown["block"]["message"] for part in ("控制计划", filename, "解压", "附件栏"))
            assert space.submit(space.supplier).status_code == 409
        space.host.hidden[space.supplier_key] = {"field_files"}
        assert "替换.zip" not in str(space.summary())
        space.host.hidden.clear()
        space.host.files[0]["name"] = "计划.xlsx"
        assert space.summary()["can_submit"]
        assert not space.downloaded and space.charged() == (0, [])


@pytest.mark.parametrize("ng", [0, 1])
def test_replacement_during_delivery_never_publishes_the_old_conclusion(auth_store_factory, monkeypatch, ng):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        space.submit_round()
        space.write_all()
        space.finish_round(passed=not ng, ng=ng)
        put = space.host.put
        published = []

        def replace_during_write(update):
            put(update)
            if update["field_key"] == "field_checks":
                space.host.files[0]["uid"] = "same-name-new-upload"
            if update["field_key"] == "field_ppap" and update["field_value"]:
                published.append(update["field_value"])

        monkeypatch.setattr(space.host, "put", replace_during_write)
        space.write_all()
        assert space.host.files[0]["uid"] == "same-name-new-upload"
        assert not published
        assert space.summary()["voided"] and space.charged()[0] == 1


class EnterpriseSpace(NodeSpace):
    """The registered enterprise pays directly. The administrator only configures the form and output fields."""

    def route(self, request):
        response = super().route(request)
        path = request.url.path
        if path.endswith("/template_detail/10"):
            payload = response.json()
            payload["data"]["workflow_confs"][0]["fields"].append({"field_key": "field_drawing"})
            return httpx.Response(200, json=payload)
        if path.endswith("/work_item/story/query") and response.status_code == 200:
            payload = response.json()
            for item in payload.get("data") or []:
                [item["id"]] = json.loads(request.content)["work_item_ids"]
                form = item["workflow_infos"]["workflow_nodes"][0]["fields"]
                form.extend(f for f in item["fields"] if f["field_key"] == "field_drawing")
                item["fields"].append({"field_key": "part_class", "field_value": "C" if item["id"] == 42 else "A"})
            return httpx.Response(200, json=payload)
        return response

    def configure(self):
        from apps.api.tests import test_meego as host

        self.host.definitions.append({"field_key": "field_drawing", "field_type_key": "multi_file", "field_name": "图纸"})
        return super().configure(
            [
                {"field_key": "field_files", "type_code": host.CONTROL_PLAN, "reference": False},
                {"field_key": "field_drawing", "type_code": "图纸", "reference": True},
            ]
        )


def test_report_bundle_delivers_the_frozen_pdfs_for_same_named_targets_only(auth_store_factory, monkeypatch):
    with EnterpriseSpace(auth_store_factory, monkeypatch) as space:
        files = space.host.files
        files.append({**files[0], "uid": "second"})
        space.contents["second"] = workbook_bytes(part="P-2")
        space.host.attachments["field_drawing"] = [{"uid": "drawing", "name": "技术图纸.xlsx"}]
        space.contents["drawing"] = workbook_bytes("技术图纸")
        rid = space.written_round(passed=True, reports=True)
        charged = space.charged()
        files.reverse()
        shown = space.summary()
        assert shown["file_counts"]["passed"] == 2 and sum(shown["file_counts"].values()) == 2
        entries = shown["materials"]["entries"]
        [reference] = [entry for entry in entries if entry["reference"]]
        assert not {"result", "report_id", "report_state"}.intersection(reference)
        targets = [entry for entry in entries if not entry["reference"]]
        assert len({entry["report_id"] for entry in targets}) == 2
        path = ITEM + "/report?round_id=" + rid
        with space.seed._conn() as conn:
            materials = conn.execute("SELECT materials FROM product.meego_submissions WHERE round_id=%s", (rid,)).fetchone()[0]
            keys = dict(conn.execute("SELECT payload->>'source_file_version_id', result->>'object_key' FROM engine.jobs WHERE kind='report_pdf' AND audit_round_id=%s", (rid,)))
        versions = {file["uid"]: file["file_version_id"] for file in materials}
        pdfs = {}
        for file, entry in zip(files, targets, strict=True):
            single = space.client.get(path + "&report_id=" + entry["report_id"], headers=space.supplier)
            assert single.headers["content-type"] == "application/pdf" and single.content.startswith(b"%PDF-")
            assert single.content == space.seed.objects.get(keys[versions[file["uid"]]])
            name = unquote(single.headers["content-disposition"].split("filename*=UTF-8''")[1])
            assert entry["display_name"] in name
            pdfs[name] = single.content
        assert len(pdfs) == 2
        package = space.client.get(path, headers=space.supplier)
        bundle = space.client.get(path + "&report_id=bundle", headers=space.supplier)
        assert bundle.headers["content-type"] == "application/zip" and "no-store" in bundle.headers["cache-control"]
        with ZipFile(BytesIO(bundle.content)) as archive:
            assert len(archive.namelist()) == 3
            [whole] = set(archive.namelist()) - pdfs.keys()
            assert archive.read(whole) == package.content
            assert all(archive.read(name) == pdf for name, pdf in pdfs.items())
        space.host.hidden[space.supplier_key] = {"field_drawing"}
        assert space.summary()["evidence_limited"]
        for requested in (targets[0]["report_id"], "bundle"):
            assert space.client.get(path + "&report_id=" + requested, headers=space.supplier).status_code == 403
        space.host.hidden.clear()
        space.seed.objects.delete(keys[versions["second"]])
        assert space.client.get(path + "&report_id=bundle", headers=space.supplier).status_code == 409
        assert space.charged() == charged


def test_same_named_target_and_reference_show_only_the_current_readers_visible_files(auth_store_factory, monkeypatch):
    with EnterpriseSpace(auth_store_factory, monkeypatch) as space:
        target = space.host.files[0]
        target["size"] = 768
        space.host.attachments["field_drawing"] = [{"uid": "drawing", "name": target["name"], "size": "12KB"}]
        entries = space.summary()["materials"]["entries"]
        labels = {entry["reference"]: entry["display_name"] for entry in entries}
        assert "768" in labels[False] and "12" in labels[True] and "KB" in labels[True]
        space.host.hidden[space.supplier_key] = {"field_drawing"}
        [visible] = space.summary()["materials"]["entries"]
        assert visible["name"] == target["name"] and "display_name" not in visible
        assert not space.downloaded and space.charged() == (0, [])


def test_enterprise_points_use_the_actual_applicant_and_only_charge_accepted_targets(auth_store_factory, monkeypatch):
    from apps.api.tests import test_meego as host

    with EnterpriseSpace(auth_store_factory, monkeypatch, 2000) as space:
        space.host.attachments["field_drawing"] = [{"uid": "drawing", "name": "技术图纸.xlsx"}]
        space.contents["drawing"] = host.workbook_bytes("技术图纸")
        rounds = []
        for item in (42, 43):
            space.host.item_id = item
            monkeypatch.setattr(host, "ITEM", f"/integrations/meego/work-items/A/story/{item}")
            space.host.values.clear()
            for attempt in (1, 2):
                original = f"original-{item}-{attempt}"
                copy = f"copy-{item}-{attempt}"
                space.contents[original] = space.contents[copy] = host.workbook_bytes(f"控制计划 {item} 第 {attempt} 版")
                space.host.files[:] = [{"uid": original, "name": "控制计划.xlsx"}, {"uid": copy, "name": "计划副本.xlsx"}]
                shown = space.summary()
                if attempt == 2:
                    space.write_all()
                    shown = space.summary()
                    assert shown["voided"] == {"cause": "materials"}
                assert shown["can_submit"]
                assert shown["audit_points"] == 1000 and shown["materials"]["references"] == 1
                command = space.submit_command(space.supplier)
                path = host.ITEM + "/submissions"
                assert space.client.post(path, headers=space.supplier, json=command).status_code == 202
                space.prepare()
                space.write_all()
                rounds.append(space.finish_round(passed=True))
                space.write_all()
                assert space.host.values["field_ppap"] == "701"
                assert space.summary()["items_round"] == rounds[-1]
                receipt = space.client.get(path + "/" + command["request_id"], headers=space.supplier).json()["submission"]
                assert receipt["state"] == "accepted"
                assert space.client.post(path, headers=space.supplier, json=command).json()["submission"] == receipt
                assert space.api.ppap_points(space.tenant_id)["remaining"] == 2000 - len(rounds) * 500
        with space.seed._conn() as conn:
            uid = conn.execute("SELECT user_id::text FROM product.identities WHERE provider = 'meego' AND subject = %s", (space.supplier_key,)).fetchone()[0]
            accepted = conn.execute(
                """SELECT round_id::text FROM product.meego_submissions WHERE tenant_id=%s AND submitted_by=%s
               AND state='accepted' AND target_count=1 ORDER BY created_at""",
                (space.tenant_id, uid),
            ).fetchall()
        assert [x[0] for x in accepted] == rounds
        assert space.charged() == (4, [(uid, 500, True, "none")] * 4)
        assert not space.feishu_calls
        assert space.space_info()["points"]["remaining"] == 0


@pytest.mark.parametrize("balance", [0, 999, 1000])
def test_enterprise_points_require_balance_for_the_whole_package_and_recheck_after_top_up(auth_store_factory, monkeypatch, balance):
    from apps.api.tests import test_meego as host

    with EnterpriseSpace(auth_store_factory, monkeypatch, balance) as space:
        space.host.files.append({"uid": "second", "name": "另一份计划.xlsx"})
        space.contents["second"] = host.workbook_bytes("另一份控制计划")
        space.submit_round()
        if balance < 1000:
            blocked = space.summary()["submission"]
            assert (blocked["state"], blocked["reason_code"]) == ("blocked", "points_insufficient")
            assert all(text in blocked["reason"] for text in ("1,000", "不足", "未扣点", "重新提交"))
            assert blocked["required_points"] == 1000 and "还差" not in blocked["reason"]
            space.host.hidden[space.supplier_key] = {"field_files"}
            assert "required_points" not in space.summary()["submission"]
            space.host.hidden.clear()
            administrative = space.summary(who=space.admin_key, headers=space.admin)["submission"]
            assert f"还差 {1000 - balance:,} 点" in administrative["reason"]
            space.api.settings.feishu_trial_quota_overrides[space.host.enterprise] = 1000
            assert "点数已足够" in space.summary(who=space.admin_key, headers=space.admin)["submission"]["reason"]
            space.prepare()
            assert space.summary()["submission"] == blocked and space.charged() == (0, [])
            space.submit_round()
        assert space.summary()["submission"]["state"] == "accepted"
        assert space.api.ppap_points(space.tenant_id)["remaining"] == 0
        rounds, charges = space.charged()
        assert rounds == 1 and [charge[1] for charge in charges] == [500, 500]


def test_enterprise_points_reaudit_charges_retained_and_new_files_once_even_when_writeback_is_delayed(auth_store_factory, monkeypatch):
    from apps.api.tests import test_meego as host

    with EnterpriseSpace(auth_store_factory, monkeypatch, 1500) as space:
        space.host.refuse_writes = {space.admin_key}
        space.submit_round()
        assert space.writeback()
        first = space.finish_round(passed=True)
        for _ in range(7):
            assert space.writeback()
        assert space.job(first, "result")[0] == "queued"
        assert not space.host.item_writes
        original = space.charged()
        assert original[0] == 1 and len(original[1]) == 1 and space.api.ppap_points(space.tenant_id)["remaining"] == 1000
        space.host.refuse_writes.clear()
        space.write_all()
        assert space.host.values["field_ppap"] == "701" and space.summary()["items_round"] == first
        assert space.charged() == original
        # A damaged host reply is not proof of a replacement. Recovery reads back the same accepted round.
        space.host.files.append({"name": "缺失附件编号.xlsx"})
        space.acting(space.supplier_key)
        assert space.client.get(ITEM + "/summary", headers=space.supplier).status_code == 502
        space.write_all()
        space.host.files.pop()
        assert space.summary()["items_round"] == first and space.host.values["field_ppap"] == "701" and space.charged() == original
        space.host.files.append({"uid": "second", "name": "新增计划.xlsx"})
        space.contents["second"] = host.workbook_bytes("新增控制计划")
        space.summary()
        space.write_all()
        assert space.api.ppap_points(space.tenant_id)["remaining"] == 1000
        space.submit_round()
        assert space.api.ppap_points(space.tenant_id)["remaining"] == 0
        assert space.charged()[0] == 2


def test_unavailable_enterprise_balance_does_not_start_or_charge(auth_store_factory, monkeypatch):
    with EnterpriseSpace(auth_store_factory, monkeypatch, 500) as space:
        monkeypatch.setattr(space.api.settings, "feishu_ai_item_id", "")
        space.submit_round()
        blocked = space.summary()["submission"]
        assert blocked["reason_code"] == "usage_quota_unavailable" and "无法核实" in blocked["reason"]
        assert space.charged() == (0, [])


def test_two_item_submissions_compete_for_the_same_last_enterprise_points(auth_store_factory, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from apps.api.tests import test_meego as host

    with EnterpriseSpace(auth_store_factory, monkeypatch, 500) as space:
        confirm = space.api.confirm_audit_task
        ready = threading.Event()
        together = threading.Barrier(2, timeout=30)

        def start_together(*args, **kwargs):
            ready.set()
            together.wait()
            return confirm(*args, **kwargs)

        monkeypatch.setattr(space.api, "confirm_audit_task", start_together)
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(space.submit_round)
            assert ready.wait(30)
            monkeypatch.setattr(host, "ITEM", "/integrations/meego/work-items/A/story/43")
            space.submit_round()
            first.result(timeout=30)
        with space.seed._conn() as conn:
            outcomes = conn.execute("SELECT state,reason_code FROM product.meego_submissions WHERE tenant_id=%s ORDER BY state", (space.tenant_id,)).fetchall()
        assert outcomes == [("accepted", None), ("blocked", "points_insufficient")]
        assert space.charged()[0] == 1 and space.api.ppap_points(space.tenant_id)["remaining"] == 0
