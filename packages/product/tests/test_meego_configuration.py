import httpx
import pytest
from product.customers import CUSTOMERS, type_names
from product.meego import MeegoClient
from product.meego_configuration import REFERENCE_KINDS, MeegoConfiguration, catalog, suggest
from product.meego_fields import LEGACY, REPORT, STANDARDS, missing_options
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


def test_fields_of_earlier_versions_are_reserved_and_never_created():
    assert REPORT in LEGACY and not set(LEGACY) & set(STANDARDS)
    # PPAP has no attachment field of its own: the supplier's files sit in the flow's own fields.
    assert [standard.name for standard in STANDARDS] == ["PPAP 审核结论", "PPAP 审核意见", "PPAP 核对项"]
    assert [standard.name for standard in LEGACY] == ["PPAP 审核报告", "PPAP 意见表", "PPAP 轮次"]


@pytest.mark.parametrize("change", ["disable", "ambiguous", "id-collision", "no-id", "unknown-enabled", "none"])
def test_conclusion_requires_distinct_active_addressable_options(change):
    options = [{"label": label, "value": str(i), "is_disabled": 2} for i, label in enumerate(["符合", "不符合", "待审核", "人工放行"], 1)]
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


def test_an_older_conclusion_field_renames_its_unknown_option_and_adds_what_it_lacks():
    legacy = [{"label": label, "value": str(i), "is_disabled": 2} for i, label in enumerate(["符合", "不符合", "尚有未确定项"], 1)]
    field = {"field_key": "existing", "field_name": "PPAP 审核结论", "field_type_key": "select", "options": legacy}
    row = conclusion.inspect([field])
    assert (row["state"], row["detail"]) == ("options_missing", "还缺选项「待审核」「人工放行」。")
    # A renamed option keeps its colour and place; an added one gets PPAP's colour and goes after all the others.
    assert missing_options(field) == [{"label": "待审核", "value": "3", "action": 1}, {"label": "人工放行", "color": "blue-1", "action": 0, "config_order": 4}]
    # Without the older option 待审核 is added like any other, in the conclusion's order.
    field["options"] = legacy[:2]
    assert missing_options(field) == [
        {"label": "待审核", "color": "orange-1", "action": 0, "config_order": 3},
        {"label": "人工放行", "color": "blue-1", "action": 0, "config_order": 4},
    ]
    # The order Feishu Project reads back counts, a disabled option's included.
    field["options"] = [{**legacy[0], "order": 4}, {**legacy[1], "order": "7", "is_disabled": 1}]
    assert [change["config_order"] for change in missing_options(field)] == [9, 10]


def test_a_new_conclusion_field_gives_each_option_its_colour():
    assert conclusion.creation()["field_value"] == [
        {"label": "符合", "color": "green-1"},
        {"label": "不符合", "color": "red-1"},
        {"label": "待审核", "color": "orange-1"},
        {"label": "人工放行", "color": "blue-1"},
    ]


