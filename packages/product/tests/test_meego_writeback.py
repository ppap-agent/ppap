"""What the server writes to a work item for one round, step by step, against a fake Feishu Project work item."""

import json
import re
from types import SimpleNamespace

import httpx
import pytest
from product.meego import MeegoClient, MeegoError, WorkItemRef, work_item, work_item_url
from product.meego_fields import CHECKS, CONCLUSION_OPTIONS
from product.meego_writeback import (
    DONE,
    RELEASE_LABEL,
    Steps,
    checks_marks,
    comment_marks,
    comment_text,
    conclusion_option,
    legacy_mark,
    materials_text,
    mention,
    open_mark,
    open_text,
    opinion_marks,
    run,
    step_id,
)
from product.opinion_sheet import build_opinion
from product.settings import Settings
from product.store.task_view import round_file_audits

ROUND = "929f35fe-38ba-4e01-a2ae-fe5c1f2cf51b"
ITEM = work_item("A", "story", "42")
OPTIONS = [{"label": label, "value": str(701 + index), "is_disabled": 2} for index, label in enumerate(CONCLUSION_OPTIONS)]
IDS = {option["label"]: option["value"] for option in OPTIONS}
DEFINITIONS = [
    {"field_key": "f_files", "field_alias": "ppap_files", "field_name": "PPAP 资料", "field_type_key": "multi_file"},
    {"field_key": "f_conclusion", "field_alias": "ppap_conclusion", "field_name": "PPAP 审核结论", "field_type_key": "select", "options": OPTIONS},
    {"field_key": "f_opinion", "field_alias": "ppap_opinion", "field_name": "PPAP 审核意见", "field_type_key": "multi_text"},
    # Left from an earlier version: never written.
    {"field_key": "f_sheet", "field_alias": "ppap_opinion_sheet", "field_name": "PPAP 意见表", "field_type_key": "multi_file"},
]


class WorkItem:
    """Work item 42 as Feishu Project keeps it. Each write is in a person's name; Feishu Project may refuse that person,
    lose its reply after the write landed (``lose``) or lose the write itself (``drop``)."""

    def __init__(self, definitions=DEFINITIONS):
        self.definitions = definitions
        self.values: dict = {}
        self.comments: list[str] = []
        self.writes: list[tuple[str, str]] = []
        self.refuse: dict[str, set[str]] = {}
        self.lose: set[str] = set()
        self.drop: set[str] = set()
        self.keys: dict[str, set[str]] = {}
        # 「PPAP 资料」 as it holds now, by attachment uid.
        self.materials: list[str] = ["a1"]

    def _write(self, user_key: str, what: str, key: str) -> bool:
        if what in self.refuse.get(user_key, set()) or "*" in self.refuse.get(user_key, set()):
            raise MeegoError("meego_access_denied")
        self.keys.setdefault(what, set()).add(key)
        if what in self.drop:
            raise MeegoError("meego_unavailable", unknown=True)
        self.writes.append((user_key, what))
        return what in self.lose

    def standard_field(self, user_key, item, standard):
        return standard.resolve(self.definitions)[0]

    def field_option(self, user_key, item, key):
        return self.values.get(key)

    def set_field(self, user_key, item, key, option, idempotency):
        lost = self._write(user_key, "conclusion", idempotency)
        self.values[key] = option[1] if option else None
        if lost:
            raise MeegoError("meego_unavailable", unknown=True)

    def field_text(self, user_key, item, key):
        return self.values.get(key) or ""

    def field_markdown(self, user_key, item, key):
        return self.values.get(key) or ""

    def work_item_files(self, user_key, item):
        return {"files": [{"uid": uid, "name": uid + ".xlsx"} for uid in self.materials]}

    def set_markdown(self, user_key, item, key, markdown, idempotency):
        lost = self._write(user_key, "checks" if key == "f_checks" else "opinion", idempotency)
        self.values[key] = markdown
        if lost:
            raise MeegoError("meego_unavailable", unknown=True)

    def comment_texts(self, user_key, item):
        yield from reversed(self.comments)

    def add_comment(self, user_key, item, markdown, idempotency):
        lost = self._write(user_key, "comment", idempotency)
        self.comments.append(markdown)
        if lost:
            raise MeegoError("meego_unavailable", unknown=True)
        return "c1"

    def user(self, user_key):
        return {"name": "供应商甲", "email": "a@example.com"}


