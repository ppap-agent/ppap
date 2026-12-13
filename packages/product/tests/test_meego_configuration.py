import httpx
import pytest
from product.meego import MeegoClient
from product.meego_configuration import MeegoConfiguration, catalog
from product.meego_fields import STANDARDS, missing_options
from product.settings import Settings

conclusion, opinion, checks = STANDARDS


@pytest.mark.parametrize(
    "field",
    [
        {"field_type_key": "multi_text", "field_name": "PPAP 审核意见"},
        {"field_type_key": "multi_text", "field_name": "PPAP 审核意见", "field_alias": "other"},
        {"field_type_key": "text", "field_alias": "ppap_opinion"},
        {"field_type_key": "multi_text", "field_alias": "ppap_opinion", "is_obsoleted": True},
    ],
)
def test_provisioning_never_claims_a_title_collision_or_an_incompatible_field(field):
    assert opinion.inspect([{"field_key": "key", **field}])["state"] == "conflict"


@pytest.mark.parametrize("change", ["disable", "ambiguous", "id-collision", "no-id", "unknown-enabled", "none"])
def test_conclusion_requires_distinct_active_addressable_options(change):
    options = [{"label": label, "value": str(i), "is_disabled": 2} for i, label in enumerate(["符合", "不符合", "待审核"], 1)]
    if change == "disable":
        options[0]["is_disabled"] = 1
    if change == "unknown-enabled":
        del options[0]["is_disabled"]
    if change == "ambiguous":
        options.append({"label": "符合", "value": "other", "is_disabled": 2})
    if change == "id-collision":
        options[1]["value"] = "1"
    if change == "no-id":
        del options[1]["value"]
    field = {"field_key": "existing", "field_alias": "ppap_conclusion", "field_name": "PPAP 审核结论", "field_type_key": "select", "options": options}
    assert conclusion.inspect([field])["state"] == ("ready" if change == "none" else "conflict")


def test_missing_conclusion_options_are_appended_after_existing_options():
    legacy = [{"label": label, "value": str(i), "is_disabled": 2} for i, label in enumerate(["符合", "不符合", "尚有未确定项"], 1)]
    field = {"field_key": "existing", "field_alias": "ppap_conclusion", "field_name": "PPAP 审核结论", "field_type_key": "select", "options": legacy}
    row = conclusion.inspect([field])
    assert row["state"] == "options_missing"
    assert missing_options(field) == [{"label": "待审核", "color": "orange-1", "action": 0, "config_order": 4}]
    # The order Feishu Project reads back counts, a disabled option's included.
    field["options"] = [{**legacy[0], "order": 4}, {**legacy[1], "order": "7", "is_disabled": 1}]
    assert [change["config_order"] for change in missing_options(field)] == [9]


def test_a_new_conclusion_field_gives_each_option_its_colour():
    assert conclusion.creation()["field_value"] == [
        {"label": "符合", "color": "green-1"},
        {"label": "不符合", "color": "red-1"},
        {"label": "待审核", "color": "orange-1"},
    ]


def options(*labels: str) -> list[dict]:
    return [{"label": label, "value": f"opt_{index}", "is_disabled": 2} for index, label in enumerate(labels)]


def attachments(names: dict[str, str]) -> list[dict]:
    return [{"field_key": key, "field_name": name, "field_type_key": "multi_file", "field_alias": ""} for key, name in names.items()]


def form_fields() -> list[dict]:
    return [
        *attachments({"field_plan": "7. 控制计划  (版本确认）", "field_psw": "零件提交保证书", "field_drawing": "图纸"}),
        {"field_key": "field_conclusion", "field_name": "PPAP 审核结论", "field_alias": "ppap_conclusion", "field_type_key": "select", "options": options("符合", "不符合", "待审核")},
        {"field_key": "field_opinion", "field_name": "PPAP 审核意见", "field_alias": "ppap_opinion", "field_type_key": "multi_text"},
        {"field_key": "field_checks", "field_name": "PPAP 核对项", "field_alias": "ppap_checks", "field_type_key": "multi_text"},
    ]


