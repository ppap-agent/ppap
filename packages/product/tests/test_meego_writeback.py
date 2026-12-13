"""What the server writes to a work item for one round, step by step, against a fake Feishu Project work item."""

import json
import re
from datetime import datetime, timezone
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
    handed_marks,
    handed_text,
    held_marks,
    held_text,
    legacy_mark,
    mention,
    node_refusal_text,
    open_text,
    refusal_of,
    returned_marks,
    returned_text,
    run,
    seen_key,
    step_id,
    void_comment,
    void_marks,
    void_text,
)
from product.opinion_sheet import build_opinion
from product.settings import Settings
from product.store.task_view import round_file_audits

ROUND = "929f35fe-38ba-4e01-a2ae-fe5c1f2cf51b"
ITEM = work_item("A", "story", "42")
OPTIONS = [{"label": label, "value": str(701 + index), "is_disabled": 2} for index, label in enumerate(CONCLUSION_OPTIONS)]
IDS = {option["label"]: option["value"] for option in OPTIONS}
# What the space binds: one attachment field audited as a document type, one only compared against.
BOUND = {"f_plan": {"type_code": "T11", "reference": False}, "f_drawing": {"type_code": "图纸", "reference": True}}
DEFINITIONS = [
    {"field_key": "f_plan", "field_name": "7. 控制计划", "field_type_key": "multi_file"},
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
        # Writes Feishu Project answers as done and does not take.
        self.ignore: set[str] = set()
        self.keys: dict[str, set[str]] = {}
        # What the bound fields hold now: (field key, attachment uid).
        self.materials: list[tuple[str, str]] = [("f_plan", "a1")]
        # The flow's nodes by state key, as Feishu Project keeps them, and how it answers a node operation: "refuse"
        # (an error to raise), "lose" (done, the reply lost) or "drop" (not done, no reply).
        self.nodes: dict[str, dict] = {}
        self.node_answer: object = None
        # Bound fields the work item type no longer has.
        self.gone: set[str] = set()
        self.unreadable = False

    def _write(self, user_key: str, what: str, key: str) -> bool:
        if what in self.refuse.get(user_key, set()) or "*" in self.refuse.get(user_key, set()):
            raise MeegoError("meego_access_denied")
        self.keys.setdefault(what, set()).add(key)
        if what in self.drop:
            raise MeegoError("meego_unavailable", unknown=True)
        self.writes.append((user_key, what))
        return what in self.lose

    def field_catalog(self, user_key, project_key, type_key):
        return self.definitions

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
        return (self.values.get(key) or "").replace("**", "")

    def field_markdown(self, user_key, item, key):
        return self.values.get(key) or ""

    def work_item_files(self, user_key, item, bound):
        files = [{"uid": uid, "name": uid + ".xlsx", "field_key": key, "reference": bool(bound[key]["reference"])} for key, uid in self.materials if key in bound]
        return {"files": files, "bound_field_keys": [key for key in bound if key not in self.gone]}

    def workflow(self, user_key, item):
        if self.unreadable:
            return None
        from product.settings import MeegoReviewPath

        nodes = [{"id": "id-" + key, "key": key, "name": key, "owners": [], "began_at": None, "finished_at": None, **row} for key, row in self.nodes.items()]
        if "review" not in self.nodes:
            nodes.append({"id": "id-review", "key": "review", "state": "unreached", "owners": ["sqe"]})
        return {
            "nodes": nodes,
            "connections": [("handin", "review")],
            "review_path": MeegoReviewPath(work_item_type_key="story", template_id=1, versions=frozenset({1}), handin="handin", review="review"),
        }

    def operate_node(self, user_key, item, node_key, action, *, reason=None, fields=None, idempotency):
        self.keys.setdefault("node", set()).add(idempotency)
        if isinstance(self.node_answer, MeegoError):
            raise self.node_answer
        if self.node_answer == "drop":
            raise MeegoError("meego_node_failed", unknown=True)
        self.writes.append((user_key, f"{action}:{node_key}"))
        for value in fields or ():
            self.values[value["field_key"]] = value["field_value"]
        if self.node_answer == "inert":
            # Answered for, and the node did not move.
            return {}
        moved = (
            {"state": "done", "finished_at": datetime(2026, 12, 11, 9, 30, tzinfo=timezone.utc)}
            if action == "confirm"
            else {"state": "ongoing", "began_at": datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)}
        )
        self.nodes[node_key].update(moved)
        if self.node_answer == "lose":
            raise MeegoError("meego_node_failed", unknown=True)
        return {}

    def field_values(self, user_key, item, field_keys):
        return {key: self.values.get(key) for key in field_keys}

    def set_fields(self, user_key, item, values, idempotency):
        lost = self._write(user_key, "fields", idempotency)
        self.sent = [dict(value) for value in values]
        if "fields" not in self.ignore:
            self.values.update({value["field_key"]: value["field_value"] for value in values})
        if lost:
            raise MeegoError("meego_unavailable", unknown=True)

    def upload_file(self, user_key, item, field_key, name, data, content_type):
        lost = self._write(user_key, "upload", name)
        self.values[field_key] = [*(self.values.get(field_key) or []), {"uid": f"u{len(self.writes)}", "name": name}]
        if lost:
            raise MeegoError("meego_upload_failed", unknown=True)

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
        ("opinion", lambda user_key: steps.text(user_key, opinion.markdown, number)),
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
    return build_opinion(number=number, customer="UAES", audits=audits, files=files, round_inputs=round["inputs"], execution=round["execution"])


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
    assert opened.text("approver", open_text(2), 2) == {"state": "written"}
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
        "@甲 第 2 轮：需修改 3 处，详见「PPAP 审核意见」",
        "@甲 第 2 轮：无需修改，详见「PPAP 审核意见」",
        "@甲 第 2 轮：文件在审核期间改过，请重新提交",
        "@甲 第 2 轮没有审完，请重新提交",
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
    assert host.values["f_opinion"] == "**PPAP 第 2 轮没有审完，请重新提交**\n\n没有审完的文件：控制计划.xlsx。\n"
    (comment,) = host.comments
    assert comment.startswith("@供应商甲<!-- mention:") and comment.endswith(" --> 第 2 轮没有审完，请重新提交")
    # Read again, the opinion is the one: nothing is written twice.
    assert Steps(host, ITEM, ROUND, "result").text("admin", opinion.markdown, 2) == {"state": "unchanged"}