def result_steps(host: WorkItem, opinion, number: int, receipts: dict, baseline):
    """The result writeback's steps in order, as the API runs them."""
    steps = Steps(host, ITEM, ROUND, "result")

    incomplete = opinion.conclusion == "INCOMPLETE"

    def comment(user_key):
        case = "incomplete" if incomplete else "result"
        body = comment_text(number, mention("sup", "供应商甲", "a@example.com"), case, opinion.counts["supplier"])
        return steps.comment(user_key, body, comment_marks(number))

    def conclude(user_key):
        return steps.withhold(user_key, baseline) if incomplete else steps.conclusion(user_key, opinion.conclusion, baseline)

    return [
        ("opinion", lambda user_key: steps.text(user_key, opinion.markdown, opinion_marks(number))),
        ("conclusion", conclude),
        ("comment", comment),
    ]


def frozen_round(execution="completed", findings=()):
    rules = [{"id": "CP:1", "category": "类别", "rule_to_check": "须写明件号"}]
    inputs = [{"role": "target", "file_version_id": "plan", "rule": {"id": "rule-plan", "title": "控制计划要求", "body": {"kind": "engine", "type": "控制计划", "rules": rules}}}]
    return {"id": ROUND, "execution": execution, "result_attempt": 1, "failure": None, "coverage": {}, "findings": list(findings), "inputs": inputs}


def opinion_of(round, number=2):
    files = [{"file": {"id": "plan", "original_filename": "控制计划.xlsx"}, "selection": "selected", "removal_reason": None, "match": {"state": "matched", "document_type": "控制计划"}}]
    audits = round_file_audits(round, {"plan"}, for_report=True)
    return build_opinion(number=number, customer="UAES", required_types=[], audits=audits, files=files, round_inputs=round["inputs"], execution=round["execution"])


def remembering() -> tuple[dict, object]:
    """What the open writeback keeps of the field as the round began: recorded the first time, then given back."""
    noted: dict = {}

    def before(current):
        noted.setdefault("before", current)
        return noted["before"]

    return noted, before


def test_open_clears_the_conclusion_and_a_person_s_later_value_is_kept_by_the_result():
    host = WorkItem()
    host.values["f_conclusion"] = IDS["不符合"]
    remembered, before = remembering()
    opened = Steps(host, ITEM, ROUND, "open")
    assert opened.clear("approver", before) == {"state": "written"} and host.values["f_conclusion"] is None
    assert opened.text("approver", open_text(2), [open_mark(2)]) == {"state": "written"}
    assert host.values["f_opinion"] == "**PPAP 第 2 轮审核中**\n" and remembered == {"before": IDS["不符合"]}
    # While the round runs an SQE lets the work item pass.
    host.values["f_conclusion"] = IDS[RELEASE_LABEL]
    kept = Steps(host, ITEM, ROUND, "result").conclusion("approver", "NG", lambda current: None)
    assert kept == {"state": "kept", "label": RELEASE_LABEL} and host.values["f_conclusion"] == IDS[RELEASE_LABEL]
    # PPAP itself never writes 人工放行.
    assert all(conclusion_option(IDS, conclusion)[0] != RELEASE_LABEL for conclusion in ("PASS", "NG", "UNKNOWN"))


def test_a_clear_taken_up_again_leaves_what_a_person_set_since_the_round_began():
    host = WorkItem()
    host.values["f_conclusion"] = IDS["不符合"]
    host.refuse = {"approver": {"conclusion"}}
    remembered, before = remembering()
    with pytest.raises(MeegoError):
        Steps(host, ITEM, ROUND, "open").clear("approver", before)
    assert remembered == {"before": IDS["不符合"]}
    # Before it is tried again an SQE sets 人工放行 for this round: it stays.
    host.refuse, host.values["f_conclusion"] = {}, IDS[RELEASE_LABEL]
    assert Steps(host, ITEM, ROUND, "open").clear("approver", before) == {"state": "kept", "label": RELEASE_LABEL}
    assert host.values["f_conclusion"] == IDS[RELEASE_LABEL] and host.writes == []
    # Still what the round began with: cleared as usual.
    host.values["f_conclusion"] = IDS["不符合"]
    assert Steps(host, ITEM, ROUND, "open").clear("approver", before) == {"state": "written"} and host.values["f_conclusion"] is None


