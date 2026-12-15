"""Native file reads and audit result writes through the Feishu Project client."""

import json

import httpx
import pytest
from product.meego import MeegoClient, MeegoError, work_item
from product.settings import Settings

ITEM = work_item("space", "story", "42")
OWNER = "7700000000000000001"
WORK_ITEM_SCOPE = {"kind": "work_item"}


def client(reply) -> tuple[MeegoClient, list[httpx.Request]]:
    """A client whose every call but the plugin token goes to ``reply``; the requests it sent are kept."""
    sent: list[httpx.Request] = []

    def transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/open_api/authen/plugin_token":
            return httpx.Response(200, json={"data": {"token": "p-token", "expire_time": 7200}, "error": {"code": 0}})
        sent.append(request)
        return reply(request)

    settings = Settings(meego_plugin_id="MII_CLIENT", meego_plugin_secret="secret")
    return MeegoClient(httpx.Client(transport=httpx.MockTransport(transport)), settings), sent


def refused(status: int, code: int, outer: str, inner: str) -> httpx.Response:
    return httpx.Response(status, json={"err_code": code, "err_msg": outer, "err": {"code": code, "msg": inner, "log_id": "log"}})


def test_a_coded_5xx_does_not_confirm_a_field_write_outcome():
    # A write answered 5xx may have happened: it stays unknown and is read back.
    adapter, _sent = client(lambda request: refused(500, 50006, "RPC Call Error", "whatever"))
    with pytest.raises(MeegoError) as raised:
        adapter.set_field(OWNER, ITEM, "field_x", ("符合", "option"), "key")
    assert (raised.value.unknown, raised.value.refusal) == (True, None)


def file(uid: str, name: str) -> dict:
    return {"uid": uid, "name": name, "size": 1024, "type": "application/pdf", "url": "https://signed.example/" + uid}


def work_item_answers(values: dict[str, object], definitions: list[dict]):
    """A fake of 获取工作项详情 and 获取字段信息 for ``ITEM``: each field's value, and the type's definitions."""

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/open_api/space/field/all":
            return httpx.Response(200, json={"data": definitions})
        assert request.url.path == "/open_api/space/work_item/story/query"
        asked = json.loads(request.content)
        fields = [
            {"field_key": key, "field_alias": "", "field_type_key": next((d["field_type_key"] for d in definitions if d["field_key"] == key), "text"), "field_value": value}
            for key, value in values.items()
        ]
        if "fields" in asked:
            fields = [field for field in fields if field["field_key"] in asked["fields"]]
        return httpx.Response(200, json={"data": [{"id": int(ITEM.work_item_id), "name": "测试资料审核", "work_item_status": {"state_key": "state_d"}, "fields": fields}]})

    return reply


def attachment(key: str, name: str, **more) -> dict:
    return {"field_key": key, "field_name": name, "field_type_key": "multi_file", "field_alias": "", **more}


@pytest.mark.parametrize("invalid", [[file("u1", "CP.xlsx"), {"name": "第二份.xlsx"}], [{"uid": "u2"}], {"uid": "u1"}])
def test_an_incomplete_bound_attachment_response_cannot_stand_for_a_smaller_submission(invalid):
    adapter, _ = client(work_item_answers({"field_cp": invalid}, [attachment("field_cp", "控制计划")]))
    with pytest.raises(MeegoError) as raised:
        adapter.work_item_files(OWNER, ITEM, {"field_cp": {"type_code": "T11", "reference": False}}, scope=WORK_ITEM_SCOPE)
    assert raised.value.code == "meego_work_item_failed"


@pytest.mark.parametrize("values, available", [({}, False), ({"field_cp": None}, True), ({"field_cp": []}, True)])
def test_a_catalog_entry_does_not_make_an_omitted_audit_field_readable(values, available):
    adapter, _ = client(work_item_answers(values, [attachment("field_cp", "控制计划")]))
    bound = {"field_cp": {"type_code": "T11", "reference": False}}
    package = adapter.work_item_files(OWNER, ITEM, bound, scope=WORK_ITEM_SCOPE)
    assert package["audit_fields_available"] is available and package["files"] == []