def test_only_active_native_attachments_are_eligible_regardless_of_title_or_alias():
    fields = [
        {"field_key": "one", "field_type_key": "multi_file", "field_alias": "ppap_files", "field_name": "PPAP 审核意见"},
        {"field_key": "two", "field_type_key": "multi_file", "field_name": "PPAP 审核意见"},
        {"field_key": "three", "field_type_key": "multi_text", "field_name": "图纸"},
        {"field_key": "four", "field_type_key": "multi_file", "is_obsoleted": True},
    ]
    assert {field["field_key"] for field in catalog(fields)} == {"one", "two"}


def test_the_selected_node_bounds_inputs_not_outputs_and_missing_nodes_never_widen_the_scope():
    definitions = form_fields()
    template = "9007199254740993"
    nodes = [
        {"state_key": "state_1", "name": "资料", "fields": [{"field_key": "field_plan", "is_required": 2}, {"field_key": "field_checks"}]},
        {"state_key": "state_2", "name": "资料", "fields": [{"field_key": "field_drawing"}]},
        {"state_key": "state_3", "name": "审批"},
    ]

    def reply(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/open_api/authen/plugin_token":
            return httpx.Response(200, json={"data": {"token": "p-token", "expire_time": 7200}, "error": {"code": 0}})
        if path == "/open_api/projects/detail":
            return httpx.Response(200, json={"data": {"space": {"project_key": "space", "name": "测试空间", "administrators": ["admin"]}}})
        if path == "/open_api/space/work_item/all-types":
            return httpx.Response(200, json={"data": [{"type_key": "story", "name": "审核", "is_disable": 2}]})
        if path == "/open_api/space/template_list/story":
            return httpx.Response(200, json={"data": [{"template_id": template, "template_name": "零件", "is_disabled": 2}]})
        if path == f"/open_api/space/template_detail/{template}":
            return httpx.Response(200, json={"data": {"template_id": int(template), "work_item_type_key": "story", "workflow_confs": nodes}})
        assert path == "/open_api/space/field/all"
        return httpx.Response(200, json={"data": definitions})

    client = MeegoClient(httpx.Client(transport=httpx.MockTransport(reply)), Settings(meego_plugin_id="MII_CONFIGURATION", meego_plugin_secret="secret"))
    configuration = MeegoConfiguration(client, "admin", "space")
    assert configuration.prepare("story", apply=False)["catalog"] == []
    partial = {"kind": "node", "template_id": template}
    assert configuration.prepare("story", apply=False, scope=partial)["catalog"] == []
    result = configuration.prepare("story", apply=False, scope={**partial, "node_id": "state_1"})
    assert [f["field_key"] for f in result["catalog"]] == ["field_plan"]
    assert {f["field_key"] for f in result["output_catalog"]} == {"field_conclusion", "field_opinion", "field_checks"}
    assert result["created_outputs"] is None
    assert configuration.prepare("story", apply=False, scope={**partial, "node_id": "state_3"})["catalog"] == []
    with pytest.raises(ValueError, match="invalid_scope"):
        configuration.prepare("story", apply=False, scope={**partial, "node_id": "unknown"})


def test_installation_access_requires_both_provider_records(monkeypatch):
    from product.meego import MeegoError
    from product.settings import MeegoConfigurationInstallation

    target = MeegoConfigurationInstallation(meego_tenant_key="tenant", ppap_tenant_key="buyer", project_key="space")
    remote = {"tenant": {"tenant_key": "tenant", "tenant_key_lark": "buyer"}}
    installed = {"tenant_key": "tenant", "project_key_list": ["space"]}

    def lookup(request):
        if request.method == "GET":
            return httpx.Response(200, json={"err_code": 0, "data": remote})
        return httpx.Response(200, json={"err_code": 0, "data": installed})

    removed = []
    with httpx.Client(transport=httpx.MockTransport(lookup)) as http:
        client = MeegoClient(http, Settings(), on_removed=removed.append)
        monkeypatch.setattr(client, "plugin_token", lambda: "fixture")
        assert client.installed(target)
        assert not client.installed(target.model_copy(update={"ppap_tenant_key": "other"}))
        installed["tenant_key"] = "other"
        with pytest.raises(MeegoError):
            client.installed(target)
        assert not removed
        installed.update(tenant_key="tenant", project_key_list=[])
        assert not client.installed(target)
        assert removed == [target]
