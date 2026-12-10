"""What the server writes to a work item for one round, step by step, against a fake Feishu Project work item."""

import json
import re
from types import SimpleNamespace

import httpx
import pytest
from product.meego import MeegoClient, MeegoError, WorkItemRef, work_item, work_item_url
from product.meego_fields import CONCLUSION_OPTIONS
from product.meego_writeback import (
    DONE,
    RELEASE_LABEL,
    Steps,
    comment_text,
    conclusion_option,
    fit,
    is_sheet,
    kept_text,
    materials_text,
    mention,
    open_mark,
    open_text,
    round_mark,
    run,
    sheet_name,
    step_id,
    written_by,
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
    {"field_key": "f_sheet", "field_alias": "ppap_opinion_sheet", "field_name": "PPAP 意见表", "field_type_key": "multi_file"},
    {"field_key": "f_round", "field_alias": "ppap_round", "field_name": "PPAP 轮次", "field_type_key": "number"},
]


class WorkItem:
    """Work item 42 as Feishu Project keeps it. Each write is in a person's name; Feishu Project may refuse that person,
    lose its reply after the write landed (``lose``) or lose the write itself (``drop``)."""

    def __init__(self, definitions=DEFINITIONS):
        self.definitions = definitions
        self.values: dict = {}
        self.files: dict[str, list[dict]] = {"f_sheet": []}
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

    def field_number(self, user_key, item, key):
        return self.values.get(key)

    def set_number(self, user_key, item, key, value, idempotency):
        self._write(user_key, "round", idempotency)
        self.values[key] = float(value)

    def work_item_files(self, user_key, item):
        return {"files": [{"uid": uid, "name": uid + ".xlsx"} for uid in self.materials]}

    def set_markdown(self, user_key, item, key, markdown, idempotency):
        lost = self._write(user_key, "opinion", idempotency)
        self.values[key] = markdown
        if lost:
            raise MeegoError("meego_unavailable", unknown=True)

    def field_files(self, user_key, item, key):
        return [dict(file) for file in self.files.get(key, [])]

    def upload_file(self, user_key, item, key, name, content, content_type, idempotency):
        lost = self._write(user_key, "upload", idempotency)
        self.files.setdefault(key, []).append({"uid": f"u{len(self.writes)}", "name": name, "content": content})
        if lost:
            raise MeegoError("meego_upload_failed", unknown=True)

    def delete_files(self, user_key, item, key, uids, idempotency):
        self._write(user_key, "delete", idempotency)
        self.files[key] = [file for file in self.files[key] if file["uid"] not in uids]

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

    def comment(user_key):
        kept = receipts.get("conclusion") or {}
        body = comment_text(
            opinion.markdown,
            opinion.summary,
            number=number,
            who=mention("sup", "供应商甲", "a@example.com"),
            note="由 PPAP 写回。",
            kept=kept_text(kept.get("label")) if kept.get("state") == "kept" else None,
            attachment=sheet_name(number),
        )
        return steps.comment(user_key, body, round_mark(number))

    return [
        ("sheet", lambda user_key: steps.sheet(user_key, number, opinion.xlsx)),
        ("opinion", lambda user_key: steps.text(user_key, fit(opinion.markdown, sheet_name(number)) + f"\n（{round_mark(number)}）\n", round_mark(number))),
        ("conclusion", lambda user_key: steps.conclusion(user_key, opinion.conclusion, baseline)),
        ("comment", comment),
    ]


def frozen_round(execution="completed", findings=()):
    rules = [{"id": "CP:1", "category": "类别", "rule_to_check": "须写明件号"}]
    inputs = [{"role": "target", "file_version_id": "plan", "rule": {"id": "rule-plan", "title": "控制计划要求", "body": {"kind": "engine", "type": "控制计划", "rules": rules}}}]
    return {"id": ROUND, "execution": execution, "result_attempt": 1, "failure": None, "coverage": {}, "findings": list(findings), "inputs": inputs}


def opinion_of(round, number=2):
    files = [{"file": {"id": "plan", "original_filename": "控制计划.xlsx"}, "selection": "selected", "removal_reason": None, "match": {"state": "matched", "document_type": "控制计划"}}]
    audits = round_file_audits(round, {"plan"}, for_report=True)
    return build_opinion(number=number, customer="UAES", required_types=[], previous=None, audits=audits, files=files, round_inputs=round["inputs"])