def test_only_the_bound_fields_are_read_each_file_as_its_field_s_type_and_the_others_are_counted():
    definitions = [
        attachment("field_cp", "7. 控制计划  (版本确认）"),
        attachment("field_design", "1. 设计记录"),
        attachment("field_pfd", "5. 过程流程图"),
        attachment("field_tests", "10.2  材料、性能试验结果"),
        attachment("field_empty", "16. 检查辅具清单"),
        attachment("field_report", "PPAP 审核报告", field_alias="ppap_reports"),
        attachment("field_old", "旧附件", is_obsoleted=True),
        {"field_key": "field_note", "field_name": "备注", "field_type_key": "text"},
    ]
    values = {
        "field_cp": [file("u1", "CP-A.xlsx"), file("u2", "CP-B.xlsx")],
        "field_design": [file("u3", "drawing.pdf")],
        "field_pfd": None,
        "field_tests": [file("u4", "tests.pdf")],
        "field_empty": [],
        "field_report": [file("u7", "report.pdf")],
        "field_old": [file("u8", "old.pdf")],
        "field_note": "text",
    }
    bound = {
        "field_pfd": {"type_code": "T09", "reference": False},
        "field_cp": {"type_code": "T11", "reference": False},
        "field_design": {"type_code": "图纸", "reference": True},
        # Bound once, no longer an attachment field of the type: not read, and not among the fields it still has.
        "field_gone": {"type_code": "T17", "reference": False},
        "field_note": {"type_code": "E05", "reference": False},
    }
    adapter, sent = client(work_item_answers(values, definitions))
    package = adapter.work_item_files(OWNER, ITEM, bound, scope=WORK_ITEM_SCOPE)
    assert package["name"] == "测试资料审核" and package["ended"] is False
    assert package["bound_field_keys"] == ["field_pfd", "field_cp", "field_design"]
    assert not package["audit_fields_available"]
    assert package["files"] == [
        {
            "uid": "u1",
            "name": "CP-A.xlsx",
            "size": "1024",
            "content_type": "application/pdf",
            "field_key": "field_cp",
            "field_name": "7. 控制计划  (版本确认）",
            "type_code": "T11",
            "reference": False,
        },
        {
            "uid": "u2",
            "name": "CP-B.xlsx",
            "size": "1024",
            "content_type": "application/pdf",
            "field_key": "field_cp",
            "field_name": "7. 控制计划  (版本确认）",
            "type_code": "T11",
            "reference": False,
        },
        {"uid": "u3", "name": "drawing.pdf", "size": "1024", "content_type": "application/pdf", "field_key": "field_design", "field_name": "1. 设计记录", "type_code": "图纸", "reference": True},
    ]
    # Count the other active input fields with files.
    assert {row["field_key"]: row["count"] for row in package["others"]} == {"field_tests": 1, "field_report": 1}
    # Nothing was downloaded: one read of the work item, one of the type's fields.
    assert sorted(request.url.path for request in sent) == ["/open_api/space/field/all", "/open_api/space/work_item/story/query"]
    only_reference_missing = {"field_cp": bound["field_cp"], "field_gone": {"type_code": "图纸", "reference": True}}
    assert adapter.work_item_files(OWNER, ITEM, only_reference_missing, scope=WORK_ITEM_SCOPE)["audit_fields_available"]
    # Nothing bound: nothing read, every attachment field with files counted.
    unbound = adapter.work_item_files(OWNER, ITEM, {}, scope=WORK_ITEM_SCOPE)
    assert (unbound["files"], unbound["bound_field_keys"]) == ([], []) and [other["field_key"] for other in unbound["others"]] == ["field_cp", "field_design", "field_tests", "field_report"]


def test_a_hidden_reference_is_distinct_from_a_visible_empty_field():
    definitions = [attachment("cp", "控制计划"), attachment("drawing", "图纸")]
    bound = {"cp": {"type_code": "T11", "reference": False}, "drawing": {"type_code": "图纸", "reference": True}}
    files = {"cp": [file("cp1", "CP.xlsx")]}
    for values, visible in ((files, {"cp"}), ({**files, "drawing": []}, {"cp", "drawing"})):
        adapter, _ = client(work_item_answers(values, definitions))
        package = adapter.work_item_files(OWNER, ITEM, bound, scope=WORK_ITEM_SCOPE)
        assert package["audit_fields_available"]
        assert set(package["bound_field_keys"]) == visible