# The showroom's form (AQP 机械件 PPAP 样板, read 2026-12-11): every attachment field of the type as 获取字段信息 names it,
# then fields of other kinds whose names read like a document type's.
SHOWROOM_ATTACHMENTS = {
    "field_562630": "1. 设计记录",
    "field_ca5fa1": "3. 顾客工程批准,如果被要求",
    "field_4a4821": "4.1 设计FMEA",
    "field_1799d1": "5. 过程流程图",
    "field_6009fb": "6. 过程FMEA  (版本确认）",
    "field_a31d74": "7. 控制计划  (版本确认）",
    "field_72abff": "8. 测量系统分析(确认结果）",
    "field_eec28d": "9. 初始样品检验报告",
    "field_c7a99a": "10.2  材料、性能试验结果(包括材料数据页、测试项目及方法）",
    "field_9ab577": "11. 初始过程能力研究(确认结果）",
    "field_83dd20": "12.2  合格的实验室文件",
    "field_43fda0": "13.1 外观批准报告，如果适用",
    "field_93567f": "16. 检查辅具清单",
    "field_aef136": "17. 符合顾客特殊要求的记录",
    "field_e3c3d8": "18. 零件提交保证书",
    "field_447173": "19.1 散装材料要求检查清单",
    "field_526ceb": "2.1 工程更改附件",
    "field_3a9687": "17.1 特殊特性清单",
    "field_f1e5cb": "17.2 分供方清单",
    "field_073ea3": "17.3 分供方PPAP认可",
    "field_ee7a34": "17.4.1 样品阶段变更履历",
    "field_ec1ebc": "17.5 供应商零件追溯说明",
    "field_93ca98": "条件认可清单",
    "field_814e32": "经验教训分享（如有）",
    "field_8887cc": "2.2  PGQP1会签和上传",
    "field_2a0bfd": "3.2  包装认可会签和上传",
    "field_29dd44": "4.2 测量对比会签",
    "field_89f241": "6. 试装单",
    "field_c591c2": "0.1 ECR/SPCR 说明附件",
    "field_6c9914": "5. 采购件追溯性评审清单",
    "field_5d2234": "7.1.2 下载供应商产能确认表模板",
    "field_215bee": "7.1.1 上传已签署的供应商产能确认表 ",
    "field_a0e4e2": "14.2 生产件样品和标签照片",
    "field_a05621": "材料规范",
    "field_a05622": "订货规范",
    "field_442l7o": "PPAP 资料",
}
SHOWROOM_OTHERS = [
    ("field_f2e755", "3. 是否涉及包装认可？", "select"),
    ("field_655a0b", "3.1  不涉及包装认可的原因?", "text"),
    ("field_80c9f3", "12. 实验室资质确认", "select"),
    ("field_177c6c", "12.1 实验室资质情况说明", "multi_text"),
    ("field_51e65e", "14. 是否有生产件样品和标签的照片？", "select"),
    ("field_8f0501", "15. 标准样品和标签照片", "multi_text"),
    ("field_705add", "4. 样品阶段变更履历", "select"),
]
# Which field holds which of 联电's types on that form (showroom-map §5), and the two fields only compared against.
SHOWROOM_TYPES = {
    "T04": "field_f1e5cb",
    "T07": "field_72abff",
    "T08": "field_9ab577",
    "T09": "field_1799d1",
    "T10": "field_6009fb",
    "T11": "field_a31d74",
    "T12": "field_3a9687",
    "T17": "field_e3c3d8",
    "E01": "field_eec28d",
    "E02": "field_29dd44",
    "E03": "field_2a0bfd",
    "E04": "field_83dd20",
    "E05": "field_a05621",
    "E06": "field_ee7a34",
    "E07": "field_a0e4e2",
    "E08": "field_a05622",
    "E09": "field_89f241",
    "E10": "field_ec1ebc",
    "E11": "field_ca5fa1",
}
SHOWROOM_REFERENCES = {"图纸": "field_562630", "E12": "field_8887cc"}


def options(*labels: str) -> list[dict]:
    return [{"label": label, "value": f"opt_{index}", "is_disabled": 2} for index, label in enumerate(labels)]


def attachments(names: dict[str, str]) -> list[dict]:
    return [{"field_key": key, "field_name": name, "field_type_key": "multi_file", "field_alias": ""} for key, name in names.items()]


def showroom() -> list[dict]:
    review = [
        {"field_key": "field_582bde", "field_name": "认可状态", "field_type_key": "radio", "options": options("完全认可", "条件认可", "不认可")},
        {"field_key": "field_163cbe", "field_name": "条件认可分类", "field_type_key": "select", "options": options("供应商原因", "UAES原因")},
        {"field_key": "field_062fa9", "field_name": "条件认可截止日期", "field_type_key": "date"},
    ]
    own = [
        {"field_key": "field_arvokf", "field_name": "PPAP 审核结论", "field_alias": "ppap_conclusion", "field_type_key": "select", "options": options("符合", "不符合", "待审核", "人工放行")},
        {"field_key": "field_j724d9", "field_name": "PPAP 审核意见", "field_alias": "ppap_opinion", "field_type_key": "multi_text"},
        {"field_key": "field_4u180t", "field_name": "PPAP 核对项", "field_alias": "ppap_checks", "field_type_key": "multi_text"},
    ]
    others = [{"field_key": key, "field_name": name, "field_type_key": kind, **({"options": options("是", "否")} if kind == "select" else {})} for key, name, kind in SHOWROOM_OTHERS]
    return [*attachments(SHOWROOM_ATTACHMENTS), *others, *review, *own]