def test_the_round_s_workbook_is_attached_once_and_only_earlier_ppap_workbooks_are_removed():
    host = WorkItem()
    others = [
        {"uid": "own", "name": "供应商自评意见表.xlsx"},
        {"uid": "copy", "name": "PPAP意见表-第1轮.xlsx.bak"},
        {"uid": "renamed", "name": "PPAP意见表-第1轮(1).xlsx"},
    ]
    host.files["f_sheet"] = [*others, {"uid": "old", "name": "PPAP意见表-第1轮.xlsx"}]
    steps = Steps(host, ITEM, ROUND, "result")
    assert steps.sheet("approver", 2, b"xlsx") == {"state": "written", "name": "PPAP意见表-第2轮.xlsx", "earlier": "written"}
    assert [file["name"] for file in host.files["f_sheet"]] == [file["name"] for file in others] + ["PPAP意见表-第2轮.xlsx"]
    assert host.writes == [("approver", "upload"), ("approver", "delete")]
    # Taken up again: the workbook is there and nothing earlier is left, so nothing is sent.
    assert steps.sheet("admin", 2, b"xlsx") == {"state": "unchanged", "name": "PPAP意见表-第2轮.xlsx", "earlier": "none"}
    assert len(host.writes) == 2
    assert [is_sheet(name) for name in ("PPAP意见表-第12轮.xlsx", "PPAP意见表-第1轮.xlsx.bak", "意见表-第1轮.xlsx", "PPAP意见表-第一轮.xlsx")] == [True, False, False, False]


def test_a_workbook_upload_whose_reply_is_lost_is_read_back_not_sent_again():
    host = WorkItem()
    host.lose = {"upload"}
    steps = Steps(host, ITEM, ROUND, "result")
    assert steps.sheet("approver", 1, b"xlsx")["state"] == "written" and host.writes == [("approver", "upload")]
    host.files["f_sheet"].clear()
    host.drop, host.lose = {"upload"}, set()
    assert steps.sheet("approver", 1, b"xlsx") == {"state": "unknown", "name": "PPAP意见表-第1轮.xlsx"}
    # The same write of the same round always carries the same idempotency key.
    assert len(host.keys["upload"]) == 1


def test_a_refused_deletion_leaves_the_new_workbook_standing():
    host = WorkItem()
    host.files["f_sheet"] = [{"uid": "old", "name": "PPAP意见表-第1轮.xlsx"}]
    host.refuse = {"approver": {"delete"}}
    assert Steps(host, ITEM, ROUND, "result").sheet("approver", 2, b"xlsx")["earlier"] == "failed"
    assert [file["name"] for file in host.files["f_sheet"]] == ["PPAP意见表-第1轮.xlsx", "PPAP意见表-第2轮.xlsx"]