def test_feishu_project_not_answering_stops_the_writeback_without_trying_other_writers():
    host = WorkItem()
    receipts: dict = {}

    def unreachable(user_key):
        host.writes.append((user_key, "tried"))
        raise MeegoError("meego_unavailable")

    outcome = run([("opinion", unreachable)], ["approver", "admin"], receipts, lambda done: None)
    assert outcome == {"state": "unavailable", "reason": "meego_unavailable", "step": "opinion"}
    assert host.writes == [("approver", "tried")] and receipts == {}


def test_without_an_open_clear_the_value_found_first_stands_for_the_round_s_start():
    host = WorkItem()
    host.values["f_conclusion"] = IDS["不符合"]
    noted: dict = {}

    def baseline(current):
        noted.setdefault("baseline", current)
        return noted["baseline"]

    steps = Steps(host, ITEM, ROUND, "result")
    assert steps.conclusion("approver", "PASS", baseline) == {"state": "written", "label": "符合"} and host.values["f_conclusion"] == IDS["符合"]
    assert steps.conclusion("approver", "PASS", baseline) == {"state": "unchanged", "label": "符合"}
    assert noted == {"baseline": IDS["不符合"]}
    # An empty field is noted too, so a value a person sets later is not mistaken for the round's start.
    host, noted = WorkItem(), {}
    Steps(host, ITEM, ROUND, "result").conclusion("approver", "NG", baseline)
    assert noted == {"baseline": None}


def test_the_round_s_comment_is_posted_once_and_a_lost_reply_is_read_back():
    host = WorkItem()
    host.lose = {"comment"}
    steps = Steps(host, ITEM, ROUND, "result")
    first = comment_text(2, "@供应商甲", "result", 3)
    assert steps.comment("approver", first, comment_marks(2)) == {"state": "written"}
    # Read again, a comment of the round in any wording is the one: it is not posted again however the round now reads.
    assert steps.comment("admin", comment_text(2, "@供应商甲", "changed"), comment_marks(2)) == {"state": "unchanged"}
    assert host.comments == [first]
    # A comment written before the comment became one line is still found by what it ended with.
    host = WorkItem()
    host.comments = [f"@供应商甲 第 2 轮：需修改 1 处。\n| 1 | 件号栏为空 |\n由 PPAP 写回。（{legacy_mark(2)}）\n"]
    assert Steps(host, ITEM, ROUND, "result").comment("approver", first, comment_marks(2)) == {"state": "unchanged"}
    # Another round's comment is not this one's.
    host.comments = [comment_text(12, "@供应商甲", "result", 1), comment_text(1, "@供应商甲", "incomplete")]
    assert Steps(host, ITEM, ROUND, "result").comment("approver", first, comment_marks(2)) == {"state": "written"}
    # A comment whose write was lost and is not found stays unknown: it is never sent again blindly.
    host = WorkItem()
    host.drop = {"comment"}
    receipts: dict = {}
    steps = [("comment", lambda user_key: Steps(host, ITEM, ROUND, "result").comment(user_key, "x", comment_marks(2)))]
    outcome = run(steps, ["approver", "admin"], receipts, lambda saved: None)
    assert outcome == {"state": "unknown", "reason": "meego_writeback_unknown", "step": "comment"} and receipts["comment"]["state"] == "unknown"
    assert host.comments == [] and len(host.keys["comment"]) == 1