def test_a_space_without_a_ppap_field_skips_that_step_only():
    host = WorkItem([definition for definition in DEFINITIONS if definition.get("field_alias") != "ppap_conclusion"])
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
        return run([("materials", lambda user_key: Steps(client, ITEM, ROUND, "materials").materials(user_key, None, BOUND))], ["approver", "admin"], {}, lambda done: None)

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
    # Two comments one person writes in one phase are two requests: each kind has its own key.
    host.comments.clear()
    told = Steps(host, ITEM, ROUND, "handin")
    told.comment("admin", "资料已递交\n", ("资料已递交",), "handed")
    host.comments.clear()
    told.comment("admin", "本节点还没完成\n", ("本节点还没完成",), "held")
    assert {step_id(ROUND, "handin", "comment", "admin", "handed"), step_id(ROUND, "handin", "comment", "admin", "held")} <= host.keys["comment"] and len(host.keys["comment"]) == 4


def test_files_that_changed_after_the_round_are_read_again_and_clear_what_speaks_for_the_old_files():
    host = WorkItem()
    steps = Steps(host, ITEM, ROUND, "materials")

    def kept(field: str, uid: str, kind: str, reference: bool = False) -> dict:
        return {"field_key": field, "field_name": field, "uid": uid, "name": uid + ".xlsx", "type_code": kind, "reference": reference}

    read = [kept("f_plan", "a1", "T11"), kept("f_drawing", "d0", "图纸", True)]
    host.materials = [("f_plan", "a1"), ("f_drawing", "d0")]
    assert steps.materials("admin", read, BOUND) == {"state": "checked", "changed": False, "files": [["f_plan", "a1"]]}
    # Not known what the round read: nothing is taken for changed.
    assert steps.materials("admin", None, BOUND)["changed"] is False
    # A file in a field the space did not bind is not read, so it changes nothing.
    host.materials = [("f_plan", "a1"), ("f_drawing", "d0"), ("f_other", "x9")]
    assert steps.materials("admin", read, BOUND)["changed"] is False
    # The conclusion speaks for the audited files alone: what is only compared against may be replaced, added or removed.
    for drawings in ([("f_drawing", "d1")], [("f_drawing", "d0"), ("f_drawing", "d2")], []):
        host.materials = [("f_plan", "a1"), *drawings]
        assert steps.materials("admin", read, BOUND) == {"state": "checked", "changed": False, "files": [["f_plan", "a1"]]}
    # An audited file added, removed, replaced, or moved to another field is a change.
    for audited in ([("f_plan", "a1"), ("f_plan", "a2")], [], [("f_plan", "a9")]):
        host.materials = audited
        assert steps.materials("admin", read, BOUND)["changed"] is True
    host.materials = [("f_drawing", "a1")]
    moved = steps.materials("admin", read, BOUND)
    assert moved["changed"] is True and seen_key(moved["files"]) != seen_key([["f_plan", "a1"]]) and seen_key([["b", "2"], ["a", "1"]]) == seen_key([["a", "1"], ["b", "2"]])
    assert "checked" not in DONE
    # What a field is for is what the round kept for it, whatever the space binds it to now: the fields the round
    # audited are read though the space no longer binds them, a field it compared against stays one, and a field the
    # round read nothing from counts as it is bound now.
    host.materials = [("f_plan", "a1"), ("f_drawing", "d5")]
    rebound = {"f_drawing": {"type_code": "T04", "reference": False}, "f_new": {"type_code": "T05", "reference": False}}
    assert steps.materials("admin", read, rebound)["changed"] is False
    host.materials = [("f_plan", "a1"), ("f_new", "n1")]
    assert steps.materials("admin", read, rebound) == {"state": "checked", "changed": True, "files": [["f_new", "n1"], ["f_plan", "a1"]]}
    # A field the work item type no longer has says nothing.
    host.materials, host.gone = [], {"f_plan"}
    assert steps.materials("admin", read, BOUND)["changed"] is False
    host.gone = set()
    # 人工放行 too is cleared: it was given for the files as they were.
    host.values["f_conclusion"] = IDS[RELEASE_LABEL]
    assert steps.release("admin", "v2") == {"state": "written"} and host.values["f_conclusion"] is None
    assert steps.release("admin", "v2") == {"state": "unchanged"}
    # The opinion opens by saying so; all it said stays, its title too.
    opinion = "**PPAP 第 1 轮意见 · 需修改 1 处（1 个文件）**\n\n**控制计划.xlsx**\n\n1）件号栏为空 → 按依据条款修改后重新提交。\n"
    host.values["f_opinion"] = opinion
    remembered = {}
    assert steps.notice("admin", 1, "v2", remember=remembered.setdefault) == {"state": "written"}
    assert host.values["f_opinion"] == "**文件在第 1 轮之后改过，需要重新提交**\n\n" + opinion and void_text(1, "materials") == "文件在第 1 轮之后改过，需要重新提交"
    assert steps.notice("admin", 1, "v2", remember=remembered.setdefault) == {"state": "unchanged"}
    # Read again, the round's opinion still carries its mark.
    assert Steps(host, ITEM, ROUND, "result").text("admin", opinion, 1) == {"state": "kept"}
    # A node under way again says so in its own words, in the fields and in the one comment.
    host = WorkItem()
    host.values["f_opinion"] = opinion
    assert Steps(host, ITEM, ROUND, "reopened").notice("admin", 1, "reopened", cause="reopened", remember={}.setdefault) == {"state": "written"}
    assert host.values["f_opinion"].startswith("**节点在第 1 轮之后被退回，需要重新提交**\n\n**PPAP 第 1 轮意见")
    assert [void_comment(1, "@甲", cause) for cause in ("materials", "reopened")] == ["@甲 文件在第 1 轮之后改过，需要重新提交", "@甲 节点在第 1 轮之后被退回，需要重新提交"]
    for cause in ("materials", "reopened"):
        text = void_comment(1, "@甲", cause)
        assert any(mark in text for mark in void_marks(1)) and not any(mark in text for mark in (*void_marks(12), *comment_marks(1)))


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
    assert opinion.conclusion == "UNKNOWN" and opinion.markdown.endswith("另有 1 项由 SQE 在评审节点逐项确认。\n")
    assert opinion.checks_markdown.startswith("**第 2 轮有 1 项待 SQE 判断，在评审节点的「PPAP 预审」控件里逐项表态。**\n\n2-S1）控制计划（控制计划.xlsx）：")

    # Under way, it says so as 「PPAP 审核意见」 does; then the round's own text replaces it, read back by its marks.
    opened = Steps(host, ITEM, ROUND, "open")
    assert opened.text("approver", open_text(2), 2, CHECKS, "checks") == {"state": "written"} and host.values["f_checks"] == "**PPAP 第 2 轮审核中**\n"
    result = Steps(host, ITEM, ROUND, "result")
    assert result.text("approver", opinion.checks_markdown, 2, CHECKS, "checks") == {"state": "written"}
    assert host.values["f_checks"] == opinion.checks_markdown and result.text("admin", opinion.checks_markdown, 2, CHECKS, "checks") == {"state": "unchanged"}
    # A later round's text is not taken for this one's, nor a round that did not run to its end for another's.
    assert not any(mark in opinion.checks_markdown for mark in checks_marks(12)) and not any(mark in "**第 2 轮没有要 SQE 核对的项。**" for mark in checks_marks(1))
    assert {what for _, what in host.writes} == {"checks"} and host.keys["checks"].isdisjoint(host.keys.get("opinion", set()))
    # The files change: it opens with the same line as 「PPAP 审核意见」, all it said stays.
    assert Steps(host, ITEM, ROUND, "materials").notice("admin", 2, "v2", CHECKS, "checks_notice", remember={}.setdefault) == {"state": "written"}
    assert host.values["f_checks"] == "**文件在第 2 轮之后改过，需要重新提交**\n\n" + opinion.checks_markdown
    # A space that has no such field yet skips the step.
    assert Steps(WorkItem(), ITEM, ROUND, "result").text("approver", opinion.checks_markdown, 2, CHECKS, "checks") == {"state": "not_configured"}


