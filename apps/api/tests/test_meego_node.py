"""One native supplier node, upstream part fields and the Feishu Project completion callback."""

import httpx
import pytest

from apps.api.tests.test_meego import CONTROL_PLAN, CUSTOMER_PLUGIN, EVENTS, ITEM, ApprovedSpace, output_bindings, signed_event


class NodeSpace(ApprovedSpace):
    grade = "C"
    part = "P-1"
    model = "M1"
    required = None
    sqe = True

    def configure(self):
        self.acting(self.admin_key)
        self.host.definitions.extend(
            [
                {"field_key": "part", "field_type_key": "text", "field_name": "零件号"},
                {"field_key": "model", "field_type_key": "text", "field_name": "车型"},
                {"field_key": "factory", "field_type_key": "text", "field_name": "工厂"},
                {"field_key": "grade", "field_type_key": "select", "field_name": "零件分级", "options": [{"label": k, "value": k, "is_disabled": 2} for k in "ABC"]},
                {"field_key": "explanation", "field_type_key": "text", "field_name": "变更说明"},
            ]
        )
        self.policy = {"class_field": "grade", "class_options": {k: k for k in "ABC"}, "basis_fields": ["part"], "sqe_role": "review-role"}
        settings = {"customer": "uaes", "type_fields": [{"field_key": "field_files", "type_code": CONTROL_PLAN, "reference": False}], "outputs": {**output_bindings(), "handoff": self.policy}}
        self.command = {
            "code": "good-code",
            "plugin_id": CUSTOMER_PLUGIN,
            "project_key": "A",
            "work_item_type_key": "story",
            "operation": "save",
            "expected_revision": 0,
            "scope": {"kind": "node", "template_id": "10", "node_id": "submit"},
            "settings": settings,
        }
        result = self.client.post("/integrations/meego/configuration", json=self.command)
        assert result.status_code == 200, result.text
        return result.json()["settings"]

    def route(self, request):
        path = request.url.path
        if path == "/open_api/A/template_list/story":
            return httpx.Response(200, json={"data": [{"template_id": "10", "template_name": "零件", "is_disabled": 2}]})
        if path == "/open_api/A/template_detail/10":
            return httpx.Response(
                200,
                json={"data": {"template_id": 10, "work_item_type_key": "story", "workflow_confs": [{"state_key": "submit", "fields": [{"field_key": "field_files"}, {"field_key": "explanation"}]}]}},
            )
        if path == "/open_api/work_item/transition_required_info/get":
            if self.required is False:
                return httpx.Response(503)
            return httpx.Response(200, json={"data": {"form_items": self.required or []}})
        response = super().route(request)
        if path.endswith("/work_item/story/query") and response.status_code == 200:
            payload = response.json()
            for item in payload.get("data") or []:
                form = [f for f in item["fields"] if f["field_key"] == "field_files"] + [{"field_key": "explanation", "field_value": ""}]
                item.update(template_id=10, workflow_infos={"workflow_nodes": [{"id": "submit", "state_key": "submit", "status": 2, "fields": form}]})
                item["fields"].extend(
                    [
                        {"field_key": "part", "field_value": self.part},
                        {"field_key": "model", "field_value": self.model},
                        {"field_key": "factory", "field_value": "F1"},
                        {"field_key": "grade", "field_value": {"value": self.grade}},
                        {"field_key": "role_owners", "field_value": [{"role": "review-role", "owners": [self.admin_key] if self.sqe else []}]},
                    ]
                )
            return httpx.Response(200, json=payload)
        return response

    def intercepted(self, node="submit"):
        event = signed_event(
            {
                "event_type": 2001,
                "idempotent_key": "finish",
                "project_key": "A",
                "work_item_info": [{"work_item_type_key": "story", "work_item_id": 42}],
                "user_info": {"user_key": self.supplier_key},
                "node_info": {"update_nodes": [node]},
            }
        )
        result = self.client.post(EVENTS, json=event)
        assert result.status_code == 200, result.text
        return result.json()["need_intercept"]