def offered() -> list[dict]:
    names = type_names()
    return [{"code": customer.id, "name": customer.name, "types": [{"code": code, "name": names[code]} for code in customer.type_set.types]} for customer in CUSTOMERS if customer.type_set]


def proposed(fields: list[dict], customer: str = "uaes") -> list[tuple[str, str, bool]]:
    return [(row["type_code"], row["field_key"], row["reference"]) for row in suggest(catalog(fields), offered())["type_fields"][customer]]


def test_the_showroom_form_prefills_all_nineteen_types_and_the_two_fields_only_compared_against():
    rows = proposed(showroom())
    assert rows == [*((code, key, False) for code, key in SHOWROOM_TYPES.items()), *((code, key, True) for code, key in SHOWROOM_REFERENCES.items())]
    # Every type of 联电's set found its field, in the set's order; no field is proposed twice.
    types = [kind["code"] for customer in offered() if customer["code"] == "uaes" for kind in customer["types"]]
    assert len(types) == 19 and [code for code, _key, reference in rows if not reference] == types
    assert len({key for _code, key, _reference in rows}) == len(rows)
    assert set(SHOWROOM_REFERENCES) <= set(REFERENCE_KINDS)


@pytest.mark.parametrize("name", ["17.3 分供方PPAP认可", "4.1 设计FMEA", "15. 标准样品和标签照片", "10.2  材料、性能试验结果(包括材料数据页、测试项目及方法）"])
def test_a_field_that_only_resembles_a_type_is_proposed_for_none(name):
    # Even as the only attachment field, so no better match explains it away.
    assert proposed(attachments({"field_x": name})) == []
    # And one more such attachment field on the whole form takes no type's field away.
    assert proposed([*showroom(), *attachments({"field_x": name})]) == proposed(showroom())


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
    # 联电's words for its form are not 理想's or 蔚来's: 「6. 过程FMEA」 and 「17.1 特殊特性清单」 name no type of theirs.
    fields = showroom()
    assert proposed(fields, "li") == [("T08", "field_9ab577", False), ("T09", "field_1799d1", False), ("T11", "field_a31d74", False), ("T17", "field_e3c3d8", False)]
    assert proposed(fields, "nio") == [("T09", "field_1799d1", False), ("T11", "field_a31d74", False)]


def test_the_review_table_is_prefilled_by_field_name_and_option_label():
    review = suggest(catalog(showroom()), offered())["review_fields"]
    assert review == {
        "approval_field_key": "field_582bde",
        "approved_option": "opt_0",
        "conditional_option": "opt_1",
        "rejected_option": "opt_2",
        "category_field_key": "field_163cbe",
        "deadline_field_key": "field_062fa9",
        "list_field_key": "field_93ca98",
    }
    empty = dict.fromkeys(review)
    # A space without such fields gets an empty table, every key present.
    assert suggest(catalog(attachments({"a": "5. 过程流程图"})), offered())["review_fields"] == empty

    def only(*fields: dict) -> dict:
        return {key: value for key, value in suggest(catalog(list(fields)), [])["review_fields"].items() if value is not None}

    # The kind must fit: a text 认可状态, a text deadline or a select list is not proposed; a text category is.
    assert only({"field_key": "a", "field_name": "认可状态", "field_type_key": "text"}, {"field_key": "d", "field_name": "条件认可截止日期", "field_type_key": "text"}) == {}
    assert only({"field_key": "l", "field_name": "条件认可清单", "field_type_key": "select", "options": options("有")}, {"field_key": "c", "field_name": "条件认可分类", "field_type_key": "text"}) == {
        "category_field_key": "c"
    }
    # An option the field lacks, or has only disabled, is left for the person to choose.
    partial = [*options("完全认可", "不认可"), {"label": "条件认可", "value": "off", "is_disabled": 1}]
    assert only({"field_key": "a", "field_name": "认可状态", "field_type_key": "select", "options": partial}) == {"approval_field_key": "a", "approved_option": "opt_0", "rejected_option": "opt_1"}
    # Two fields of the name decide nothing.
    assert only(*({"field_key": key, "field_name": "认可状态", "field_type_key": "select", "options": options("完全认可", "条件认可", "不认可")} for key in ("a", "b"))) == {}