def test_a_node_already_where_it_should_be_is_not_asked_again_and_a_completed_one_gives_its_time():
    host = WorkItem()
    host.nodes = {"handin": {"state": "ongoing"}, "review": {"state": "unreached"}}
    steps = Steps(host, ITEM, ROUND, "result")
    assert steps.node("sup", "handin", "confirm") == {"state": "written", "at": "2026-12-11T09:30:00+00:00"}
    assert host.writes == [("sup", "confirm:handin")] and host.keys["node"] == {step_id(ROUND, "result", "confirm", "sup", "handin:")}
    # Asked again, by the host's node id too, the workflow is read first and nothing is sent.
    assert steps.node("sup", "id-handin", "confirm") == {"state": "unchanged", "at": "2026-12-11T09:30:00+00:00"}
    assert len(host.writes) == 1
    # Rolled back in the reviewer's name, with the reason and the conclusion cleared in the same call.
    host.values["f_conclusion"] = IDS["待审核"]
    review = Steps(host, ITEM, ROUND, "review")
    back = review.node("sqe", "handin", "rollback", reason="追溯说明缺批次号", fields=[{"field_key": "f_conclusion", "field_value": None}])
    assert back == {"state": "written", "at": "2026-12-11T10:00:00+00:00"} and host.values["f_conclusion"] is None and host.nodes["handin"]["state"] == "ongoing"
    assert review.node("sqe", "handin", "rollback", reason="追溯说明缺批次号")["state"] == "unchanged" and len(host.writes) == 2


