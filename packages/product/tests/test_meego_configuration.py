import httpx
import pytest
from product.meego import MeegoClient
from product.meego_configuration import MeegoConfiguration, catalog, output_catalog
from product.meego_fields import active_options
from product.settings import Settings
from product.store import meego_submissions as submissions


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
        del options[0]["value"]
    available = active_options({"options": options})
    assert available.get("不符合") == (None if change == "id-collision" else "2")
    assert available.get("符合") == ("1" if change == "none" else None)
    assert available["待审核"] == "3"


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
    assert {field["field_key"] for field in output_catalog(fields) if field["type"] == "multi_file"} == {"one", "two"}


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
    assert configuration.prepare("story")["catalog"] == []
    partial = {"kind": "node", "template_id": template}
    assert configuration.prepare("story", scope=partial)["catalog"] == []
    result = configuration.prepare("story", scope={**partial, "node_id": "state_1"})
    assert [f["field_key"] for f in result["catalog"]] == ["field_plan"]
    assert {f["field_key"] for f in result["output_catalog"]} == {f["field_key"] for f in definitions}
    assert configuration.prepare("story", scope={**partial, "node_id": "state_3"})["catalog"] == []
    with pytest.raises(ValueError, match="invalid_scope"):
        configuration.prepare("story", scope={**partial, "node_id": "unknown"})


def test_report_requires_a_dedicated_attachment_and_does_not_change_the_audit_inputs():
    fields = [*form_fields(), *attachments({"field_report": "整包报告"})]
    inputs = [{"field_key": "field_plan", "type_code": "T11", "reference": False}, {"field_key": "field_drawing", "type_code": "图纸", "reference": True}]
    outputs = {
        "conclusion": {"field_key": "field_conclusion", "options": {"PASS": "opt_0", "NG": "opt_1", "UNKNOWN": "opt_2"}},
        "opinion": "field_opinion",
        "checks": "field_checks",
        "feedback": {},
    }

    def checked(**extra):
        settings = {"customer": "uaes", "type_fields": inputs, "outputs": {**outputs, **extra}}
        return submissions._checked_settings(settings, catalog(fields), output_catalog(fields))

    assert checked() == ("uaes", inputs, outputs)
    assert checked(report="field_report") == ("uaes", inputs, {**outputs, "report": "field_report"})
    for key in ("field_plan", "field_drawing"):
        with pytest.raises(submissions.SettingsRefused, match="field_bound_twice"):
            checked(report=key)
    for key in ("field_opinion", "missing", "", None):
        with pytest.raises(submissions.SettingsRefused, match="invalid_output_field"):
            checked(report=key)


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