def test_the_comment_is_one_line_that_mentions_the_submitter_and_points_to_the_opinion():
    note = mention("7012345678901234567", "张三>", "zs@example.com")
    data = json.loads(note.split("<!-- mention:", 1)[1].removesuffix(" -->"))
    assert note.startswith("@张三＞<!-- mention:") and data == {"id": "7012345678901234567", "cn_name": "张三>", "en_name": "张三>", "email": "zs@example.com", "blockType": "AT_USER_BLOCK"}
    # People name themselves: a name never becomes a link, a mention, a hidden comment or a heading.
    for name in ("[点此](https://evil.example)", "<!-- x -->", "@所有人", "www.evil.example", "**粗体**"):
        shown = mention("7012345678901234567", name, "").split("<!-- mention:", 1)[0]
        assert not re.search(r"[\[\]<>@*]|://|www\.", shown.removeprefix("@")), shown
    assert [comment_text(2, "@甲", case, fixes) for case, fixes in (("result", 3), ("result", 0), ("changed", 0), ("incomplete", 0), ("later", 3))] == [
        "@甲 第 2 轮：需修改 3 处，逐条见交资料节点里的「PPAP 预审」，全文见「PPAP 审核意见」",
        "@甲 第 2 轮：无需修改，详见「PPAP 审核意见」",
        "@甲 第 2 轮：资料在审核期间改过，请重新提交预审",
        "@甲 第 2 轮没有审完，请重新提交预审",
        "第 2 轮已结束，之后已有新的一轮，以「PPAP 审核意见」为准",
    ]
    for case in ("result", "changed", "incomplete", "later"):
        text = comment_text(2, "@甲", case, 1)
        assert "\n" not in text and any(mark in text for mark in comment_marks(2)) and not any(mark in text for mark in comment_marks(12))


def test_each_step_is_written_by_the_first_writer_feishu_project_lets_write_it():
    host = WorkItem()
    host.refuse = {"approver": {"*"}, "admin1": {"comment"}}
    opinion = opinion_of(frozen_round(findings=[]))
    receipts: dict = {}
    saved = []
    outcome = run(result_steps(host, opinion, 2, receipts, lambda current: None), ["approver", "admin1", "admin2"], receipts, lambda done: saved.append(dict(done)))
    assert outcome == {"state": "written", "reason": None}
    assert {name: receipt["by"] for name, receipt in receipts.items()} == {"opinion": "admin1", "conclusion": "admin1", "comment": "admin2"}
    assert [writer for writer, _ in host.writes] == ["admin1", "admin1", "admin2"] and len(saved) == 3
    # Taken up again, nothing is sent twice.
    assert run(result_steps(host, opinion, 2, receipts, lambda current: None), ["approver"], receipts, lambda done: None)["state"] == "written"
    assert len(host.writes) == 3


def test_when_nobody_can_write_a_step_the_rest_waits_and_a_later_writer_finishes_only_what_is_left():
    host = WorkItem()
    host.refuse = {"approver": {"conclusion"}}
    opinion = opinion_of(frozen_round(findings=[]))
    receipts: dict = {}
    waiting = run(result_steps(host, opinion, 2, receipts, lambda current: None), ["approver"], receipts, lambda done: None)
    assert waiting == {"state": "waiting_writer", "reason": "no_writer", "step": "conclusion", "partial": True}
    assert set(receipts) == {"opinion"} and host.comments == []
    # A space administrator opens the approval plan and is tried first.
    assert run(result_steps(host, opinion, 2, receipts, lambda current: None), ["admin", "approver"], receipts, lambda done: None)["state"] == "written"
    assert [what for writer, what in host.writes if writer == "admin"] == ["conclusion", "comment"]
    assert all(receipts[name]["state"] in DONE for name in ("opinion", "conclusion", "comment"))


def test_a_round_that_did_not_run_to_its_end_writes_no_conclusion_and_asks_for_a_new_submission():
    round = frozen_round("failed")
    round["failure"] = {"code": "execution_failed", "message": "审核执行失败。"}
    opinion = opinion_of(round)
    assert opinion.conclusion == "INCOMPLETE"
    host = WorkItem()
    # What the field held as the round began is not taken for this round's.
    host.values["f_conclusion"] = IDS["符合"]
    receipts: dict = {}
    assert run(result_steps(host, opinion, 2, receipts, lambda current: IDS["符合"]), ["approver"], receipts, lambda done: None)["state"] == "written"
    assert host.values["f_conclusion"] is None and receipts["conclusion"]["state"] == "withheld"
    assert host.values["f_opinion"] == "**PPAP 第 2 轮没有审完，请重新提交预审**\n\n没有审完的文件：控制计划.xlsx。\n"
    (comment,) = host.comments
    assert comment.startswith("@供应商甲<!-- mention:") and comment.endswith(" --> 第 2 轮没有审完，请重新提交预审")
    # Read again, the opinion is the one: nothing is written twice.
    assert Steps(host, ITEM, ROUND, "result").text("admin", opinion.markdown, opinion_marks(2)) == {"state": "unchanged"}