def test_review_completion_needs_the_original_visit_before_and_after_the_operation(monkeypatch):
    host = WorkItem()

    original = datetime(2026, 12, 11, 9, tzinfo=timezone.utc)
    later = original.replace(hour=10)
    visit = (original.isoformat(), original.replace(minute=10))
    host.nodes = {"handin": {"state": "done"}, "review": {"state": "ongoing", "began_at": later, "owners": ["sqe"]}}
    steps = Steps(host, ITEM, ROUND, "review")
    receipt = steps.node("sqe", "review", "confirm", review_visit=visit, review_from="handin")
    assert receipt == {"state": "unverified", "command_sent": False, "observed_begin": later.isoformat(), "observed_state": "ongoing"}
    assert not host.writes

    original_read = host.workflow
    host.nodes["review"]["began_at"] = original

    def latest(*args):
        if host.writes:
            host.nodes["review"].update(began_at=later, finished_at=later)
        return original_read(*args)

    monkeypatch.setattr(host, "workflow", latest)
    receipt = steps.node("sqe", "review", "confirm", review_visit=visit, review_from="handin")
    assert receipt == {"state": "unverified", "command_sent": True, "observed_begin": later.isoformat(), "observed_state": "done"}
    assert host.writes == [("sqe", "confirm:review")]


def test_a_refused_node_is_told_with_its_reason_and_never_sent_again_or_as_someone_else():
    host = WorkItem()
    host.nodes = {"handin": {"state": "ongoing"}}
    named = [{"field_key": "field_7zllh1", "name": "2.1 工程更改附件"}]
    host.node_answer = MeegoError("meego_node_failed", refusal="required", platform=20038, fields=named)
    steps = Steps(host, ITEM, ROUND, "result")
    receipts: dict = {}
    outcome = run([("handin", lambda user_key: steps.node(user_key, "handin", "confirm")), ("comment", lambda user_key: {"state": "written"})], ["sup", "admin"], receipts, lambda done: None)
    # One person's node: the refusal stops here, nobody else is tried and what follows the node is not done.
    assert outcome == {"state": "refused", "reason": "required", "step": "handin"} and set(receipts) == {"handin"}
    assert receipts["handin"] == {"state": "refused", "reason": "required", "platform": 20038, "fields": named, "by": "sup"} and "refused" not in DONE
    assert len(host.keys["node"]) == 1 and host.writes == []
    assert refusal_of(receipts["handin"]) == {"code": "required", "fields": ["2.1 工程更改附件"]} and refusal_of({"state": "written"}) is None
    # The person fills the field and asks again: a new attempt is a new request, the same attempt the same one.
    host.node_answer = None
    assert steps.node("sup", "handin", "confirm", attempt="click-2")["state"] == "written"
    assert host.keys["node"] == {step_id(ROUND, "result", "confirm", "sup", "handin:"), step_id(ROUND, "result", "confirm", "sup", "handin:click-2")}
    # Every way Feishu Project turns a node down is an answer, the conditions answered with HTTP 500 too.
    for refusal in ("conditions", "permission", "intercepted"):
        host.nodes["handin"]["state"], host.node_answer = "ongoing", MeegoError("meego_node_failed", refusal=refusal, platform=50006)
        assert steps.node("sup", "handin", "confirm", attempt=refusal) == {"state": "refused", "reason": refusal, "platform": 50006, "fields": []}
    # A refusal that does not say where the node stands is settled by reading the workflow once more.
    host.node_answer = MeegoError("meego_node_failed", refusal="other", platform=20007)
    assert steps.node("sup", "handin", "confirm", attempt="x")["state"] == "refused"
    host.unreadable = True
    host.nodes["handin"]["state"] = "done"
    host.node_answer = MeegoError("meego_node_failed", refusal="node_state", platform=20017)
    attempts = set(host.keys["node"])
    with pytest.raises(MeegoError):
        steps.node("sup", "handin", "confirm", attempt="y")
    assert host.keys["node"] == attempts
    # Feishu Project not reached at all is no answer: raised, to be tried again later.
    host.unreadable, host.nodes["handin"]["state"], host.node_answer = False, "ongoing", MeegoError("meego_unavailable")
    with pytest.raises(MeegoError):
        steps.node("sup", "handin", "confirm")


