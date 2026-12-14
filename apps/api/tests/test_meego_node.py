"""One native supplier node, upstream part fields and the Feishu Project completion callback."""

import httpx

from apps.api.tests.test_meego import CONTROL_PLAN, CUSTOMER_PLUGIN, EVENTS, ITEM, ApprovedSpace, output_bindings, signed_event


class NodeSpace(ApprovedSpace):
    grade = "C"
    part = "P-1"
    required = None
    sqe = True

    def configure(self):
        self.acting(self.admin_key)
        self.host.definitions.extend(
            [
                {"field_key": "part", "field_type_key": "text", "field_name": "零件号"},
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


def test_overdue_platform_read_answers_with_an_interception(auth_store_factory, monkeypatch):
    from threading import Event

    from product.meego import MeegoClient

    with NodeSpace(auth_store_factory, monkeypatch) as space:
        space.written_round(passed=True)
        assert not space.intercepted()
        release = Event()
        original = MeegoClient.field_catalog

        def slow(*args, **kwargs):
            release.wait(5)
            return original(*args, **kwargs)

        monkeypatch.setattr(MeegoClient, "field_catalog", slow)
        try:
            assert space.intercepted()
        finally:
            release.set()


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
