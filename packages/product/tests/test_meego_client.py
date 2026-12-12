"""The Feishu Project client against the answers the platform gave on the demo space (2026-12-11): what a work item holds
in the fields a space bound, where its nodes stand, and how a node operation and a field write end."""

import json
from datetime import datetime, timezone

import httpx
import pytest
from product.meego import MeegoClient, MeegoError, named_fields, node, personal_signature, successors, work_item
from product.settings import Settings

ITEM = work_item("space", "aqp", "7207296709")
OWNER = "7700000000000000001"


def client(reply) -> tuple[MeegoClient, list[httpx.Request]]:
    """A client whose every call but the plugin token goes to ``reply``; the requests it sent are kept."""
    sent: list[httpx.Request] = []

    def transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/open_api/authen/plugin_token":
            return httpx.Response(200, json={"data": {"token": "p-token", "expire_time": 7200}, "error": {"code": 0}})
        sent.append(request)
        return reply(request)

    return MeegoClient(httpx.Client(transport=httpx.MockTransport(transport)), Settings(meego_plugin_id="MII_CLIENT", meego_plugin_secret="secret")), sent


def refused(status: int, code: int, outer: str, inner: str) -> httpx.Response:
    return httpx.Response(status, json={"err_code": code, "err_msg": outer, "err": {"code": code, "msg": inner, "log_id": "log"}})


# Node operations ----------------------------------------------------------------


def test_completing_and_rolling_back_a_node_send_one_request_as_the_person():
    adapter, sent = client(lambda request: httpx.Response(200, json={"data": {}, "err": {}, "err_msg": "", "err_code": 0}))
    assert adapter.operate_node(OWNER, ITEM, "state_12", "confirm", idempotency="key-1") == {}
    request = sent[-1]
    assert (request.method, request.url.path) == ("POST", "/open_api/space/workflow/aqp/7207296709/node/state_12/operate")
    assert json.loads(request.content) == {"action": "confirm"}
    assert (request.headers["X-User-Key"], request.headers["X-IDEM-UUID"], request.headers["X-Plugin-Token"]) == (OWNER, "key-1", "p-token")
    # A rollback carries its reason, and may empty PPAP's own field in the same call.
    adapter.operate_node(OWNER, ITEM, "state_12", "rollback", reason="尺寸报告缺第 3 页", fields=[{"field_key": "field_arvokf", "field_value": None}], idempotency="key-2")
    assert json.loads(sent[-1].content) == {"action": "rollback", "rollback_reason": "尺寸报告缺第 3 页", "fields": [{"field_key": "field_arvokf", "field_value": None}]}


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        (("state_12", "rollback"), "invalid_node_operation"),
        (("state_12", "finish"), "invalid_node_operation"),
        (("../state_12", "confirm"), "invalid_node_operation"),
    ],
)
def test_a_node_operation_that_cannot_be_meant_is_never_sent(arguments, error):
    adapter, sent = client(lambda request: httpx.Response(200, json={"err_code": 0}))
    with pytest.raises(ValueError, match=error):
        adapter.operate_node(OWNER, ITEM, *arguments, idempotency="key")
    with pytest.raises(ValueError, match="invalid_field_values"):
        adapter.operate_node(OWNER, ITEM, "state_12", "confirm", fields=[{"field_key": "field_x"}], idempotency="key")
    assert sent == []