def test_a_node_operation_whose_outcome_is_unknown_is_read_back_and_never_sent_blindly():
    host = WorkItem()
    host.nodes = {"handin": {"state": "ongoing"}}
    steps = Steps(host, ITEM, ROUND, "result")
    # The reply was lost after the node completed: read back, it is done.
    host.node_answer = "lose"
    assert steps.node("sup", "handin", "confirm") == {"state": "written", "at": "2026-12-11T09:30:00+00:00"}
    # Nothing came back and the node has not moved: unknown, and the writeback stops there.
    host.nodes["handin"] = {"state": "ongoing"}
    host.node_answer = "drop"
    receipts: dict = {}
    outcome = run([("handin", lambda user_key: steps.node(user_key, "handin", "confirm"))], ["sup"], receipts, lambda done: None)
    assert outcome == {"state": "unknown", "reason": "meego_writeback_unknown", "step": "handin"} and receipts["handin"]["state"] == "unknown"
    # Taken up again it reads the workflow first; still not done, the same request goes out under the same key.
    host.node_answer = None
    assert steps.node("sup", "handin", "confirm")["state"] == "written" and len(host.keys["node"]) == 1
    # Feishu Project answers that it did it, and the workflow read back does not show the node there: not known to
    # have happened, never taken for done.
    host.nodes["handin"] = {"state": "ongoing"}
    host.node_answer = "inert"
    assert steps.node("sup", "handin", "confirm", attempt="inert") == {"state": "unknown"}
    host.node_answer = None
    assert steps.node("sup", "handin", "confirm", attempt="inert")["state"] == "written"
    # Loss of access cannot authorize another command. A later read can still settle a completed one.
    attempts = set(host.keys["node"])
    host.unreadable = True
    with pytest.raises(MeegoError):
        steps.node("sup", "handin", "confirm", attempt="z")
    host.unreadable = False
    assert steps.node("sup", "handin", "confirm", attempt="z") == {"state": "unchanged", "at": "2026-12-11T09:30:00+00:00"}
    assert host.keys["node"] == attempts


def test_an_acknowledgement_without_field_readback_does_not_authorize_completion():
    class Delayed(WorkItem):
        unavailable = True

        def field_values(self, *args):
            if self.writes and self.unavailable:
                raise MeegoError("meego_unreadable")
            return super().field_values(*args)

    host = Delayed()
    steps = Steps(host, ITEM, ROUND, "review")
    wanted = [{"field_key": "f_approval", "field_value": "opt_2"}]
    assert steps.fields("sqe", wanted)["state"] == "unknown"
    host.unavailable = False
    assert steps.fields("sqe", wanted)["state"] == "unchanged"
    assert len(host.writes) == 1