def test_node_requires_only_personal_visible_inputs_and_never_its_own_outputs(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        space.required = [{"class": "field", "key": k, "finished": False, "not_finished_owner": [space.supplier_key]} for k in ("explanation", "field_ppap")]
        result = space.summary()
        assert result["required_missing"] == ["变更说明"] and not result["can_submit"]
        assert space.submit(space.supplier).status_code == 409
        space.required[0]["not_finished_owner"] = [space.admin_key]
        assert space.summary()["can_submit"]
        space.required = False
        result = space.summary()
        assert not result["can_submit"] and not result["required_missing"]
        space.required = [{"class": "field", "key": "hidden", "finished": False}]
        result = space.summary()
        assert result["block"]["code"] == "node_input_unknown" and result["required_missing"] == []
        space.required = []
        space.part = None
        assert space.summary()["block"]["code"] == "basis_unavailable"
        assert not space.charged()[0]


def test_finish_reads_current_inputs_before_any_field_notification(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        assert space.intercepted() and not space.intercepted("other")
        for grade in ("A", "B", None, "new-grade"):
            space.grade = grade
            assert not space.intercepted()
            assert space.summary()["completion"]["state"] == ("unchanged" if grade in ("A", "B") else "unknown")
        space.grade = "C"
        assert space.summary()["can_submit"]
        space.host.values["field_ppap"] = "701"
        assert space.intercepted()
        space.written_round(passed=True)
        assert not space.intercepted()
        assert space.summary()["completion"]["state"] == "eligible"
        space.required = [{"class": "field", "key": "explanation", "finished": False}]
        assert space.intercepted()
        space.required = []
        space.part = "P-2"
        assert space.intercepted()
        space.part = "P-1"
        space.host.files[0]["uid"] = "new-uid"
        assert space.intercepted()
        assert space.charged()[0] == 1


def test_finish_applies_a_failed_required_check_only_to_confirmed_c_parts(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        space.written_round(passed=True)
        space.required = False
        for grade, state in (("A", "unchanged"), ("B", "unchanged"), (None, "unknown"), ("new-grade", "unknown"), ("C", "blocked")):
            space.grade = grade
            assert space.intercepted() == (grade == "C"), grade
            assert space.summary()["completion"]["state"] == state
        grade_field = next(field for field in space.host.definitions if field["field_key"] == "grade")
        c = next(option for option in grade_field["options"] if option["value"] == "C")
        c["is_disabled"] = 1
        assert not space.intercepted() and space.summary()["completion"]["state"] == "unknown"
        uid = space.host.files[0].pop("uid")
        assert not space.intercepted()
        c["is_disabled"] = 2
        space.required = []
        assert space.intercepted()
        space.host.files[0]["uid"] = uid
        assert not space.intercepted()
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


def test_missing_fields_and_unsupported_files_can_be_corrected_together(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        space.required = [{"class": "field", "key": "explanation", "finished": False}]
        for filename in ("资料.rar", "替换.zip"):
            space.host.files[0]["name"] = filename
            shown = space.summary()
            assert not shown["can_submit"] and shown["required_missing"] == ["变更说明"]
            assert all(part in shown["block"]["message"] for part in ("控制计划", filename, "解压", "附件栏"))
            assert space.submit(space.supplier).status_code == 409
        space.host.hidden[space.supplier_key] = {"field_files"}
        assert "替换.zip" not in str(space.summary())
        space.host.hidden.clear()
        space.host.files[0]["name"] = "计划.xlsx"
        assert space.summary()["block"]["code"] == "node_input_missing"
        space.required = []
        assert space.summary()["can_submit"]
        assert not space.downloaded and space.charged() == (0, [])


@pytest.mark.parametrize("change", ["model_value", "primary_field"])
def test_reordering_only_additional_fields_preserves_current_delivery_and_completion(auth_store_factory, monkeypatch, change):
    with NodeSpace(auth_store_factory, monkeypatch) as space:

        def bind(*fields):
            space.acting(space.admin_key)
            space.command["expected_revision"] += 1
            space.policy["basis_fields"] = list(fields)
            response = space.client.post("/integrations/meego/configuration", json=space.command)
            assert response.status_code == 200, response.text
            space.write_all()

        bind("part", "model", "factory")
        space.written_round(passed=True, reports=True)
        charged = space.charged()
        for extra in (("model", "factory"), ("factory", "model")):
            bind("part", *extra)
            summary = space.summary()
            assert not summary["voided"] and summary.get("audit_conclusion") == "符合"
            assert summary["report_available"] and space.host.values["field_ppap"] == "701"
            assert not space.intercepted() and space.charged() == charged
        if change == "model_value":
            space.model = "M2"
        else:
            bind("factory", "model", "part")
        assert space.intercepted()
        assert not space.summary()["report_available"]
        space.write_all()
        assert space.summary()["voided"] and space.host.values["field_ppap"] is None
        assert space.charged() == charged


def test_wrong_grade_binding_and_duplicate_use_of_part_number_are_rejected(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        space.acting(space.admin_key)
        command = {**space.command, "expected_revision": 1}
        outputs = command["settings"]["outputs"]
        for invalid in ({"class_field": "field_ppap"}, {"class_options": {"A": "A", "B": "B", "C": "B"}}, {"basis_fields": ["grade"]}, {"basis_fields": []}, {"sqe_role": ""}):
            outputs["handoff"] = {**space.policy, **invalid}
            response = space.client.post("/integrations/meego/configuration", json=command)
            assert response.status_code == 400 and response.json()["error"] == "invalid_space_settings"


def test_replacement_during_delivery_never_writes_a_stale_pass(auth_store_factory, monkeypatch):
    from product.meego import MeegoClient
    from product.meego_writeback import Steps

    with NodeSpace(auth_store_factory, monkeypatch) as space:
        space.submit_round()
        space.write_all()
        space.finish_round(passed=True)
        sent = []
        text = Steps.text
        field = MeegoClient.set_field

        def replace(steps, *args, **kwargs):
            receipt = text(steps, *args, **kwargs)
            space.part = "P-2"
            return receipt

        def record(client, user, item, key, option, command):
            sent.append(option)
            return field(client, user, item, key, option, command)

        monkeypatch.setattr(Steps, "text", replace)
        monkeypatch.setattr(MeegoClient, "set_field", record)
        space.write_all()
        assert not any(v and v[1] == "701" for v in sent)
        assert space.intercepted() and space.summary()["voided"]


def test_finish_on_slow_or_unreadable_inputs_depends_on_the_current_class(auth_store_factory, monkeypatch):
    from threading import Event

    class SlowNode(NodeSpace):
        unavailable = None

        def route(self, request):
            if request.url.path == self.unavailable:
                self.release.wait(5)
                return httpx.Response(503)
            return super().route(request)

    with SlowNode(auth_store_factory, monkeypatch) as space:
        space.written_round(passed=True)
        assert not space.intercepted()
        for path, c_known in (("/open_api/work_item/transition_required_info/get", True), ("/open_api/A/field/all", True), ("/open_api/A/work_item/story/query", False)):
            space.unavailable = path
            space.release = Event()
            try:
                space.grade = "C"
                assert space.intercepted() == c_known
                space.grade = "B"
                assert not space.intercepted()
            finally:
                space.release.set()
            for grade in ("A", "B", None, "C"):
                space.grade = grade
                assert space.intercepted() == (grade == "C" and c_known)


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
        assert not space.intercepted()
        assert space.charged() == (1, [])
        coverage = manage(space.api, Listing(tenant_key=space.host.enterprise))["contracts"]
        assert [(entry["rounds"], entry["files"]) for entry in coverage] == [(1, 1)]


def test_contract_covers_first_writeback_and_replacements_across_items_without_points(auth_store_factory, monkeypatch):
    from datetime import datetime, timedelta, timezone

    import pytest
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
        for item, grade in ((42, "C"), (43, "B")):
            space.host.item_id = item
            monkeypatch.setattr(host, "ITEM", f"/integrations/meego/work-items/A/story/{item}")
            space.grade = grade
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