@pytest.mark.parametrize(
    ("answer", "refusal", "named"),
    [
        # Seen on the demo space: transition conditions not met is HTTP 500 with Feishu Project's own code.
        (refused(500, 50006, "RPC Call Error", "Cannot complete the node as transition conditions are not met."), "conditions", ()),
        (refused(400, 20038, "Param missing", "测试必填(field_7zllh1) required"), "required", ({"field_key": "field_7zllh1", "name": "测试必填"},)),
        (refused(403, 10001, "No right to edit", 'Unable to edit "测试结论" (field_mlfsgk)'), "permission", ({"field_key": "field_mlfsgk", "name": "测试结论"},)),
        (refused(400, 20016, "Node Is Not Arrived", "Node Is Not Arrived, Could Not Be operated"), "node_state", ()),
        (refused(400, 20017, "Node Is Completed", "Node Is Completed, Could Not Be Completed , please refer to https://project.feishu.cn/b/helpcenter/1p8d7djs/5aueo3jr"), "node_state", ()),
        (refused(400, 20037, "Node Is not completed", "Node Is not completed, Could Not Be Rollback"), "node_state", ()),
        # Documented, not seen: no rights in the space, another plugin's interception, a confirmation already given.
        (refused(401, 10301, "Check Token Perm Failed", "Check Token Perm Failed"), "permission", ()),
        (refused(400, 20090, "Your request has been Intercept", "Your request has been intercepted."), "intercepted", ()),
        (refused(500, 50006, "task has been finished", "Task has been finished"), "node_state", ()),
        (refused(500, 50006, "RPC Call Error", "No right to edit"), "permission", ()),
        # Anything else Feishu Project answers with its own code is a refusal too, told by that code.
        (refused(400, 20007, "Workitem is abort", "Unable to operate on terminated work items"), "other", ()),
        (refused(500, 1000051234, "RPC Call Error", "something else"), "other", ()),
        (httpx.Response(200, json={"err_code": 20038, "err_msg": "Milestone due time is required"}), "required", ()),
    ],
)
def test_a_node_operation_feishu_project_refuses_is_a_refusal_told_by_kind_never_an_unknown_outcome(answer, refusal, named):
    adapter, sent = client(lambda request: answer)
    with pytest.raises(MeegoError) as raised:
        adapter.operate_node(OWNER, ITEM, "state_12", "confirm", idempotency="key")
    error = raised.value
    assert (error.code, error.unknown, error.refusal, error.fields) == ("meego_node_failed", False, refusal, named)
    assert error.platform == json.loads(answer.content)["err_code"] and len(sent) == 1


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500, json={"message": "internal"}),
        httpx.Response(500, json={"err_code": 0, "err_msg": ""}),
        httpx.Response(502, text="<html>Bad Gateway</html>"),
        httpx.Response(504, json=["timeout"]),
        httpx.ReadTimeout("no answer in time"),
    ],
)
def test_a_node_operation_without_an_answer_of_feishu_project_s_own_is_unknown(answer):
    def reply(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer

    adapter, sent = client(reply)
    with pytest.raises(MeegoError) as raised:
        adapter.operate_node(OWNER, ITEM, "state_12", "confirm", idempotency="key")
    assert (raised.value.unknown, raised.value.refusal, raised.value.fields) == (True, None, ()) and len(sent) == 1


def test_a_node_operation_never_sent_or_turned_away_before_feishu_project_is_neither_refused_nor_unknown():
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable")

    for reply in (unreachable, lambda request: httpx.Response(429, json={"err_code": 10429}), lambda request: httpx.Response(401, json={"message": "unauthorized"})):
        adapter, _sent = client(reply)
        with pytest.raises(MeegoError) as raised:
            adapter.operate_node(OWNER, ITEM, "state_12", "confirm", idempotency="key")
        assert (raised.value.unknown, raised.value.refusal) == (False, None)


def test_only_a_node_operation_reads_a_coded_5xx_as_a_refusal():
    # Any other write answered 5xx may have happened: it stays unknown and is read back.
    adapter, _sent = client(lambda request: refused(500, 50006, "RPC Call Error", "whatever"))
    with pytest.raises(MeegoError) as raised:
        adapter.set_fields(OWNER, ITEM, [{"field_key": "field_x", "field_value": "v"}], "key")
    assert (raised.value.unknown, raised.value.refusal) == (True, None)


@pytest.mark.parametrize(
    ("message", "named"),
    [
        ("测试必填(field_7zllh1) required", [("field_7zllh1", "测试必填")]),
        ('Unable to edit "测试结论" (field_mlfsgk)', [("field_mlfsgk", "测试结论")]),
        ('Unable to edit "" (field_5dfb03)', [("field_5dfb03", "")]),
        # A name with brackets of its own, half or full width, stays whole.
        ("8. 测量系统分析(确认结果）(field_72abff) required", [("field_72abff", "8. 测量系统分析(确认结果）")]),
        ("5. 采购件追溯性评审清单(field_6c9914) required", [("field_6c9914", "5. 采购件追溯性评审清单")]),
        ("MSA(GRR)(field_aaaaaa) required", [("field_aaaaaa", "MSA(GRR)")]),
        ("名称(name) required", [("name", "名称")]),
        ("甲(field_a) required, 乙(field_b) required", [("field_a", "甲"), ("field_b", "乙")]),
        ("Cannot complete the node as transition conditions are not met.", []),
        ("", []),
    ],
)
def test_the_fields_a_refusal_names_are_kept_by_key_and_name(message, named):
    assert [(field["field_key"], field["name"]) for field in named_fields(message)] == named


# Files ---------------------------------------------------------------------------


def file(uid: str, name: str) -> dict:
    return {"uid": uid, "name": name, "size": 1024, "type": "application/pdf", "url": "https://signed.example/" + uid}


def work_item_answers(values: dict[str, object], definitions: list[dict]):
    """A fake of 获取工作项详情 and 获取字段信息 for ``ITEM``: each field's value, and the type's definitions."""

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/open_api/space/field/all":
            return httpx.Response(200, json={"data": definitions})
        assert request.url.path == "/open_api/space/work_item/aqp/query"
        asked = json.loads(request.content)
        fields = [
            {"field_key": key, "field_alias": "", "field_type_key": next((d["field_type_key"] for d in definitions if d["field_key"] == key), "text"), "field_value": value}
            for key, value in values.items()
        ]
        if "fields" in asked:
            fields = [field for field in fields if field["field_key"] in asked["fields"]]
        return httpx.Response(200, json={"data": [{"id": int(ITEM.work_item_id), "name": "DEMO-0001 示例阀体 PPAP", "work_item_status": {"state_key": "state_d"}, "fields": fields}]})

    return reply


def attachment(key: str, name: str, **more) -> dict:
    return {"field_key": key, "field_name": name, "field_type_key": "multi_file", "field_alias": "", **more}


@pytest.mark.parametrize("invalid", [[file("u1", "CP.xlsx"), {"name": "第二份.xlsx"}], [{"uid": "u2"}], {"uid": "u1"}])
def test_an_incomplete_bound_attachment_response_cannot_stand_for_a_smaller_submission(invalid):
    adapter, _ = client(work_item_answers({"field_cp": invalid}, [attachment("field_cp", "控制计划")]))
    with pytest.raises(MeegoError) as raised:
        adapter.work_item_files(OWNER, ITEM, {"field_cp": {"type_code": "T11", "reference": False}})
    assert raised.value.code == "meego_work_item_failed"


def test_only_the_bound_fields_are_read_each_file_as_its_field_s_type_and_the_others_are_counted():
    definitions = [
        attachment("field_cp", "7. 控制计划  (版本确认）"),
        attachment("field_design", "1. 设计记录"),
        attachment("field_pfd", "5. 过程流程图"),
        attachment("field_tests", "10.2  材料、性能试验结果"),
        attachment("field_empty", "16. 检查辅具清单"),
        attachment("field_legacy", "PPAP 资料", field_alias="ppap_files"),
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
        "field_legacy": [file("u5", "package.zip"), file("u6", "more.pdf")],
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
    package = adapter.work_item_files(OWNER, ITEM, bound)
    assert package["name"] == "DEMO-0001 示例阀体 PPAP" and package["ended"] is False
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
    # Unbound attachment fields with files are only counted: the field earlier versions read counts, PPAP's own and
    # fields out of use do not, nor an empty one.
    assert package["others"] == [{"field_key": "field_tests", "name": "10.2  材料、性能试验结果", "count": 1}, {"field_key": "field_legacy", "name": "PPAP 资料", "count": 2}]
    # Nothing was downloaded: one read of the work item, one of the type's fields.
    assert sorted(request.url.path for request in sent) == ["/open_api/space/field/all", "/open_api/space/work_item/aqp/query"]
    only_reference_missing = {"field_cp": bound["field_cp"], "field_gone": {"type_code": "图纸", "reference": True}}
    assert adapter.work_item_files(OWNER, ITEM, only_reference_missing)["audit_fields_available"]
    # Nothing bound: nothing read, every attachment field with files counted.
    unbound = adapter.work_item_files(OWNER, ITEM, {})
    assert (unbound["files"], unbound["bound_field_keys"]) == ([], []) and [other["field_key"] for other in unbound["others"]] == ["field_cp", "field_design", "field_tests", "field_legacy"]


def test_a_work_item_the_person_cannot_see_is_not_read():
    adapter, _sent = client(lambda request: httpx.Response(200, json={"data": []}))
    with pytest.raises(MeegoError) as raised:
        adapter.work_item_files(OWNER, ITEM, {"field_cp": {"type_code": "T11", "reference": False}})
    assert (raised.value.code, raised.value.refusal) == ("meego_work_item_not_found", "permission")


# Workflow ------------------------------------------------------------------------

# 获取工作流详情 as the showroom answered it (showroom-map §12 H2), form fields and schedules left out: a node not started
# yet carries its owners; a connection has only its two state keys.
FLOW = {
    "workflow_nodes": [
        {
            "id": "started",
            "state_key": "started",
            "name": "开始",
            "status": 3,
            "owner_usage_mode": 1,
            "actual_begin_time": "2026-12-11T08:38:06.169Z",
            "actual_finish_time": "2026-12-11T08:38:06.184Z",
        },
        {
            "id": "state_20",
            "state_key": "state_20",
            "name": "PPAP递交等级确认",
            "status": 3,
            "owners": [OWNER],
            "owner_roles": ["role_b20e88"],
            "role_assignee": [{"role": "role_b20e88", "owners": [OWNER], "exist": True}],
            "actual_begin_time": "2026-12-11T08:38:06.184Z",
            "actual_finish_time": "2026-12-11T08:38:08.677Z",
        },
        {
            "id": "state_12",
            "state_key": "state_12",
            "name": "PPAP资料递交(供应商）",
            "status": 2,
            "owners": [OWNER, "7700000000000000002"],
            "owner_roles": ["role_b20e88", "role_801eff"],
            "role_assignee": [{"role": "role_b20e88", "owners": [OWNER], "exist": True}, {"role": "role_801eff", "owners": ["7700000000000000002"], "exist": True}],
            "actual_begin_time": "2026-12-11T08:38:08.694Z",
            "actual_finish_time": "",
        },
        {
            "id": "state_35",
            "state_key": "state_35",
            "name": "PPAP资料评审（UAES)",
            "status": 1,
            "owners": [OWNER],
            "owner_roles": ["role_b20e88"],
            "owner_usage_mode": 2,
            "role_assignee": [{"role": "role_b20e88", "name": "", "owners": [OWNER]}],
            "actual_begin_time": "",
            "actual_finish_time": "",
        },
        {"id": "state_13", "state_key": "state_13", "name": "PPAP 特定要求确认(UAES)", "status": 2, "owners": [OWNER], "actual_begin_time": "2026-12-11T08:38:08.694Z", "actual_finish_time": ""},
        {"id": "state_47", "state_key": "state_47", "name": "PPAP/QG3评审会", "status": 1, "owners": [], "actual_begin_time": "", "actual_finish_time": ""},
    ],
    "connections": [
        {"source_state_key": "started", "target_state_key": "state_20"},
        {"source_state_key": "state_20", "target_state_key": "state_12"},
        {"source_state_key": "state_20", "target_state_key": "state_13"},
        {"source_state_key": "state_12", "target_state_key": "state_35"},
        {"source_state_key": "state_35", "target_state_key": "state_47"},
        {"source_state_key": "state_13", "target_state_key": "state_47"},
    ],
    "template_id": 11633961,
    "version": 14,
}


def flow_of(data: object) -> dict | None:
    adapter, sent = client(lambda request: httpx.Response(200, json={"data": data, "err_code": 0}))
    flow = adapter.workflow(OWNER, ITEM)
    assert (sent[-1].url.path, json.loads(sent[-1].content)) == ("/open_api/space/work_item/aqp/7207296709/workflow/query", {"flow_type": 0})
    return flow


def test_the_workflow_tells_each_node_s_state_owners_and_times_and_how_the_nodes_connect():
    flow = flow_of(FLOW)
    assert flow is not None
    assert [(row["key"], row["state"]) for row in flow["nodes"]] == [
        ("started", "done"),
        ("state_20", "done"),
        ("state_12", "ongoing"),
        ("state_35", "unreached"),
        ("state_13", "ongoing"),
        ("state_47", "unreached"),
    ]
    handin, review = node(flow, "state_12"), node(flow, "state_35")
    assert handin == {
        "id": "state_12",
        "key": "state_12",
        "name": "PPAP资料递交(供应商）",
        "state": "ongoing",
        "owners": [OWNER, "7700000000000000002"],
        "began_at": datetime(2026, 12, 11, 8, 38, 8, 694000, tzinfo=timezone.utc),
        "finished_at": None,
    }
    # The review node has not started and already says who owns it.
    assert review is not None and (review["state"], review["owners"], review["began_at"], review["finished_at"]) == ("unreached", [OWNER], None, None)
    assert node(flow, "state_20")["finished_at"] == datetime(2026, 12, 11, 8, 38, 8, 677000, tzinfo=timezone.utc)
    assert node(flow, "started")["owners"] == []
    assert flow["connections"][:3] == [("started", "state_20"), ("state_20", "state_12"), ("state_20", "state_13")]
    assert successors(flow, "state_12") == ["state_35"] and successors(flow, "state_20") == ["state_12", "state_13"] and successors(flow, "state_47") == []
    # No such node, or nothing to look for.
    assert node(flow, "state_99") is None and node(flow, None) is None and node(None, "state_12") is None and successors(None, "state_12") is None


def test_personal_confirmation_requires_one_current_reviewer_and_a_time_within_the_decided_visit():
    # The native sample reports milliseconds. Its personal signature precedes the whole node's finish by 15 ms.
    began = datetime.fromisoformat("2026-12-11T20:13:39.593+00:00")
    finished = datetime.fromisoformat("2026-12-11T20:18:49.357+00:00")
    person = {"owner": OWNER, "status": 1, "checked_time": 1797020329342}
    step = {"owners": [OWNER], "began_at": began, "finished_at": finished, "sub_status": [person]}
    expected = {"state": "observed", "at": "2026-12-11T20:18:49.342000+00:00"}
    assert personal_signature(step, OWNER, began) == personal_signature(step, OWNER, began, expected) == expected
    assert personal_signature(step, OWNER, finished) == {"state": "unverified"}
    for entries in ([person, person], [{"owner": "peer", "status": 1, "checked_time": person["checked_time"]}], [{**person, "checked_time": 0}], [{**person, "checked_time": 1797020329358}]):
        assert personal_signature({**step, "sub_status": entries}, OWNER, began) == {"state": "unverified"}
    unsigned = {**step, "sub_status": [{**person, "status": 0, "checked_time": 0}]}
    assert personal_signature(unsigned, OWNER, began) == {"state": "pending"}
    assert personal_signature(unsigned, OWNER, began, expected) == {"state": "unverified"}
    assert personal_signature({**step, "owners": []}, OWNER, began, expected) == {"state": "unverified"}


def test_a_node_is_found_by_its_id_or_its_state_key_only_when_one_node_answers_to_it():
    nodes = [
        {"id": "7001", "state_key": "handin", "name": "递交", "status": 3, "owners": [OWNER]},
        {"id": "7002", "state_key": "review", "name": "评审", "status": 2, "owners": [OWNER]},
        # Another node whose id reads like the first one's state key.
        {"id": "handin", "state_key": "other", "name": "其他", "status": 1},
    ]
    flow = flow_of({"workflow_nodes": nodes, "connections": [{"source_state_key": "handin", "target_state_key": "review"}]})
    assert node(flow, "7002")["key"] == "review" and node(flow, "review")["id"] == "7002" and node(flow, "7001")["key"] == "handin"
    assert node(flow, "handin") is None


@pytest.mark.parametrize("connections", [None, "none", [{"source_state_key": "started"}], [["started", "state_20"]]])
def test_a_workflow_whose_connections_do_not_read_still_tells_its_nodes(connections):
    flow = flow_of({key: value for key, value in {**FLOW, "connections": connections}.items() if value is not None})
    assert flow is not None and node(flow, "state_12")["state"] == "ongoing"
    assert flow["connections"] is None and successors(flow, "state_12") is None


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        {"workflow_nodes": []},
        {"state_flow_nodes": [{"id": "s1"}], "connections": []},
        {"workflow_nodes": [{"id": "state_12", "state_key": "state_12", "status": 4}]},
        {"workflow_nodes": [{"id": "state_12", "status": 2}]},
        {"workflow_nodes": ["state_12"]},
    ],
)
def test_a_workflow_that_does_not_read_as_documented_is_not_told_at_all(data):
    assert flow_of(data) is None