def test_a_space_without_a_ppap_field_skips_that_step_only():
    host = WorkItem([definition for definition in DEFINITIONS if definition["field_alias"] != "ppap_conclusion"])
    opinion = opinion_of(frozen_round(findings=[]))
    receipts: dict = {}
    assert run(result_steps(host, opinion, 1, receipts, lambda current: None), ["approver"], receipts, lambda done: None)["state"] == "written"
    assert (receipts["opinion"]["state"], receipts["conclusion"]["state"], receipts["comment"]["state"]) == ("written", "not_configured", "written")
    # A field of an earlier version is left as it is.
    assert [what for _, what in host.writes] == ["opinion", "comment"] and "f_sheet" not in host.values


def test_an_unknown_conclusion_finds_the_new_option_or_a_space_s_older_option_name():
    assert conclusion_option({"符合": "a", "不符合": "b", "待审核": "c"}, "UNKNOWN") == ("待审核", "c")
    assert conclusion_option({"符合": "a", "不符合": "b", "尚有未确定项": "old"}, "UNKNOWN") == ("尚有未确定项", "old")
    assert conclusion_option({"尚有未确定项": "old"}, "NG") is None


def test_work_item_references_reject_paths_and_open_at_their_address():
    assert WorkItemRef.parse("proj_1/story/42").work_item_id == "42"
    for bad in ("proj/story", "proj/story/abc", "../x/story/1", "proj/sto ry/1"):
        with pytest.raises(ValueError):
            WorkItemRef.parse(bad)
    settings = SimpleNamespace(meego_base_url="https://project.feishu.cn/")
    assert work_item_url(settings, work_item("6afa8c695111c30e59b3bd22", "story", "7170181153")) == "https://project.feishu.cn/6afa8c695111c30e59b3bd22/story/detail/7170181153"


@pytest.mark.parametrize(
    ("code", "message", "refusal"),
    [
        # /b/helpcenter/1p8d7djs/5aueo3jr and 更新工作项 (/b/helpcenter/1p8d7djs/3e73r2k5): these say the person may not.
        (10001, "No Permission", "permission"),
        (10301, "Check Token Perm Failed", "permission"),
        (10404, "No Project Permission", "permission"),
        (50006, "No right to edit", "permission"),
        # These refuse the request itself: whoever sends it again gets the same answer.
        (50006, "WorkItemValue Limit Exceeded", "request"),
        (30009, "Field Not Found", "request"),
        (20006, "Invalid Param", "request"),
        (30005, "WorkItem Not Found", "request"),
    ],
)
def test_feishu_project_s_refusals_tell_no_permission_from_a_refused_request(code, message, refusal):
    client = MeegoClient(httpx.Client(), Settings())
    with pytest.raises(MeegoError) as raised:
        client._json(httpx.Response(200, json={"err_code": code, "err_msg": message, "err": {}}), "field_update")
    assert (raised.value.refusal, raised.value.platform) == (refusal, code)
    # Too many requests is neither: it is tried again later as the same person.
    with pytest.raises(MeegoError) as raised:
        client._json(httpx.Response(429, json={"err_code": 10429}), "field_update")
    assert raised.value.code == "meego_unavailable" and raised.value.refusal is None


