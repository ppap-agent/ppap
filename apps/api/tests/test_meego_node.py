"""Audit inputs and results in the selected native attachment node."""

import httpx
import pytest

from apps.api.tests.test_meego import CUSTOMER_PLUGIN, ITEM, ApprovedSpace


class NodeSpace(ApprovedSpace):
    explanation = ""

    def configure(self):
        self.host.definitions.append({"field_key": "explanation", "field_type_key": "text", "field_name": "变更说明"})
        return super().configure(scope={"kind": "node", "template_id": "10", "node_id": "submit"})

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


def test_node_report_is_bound_to_the_work_item_inputs_and_native_checks(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        rid = space.written_round(ng=1, unable=1, reports=True)
        assert space.summary()["report_available"]
        path = ITEM + "/report?round_id=" + rid
        received = space.client.get(path, headers=space.supplier)
        assert received.status_code == 200 and received.content.startswith(b"%PDF-")
        assert "no-store" in received.headers["cache-control"]
        assert space.client.get(path + "3", headers=space.supplier).status_code == 409
        space.unread_fields.add("field_checks")
        assert not space.summary()["report_available"]
        assert space.client.get(path, headers=space.supplier).status_code == 403
        space.unread_fields.clear()
        space.host.files[0]["uid"] = "replacement"
        assert space.client.get(path, headers=space.supplier).status_code == 403


def test_report_can_finish_after_delivery_only_for_the_authorized_round(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        rid = space.written_round(unable=1, reports=None)
        charged = space.charged()
        shown = space.summary()
        assert shown["writeback"] == "done" and not shown["report_available"] and shown.get("report_pending")
        path = ITEM + "/report?round_id=" + rid
        assert space.client.get(path, headers=space.supplier).status_code == 403
        space.unread_fields.add("field_checks")
        assert not space.summary().get("report_pending")
        space.unread_fields.clear()
        space.finish_reports(render=True)
        shown = space.summary()
        assert shown["report_available"] and not shown.get("report_pending")
        assert space.client.get(path, headers=space.supplier).content.startswith(b"%PDF-")
        assert space.charged() == charged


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


def test_a_pending_points_request_must_be_reconfirmed_when_a_contract_starts(auth_store_factory, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from product.meego_contracts import Grant, Listing, manage

    class WithoutApproval(NodeSpace):
        def approve(self):
            pass

    with WithoutApproval(auth_store_factory, monkeypatch, ops_operators="ops:operator") as space:
        space.submit_round()
        assert space.summary()["submission"]["state"] == "waiting"
        old = space.submit_command(space.supplier)
        now = datetime.now(timezone.utc)
        contract = Grant(
            tenant_key=space.host.enterprise,
            plugin_id=CUSTOMER_PLUGIN,
            meego_tenant_key=space.host.tenant,
            project_key="A",
            work_item_type_key="story",
            contract_ref="test annual",
            starts_at=now - timedelta(hours=1),
            ends_at=now + timedelta(days=1),
            operator="ops:operator",
        )
        manage(space.api, contract)
        shown = space.summary()
        assert shown["annual"] and shown["audit_points"] == 0 and shown["can_submit"]
        assert space.client.post(ITEM + "/submissions", headers=space.supplier, json=old).status_code == 409
        space.written_round(passed=True)
        assert space.host.values["field_ppap"] == "701"
        assert space.charged() == (1, [])
        coverage = manage(space.api, Listing(tenant_key=space.host.enterprise))["contracts"]
        assert [(entry["rounds"], entry["files"]) for entry in coverage] == [(1, 1)]


def test_contract_covers_first_writeback_and_replacements_across_items_without_points(auth_store_factory, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from product.meego_contracts import Grant, Listing, Withdraw, manage

    from apps.api.tests import test_meego as host

    class NoPoints(NodeSpace):
        def __init__(self):
            host.NativeSpace.__init__(
                self,
                auth_store_factory,
                monkeypatch,
                ops_operators="ops:operator",
                feishu_trial_quota_overrides={host.FieldDefinitionHost().enterprise: 0},
                meego_event_tokens={CUSTOMER_PLUGIN: host.EVENT_TOKEN},
            )

        def approve(self):
            pass

    with NoPoints() as space:
        now = datetime.now(timezone.utc)
        contract = Grant(
            tenant_key=space.host.enterprise,
            plugin_id=CUSTOMER_PLUGIN,
            meego_tenant_key=space.host.tenant,
            project_key="A",
            work_item_type_key="story",
            contract_ref="test annual",
            starts_at=now - timedelta(hours=1),
            ends_at=now + timedelta(days=365),
            operator="ops:operator",
        )
        with pytest.raises(ValueError, match="unregistered_contract_scope"):
            manage(space.api, contract.model_copy(update={"project_key": "unregistered"}))
        future = contract.model_copy(update={"starts_at": now + timedelta(days=1)})
        scheduled = manage(space.api, future)
        assert not space.summary()["annual"]
        manage(space.api, Withdraw(tenant_key=contract.tenant_key, id=scheduled["id"], operator=contract.operator))
        recorded = manage(space.api, contract)
        assert manage(space.api, contract) == recorded
        for item in (42, 43):
            space.host.item_id = item
            monkeypatch.setattr(host, "ITEM", f"/integrations/meego/work-items/A/story/{item}")
            space.host.values.clear()
            space.host.files[0]["uid"] = f"original-{item}"
            assert space.summary()["annual"]
            space.written_round(passed=True)
            assert space.host.values["field_ppap"] == "701"
            space.replace_plan(space.supplier)
            space.written_round(passed=True)
            assert space.host.values["field_ppap"] == "701"
        assert space.charged() == (4, [])
        manage(space.api, Withdraw(tenant_key=contract.tenant_key, id=recorded["id"], operator=contract.operator))
        assert not space.summary()["annual"]
        records = manage(space.api, Listing(tenant_key=contract.tenant_key))["contracts"]
        assert [(entry["rounds"], entry["files"]) for entry in records] == [(4, 4), (0, 0)]


class EnterpriseSpace(NodeSpace):
    """The registered enterprise pays directly. The administrator only configures the form and output fields."""

    def __init__(self, factory, monkeypatch, points):
        from apps.api.tests import test_meego as host

        host.NativeSpace.__init__(
            self,
            factory,
            monkeypatch,
            ops_operators="ops:operator",
            feishu_trial_quota_overrides={host.FieldDefinitionHost().enterprise: points},
            meego_event_tokens={CUSTOMER_PLUGIN: host.EVENT_TOKEN},
        )

    def route(self, request):
        import json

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
        return host.NativeSpace.configure(
            self,
            [
                {"field_key": "field_files", "type_code": host.CONTROL_PLAN, "reference": False},
                {"field_key": "field_drawing", "type_code": "图纸", "reference": True},
            ],
            scope={"kind": "node", "template_id": "10", "node_id": "submit"},
        )

    def charge_directly(self, enabled=True, project_key="A"):
        from product.meego_contracts import DirectPoints, manage

        policy = DirectPoints(tenant_key=self.host.enterprise, plugin_id=CUSTOMER_PLUGIN, meego_tenant_key=self.host.tenant, project_key=project_key, enabled=enabled, operator="ops:operator")
        assert manage(self.api, policy) == {"direct_points": enabled}

    def approve(self):
        self.charge_directly()


def test_direct_points_use_the_actual_applicant_and_only_charge_accepted_targets(auth_store_factory, monkeypatch):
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
                if attempt == 2:
                    space.replace_plan(space.supplier)
                original = f"original-{item}-{attempt}"
                copy = f"copy-{item}-{attempt}"
                space.contents[original] = space.contents[copy] = host.workbook_bytes(f"控制计划 {item} 第 {attempt} 版")
                space.host.files[:] = [{"uid": original, "name": "控制计划.xlsx"}, {"uid": copy, "name": "计划副本.xlsx"}]
                shown = space.summary()
                assert shown["direct_points"] and not shown["annual"] and shown["can_submit"]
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
               AND direct_points AND target_count=1 AND approval_id IS NULL AND annual_contract_id IS NULL ORDER BY created_at""",
                (space.tenant_id, uid),
            ).fetchall()
        assert [x[0] for x in accepted] == rounds
        assert space.charged() == (4, [(uid, 500, True, "none")] * 4)
        assert not space.feishu_calls
        plan = space.plan()
        assert plan["direct_points"] and not plan["waiting"] and not plan["approvals"]
        assert space.client.post(host.APPROVALS, json={"scope": "space"}, headers=space.admin).status_code == 409


@pytest.mark.parametrize("balance", [0, 999, 1000])
def test_direct_points_require_balance_for_the_whole_package_and_recheck_after_top_up(auth_store_factory, monkeypatch, balance):
    from apps.api.tests import test_meego as host

    with EnterpriseSpace(auth_store_factory, monkeypatch, balance) as space:
        space.host.files.append({"uid": "second", "name": "另一份计划.xlsx"})
        space.contents["second"] = host.workbook_bytes("另一份控制计划")
        space.submit_round()
        if balance < 1000:
            blocked = space.summary()["submission"]
            assert (blocked["state"], blocked["reason_code"]) == ("blocked", "points_insufficient")
            assert all(text in blocked["reason"] for text in ("1,000", "不足", "未扣点", "重新提交"))
            assert "还差" not in blocked["reason"]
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


def test_direct_points_reaudit_charges_retained_and_new_files_once_even_when_writeback_is_delayed(auth_store_factory, monkeypatch):
    from apps.api.tests import test_meego as host

    with EnterpriseSpace(auth_store_factory, monkeypatch, 1500) as space:
        space.host.refuse_writes = {space.admin_key}
        first = space.written_round(passed=True)
        assert space.plan()["writebacks"]
        original = space.charged()
        assert original[0] == 1 and len(original[1]) == 1 and space.api.ppap_points(space.tenant_id)["remaining"] == 1000
        space.host.refuse_writes.clear()
        space.plan()
        space.write_all()
        assert space.host.values["field_ppap"] == "701" and space.summary()["items_round"] == first
        assert space.charged() == original and not space.plan()["writebacks"]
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


def test_a_direct_charge_requires_a_new_click_after_a_policy_change_and_a_verifiable_balance(auth_store_factory, monkeypatch):
    with EnterpriseSpace(auth_store_factory, monkeypatch, 500) as space:
        with pytest.raises(ValueError, match="unregistered_space"):
            space.charge_directly(project_key="unregistered")
        space.charge_directly(False)
        space.submit_round()
        pending = space.summary()["submission"]
        assert pending["state"] == "waiting"
        old = space.submit_command(space.supplier)
        space.charge_directly()
        space.prepare()
        assert space.submission(pending["request_id"])[:2] == ("blocked", "meego_contract_changed")
        assert space.client.post(ITEM + "/submissions", headers=space.supplier, json=old).status_code == 409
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
        preparer = space.client.app.state.meego_submissions
        confirm = preparer._confirm
        ready = threading.Event()
        together = threading.Barrier(2, timeout=30)

        def start_together(*args):
            ready.set()
            together.wait()
            confirm(*args)

        monkeypatch.setattr(preparer, "_confirm", start_together)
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