def test_only_the_selected_node_supplies_files_counts_visibility_and_refresh_keys():
    scope = {"kind": "node", "template_id": "71", "node_id": "state_1"}
    bound = {"field_cp": {"type_code": "T11", "reference": False}}
    definitions = [attachment("field_cp", "控制计划"), attachment("extra", "附件"), attachment("other", "其他节点")]
    fields = [{"field_key": "field_cp", "field_value": [file("inside", "控制计划.xlsx")]}, {"field_key": "extra", "field_value": [file("extra-file", "备注.pdf")]}]
    other = [{"field_key": "field_cp", "field_value": [file("outside", "控制计划.xlsx")]}, {"field_key": "other", "field_value": [{"name": "不完整的范围外文件"}]}]
    nodes = [{"id": "state_2", "name": "资料", "fields": other}, {"id": "state_1", "name": "资料", "fields": fields}]
    row = {"id": 42, "template_id": 71, "fields": other, "workflow_infos": {"workflow_nodes": nodes}}

    def reply(request):
        if request.url.path == "/open_api/space/field/all":
            return httpx.Response(200, json={"data": definitions})
        assert json.loads(request.content)["expand"]["need_workflow"]
        return httpx.Response(200, json={"data": [row]})

    adapter, _sent = client(reply)
    read = adapter.work_item_files(OWNER, ITEM, bound, scope=scope)
    assert [f["uid"] for f in read["files"]] == ["inside"]
    assert {f["field_key"] for f in read["others"]} == {"extra"}
    assert read["visible_sources"] == {("field_cp", "inside"), ("extra", "extra-file")}
    assert set(read["bound_field_keys"]) == {"field_cp"}
    assert set(read["watch_field_keys"]) == {"field_cp", "extra"}
    nodes[1]["fields"] = []
    empty = adapter.work_item_files(OWNER, ITEM, bound, scope=scope)
    assert empty["files"] == [] and not empty["audit_fields_available"]
    for unavailable in ({**row, "template_id": 72}, {**row, "workflow_infos": {}}, {**row, "workflow_infos": {"workflow_nodes": nodes[:1]}}):
        with pytest.raises(MeegoError):
            adapter.work_item_files(OWNER, ITEM, bound, scope=scope, row=unavailable)


def test_a_work_item_the_person_cannot_see_is_not_read():
    adapter, _sent = client(lambda request: httpx.Response(200, json={"data": []}))
    with pytest.raises(MeegoError) as raised:
        adapter.work_item_files(OWNER, ITEM, {"field_cp": {"type_code": "T11", "reference": False}}, scope=WORK_ITEM_SCOPE)
    assert (raised.value.code, raised.value.refusal) == ("meego_work_item_not_found", "permission")


def test_a_conclusion_can_be_set_and_cleared_in_the_persons_name():
    adapter, sent = client(lambda request: httpx.Response(200, json={"err_code": 0, "data": {}}))
    adapter.set_field(OWNER, ITEM, "field_conclusion", ("符合", "yes"), "key-1")
    request = sent[-1]
    assert (request.method, request.url.path, request.headers["X-IDEM-UUID"], request.headers["X-User-Key"]) == ("PUT", "/open_api/space/work_item/story/42", "key-1", OWNER)
    assert json.loads(request.content) == {"update_fields": [{"field_key": "field_conclusion", "field_value": {"label": "符合", "value": "yes"}}]}
    adapter.set_field(OWNER, ITEM, "field_conclusion", None, "key-2")
    assert json.loads(sent[-1].content) == {"update_fields": [{"field_key": "field_conclusion", "field_value": None}]}
    assert sent[-1].headers["X-IDEM-UUID"] == "key-2"


def test_a_field_the_person_may_not_edit_refuses_the_write():
    adapter, _sent = client(lambda request: refused(403, 10001, "No right to edit", 'Unable to edit "PPAP 审核结论" (field_conclusion)'))
    with pytest.raises(MeegoError) as raised:
        adapter.set_field(OWNER, ITEM, "field_conclusion", None, "key")
    assert (raised.value.refusal, raised.value.unknown) == ("permission", False)


def test_attachment_and_opinion_values_are_read_back_as_feishu_project_holds_them():
    values = {"field_files": [file("u1", "控制计划.xlsx")], "field_opinion": {"doc_text": "第 2 轮意见"}, "field_other": "x"}
    adapter, sent = client(work_item_answers(values, []))
    read = adapter.field_values(OWNER, ITEM, ["field_files", "field_opinion", "field_missing"])
    assert json.loads(sent[-1].content) == {"work_item_ids": [42], "fields": ["field_files", "field_opinion", "field_missing"]}
    assert read == {"field_files": [file("u1", "控制计划.xlsx")], "field_opinion": {"doc_text": "第 2 轮意见"}, "field_missing": None}