def test_fields_that_already_hold_their_value_are_not_written():
    host = WorkItem()
    steps = Steps(host, ITEM, ROUND, "review")
    wanted = [
        {"field_key": "f_approval", "field_value": {"label": "条件认可", "value": "opt_2"}},
        {"field_key": "f_category", "field_value": "模具未放行"},
        {"field_key": "f_deadline", "field_value": 1799337600000},
    ]
    assert steps.fields("sqe", wanted) == {"state": "written"} and host.sent == wanted
    # Read back as Feishu Project returns them, every one holds its value: nothing is sent.
    host.values["f_approval"] = {"label": "条件认可", "value": "opt_2"}
    assert steps.fields("sqe", wanted) == {"state": "unchanged"} and len(host.writes) == 1
    # Only what differs is written, in one call; another content is another request.
    host.values["f_deadline"] = 1799424000000
    host.values["f_approval"] = "opt_2"
    assert steps.fields("sqe", wanted) == {"state": "written"} and host.sent == [wanted[2]] and len(host.keys["fields"]) == 2
    # Emptying a field is a write too, and an empty field is already empty.
    host.values["f_list"] = [{"uid": "u1", "name": "旧清单.xlsx"}]
    assert steps.fields("sqe", [{"field_key": "f_list", "field_value": None}, {"field_key": "f_note", "field_value": None}]) == {"state": "written"}
    assert host.sent == [{"field_key": "f_list", "field_value": None}] and host.values["f_list"] is None
    # A reply lost after the write landed is read back.
    host.lose = {"fields"}
    assert steps.fields("sqe", [{"field_key": "f_category", "field_value": "尺寸超差"}]) == {"state": "written"}
    # Answered as written and not there when read back: Feishu Project did not take it, and no one else's name would change that.
    host.lose, host.ignore = set(), {"fields"}
    outcome = run([("fields", lambda user_key: steps.fields(user_key, [{"field_key": "f_category", "field_value": "外观"}]))], ["sqe", "admin"], {}, lambda done: None)
    assert outcome == {"state": "failed", "reason": "meego_field_update_failed", "step": "fields", "message": "写入评审结果时，飞书项目没有收下这次写入。"}
    assert [writer for writer, what in host.writes if what == "fields"][-1] == "sqe"


def test_a_file_of_the_same_name_already_in_the_field_is_not_uploaded_again():
    host = WorkItem()
    steps = Steps(host, ITEM, ROUND, "review")
    name = "PPAP条件认可清单-第2轮.xlsx"
    assert steps.upload("sqe", "f_list", name, b"workbook") == {"state": "written"}
    assert steps.upload("sqe", "f_list", name, b"workbook") == {"state": "unchanged"} and [what for _, what in host.writes] == ["upload"]
    # Another round's list is another file, beside the first.
    assert steps.upload("sqe", "f_list", "PPAP条件认可清单-第3轮.xlsx", b"workbook") == {"state": "written"}
    assert [file["name"] for file in host.values["f_list"]] == [name, "PPAP条件认可清单-第3轮.xlsx"]
    # An upload has no idempotency key: a lost reply is settled by the same read, and one not found stays unknown.
    host = WorkItem()
    host.lose = {"upload"}
    assert Steps(host, ITEM, ROUND, "review").upload("sqe", "f_list", name, b"workbook") == {"state": "written"}
    host = WorkItem()
    host.drop = {"upload"}
    assert Steps(host, ITEM, ROUND, "review").upload("sqe", "f_list", name, b"workbook") == {"state": "unknown"} and host.values.get("f_list") is None


def test_the_comments_about_handing_in_say_who_does_what_next_in_plain_words():
    assert handed_text(2, "@评审甲 @评审乙", 3) == "@评审甲 @评审乙 第 2 轮资料已递交，有 3 项待 SQE 判断，请在评审节点的「PPAP 预审」控件里确认"
    # Nobody to mention, nothing to take a stance on: the round is still confirmed by a person.
    assert handed_text(2, "", 0) == "第 2 轮资料已递交，没有待 SQE 判断的项，请在评审节点的「PPAP 预审」控件里确认"
    assert held_text(2, "@甲", "required", ["2.1 工程更改附件", "3. 备注"]) == "@甲 第 2 轮预审已通过，节点还没完成：必填栏「2.1 工程更改附件」「3. 备注」还没填。处理好后可完成递交，不会重新审核"
    notice = held_text(2, "@甲", "permission")
    assert "@甲" in notice and "第 2 轮" in notice and "有权限的人" in notice and "「完成」" in notice
    for message in (returned_text(2, "@甲", 1, native=False), comment_text(2, "@甲", "result", 1, native=False)):
        assert "递交节点" in message and "PPAP 审核意见" not in message
    assert mention("u1", "", "", "评审人").startswith("@评审人<!-- mention:")
    # Each is found again by its own mark, and never taken for the round's result comment or another round's.
    texts = {handed_marks: handed_text(2, "@乙", 1), held_marks: held_text(2, "@甲", "conditions"), returned_marks: returned_text(2, "@甲", 2, native=True)}
    for marks, text in texts.items():
        assert "\n" not in text and any(mark in text for mark in marks(2)) and not any(mark in text for mark in (*marks(12), *comment_marks(2), *void_marks(2)))
        assert not any(mark in other for other_marks, other in texts.items() if other_marks is not marks for mark in marks(2))
    assert not any(mark in comment_text(2, "@甲", "result", 3) for marks in texts for mark in marks(2))
    # Why a node did not move, for whoever asked; a field's name is the space's own words and is never markup.
    assert [node_refusal_text(code) for code in ("required", "conditions", "node_state", "intercepted", "other", "unknown", None)] == [
        "有必填的栏还没填",
        "节点的流转条件还没满足",
        "节点现在的状态不能完成",
        "被空间的拦截规则挡下了",
        "飞书项目没有完成这个节点",
        "还没有确认节点是否已完成",
        "飞书项目没有完成这个节点",
    ]
    assert node_refusal_text("permission", ["认可状态"], "rollback") == "「认可状态」不能修改，节点没有退回" and node_refusal_text("permission", action="rollback") == "没有退回这个节点的权限"
    assert "[" not in node_refusal_text("required", ["[点此](https://evil.example)"])
    for text in (*texts.values(), void_text(1, "materials"), comment_text(2, "@甲", "incomplete")):
        assert not any(old in text for old in ("PPAP 资料", "提交预审", "应交文件"))


