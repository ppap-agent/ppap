"""Two independent native nodes on the same work item, each reading the same original drawing."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from uuid import uuid4

import httpx
import pytest
from api.notifications import dispatch_meego_writeback
from product.store import meego_writebacks

from apps.api.tests.test_meego import CONTROL_PLAN, CUSTOMER_PLUGIN, EVENTS, ITEM, WrittenSpace, materials_event, output_bindings, workbook_bytes


class SplitSpace(WrittenSpace):
    targets = {"submit": "field_files", "check": "field_check_plan"}

    def configure(self):
        host = self.host
        self.names = {"submit": "PPAP资料递交(供应商）", "check": "PPAP 特定要求确认(UAES)"}
        host.definitions.extend([{**d, "field_key": d["field_key"] + "_2"} for d in host.definitions if d["field_type_key"] != "multi_file"])
        for field, name in (("drawing", "图纸"), ("field_check_plan", "试制控制计划")):
            host.definitions.append({"field_key": field, "field_type_key": "multi_file", "field_name": name})
            host.attachments[field] = [{**host.files[0], "uid": field, "name": name + ".xlsx"}]
            self.contents[field] = workbook_bytes(name)
        self.settings = {}
        for node, target in self.targets.items():
            outputs = output_bindings()
            if node == "check":
                outputs = output_bindings(opinion="field_opinion_2", checks="field_checks_2")
                outputs["conclusion"]["field_key"] = "field_ppap_2"
            inputs = [{"field_key": target, "type_code": CONTROL_PLAN, "reference": False}, {"field_key": "drawing", "type_code": "图纸", "reference": True}]
            self.save(node, {"customer": "uaes", "type_fields": inputs, "outputs": outputs})

    def save(self, node, settings, *, confirm=False):
        self.acting(self.admin_key)
        scope = {"kind": "node", "template_id": "10", "node_id": node}
        body = {"operation": "save", "code": "good-code", "plugin_id": CUSTOMER_PLUGIN, "project_key": "A", "work_item_type_key": "story", "scope": scope}
        old = self.settings.get(node)
        body.update(expected_revision=old["revision"] if old else 0)
        if settings is None:
            body["operation"] = "disable"
        else:
            body.update(settings=settings, confirm_delivery=confirm)
        saved = self.client.post("/integrations/meego/configuration", json=body)
        assert saved.status_code == 200, saved.text
        self.settings[node] = saved.json()["settings"]

    def route(self, request):
        path = request.url.path
        if path == "/open_api/A/template_list/story":
            return httpx.Response(200, json={"data": [{"template_id": "10", "template_name": "零件", "is_disabled": 2}]})
        if path == "/open_api/A/template_detail/10":
            nodes = [{"state_key": node, "name": self.names[node], "fields": [{"field_key": key} for key in (target, "drawing")]} for node, target in self.targets.items()]
            return httpx.Response(200, json={"data": {"template_id": 10, "work_item_type_key": "story", "workflow_confs": nodes}})
        response = super().route(request)
        if path.endswith("/work_item/story/query") and response.status_code == 200:
            payload = response.json()
            for item in payload["data"]:
                nodes = []
                for node, target in self.targets.items():
                    form = [f for f in item["fields"] if f["field_key"] in (target, "drawing")]
                    nodes.append({"id": node, "state_key": node, "name": self.names[node], "status": 2, "fields": form})
                item.update(template_id=10, workflow_infos={"workflow_nodes": nodes})
            return httpx.Response(200, json=payload)
        return response

    def read(self, node):
        self.acting(self.supplier_key)
        return self.client.get(ITEM + "/summary", params={"node_id": node}, headers=self.supplier).raise_for_status().json()

    def start(self, node):
        basis = self.read(node)["submission_basis"]
        command = {"request_id": str(uuid4()), "expected_basis": basis}
        taken = self.client.post(ITEM + "/submissions", params={"node_id": node}, json=command, headers=self.supplier)
        assert taken.status_code == 202, taken.text
        return command["request_id"]

    def audit(self, node, *, ng=0, reports=False):
        self.start(node)
        self.prepare()
        self.write_all()
        return self.finish_round(passed=True, ng=ng, reports=reports)


def test_tab_selects_an_explicit_node_and_downloads_only_its_frozen_report(auth_store_factory, monkeypatch):
    with SplitSpace(auth_store_factory, monkeypatch) as space:
        default, other = space.read(""), space.read("check")
        assert default["node_id"] == "submit" and other["node_id"] == "check"
        assert {node["node_id"]: node["name"] for node in default["available_nodes"]} == space.names
        assert default["submission_basis"] != other["submission_basis"]
        command = {"request_id": str(uuid4()), "expected_basis": default["submission_basis"]}
        refused = space.client.post(ITEM + "/submissions", json=command, headers=space.supplier)
        assert refused.status_code == 409 and refused.json()["error"] == "meego_node_required"
        assert space.submission(command["request_id"]) is None

        names = dict(space.names)
        rounds = {}
        for node in names:
            rounds[node] = space.audit(node, reports=True)
            space.write_all()
        space.names["submit"] = "供应商重新命名后的节点"
        for node, rid in rounds.items():
            assert space.read(node)["report_available"]
            with space.seed._conn() as conn:
                (scope,) = conn.execute("SELECT payload #> '{package_input,scope}' FROM engine.jobs WHERE kind = 'package_report_pdf' AND audit_round_id = %s", (rid,)).fetchone()
            assert scope["node_name"] == names[node] and scope["targets"] == 1 and scope["references"] == 1
            for view in names:
                doc = space.client.get(ITEM + "/report", params={"node_id": view, "round_id": rid}, headers=space.supplier)
                if view == node:
                    assert doc.status_code == 200 and doc.content.startswith(b"%PDF")
                else:
                    assert doc.status_code == 409 and doc.json()["error"] == "submission_changed"


def test_node_results_survive_another_nodes_retry_and_withdraw_only_for_changed_inputs(auth_store_factory, monkeypatch):
    with SplitSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        first = space.audit("submit")
        # A failed first result must remain recoverable after the other node succeeds.
        host.reject_requests = {"field_checks": (50006, "WorkItemValue Limit Exceeded")}
        space.write_all()
        host.reject_requests.clear()
        second = space.audit("check", ng=1)
        space.write_all()
        assert not host.values.get("field_ppap") and host.values["field_ppap_2"] == "702"
        space.space_info()
        space.write_all()
        assert host.values["field_ppap"] == "701" and host.values["field_ppap_2"] == "702"
        assert space.read("submit")["items_round"] == first and space.read("check")["items_round"] == second
        assert "第 1 轮" in host.values["field_opinion"] and "第 2 轮" in host.values["field_opinion_2"]

        before = space.charged()
        host.files[0]["uid"] = "revision"
        assert space.client.post(EVENTS, json=materials_event("changed")).status_code == 200
        space.write_all()
        assert host.values["field_ppap"] is None and host.values["field_ppap_2"] == "702"
        assert space.charged() == before

        third = space.audit("submit")
        space.write_all()
        assert space.api.get_round(third)["predecessor_id"] == first
        assert space.read("submit")["items_round"] == third and space.read("check")["items_round"] == second
        assert "第 3 轮" in host.values["field_opinion"]
        before = space.charged()

        # A hidden original is not a deleted original. Recheck both nodes when the writer can read it again.
        host.hidden = {user: {"drawing"} for user in (space.supplier_key, space.admin_key)}
        assert space.client.post(EVENTS, json=materials_event("hidden", field="drawing")).status_code == 200
        # Let the two checks wait for access instead of forcing their retries immediately.
        for _ in range(2):
            assert dispatch_meego_writeback(space.api, space.client.app.state.write_meego_round, "test-writer")
        assert space.read("submit")["evidence_limited"] and space.read("check")["evidence_limited"]
        assert host.values["field_ppap"] == "701" and host.values["field_ppap_2"] == "702"
        host.hidden.clear()
        assert space.client.post(EVENTS, json=materials_event("visible", field="drawing")).status_code == 200
        space.write_all()
        assert space.read("submit")["items_round"] == third and space.read("check")["items_round"] == second

        host.attachments["drawing"][0]["uid"] = "new-drawing"
        for _ in range(2):
            assert space.client.post(EVENTS, json=materials_event("both", field="drawing")).status_code == 200
            space.write_all()
        assert host.values["field_ppap"] is None and host.values["field_ppap_2"] is None
        assert space.read("submit")["voided"] and space.read("check")["voided"]
        assert space.charged() == before


@pytest.mark.parametrize(("ng", "manual", "expected", "late"), [(0, None, "701", True), (1, None, "702", True), (1, "703", "703", True), (1, "701", "701", False)])
def test_reassigning_a_conclusion_respects_its_last_delivery_and_manual_edits(auth_store_factory, monkeypatch, ng, manual, expected, late):
    with SplitSpace(auth_store_factory, monkeypatch) as space:
        # The older round will receive the field last. Acceptance order cannot identify its current owner.
        retained = space.audit("check", ng=ng)
        space.write_all()
        retired = space.audit("submit")
        space.write_all()
        before = space.charged()
        space.save("submit", None)
        withdrawal = meego_writebacks.claim(space.api, "withdraw")
        assert withdrawal and withdrawal["round_id"] == retired and withdrawal["phase"] == meego_writebacks.MATERIALS
        if not late:
            # A person can put back the same option after PPAP has withdrawn it.
            meego_writebacks.finish(space.api, withdrawal, space.client.app.state.write_meego_round(withdrawal))
            assert space.host.values["field_ppap"] is None

        # A conflicting option may still belong to the node whose withdrawal is pending.
        if manual:
            space.host.values["field_ppap"] = manual
        check = space.settings["check"]
        outputs = {**check["outputs"], "conclusion": output_bindings()["conclusion"]}
        space.save("check", {"customer": check["customer"], "type_fields": check["type_fields"], "outputs": outputs}, confirm=True)
        space.write_all()
        assert space.host.values["field_ppap_2"] is None and space.host.values["field_ppap"] == expected
        if late:
            meego_writebacks.finish(space.api, withdrawal, space.client.app.state.write_meego_round(withdrawal))
            assert space.host.values["field_ppap"] == expected
        shown = space.read("check")
        assert shown["items_round"] == retained
        if not manual:
            assert shown["writeback"] == "done"
        assert space.charged() == before


def test_slow_attachment_read_does_not_block_another_nodes_submission(auth_store_factory, monkeypatch):
    with SplitSpace(auth_store_factory, monkeypatch) as space:
        command = {"request_id": str(uuid4()), "expected_basis": space.read("check")["submission_basis"]}
        reading, resume = Event(), Event()
        fields = space.host.item_fields

        def slow_read(markdown):
            if not reading.is_set():
                reading.set()
                assert resume.wait(10)
            return fields(markdown)

        monkeypatch.setattr(space.host, "item_fields", slow_read)
        monkeypatch.setattr("api.meego_routes.CLICK_WAIT_SECONDS", 0.0)
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(space.client.post, ITEM + "/submissions", params={"node_id": "check"}, json=command, headers=space.supplier)
            try:
                assert reading.wait(10)
                space.start("submit")
            finally:
                resume.set()
            assert first.result().status_code == 202


def test_receipt_requires_a_visible_node_and_replay_requires_its_original_submitter(auth_store_factory, monkeypatch):
    with SplitSpace(auth_store_factory, monkeypatch) as space:
        basis = space.read("check")["submission_basis"]
        request = space.start("check")
        command = {"request_id": request, "expected_basis": basis}
        node = {"node_id": "check"}
        path = f"{ITEM}/submissions/{request}"
        space.acting(space.admin_key)
        assert space.client.get(path, params=node, headers=space.admin).status_code == 200
        denied = space.client.post(ITEM + "/submissions", params=node, json=command, headers=space.admin)
        assert (denied.status_code, denied.json()["error"]) == (409, "idempotency_conflict")

        # A stale tab still knows the node ID. The shared drawing alone cannot reveal its request.
        space.host.hidden[space.supplier_key] = {"field_check_plan"}
        hidden = space.read("check")
        assert hidden["block"]["code"] == "audit_fields_unavailable"
        assert hidden["submission"] is None and hidden["round"] is None
        assert space.client.get(path, params=node, headers=space.supplier).status_code == 404
        space.host.hidden.clear()
        replay = space.client.post(ITEM + "/submissions", params=node, json=command, headers=space.supplier)
        assert replay.status_code == 200 and replay.json()["submission"]["request_id"] == request


def test_second_node_can_finish_first_without_receiving_the_first_nodes_receipt_or_number(auth_store_factory, monkeypatch):
    with SplitSpace(auth_store_factory, monkeypatch) as space:
        request = space.start("check")

        def assert_supplier_can_start():
            other = space.read("submit")
            assert other["can_submit"] and other["submission"] is None and other["round"] is None
            receipt = space.client.get(f"{ITEM}/submissions/{request}", params={"node_id": "submit"}, headers=space.supplier)
            assert receipt.status_code == 404

        assert_supplier_can_start()
        space.prepare()
        first = space.worker.claim_job("test-worker")
        assert first and first.kind == "audit" and space.read("check")["round"]["number"] == 1
        assert_supplier_can_start()
        space.start("submit")
        space.prepare()
        second = space.read("submit")["round"]
        assert second["number"] == 2 and space.api.get_round(second["id"])["predecessor_id"] is None
        # A concurrent transaction can start earlier but accept later. It must not renumber either round.
        with space.seed._conn() as conn:
            conn.execute("UPDATE product.audit_rounds SET created_at=created_at-interval '1 day' WHERE id=%s", (second["id"],))
        assert space.finish_round(passed=True) == second["id"]
        space.write_all()
        assert space.read("check")["round"]["state"] == "running"
        assert space.finish_round(claimed=first, ng=1) == str(first.round_id)
        space.write_all()
        assert space.read("check")["round"]["number"] == 1 and "第 1 轮" in space.host.values["field_opinion_2"]
        assert space.read("submit")["round"]["number"] == 2 and "第 2 轮" in space.host.values["field_opinion"]
        assert space.host.values["field_ppap"] == "701" and space.host.values["field_ppap_2"] == "702"


@pytest.mark.parametrize("balance", [500, 1000])
def test_concurrent_node_preparations_keep_both_drafts_and_share_one_balance(auth_store_factory, monkeypatch, balance):
    with SplitSpace(auth_store_factory, monkeypatch, points=balance) as space:
        confirm = space.api.confirm_audit_task
        ready = Event()
        together = Barrier(2, timeout=30)

        def start_together(*args, **kwargs):
            ready.set()
            together.wait()
            return confirm(*args, **kwargs)

        monkeypatch.setattr(space.api, "confirm_audit_task", start_together)
        requests = {"check": space.start("check"), "submit": space.start("submit")}
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(space.prepare)
            assert ready.wait(30)
            space.prepare()
            first.result(timeout=30)

        outcomes = []
        for node, request in requests.items():
            shown = space.read(node)
            receipt = shown["submission"]
            assert receipt["request_id"] == request
            outcomes.append((receipt["state"], receipt["reason_code"]))
            if receipt["state"] == "accepted":
                assert shown["charged_points"] == 500
            else:
                assert shown["round"] is None
        assert sorted(outcomes) == [("accepted", None), ("blocked", "points_insufficient") if balance == 500 else ("accepted", None)]
        rounds, charges = space.charged()
        assert rounds == balance // 500 and [c[1] for c in charges] == [500] * rounds
        assert space.api.ppap_points(space.tenant_id)["remaining"] == 0