def test_a_plugin_token_feishu_project_no_longer_takes_or_its_credentials_refused_are_tried_again_not_failed():
    """Neither says anything about the request or anyone's rights: what needed the token is tried again later."""
    calls: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/open_api/authen/plugin_token":
            if len([path for path in calls if path == request.url.path]) > 2:
                return httpx.Response(200, json={"data": {}, "error": {"code": 10022, "msg": "plugin secret is wrong"}})
            return httpx.Response(200, json={"data": {"token": f"token-{len(calls)}", "expire_time": 7200}, "error": {"code": 0}})
        if request.headers.get("X-Plugin-Token") == "token-1":
            return httpx.Response(403, json={"err_code": 10211, "err_msg": "Token Info Is Invalid", "err": {}})
        # A gateway's refusal without Feishu Project's own code.
        return httpx.Response(401, json={"message": "unauthorized"})

    MeegoClient._tokens.clear()
    client = MeegoClient(httpx.Client(transport=httpx.MockTransport(reply)), Settings(meego_plugin_id="MII_TOKEN", meego_plugin_secret="secret"))

    def read() -> dict:
        return run([("materials", lambda user_key: Steps(client, ITEM, ROUND, "materials").materials(user_key, None))], ["approver", "admin"], {}, lambda done: None)

    try:
        # The token it no longer takes is dropped, so the next call fetches another.
        assert read()["state"] == "unavailable" and MeegoClient._tokens == {}
        # A refusal without Feishu Project's own code.
        assert read()["state"] == "unavailable"
        # The plugin's secret refused.
        MeegoClient._tokens.clear()
        assert read()["state"] == "unavailable"
        assert calls.count("/open_api/authen/plugin_token") == 3
        with pytest.raises(MeegoError) as raised:
            client.plugin_token()
        assert (raised.value.code, raised.value.refusal) == ("meego_plugin_token_failed", None)
    finally:
        MeegoClient._tokens.clear()


def test_a_refused_request_stops_the_writeback_as_failed_with_a_plain_reason_and_tries_no_other_writer():
    tried: list[str] = []

    def too_long(user_key):
        tried.append(user_key)
        raise MeegoError("meego_field_update_failed", refusal="request", platform=50006)

    receipts: dict = {}
    outcome = run([("opinion", too_long), ("comment", lambda user_key: {"state": "written"})], ["approver", "admin"], receipts, lambda done: None)
    assert outcome == {"state": "failed", "reason": "meego_field_update_failed", "step": "opinion", "message": "写入「PPAP 审核意见」时，内容超过了飞书项目的长度上限。"}
    assert tried == ["approver"] and receipts == {}
    # A code PPAP has no words for still reads plainly, and never shows the code.
    outcome = run([("comment", lambda user_key: (_ for _ in ()).throw(MeegoError("meego_comment_failed", refusal="request", platform=99999)))], ["approver"], {}, lambda done: None)
    assert outcome["message"] == "添加评论时，飞书项目没有收下这次写入。" and "99999" not in outcome["message"]


def test_the_idempotency_key_of_a_write_names_its_writer():
    assert step_id(ROUND, "result", "comment", "approver") == step_id(ROUND, "result", "comment", "approver")
    assert step_id(ROUND, "result", "comment", "approver") != step_id(ROUND, "result", "comment", "admin")
    host = WorkItem()
    host.lose = {"comment"}
    steps = Steps(host, ITEM, ROUND, "result")
    steps.comment("approver", "第 2 轮\n", comment_marks(2))
    host.comments.clear()
    steps.comment("admin", "第 2 轮\n", comment_marks(2))
    assert host.keys["comment"] == {step_id(ROUND, "result", "comment", "approver"), step_id(ROUND, "result", "comment", "admin")}


def test_materials_that_changed_after_the_round_are_read_again_and_clear_what_speaks_for_the_old_files():
    host = WorkItem()
    steps = Steps(host, ITEM, ROUND, "materials")
    assert steps.materials("admin", frozenset({"a1"})) == {"state": "checked", "changed": False, "uids": ["a1"]}
    # Not known what the round audited: nothing is taken for changed.
    assert steps.materials("admin", None)["changed"] is False
    host.materials = ["a1", "a2"]
    assert steps.materials("admin", frozenset({"a1"})) == {"state": "checked", "changed": True, "uids": ["a1", "a2"]}
    assert "checked" not in DONE
    # 人工放行 too is cleared: it was given for the files as they were.
    host.values["f_conclusion"] = IDS[RELEASE_LABEL]
    assert steps.release("admin", "v2") == {"state": "written"} and host.values["f_conclusion"] is None
    assert steps.release("admin", "v2") == {"state": "unchanged"}
    # The opinion opens by saying so; all it said stays, its title too.
    opinion = "**PPAP 第 1 轮意见 · 需修改 1 处（1 个文件）**\n\n**控制计划.xlsx**\n\n1）件号栏为空 → 按依据条款修改后重新提交。\n"
    host.values["f_opinion"] = opinion
    assert steps.notice("admin", 1, "v2") == {"state": "written"}
    assert host.values["f_opinion"] == "**资料在第 1 轮之后改过，需要重新提交预审**\n\n" + opinion and materials_text(1) == "资料在第 1 轮之后改过，需要重新提交预审"
    assert steps.notice("admin", 1, "v2") == {"state": "unchanged"}
    # Read again, the round's opinion still carries its mark.
    assert Steps(host, ITEM, ROUND, "result").text("admin", "x", opinion_marks(1)) == {"state": "unchanged"}