def test_a_long_sheet_keeps_its_summary_and_first_rows_and_points_to_the_workbook():
    rows = "\n".join(f"| {index} | 控制计划.xlsx | {'检验频次与流程图不一致。' * 20} |" for index in range(1, 400))
    files = "### 文件清单\n\n| 应交文件 | 本轮文件 | 结果 |\n|---|---|---|\n| 控制计划 | 控制计划.xlsx | 不符合 |\n"
    markdown = f"**第 3 轮：需修改 399 处。**\n\n结论：**不符合**\n\n### 需要供应商处理\n\n| # | 文件 | 问题 |\n|---|---|---|\n{rows}\n\n{files}"
    short = fit(markdown, "PPAP意见表-第3轮.xlsx", limit=20_000)
    assert len(short) <= 20_000 and short.startswith("**第 3 轮：需修改 399 处。**\n")
    assert "| # | 文件 | 问题 |\n|---|---|---|\n| 1 |" in short and "| 控制计划 | 控制计划.xlsx | 不符合 |" in short
    assert re.search(r"（另有 \d+ 行未列出）", short) and short.rstrip().endswith("完整的表格见附件「PPAP意见表-第3轮.xlsx」。")
    assert fit("**短**\n", "x.xlsx") == "**短**\n"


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
    assert opened.text("approver", open_text(2, 3), open_mark(2)) == {"state": "written"}
    assert host.values["f_opinion"].startswith("第 2 轮审核中（共 3 份文件）") and remembered == {"before": IDS["不符合"]}
    # While the round runs an SQE lets the work item pass.
    host.values["f_conclusion"] = IDS[RELEASE_LABEL]
    kept = Steps(host, ITEM, ROUND, "result").conclusion("approver", "NG", lambda current: None)
    assert kept == {"state": "kept", "label": RELEASE_LABEL} and host.values["f_conclusion"] == IDS[RELEASE_LABEL]
    assert kept_text(kept["label"]) == "「PPAP 审核结论」在本轮审核期间已被改为「人工放行」，PPAP 没有覆盖。"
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
    assert steps.comment("approver", "第 2 轮\n（PPAP 第 2 轮审核意见）\n", round_mark(2)) == {"state": "written"}
    assert steps.comment("admin", "第 2 轮\n（PPAP 第 2 轮审核意见）\n", round_mark(2)) == {"state": "unchanged"}
    assert host.comments == ["第 2 轮\n（PPAP 第 2 轮审核意见）\n"]
    # A comment whose write was lost and is not found stays unknown: it is never sent again blindly.
    host = WorkItem()
    host.drop = {"comment"}
    receipts: dict = {}
    steps = [("comment", lambda user_key: Steps(host, ITEM, ROUND, "result").comment(user_key, "x", round_mark(2)))]
    outcome = run(steps, ["approver", "admin"], receipts, lambda saved: None)
    assert outcome == {"state": "unknown", "reason": "meego_writeback_unknown", "step": "comment"} and receipts["comment"]["state"] == "unknown"
    assert host.comments == [] and len(host.keys["comment"]) == 1


def test_the_comment_mentions_the_submitter_then_gives_the_summary_and_the_sheet():
    note = mention("7012345678901234567", "张三>", "zs@example.com")
    data = json.loads(note.split("<!-- mention:", 1)[1].removesuffix(" -->"))
    assert note.startswith("@张三＞<!-- mention:") and data == {"id": "7012345678901234567", "cn_name": "张三>", "en_name": "张三>", "email": "zs@example.com", "blockType": "AT_USER_BLOCK"}
    # People name themselves: a name never becomes a link, a mention, a hidden comment or a heading.
    for name in ("[点此](https://evil.example)", "<!-- x -->", "@所有人", "www.evil.example", "**粗体**"):
        shown = mention("7012345678901234567", name, "").split("<!-- mention:", 1)[0] + written_by(name, name)
        assert not re.search(r"[\[\]<>@*]|://|www\.", shown.removeprefix("@")), shown
    assert written_by(None, "") == "由 PPAP 写回。提交人：（未显示姓名）；批准人：（未显示姓名）。"
    sheet = "**第 2 轮：需修改 1 处。**\n\n结论：**不符合**\n\n### 需要供应商处理\n\n| # | 问题 |\n|---|---|\n| 1 | 件号栏为空 |\n"
    text = comment_text(sheet, "第 2 轮：需修改 1 处。", number=2, who=note, note="由 PPAP 写回。", kept=kept_text("人工放行"), attachment=None)
    first, *rest = text.splitlines()
    assert first == note + " 第 2 轮：需修改 1 处。" and "**第 2 轮" not in text
    assert "| 1 | 件号栏为空 |" in rest and "「PPAP 审核结论」在本轮审核期间已被改为「人工放行」，PPAP 没有覆盖。" in rest
    assert rest[-1] == "由 PPAP 写回。（PPAP 第 2 轮审核意见）"


def test_each_step_is_written_by_the_first_writer_feishu_project_lets_write_it():
    host = WorkItem()
    host.refuse = {"approver": {"*"}, "admin1": {"comment"}}
    opinion = opinion_of(frozen_round(findings=[]))
    receipts: dict = {}
    saved = []
    outcome = run(result_steps(host, opinion, 2, receipts, lambda current: None), ["approver", "admin1", "admin2"], receipts, lambda done: saved.append(dict(done)))
    assert outcome == {"state": "written", "reason": None}
    assert {name: receipt["by"] for name, receipt in receipts.items()} == {"sheet": "admin1", "opinion": "admin1", "conclusion": "admin1", "comment": "admin2"}
    assert [writer for writer, _ in host.writes] == ["admin1", "admin1", "admin1", "admin2"] and len(saved) == 4
    # Taken up again, nothing is sent twice.
    assert run(result_steps(host, opinion, 2, receipts, lambda current: None), ["approver"], receipts, lambda done: None)["state"] == "written"
    assert len(host.writes) == 4


