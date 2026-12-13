import httpx
import pytest
from product.customers import CUSTOMERS, type_names
from product.meego import MeegoClient
from product.meego_configuration import MeegoConfiguration, catalog, suggest
from product.meego_fields import STANDARDS, missing_options
from product.settings import Settings

conclusion, opinion, checks = STANDARDS


@pytest.mark.parametrize(
    ("spec", "fields", "expected"),
    [
        (opinion, [{"field_type_key": "multi_text", "field_name": "PPAP 审核意见"}], "ready"),
        (opinion, [{"field_type_key": "text", "field_name": "PPAP 审核意见"}], "conflict"),
        (opinion, [{"field_type_key": "multi_text", "field_name": "审核意见"}], "missing"),
        (opinion, [{"field_type_key": "multi_text", "field_name": "PPAP 审核意见", "field_alias": "another_purpose"}], "conflict"),
        (opinion, [{"field_type_key": "multi_text", "field_name": "PPAP 审核意见"}, {"field_type_key": "multi_text", "field_alias": "ppap_opinion"}], "conflict"),
        (opinion, [{"field_type_key": "multi_text", "field_alias": "ppap_opinion", "is_obsoleted": True}], "conflict"),
        # A field an earlier version created is never taken for another PPAP role.
        (opinion, [{"field_type_key": "multi_text", "field_name": "PPAP 审核意见", "field_alias": "ppap_opinion_sheet"}], "conflict"),
        (checks, [{"field_type_key": "multi_text", "field_name": "PPAP 核对项"}], "ready"),
        # The SQE's record is never taken for the supplier's, nor the other way round.
        (checks, [{"field_type_key": "multi_text", "field_name": "PPAP 核对项", "field_alias": "ppap_opinion"}], "conflict"),
    ],
)
def test_exact_role_and_type_not_a_duplicate_name_or_another_purpose(spec, fields, expected):
    assert spec.inspect([{"field_key": f"f{i}", **f} for i, f in enumerate(fields)])["state"] == expected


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
    field = {"field_key": "existing", "field_name": "PPAP 审核结论", "field_type_key": "select", "options": options}
    assert conclusion.inspect([field])["state"] == ("ready" if change == "none" else "conflict")


def test_missing_conclusion_options_are_appended_after_existing_options():
    legacy = [{"label": label, "value": str(i), "is_disabled": 2} for i, label in enumerate(["符合", "不符合", "尚有未确定项"], 1)]
    field = {"field_key": "existing", "field_name": "PPAP 审核结论", "field_type_key": "select", "options": legacy}
    row = conclusion.inspect([field])
    assert (row["state"], row["detail"]) == ("options_missing", "还缺选项「待审核」。")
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


def offered() -> list[dict]:
    names = type_names()
    return [{"code": customer.id, "name": customer.name, "types": [{"code": code, "name": names[code]} for code in customer.type_set.types]} for customer in CUSTOMERS if customer.type_set]


def proposed(fields: list[dict], customer: str = "uaes") -> list[tuple[str, str, bool]]:
    return [(row["type_code"], row["field_key"], row["reference"]) for row in suggest(catalog(fields), offered())["type_fields"][customer]]


def test_prefill_distinguishes_audited_attachments_and_reference_material():
    assert proposed(form_fields()) == [
        ("T11", "field_plan", False),
        ("T17", "field_psw", False),
        ("图纸", "field_drawing", True),
    ]


@pytest.mark.parametrize("name", ["17.3 分供方PPAP认可", "4.1 设计FMEA", "15. 标准样品和标签照片", "10.2  材料、性能试验结果(包括材料数据页、测试项目及方法）"])
def test_a_field_that_only_resembles_a_type_is_proposed_for_none(name):
    # Even as the only attachment field, so no better match explains it away.
    assert proposed(attachments({"field_x": name})) == []
    # And one more such attachment field on the whole form takes no type's field away.
    assert proposed([*form_fields(), *attachments({"field_x": name})]) == proposed(form_fields())


def test_only_attachment_fields_are_proposed():
    fields = [
        {"field_key": "field_s", "field_name": "9. 初始样品检验报告", "field_type_key": "select", "options": options("是", "否")},
        {"field_key": "field_t", "field_name": "7. 控制计划", "field_type_key": "multi_text"},
    ]
    assert proposed(fields) == []
    assert proposed([*fields, *attachments({"field_a": "7. 控制计划  (版本确认）"})]) == [("T11", "field_a", False)]