def test_a_result_for_changed_materials_writes_no_conclusion_and_leaves_one_a_person_set():
    host = WorkItem()
    steps = Steps(host, ITEM, ROUND, "result")
    assert steps.withhold("approver", lambda current: None) == {"state": "withheld"} and host.writes == []
    # What the field held as the round began is not taken for this round's.
    host.values["f_conclusion"] = IDS["不符合"]
    assert steps.withhold("approver", lambda current: IDS["不符合"]) == {"state": "withheld"} and host.values["f_conclusion"] is None
    host.values["f_conclusion"] = IDS[RELEASE_LABEL]
    assert steps.withhold("approver", lambda current: None) == {"state": "kept", "label": RELEASE_LABEL} and host.values["f_conclusion"] == IDS[RELEASE_LABEL]
    assert "withheld" in DONE


def test_what_the_sqe_checks_has_its_own_field_written_and_read_back_by_its_own_marks():
    checks_field = {"field_key": "f_checks", "field_alias": "ppap_checks", "field_name": "PPAP 核对项", "field_type_key": "multi_text"}
    host = WorkItem([*DEFINITIONS, checks_field])
    unable = {"item_key": "plan:rule:CP:1", "item": "须写明件号", "status": "UNABLE", "suggestions": "件号看不清", "review": None}
    semantic = {"rule_version_id": "rule-plan", "clause_id": "CP:1", "rule_text": "须写明件号", "sources": [], "diagnostic_schema_version": "1"}
    unable["locator"] = {"file_version_id": "plan", "rule_item_id": "CP:1", "semantic": semantic}
    round = frozen_round(findings=[unable])
    round["coverage"] = {"rule_items": [{"file_version_id": "plan", "id": "CP:1", "coverage": "executed", "item_key": "plan:rule:CP:1"}]}
    opinion = opinion_of(round)
    assert opinion.conclusion == "UNKNOWN" and opinion.markdown.endswith("另有 1 项由 SQE 在审批时核对。\n")
    assert opinion.checks_markdown.startswith("**第 2 轮有 1 项要在审批时核对，逐项结论写在完成意见里。**\n\n2-S1）控制计划（控制计划.xlsx）：")

    # Under way, it says so as 「PPAP 审核意见」 does; then the round's own text replaces it, read back by its marks.
    opened = Steps(host, ITEM, ROUND, "open")
    assert opened.text("approver", open_text(2), [open_mark(2)], CHECKS, "checks") == {"state": "written"} and host.values["f_checks"] == "**PPAP 第 2 轮审核中**\n"
    result = Steps(host, ITEM, ROUND, "result")
    assert result.text("approver", opinion.checks_markdown, checks_marks(2), CHECKS, "checks") == {"state": "written"}
    assert host.values["f_checks"] == opinion.checks_markdown and result.text("admin", opinion.checks_markdown, checks_marks(2), CHECKS, "checks") == {"state": "unchanged"}
    # A later round's text is not taken for this one's, nor a round that did not run to its end for another's.
    assert not any(mark in opinion.checks_markdown for mark in checks_marks(12)) and not any(mark in "**第 2 轮没有要 SQE 核对的项。**" for mark in checks_marks(1))
    assert {what for _, what in host.writes} == {"checks"} and host.keys["checks"].isdisjoint(host.keys.get("opinion", set()))
    # The materials change: it opens with the same line as 「PPAP 审核意见」, all it said stays.
    assert Steps(host, ITEM, ROUND, "materials").notice("admin", 2, "v2", CHECKS, "checks_notice") == {"state": "written"}
    assert host.values["f_checks"] == "**资料在第 2 轮之后改过，需要重新提交预审**\n\n" + opinion.checks_markdown
    # A space that has no such field yet skips the step.
    assert Steps(WorkItem(), ITEM, ROUND, "result").text("approver", opinion.checks_markdown, checks_marks(2), CHECKS, "checks") == {"state": "not_configured"}