def test_a_return_updates_only_the_matching_native_record_and_recovers_a_lost_reply():
    host = WorkItem()
    steps = Steps(host, ITEM, ROUND, "review")
    words = "**第 2 轮资料被退回，共 1 项**"
    for current in ("", "PPAP 第 12 轮意见", "其他记录，包含 PPAP 第 2 轮意见"):
        host.values["f_opinion"] = current
        assert steps.returned_opinion("sqe", 2, words)["state"] == "kept"
        assert host.values["f_opinion"] == current
    host.values["f_opinion"] = "**PPAP 第 2 轮意见 · 无需修改**"
    host.lose.add("opinion")
    assert steps.returned_opinion("sqe", 2, words)["state"] == "written"
    assert steps.returned_opinion("sqe", 2, words)["state"] == "unchanged"
    assert host.writes == [("sqe", "opinion")]
    assert Steps(WorkItem([]), ITEM, ROUND, "review").returned_opinion("sqe", 2, words)["state"] == "not_configured"


def test_attachment_notes_match_only_unique_originals_and_resolve_cross_file_numbers():
    from product.meego_feedback import attachment_notes
    from product.opinion_sheet import Check, Group, Row, SeeAlso, Sheet

    files = [{"field_key": "plan", "name": "cp.xlsx"}, {"field_key": "flow", "name": "pf.xlsx"}, {"field_key": "plan", "name": "other.pdf"}]
    row = Row("2-1", "行 18", "未注明尺寸", "补足直径", "依据甲")
    second = Row("2-2", "第七页", "未注明来源", "补足名称", "依据乙")
    sheet = Sheet(
        (
            Group("first", "file", "控制计划", "cp.xlsx", (row,), 1),
            Group("also", "file", "流程图", "pf.xlsx", (SeeAlso("2-1", "first", "控制计划"),), 0),
            Group("other", "file", "补充文件", "other.pdf", (second,), 1),
        ),
        (Check("2-S1", None, None, "", "内部问题"),),
    )
    notes = attachment_notes(2, files, sheet=sheet)
    assert set(notes) == {"plan", "flow"}
    for note in notes.values():
        assert all(text in note for text in (row.number, row.location, row.problem, row.fix, row.basis))
        assert "内部问题" not in note
    assert "另见 2-1" in notes["flow"] and "2-2" not in notes["flow"]
    assert notes["plan"].index("cp.xlsx") < notes["plan"].index("2-1") < notes["plan"].index("other.pdf") < notes["plan"].index("2-2")
    for duplicate in ("plan", "other"):
        ambiguous = attachment_notes(2, [*files, {"field_key": duplicate, "name": "cp.xlsx"}], sheet=sheet)
        assert "cp.xlsx" not in ambiguous["plan"] and "2-1" not in ambiguous["plan"]
    assert not attachment_notes(2, None, sheet=sheet)


def test_attachment_notes_never_present_a_prefix_as_a_complete_instructions_list():
    from product.meego_feedback import attachment_notes

    files = [{"field_key": "plan", "name": "copy.pdf"}]
    items = [{"file": "copy.pdf", "words": "甲" * 35000}, {"file": "copy.pdf", "words": "尾条"}]
    notes = attachment_notes(2, files, returned=items)
    assert all(item["words"] in notes["plan"] for item in items)


def test_attachment_notes_need_a_unique_active_rich_text_destination():
    from product.meego_feedback import note_fields

    slot = {"field_key": "feedback", "field_alias": "ppap_fix_f_plan", "field_type_key": "multi_text"}
    assert note_fields(DEFINITIONS + [slot]) == {"f_plan": "feedback"}
    assert not note_fields(DEFINITIONS + [slot, dict(slot, field_key="second")])
    for change in ({"field_type_key": "multi_file"}, {"is_obsoleted": True}, {"field_alias": "ppap_fix_f_unknown"}):
        assert not note_fields(DEFINITIONS + [slot | change])