def test_a_workflow_the_person_cannot_read_holds_nothing_up():
    def timed_out(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no answer in time")

    for reply in (lambda request: refused(403, 10001, "No Permission", "No Permission"), lambda request: httpx.Response(500, json={}), timed_out):
        adapter, _sent = client(reply)
        assert adapter.workflow(OWNER, ITEM) is None


# Field writes -----------------------------------------------------------------------


def test_several_fields_are_written_in_one_call_each_in_its_own_format():
    adapter, sent = client(lambda request: httpx.Response(200, json={"err_code": 0, "data": {}}))
    values = [
        {"field_key": "field_582bde", "field_value": {"label": "条件认可", "value": "36r701vca"}},
        {"field_key": "field_062fa9", "field_value": 1799337600000},
        {"field_key": "field_note", "field_value": "供应商原因"},
        # An attachment field is emptied with null.
        {"field_key": "field_93ca98", "field_value": None},
    ]
    adapter.set_fields(OWNER, ITEM, values, "key-1")
    request = sent[-1]
    assert (request.method, request.url.path, request.headers["X-IDEM-UUID"], request.headers["X-User-Key"]) == ("PUT", "/open_api/space/work_item/aqp/7207296709", "key-1", OWNER)
    assert json.loads(request.content) == {"update_fields": values}
    # A single select is one of them: an option as (label, id), or emptied.
    adapter.set_field(OWNER, ITEM, "field_arvokf", ("符合", "tps3jsji1"), "key-2")
    assert json.loads(sent[-1].content) == {"update_fields": [{"field_key": "field_arvokf", "field_value": {"label": "符合", "value": "tps3jsji1"}}]}
    adapter.set_field(OWNER, ITEM, "field_arvokf", None, "key-3")
    assert json.loads(sent[-1].content) == {"update_fields": [{"field_key": "field_arvokf", "field_value": None}]} and sent[-1].headers["X-IDEM-UUID"] == "key-3"
    with pytest.raises(ValueError, match="invalid_field_values"):
        adapter.set_fields(OWNER, ITEM, [{"field_key": "", "field_value": 1}], "key-4")
    assert len(sent) == 3


def test_a_field_the_person_may_not_edit_refuses_the_write_and_is_named():
    adapter, _sent = client(lambda request: refused(403, 10001, "No right to edit", 'Unable to edit "认可状态" (field_582bde)'))
    with pytest.raises(MeegoError) as raised:
        adapter.set_fields(OWNER, ITEM, [{"field_key": "field_582bde", "field_value": None}], "key")
    assert (raised.value.refusal, raised.value.unknown, raised.value.fields) == ("permission", False, ({"field_key": "field_582bde", "name": "认可状态"},))


def test_fields_are_read_back_as_feishu_project_holds_them():
    values = {"field_582bde": {"label": "条件认可", "value": "36r701vca"}, "field_062fa9": 1799337600000, "field_93ca98": [file("u1", "条件认可清单.xlsx")], "field_other": "x"}
    definitions = [
        attachment("field_93ca98", "条件认可清单"),
        {"field_key": "field_582bde", "field_name": "认可状态", "field_type_key": "radio"},
        {"field_key": "field_062fa9", "field_name": "条件认可截止日期", "field_type_key": "date"},
    ]
    adapter, sent = client(work_item_answers(values, definitions))
    read = adapter.field_values(OWNER, ITEM, ["field_582bde", "field_062fa9", "field_93ca98", "field_163cbe"])
    assert json.loads(sent[-1].content) == {"work_item_ids": [7207296709], "fields": ["field_582bde", "field_062fa9", "field_93ca98", "field_163cbe"]}
    assert read == {"field_582bde": {"label": "条件认可", "value": "36r701vca"}, "field_062fa9": 1799337600000, "field_93ca98": [file("u1", "条件认可清单.xlsx")], "field_163cbe": None}


def test_a_file_is_uploaded_to_one_attachment_field_as_the_person():
    adapter, sent = client(lambda request: httpx.Response(200, json={"err_code": 0, "data": {}}))
    adapter.upload_file(OWNER, ITEM, "field_93ca98", "条件认可清单.xlsx", b"workbook-bytes", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    request = sent[-1]
    assert (request.method, request.url.path, request.headers["X-User-Key"]) == ("POST", "/open_api/space/work_item/aqp/7207296709/file/upload", OWNER)
    assert request.headers["Content-Type"].startswith("multipart/form-data") and "X-IDEM-UUID" not in request.headers
    body = request.content
    assert b'name="field_key"' in body and b"field_93ca98" in body and b'name="file"' in body and b"workbook-bytes" in body
    # A locked field refuses it; no answer in time leaves it unknown, to be settled by reading the field.
    adapter, _sent = client(lambda request: refused(403, 10001, "No Permission", "No Permission"))
    with pytest.raises(MeegoError) as raised:
        adapter.upload_file(OWNER, ITEM, "field_93ca98", "a.xlsx", b"x", "application/octet-stream")
    assert (raised.value.refusal, raised.value.unknown) == ("permission", False)

    def timed_out(request: httpx.Request) -> httpx.Response:
        raise httpx.WriteTimeout("no answer in time")

    adapter, _sent = client(timed_out)
    with pytest.raises(MeegoError) as raised:
        adapter.upload_file(OWNER, ITEM, "field_93ca98", "a.xlsx", b"x", "application/octet-stream")
    assert (raised.value.code, raised.value.unknown) == ("meego_upload_failed", True)