def test_the_catalog_lists_the_types_own_fields_of_the_kinds_the_tables_take():
    fields = [
        {"field_key": "f1", "field_name": "PPAP 资料", "field_alias": "ppap_files", "field_type_key": "multi_file"},
        {"field_key": "f2", "field_name": "认可状态", "field_type_key": "radio", "options": [*options("完全认可", "条件认可"), {"label": "停用的", "value": "off", "is_disabled": 1}]},
        {"field_key": "f3", "field_name": "条件认可截止日期", "field_type_key": "date"},
        {"field_key": "f4", "field_name": "备注", "field_type_key": "text"},
        # Not offered: unsupported field types, a field out of use, and PPAP's own fields of this and earlier versions.
        {"field_key": "f5", "field_name": "说明", "field_type_key": "multi_text"},
        {"field_key": "f6", "field_name": "旧附件", "field_type_key": "multi_file", "is_obsoleted": True},
        {"field_key": "f7", "field_name": "PPAP 审核结论", "field_alias": "ppap_conclusion", "field_type_key": "select", "options": options("符合")},
        {"field_key": "f8", "field_name": "PPAP 审核报告", "field_alias": "ppap_reports", "field_type_key": "multi_file"},
        {"field_key": "f9", "field_name": "PPAP 意见表", "field_type_key": "multi_file"},
    ]
    assert catalog(fields) == [
        # The field earlier versions read the supplier's files from is an ordinary attachment field now.
        {"field_key": "f1", "name": "PPAP 资料", "type": "attachment", "options": []},
        {"field_key": "f2", "name": "认可状态", "type": "select", "options": [{"label": "完全认可", "value": "opt_0"}, {"label": "条件认可", "value": "opt_1"}]},
        {"field_key": "f3", "name": "条件认可截止日期", "type": "date", "options": []},
        {"field_key": "f4", "name": "备注", "type": "text", "options": []},
    ]


def test_preparing_a_type_checks_three_fields_and_returns_its_catalog():
    definitions = showroom()

    def reply(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/open_api/authen/plugin_token":
            return httpx.Response(200, json={"data": {"token": "p-token", "expire_time": 7200}, "error": {"code": 0}})
        if path == "/open_api/projects/detail":
            return httpx.Response(200, json={"data": {"space": {"project_key": "space", "name": "样板间", "administrators": ["admin"]}}})
        if path == "/open_api/space/work_item/all-types":
            return httpx.Response(200, json={"data": [{"type_key": "aqp", "name": "AQP", "is_disable": 2}]})
        assert path == "/open_api/space/field/all"
        return httpx.Response(200, json={"data": definitions})

    client = MeegoClient(httpx.Client(transport=httpx.MockTransport(reply)), Settings(meego_plugin_id="MII_CONFIGURATION", meego_plugin_secret="secret"))
    configuration = MeegoConfiguration(client, "admin", "space")
    assert configuration.prepare(None, apply=False)["catalog"] == []
    result = configuration.prepare("aqp", apply=False)
    assert [(row["name"], row["state"]) for row in result["fields"]] == [("PPAP 审核结论", "ready"), ("PPAP 审核意见", "ready"), ("PPAP 核对项", "ready")]
    assert result["catalog"] == catalog(definitions) and "field_arvokf" not in {field["field_key"] for field in result["catalog"]}


def test_native_result_must_be_able_to_represent_each_decision():
    from product.store.meego_submissions import SettingsRefused, check_review_fields

    mapped = {"approval_field_key": "status", "approved_option": "y", "conditional_option": "c", "rejected_option": "n"}
    binary = {"status": {"type": "select", "options": [{"value": key} for key in ("y", "n")]}}
    for value in (None, "c", "y"):
        with pytest.raises(SettingsRefused):
            check_review_fields({**mapped, "conditional_option": value}, binary)
    binary["status"]["options"].append({"value": "c"})
    check_review_fields(mapped, binary)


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