def test_names_that_do_not_decide_are_left_to_the_person():
    # One type in two fields: neither is proposed; the other types still are.
    assert proposed(attachments({"a": "7. 控制计划", "b": "7.1 控制计划（旧版）", "c": "5. 过程流程图"})) == [("T09", "c", False)]
    # One field naming two types: proposed for neither, and it leaves each type with a field of its own undecided too.
    assert proposed(attachments({"a": "过程流程图和控制计划"})) == []
    assert proposed(attachments({"a": "过程流程图", "b": "过程流程图和控制计划", "c": "控制计划"})) == []
    # What stands in brackets or before the name as a number never decides.
    assert proposed(attachments({"a": "8. 其他资料（含控制计划）", "b": "11 试装单"})) == [("E09", "b", False)]
    # A kind only compared against may sit in several fields; a field naming a type and a kind is proposed for neither.
    assert proposed(attachments({"a": "1. 设计记录", "b": "图纸", "c": "气泡图（如有）"})) == [("图纸", "a", True), ("图纸", "b", True), ("图纸", "c", True)]
    assert proposed(attachments({"a": "控制计划及图纸"})) == []


def test_another_customer_is_proposed_by_its_own_type_names_only():
    fields = attachments({"field_pfd": "过程流程图", "field_fmea": "过程FMEA", "field_special": "特殊特性清单"})
    assert proposed(fields, "uaes") == [("T09", "field_pfd", False), ("T10", "field_fmea", False), ("T12", "field_special", False)]
    assert proposed(fields, "li") == [("T09", "field_pfd", False)]
    assert proposed(fields, "nio") == [("T09", "field_pfd", False)]


def test_the_catalog_lists_active_native_attachment_fields():
    fields = [
        {"field_key": "f1", "field_name": "PPAP 资料", "field_alias": "ppap_files", "field_type_key": "multi_file"},
        {"field_key": "f4", "field_name": "备注", "field_type_key": "text"},
        # Unsupported, inactive, and PPAP output fields are outside the input catalog.
        {"field_key": "f5", "field_name": "说明", "field_type_key": "multi_text"},
        {"field_key": "f6", "field_name": "旧附件", "field_type_key": "multi_file", "is_obsoleted": True},
        {"field_key": "f7", "field_name": "PPAP 审核结论", "field_alias": "ppap_conclusion", "field_type_key": "select", "options": options("符合")},
        {"field_key": "f8", "field_name": "自定义输出", "field_alias": "ppap_new_output", "field_type_key": "multi_file"},
        {"field_key": "f9", "field_name": "PPAP 意见表", "field_type_key": "multi_file"},
    ]
    assert catalog(fields) == [{"field_key": "f9", "name": "PPAP 意见表", "type": "attachment"}]


def test_preparing_a_type_checks_three_fields_and_returns_its_catalog():
    definitions = form_fields()

    def reply(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/open_api/authen/plugin_token":
            return httpx.Response(200, json={"data": {"token": "p-token", "expire_time": 7200}, "error": {"code": 0}})
        if path == "/open_api/projects/detail":
            return httpx.Response(200, json={"data": {"space": {"project_key": "space", "name": "测试空间", "administrators": ["admin"]}}})
        if path == "/open_api/space/work_item/all-types":
            return httpx.Response(200, json={"data": [{"type_key": "story", "name": "审核", "is_disable": 2}]})
        assert path == "/open_api/space/field/all"
        return httpx.Response(200, json={"data": definitions})

    client = MeegoClient(httpx.Client(transport=httpx.MockTransport(reply)), Settings(meego_plugin_id="MII_CONFIGURATION", meego_plugin_secret="secret"))
    configuration = MeegoConfiguration(client, "admin", "space")
    assert configuration.prepare(None, apply=False)["catalog"] == []
    result = configuration.prepare("story", apply=False)
    assert [(row["name"], row["state"]) for row in result["fields"]] == [("PPAP 审核结论", "ready"), ("PPAP 审核意见", "ready"), ("PPAP 核对项", "ready")]
    assert result["catalog"] == catalog(definitions) and "field_conclusion" not in {field["field_key"] for field in result["catalog"]}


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