def test_when_nobody_can_write_a_step_the_rest_waits_and_a_later_writer_finishes_only_what_is_left():
    host = WorkItem()
    host.refuse = {"approver": {"conclusion"}}
    opinion = opinion_of(frozen_round(findings=[]))
    receipts: dict = {}
    waiting = run(result_steps(host, opinion, 2, receipts, lambda current: None), ["approver"], receipts, lambda done: None)
    assert waiting == {"state": "waiting_writer", "reason": "no_writer", "step": "conclusion", "partial": True}
    assert set(receipts) == {"sheet", "opinion"} and host.comments == []
    # A space administrator opens the approval plan and is tried first.
    assert run(result_steps(host, opinion, 2, receipts, lambda current: None), ["admin", "approver"], receipts, lambda done: None)["state"] == "written"
    assert [what for writer, what in host.writes if writer == "admin"] == ["conclusion", "comment"]
    assert all(receipts[name]["state"] in DONE for name in ("sheet", "opinion", "conclusion", "comment"))


def test_a_failed_round_still_tells_the_work_item_it_waits_for_a_person():
    round = frozen_round("failed")
    round["failure"] = {"code": "execution_failed", "message": "审核执行失败。"}
    opinion = opinion_of(round)
    assert opinion.conclusion == "UNKNOWN" and opinion.counts["technical"] == 1
    host = WorkItem()
    receipts: dict = {}
    assert run(result_steps(host, opinion, 2, receipts, lambda current: None), ["approver"], receipts, lambda done: None)["state"] == "written"
    assert host.values["f_conclusion"] == IDS["待审核"] and "PPAP 未能完成的检查" in host.values["f_opinion"]
    assert host.comments[0].splitlines()[0].endswith(opinion.summary) and round_mark(2) in host.comments[0]
    assert [file["name"] for file in host.files["f_sheet"]] == ["PPAP意见表-第2轮.xlsx"]


def test_a_space_without_a_ppap_field_skips_that_step_only():
    host = WorkItem([definition for definition in DEFINITIONS if definition["field_alias"] not in {"ppap_opinion_sheet", "ppap_conclusion"}])
    opinion = opinion_of(frozen_round(findings=[]))
    receipts: dict = {}
    assert run(result_steps(host, opinion, 1, receipts, lambda current: None), ["approver"], receipts, lambda done: None)["state"] == "written"
    assert (receipts["sheet"]["state"], receipts["conclusion"]["state"], receipts["comment"]["state"]) == ("not_configured", "not_configured", "written")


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
    steps.comment("approver", "第 2 轮\n", round_mark(2))
    host.comments.clear()
    steps.comment("admin", "第 2 轮\n", round_mark(2))
    assert host.keys["comment"] == {step_id(ROUND, "result", "comment", "approver"), step_id(ROUND, "result", "comment", "admin")}


def test_the_round_field_holds_the_round_s_number_once():
    host = WorkItem()
    steps = Steps(host, ITEM, ROUND, "open")
    assert steps.round("approver", 3) == {"state": "written"} and host.values["f_round"] == 3.0
    assert steps.round("admin", 3) == {"state": "unchanged"} and [what for _, what in host.writes] == ["round"]
    without = WorkItem([definition for definition in DEFINITIONS if definition["field_alias"] != "ppap_round"])
    assert Steps(without, ITEM, ROUND, "open").round("approver", 3) == {"state": "not_configured"} and without.writes == []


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
    # The opinion opens by saying so; what it said after its first line stays.
    host.values["f_opinion"] = "**第 1 轮：需修改 1 处。**\n\n| 1 | 件号栏为空 |\n"
    assert steps.notice("admin", 1, "v2") == {"state": "written"}
    first, _, rest = host.values["f_opinion"].partition("\n")
    assert first == f"**{materials_text(1)}**" and "| 1 | 件号栏为空 |" in rest
    assert steps.notice("admin", 1, "v2") == {"state": "unchanged"}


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