def test_lost_feedback_receipt_checks_the_whole_note_and_repairs_only_missing_fields():
    class Native(WorkItem):
        def set_rich_fields(self, user_key, item, values, idempotency):
            self._write(user_key, "fields", idempotency)
            self.sent = values
            self.values.update(values)
            raise MeegoError("meego_unavailable", unknown=True)

    host = Native(DEFINITIONS + [{"field_key": "feedback", "field_alias": "ppap_fix_f_plan", "field_type_key": "multi_text"}])
    steps = Steps(host, ITEM, ROUND, "result")

    def write():
        return steps.text("writer", "PPAP 第 2 轮意见", 2, notes={"f_plan": "第 2 轮\n\n末条"})

    assert write()["state"] == "written"
    assert write()["state"] == "unchanged" and len(host.writes) == 2
    host.values["feedback"] = "第 2 轮"
    assert write()["attachments"] == "written" and host.sent == {"feedback": "第 2 轮\n\n末条"}
    assert len(host.writes) == 3
    assert steps.notice("writer", 2, "changed", remember={}.setdefault)["attachments"] == "written"
    assert host.values["feedback"] == ""
    assert steps.returned_opinion("writer", 2, "第 2 轮资料被退回，全部退回意见", notes={"f_plan": "一条可定位的退回"})["attachments"] == "written"
    assert "全部退回意见" in host.values["f_opinion"] and host.values["feedback"] == "一条可定位的退回"


def test_locked_adjacent_field_blocks_the_notification_until_delivery():
    class Locked(WorkItem):
        def set_rich_fields(self, user_key, item, values, idempotency):
            raise MeegoError("meego_access_denied", refusal="permission")

    host = Locked(DEFINITIONS + [{"field_key": "feedback", "field_alias": "ppap_fix_f_plan", "field_type_key": "multi_text"}])
    steps = Steps(host, ITEM, ROUND, "result")
    receipts = {}
    result = run(
        [("opinion", lambda user: steps.text(user, "PPAP 第 2 轮意见", 2, notes={"f_plan": "内容"})), ("comment", lambda user: steps.comment(user, "第 2 轮意见", ["第 2 轮意见"]))],
        ["writer"],
        receipts,
        lambda _done: None,
    )
    assert result["state"] == "waiting_writer"
    assert host.values["f_opinion"] and not host.comments


@pytest.mark.parametrize("lost", [True, False])
def test_same_title_and_tail_cannot_hide_a_missing_instruction(lost):
    class Truncated(WorkItem):
        def set_markdown(self, user_key, item, key, markdown, idempotency):
            super().set_markdown(user_key, item, key, markdown.replace("2）保留公差 ±0.02 mm", ""), idempotency)
            if lost:
                raise MeegoError("meego_unavailable", unknown=True)

    host = Truncated()
    steps = Steps(host, ITEM, ROUND, "result")
    text = "**PPAP 第 2 轮意见**\n\n1）首条\n\n2）保留公差 ±0.02 mm\n\n3）末条"
    for _ in range(2):
        assert steps.text("writer", text, 2)["state"] == "unknown"
    assert len(host.writes) == 1
    host.values["f_opinion"] = text
    assert steps.text("writer", text, 2)["state"] == "unchanged"


def test_void_notice_retry_cannot_adopt_a_truncated_record_as_the_original():
    host = WorkItem()
    host.values["f_opinion"] = "**PPAP 第 2 轮意见**\n\n首条\n\n" + "中间项" * 12000 + "\n\n末条"
    steps = Steps(host, ITEM, ROUND, "materials")
    saved = {}
    assert steps.notice("writer", 2, "changed", remember=saved.setdefault)["state"] == "written"
    original = host.values["f_opinion"]
    assert original.count("中间项") == 12000
    host.values["f_opinion"] = original.replace("中间项", "")
    assert steps.notice("writer", 2, "changed", remember=saved.setdefault)["state"] == "unknown"
    assert len(host.writes) == 1


def test_a_late_result_can_add_the_void_warning_but_cannot_replace_a_return_or_signature():
    host = WorkItem([*DEFINITIONS, {"field_key": "f_checks", "field_alias": "ppap_checks", "field_name": "PPAP 核对项", "field_type_key": "multi_text"}])
    steps = Steps(host, ITEM, ROUND, "result")
    opinion = "PPAP 第 2 轮意见\n\n请补频次"
    host.values["f_opinion"] = opinion
    void = void_text(2, "materials") + "\n\n" + opinion
    assert steps.text("writer", void, 2)["state"] == "written"
    assert host.values["f_opinion"] == void
    host.values["f_opinion"] = "第 2 轮资料被退回，共 1 项\n\n请核对日期"
    host.values["f_checks"] = "第 2 轮评审结果：不认可\n\n第 2 轮有 1 项"
    assert steps.text("writer", opinion, 2)["state"] == "kept"
    assert steps.text("writer", "第 2 轮有 1 项待判断", 2, CHECKS, "checks")["state"] == "kept"
    assert len(host.writes) == 1
