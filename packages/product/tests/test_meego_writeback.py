"""What the server writes to a work item for one round, step by step, against a fake Feishu Project work item."""

from types import SimpleNamespace

import httpx
import pytest
from product.meego import MeegoClient, MeegoError, WorkItemRef, work_item, work_item_url
from product.meego_feedback import text_digest
from product.meego_writeback import (
    DONE,
    Steps,
    basis_key,
    checks_marks,
    open_text,
    run,
    step_id,
    void_text,
)
from product.opinion_sheet import build_opinion
from product.settings import Settings
from product.store.task_view import round_file_audits

ROUND = "929f35fe-38ba-4e01-a2ae-fe5c1f2cf51b"
ITEM = work_item("A", "story", "42")
OPTIONS = [{"label": label, "value": str(701 + index), "is_disabled": 2} for index, label in enumerate(["符合", "不符合", "待审核"])]
IDS = {option["label"]: option["value"] for option in OPTIONS}
# What the space binds: one attachment field audited as a document type, one only compared against.
BOUND = {"f_plan": {"type_code": "T11", "reference": False}, "f_drawing": {"type_code": "图纸", "reference": True}}
OUTPUTS = {"conclusion": {"field_key": "f_conclusion", "options": {"PASS": "701", "NG": "702", "UNKNOWN": "703"}}, "opinion": "f_opinion", "checks": "f_checks", "feedback": {}}
CONTRACT = {"customer": "uaes", "scope": {"kind": "work_item"}, "type_fields": [{"field_key": key, **row} for key, row in BOUND.items()], "outputs": OUTPUTS}
WITH_FEEDBACK = {**CONTRACT, "outputs": {**OUTPUTS, "feedback": {"f_plan": "feedback"}}}
DEFINITIONS = [
    {"field_key": "f_plan", "field_name": "7. 控制计划", "field_type_key": "multi_file"},
    {"field_key": "f_conclusion", "field_alias": "ppap_conclusion", "field_name": "PPAP 审核结论", "field_type_key": "select", "options": OPTIONS},
    {"field_key": "f_opinion", "field_alias": "ppap_opinion", "field_name": "PPAP 审核意见", "field_type_key": "multi_text"},
]


class WorkItem:
    """Work item 42 as Feishu Project keeps it. Each write is in a person's name; Feishu Project may refuse that person,
    lose its reply after the write landed (``lose``) or lose the write itself (``drop``)."""

    def __init__(self, definitions=DEFINITIONS):
        self.definitions = definitions
        self.values: dict = {}
        self.writes: list[tuple[str, str]] = []
        self.refuse: dict[str, set[str]] = {}
        self.lose: set[str] = set()
        self.drop: set[str] = set()
        self.keys: dict[str, set[str]] = {}
        # What the bound fields hold now: (field key, attachment uid).
        self.materials: list[tuple[str, str]] = [("f_plan", "a1")]
        self.hidden_fields: dict[str, set[str]] = {}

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

    def work_item_files(self, user_key, item, bound, *, scope=None):
        hidden = self.hidden_fields.get(user_key, set())
        present = bound.keys() - hidden
        files = [{"uid": uid, "name": uid + ".xlsx", "field_key": key, **bound[key]} for key, uid in self.materials if key in present]
        return {
            "files": files,
            "visible_sources": {(file["field_key"], file["uid"]) for file in files},
            "bound_field_keys": list(present),
            "audit_fields_available": all(details["reference"] or key in present for key, details in bound.items()),
        }

    def set_markdown(self, user_key, item, key, markdown, idempotency):
        lost = self._write(user_key, "checks" if key == "f_checks" else "opinion", idempotency)
        self.values[key] = markdown
        if lost:
            raise MeegoError("meego_unavailable", unknown=True)

    def field_values(self, user_key, item, field_keys):
        return {key: {"doc_text": self.field_text(user_key, item, key)} for key in field_keys}


def result_steps(host: WorkItem, opinion, number: int, baseline):
    """The result writeback's steps in order, as the API runs them."""
    steps = Steps(host, ITEM, ROUND, "result", CONTRACT)

    incomplete = opinion.conclusion == "INCOMPLETE"

    def conclude(user_key):
        return steps.withhold(user_key, baseline) if incomplete else steps.conclusion(user_key, opinion.conclusion, baseline)

    return [
        ("opinion", lambda user_key: steps.text(user_key, opinion.markdown, number)),
        ("conclusion", conclude),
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
    opened = Steps(host, ITEM, ROUND, "open", CONTRACT)
    assert opened.clear("approver", before) == {"state": "written"} and host.values["f_conclusion"] is None
    assert opened.text("approver", open_text(2), 2)["state"] == "written"
    assert host.values["f_opinion"] == "**PPAP 第 2 轮审核中**\n" and remembered == {"before": IDS["不符合"]}
    # While the round runs an SQE lets the work item pass.
    host.values["f_conclusion"] = IDS["符合"]
    kept = Steps(host, ITEM, ROUND, "result", CONTRACT).conclusion("approver", "NG", lambda current: None)
    assert kept == {"state": "kept", "label": "符合"} and host.values["f_conclusion"] == IDS["符合"]


def test_a_clear_taken_up_again_leaves_what_a_person_set_since_the_round_began():
    host = WorkItem()
    host.values["f_conclusion"] = IDS["不符合"]
    host.refuse = {"approver": {"conclusion"}}
    remembered, before = remembering()
    with pytest.raises(MeegoError):
        Steps(host, ITEM, ROUND, "open", CONTRACT).clear("approver", before)
    assert remembered == {"before": IDS["不符合"]}
    # Before it is tried again a person sets 符合 for this round: it stays.
    host.refuse, host.values["f_conclusion"] = {}, IDS["符合"]
    assert Steps(host, ITEM, ROUND, "open", CONTRACT).clear("approver", before) == {"state": "kept", "label": "符合"}
    assert host.values["f_conclusion"] == IDS["符合"] and host.writes == []
    # Still what the round began with: cleared as usual.
    host.values["f_conclusion"] = IDS["不符合"]
    assert Steps(host, ITEM, ROUND, "open", CONTRACT).clear("approver", before) == {"state": "written"} and host.values["f_conclusion"] is None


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

    steps = Steps(host, ITEM, ROUND, "result", CONTRACT)
    assert steps.conclusion("approver", "PASS", baseline) == {"state": "written", "label": "符合"} and host.values["f_conclusion"] == IDS["符合"]
    assert steps.conclusion("approver", "PASS", baseline) == {"state": "unchanged", "label": "符合"}
    assert noted == {"baseline": IDS["不符合"]}
    # An empty field is noted too, so a value a person sets later is not mistaken for the round's start.
    host, noted = WorkItem(), {}
    Steps(host, ITEM, ROUND, "result", CONTRACT).conclusion("approver", "NG", baseline)
    assert noted == {"baseline": None}


def test_each_step_is_written_by_the_first_writer_feishu_project_lets_write_it():
    host = WorkItem()
    host.refuse = {"approver": {"*"}, "admin1": {"conclusion"}}
    opinion = opinion_of(frozen_round(findings=[]))
    receipts: dict = {}
    saved = []
    outcome = run(result_steps(host, opinion, 2, lambda current: None), ["approver", "admin1", "admin2"], receipts, lambda done: saved.append(dict(done)))
    assert outcome == {"state": "written", "reason": None}
    assert {name: receipt["by"] for name, receipt in receipts.items()} == {"opinion": "admin1", "conclusion": "admin2"}
    assert [writer for writer, _ in host.writes] == ["admin1", "admin2"] and len(saved) == 2
    # Taken up again, nothing is sent twice.
    assert run(result_steps(host, opinion, 2, lambda current: None), ["approver"], receipts, lambda done: None)["state"] == "written"
    assert len(host.writes) == 2


def test_when_nobody_can_write_a_step_the_rest_waits_and_a_later_writer_finishes_only_what_is_left():
    host = WorkItem()
    host.refuse = {"approver": {"conclusion"}}
    opinion = opinion_of(frozen_round(findings=[]))
    receipts: dict = {}
    waiting = run(result_steps(host, opinion, 2, lambda current: None), ["approver"], receipts, lambda done: None)
    assert waiting == {"state": "waiting_writer", "reason": "no_writer", "step": "conclusion", "partial": True}
    assert set(receipts) == {"opinion"}
    # A space administrator opens the approval plan and is tried first.
    assert run(result_steps(host, opinion, 2, lambda current: None), ["admin", "approver"], receipts, lambda done: None)["state"] == "written"
    assert [what for writer, what in host.writes if writer == "admin"] == ["conclusion"]
    assert all(receipts[name]["state"] in DONE for name in ("opinion", "conclusion"))


def test_a_round_that_did_not_run_to_its_end_writes_no_conclusion_and_asks_for_a_new_submission():
    round = frozen_round("failed")
    round["failure"] = {"code": "execution_failed", "message": "审核执行失败。"}
    opinion = opinion_of(round)
    assert opinion.conclusion == "INCOMPLETE"
    host = WorkItem()
    # What the field held as the round began is not taken for this round's.
    host.values["f_conclusion"] = IDS["符合"]
    receipts: dict = {}
    assert run(result_steps(host, opinion, 2, lambda current: IDS["符合"]), ["approver"], receipts, lambda done: None)["state"] == "written"
    assert host.values["f_conclusion"] is None and receipts["conclusion"]["state"] == "withheld"
    assert host.values["f_opinion"] == "**PPAP 第 2 轮没有审完，请重新提交**\n\n没有审完的文件：控制计划.xlsx。\n"
    # Read again, the opinion is the one: nothing is written twice.
    assert Steps(host, ITEM, ROUND, "result", CONTRACT).text("admin", opinion.markdown, 2)["state"] == "unchanged"


def test_interrupted_read_keeps_the_verified_opinion_through_late_open_and_conflicting_retries():
    finding = {"item_key": "item", "status": "NG", "suggestions": "件号为空", "locator": {"file_version_id": "plan", "rule_item_id": "CP:1"}}
    round = frozen_round(findings=[finding])
    round["coverage"]["rule_items"] = [{"file_version_id": "plan", "id": "CP:1", "coverage": "executed", "item_key": "item", "execution_gap": "第二页读取超时"}]
    opinion = opinion_of(round)
    host = WorkItem()
    receipts: dict = {}
    run(result_steps(host, opinion, 2, lambda _: None), ["approver"], receipts, lambda _: None)
    assert receipts["conclusion"]["state"] == "withheld"
    assert "件号为空" in host.values["f_opinion"]
    assert Steps(host, ITEM, ROUND, "open", CONTRACT).text("admin", open_text(2), 2)["state"] == "kept"
    assert Steps(host, ITEM, ROUND, "result", CONTRACT).text("admin", opinion.markdown + "另一条意见", 2)["state"] == "unknown"
    assert host.values["f_opinion"] == opinion.markdown


def test_native_opinion_and_package_agree_on_files_with_pending_and_interrupted_checks():
    from product.meego_feedback import file_counts, file_results, opinion_notices
    from product.opinion_sheet import render
    from product.package_report import build_package_input
    from product.store.meego_writebacks import round_opinion

    audit = frozen_round()
    audit["source_draft_id"] = "task"
    [plan] = audit["inputs"]
    audit["inputs"] = []
    audit["coverage"]["rule_items"] = []
    for version, status in (("ready", "PASS"), ("defect", "NG"), ("uncertain", "UNABLE"), ("interrupted", "ERR")):
        audit["inputs"].append({**plan, "file_version_id": version})
        audit["coverage"]["rule_items"].append({"file_version_id": version, "id": "CP:1", "coverage": "executed", "item_key": version})
        audit["findings"].append({"item_key": version, "status": status, "suggestions": "件号为空" if status == "NG" else "", "locator": {"file_version_id": version, "rule_item_id": "CP:1"}})
    audit["inputs"].append({"role": "reference", "file_version_id": "drawing", "rule": None})
    files = [{"file": {"id": row["file_version_id"], "original_filename": f"附件{index}.xlsx"}} for index, row in enumerate(audit["inputs"])]
    store = SimpleNamespace(get_round=lambda rid: audit, get_audit_task=lambda reader, task_id: {"files": files})
    opinion, frozen = round_opinion(store, ROUND, {"reader": None, "contract": CONTRACT, "materials": []}, 2)
    report = build_package_input(
        round=audit,
        files=files,
        customer="UAES",
        task_number="task",
        round_number=2,
        audited_at="",
        excluded_files=[],
        recognition={},
        type_codes={},
        previous=None,
        file_reports={},
        meego=True,
        backfilled=False,
    )
    results = file_results(report["files"])
    assert file_counts(results) == {"passed": 1, "failed": 1, "conditional": 0, "pending": 1, "incomplete": 1}
    assert results["interrupted"]["result"] == {"conclusion": "未取得完整结果", "rating": "未取得完整结果"}
    assert "drawing" not in results and frozen["conclusion"] == "INCOMPLETE"
    assert frozen["counts"]["supplier"] == 1
    for text in (render(opinion.sheet, frozen["summary"]), *opinion_notices(frozen["summary"], opinion.sheet)):
        assert all(word in text for word in ("送审 4 份", "通过 1 份", "不通过 1 份", "待审核 1 份", "未取得完整结果 1 份", "待客户裁决 1 项", "技术原因未完成 1 项"))


def test_attachment_results_follow_the_frozen_source_and_do_not_disclose_report_internals():
    from product.customers import find
    from product.meego_feedback import attachment_entries, file_counts, file_results

    standard = find("uaes")
    file = {"field_key": "primary", "field_name": "资料", "uid": "first", "reference": False, "name": "原件.xlsx", "type_code": "T11"}
    other = {**file, "uid": "second"}
    reference = {**file, "field_key": "other", "reference": True}
    accepted = [{**file, "file_version_id": "one"}, {**other, "file_version_id": "two"}, {**reference, "file_version_id": "ref"}]
    verified = {"conclusion": "PASS", "rating": "通过", "ng": 0, "pending": 1}
    conditional = {"conclusion": "NG", "rating": "有条件通过", "ng": 2, "pending": 3}
    results = file_results(
        [
            {"role": "target", "file_version_id": "one", **verified, "report": {"reason": "internal"}},
            {"role": "target", "file_version_id": "two", **conditional, "deep_review": {"diagnostic": "internal"}},
            {"role": "reference", "file_version_id": "ref", "conclusion": None},
        ]
    )
    results["one"].update(report_state="pending", object_key="internal")
    results["two"].update(report_state="ready", report_id="second-report")
    results["removed"] = {"report_state": "unavailable"}
    assert file_counts(results) == {"passed": 0, "failed": 0, "conditional": 1, "pending": 1, "incomplete": 0}
    shown = attachment_entries([other, reference, file], accepted, standard, per_version=results)
    assert [entry.get("result") for entry in shown] == [conditional, None, verified]
    assert [entry.get("report_state") for entry in shown] == ["ready", None, "pending"]
    assert [entry.get("report_id") for entry in shown] == ["second-report", None, None]
    assert "internal" not in str(shown) and all("file_version_id" not in entry and "uid" not in entry for entry in shown)
    for hidden in (None, accepted + [accepted[0]], [{**accepted[0], "field_key": "other"}]):
        [unmatched] = attachment_entries([file], hidden, standard, per_version=results)
        assert not {"result", "report_id", "report_state"}.intersection(unmatched)


def test_a_missing_delivery_field_cannot_be_replaced_by_a_field_with_the_same_name():
    host = WorkItem([dict(field, field_key="new") if field["field_key"] == "f_conclusion" else field for field in DEFINITIONS])
    receipts: dict = {}
    result = run(result_steps(host, opinion_of(frozen_round()), 1, lambda current: None), ["approver"], receipts, lambda done: None)
    assert result["state"] == "waiting_writer" and result["step"] == "conclusion"
    assert "new" not in host.values and "conclusion" not in receipts


def test_decisions_use_the_saved_option_id_despite_renamed_fields_and_options():
    options = [{"label": "需要复核", "value": "703", "is_disabled": 2}, {"label": "待审核", "value": "other", "is_disabled": 2}]
    host = WorkItem([{"field_key": "f_conclusion", "field_name": "复核结果", "field_type_key": "select", "options": options}])
    steps = Steps(host, ITEM, ROUND, "result", CONTRACT)
    assert steps.conclusion("writer", "UNKNOWN", lambda current: None)["state"] == "written"
    assert host.values["f_conclusion"] == "703"
    options[0]["is_disabled"] = 1
    with pytest.raises(MeegoError, match="meego_option_unavailable"):
        steps.conclusion("writer", "UNKNOWN", lambda current: None)
    assert len(host.writes) == 1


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
        return run([("materials", lambda user_key: client.work_item_files(user_key, ITEM, BOUND, scope=CONTRACT["scope"]))], ["approver", "admin"], {}, lambda done: None)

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
    outcome = run([("opinion", too_long), ("conclusion", lambda user_key: {"state": "written"})], ["approver", "admin"], receipts, lambda done: None)
    assert outcome == {"state": "failed", "reason": "meego_field_update_failed", "step": "opinion", "message": "写入「PPAP 审核意见」时，内容超过了飞书项目的长度上限。"}
    assert tried == ["approver"] and receipts == {}
    # A code PPAP has no words for still reads plainly, and never shows the code.
    outcome = run([("checks", lambda user_key: (_ for _ in ()).throw(MeegoError("meego_field_update_failed", refusal="request", platform=99999)))], ["approver"], {}, lambda done: None)
    assert outcome["message"] == "写入「PPAP 核对项」时，飞书项目没有收下这次写入。" and "99999" not in outcome["message"]


def test_the_idempotency_key_of_a_write_names_its_writer():
    host = WorkItem()
    steps = Steps(host, ITEM, ROUND, "result", CONTRACT)
    host.lose = {"opinion"}
    for writer in ("approver", "admin"):
        assert steps.text(writer, "第 2 轮意见", 2)["state"] == "written"
        host.values.clear()
    assert host.keys["opinion"] == {step_id(ROUND, "result", "opinion", "approver"), step_id(ROUND, "result", "opinion", "admin")}


def test_a_changed_basis_clears_the_conclusion_and_keeps_the_original_opinion():
    host = WorkItem()
    steps = Steps(host, ITEM, ROUND, "materials", CONTRACT)
    host.values["f_conclusion"] = IDS["符合"]
    assert steps.clear_conclusion("admin", "v2", IDS["符合"]) == {"state": "written"} and host.values["f_conclusion"] is None
    assert steps.clear_conclusion("admin", "v2", IDS["符合"]) == {"state": "unchanged"}

    opinion = "**PPAP 第 1 轮意见 · 需修改 1 处（1 个文件）**\n\n**控制计划.xlsx**\n\n1）件号栏为空 → 按依据条款修改后重新提交。\n"
    host.values["f_opinion"] = opinion
    remembered = {}
    assert steps.notice("admin", 1, "v2", delivered={"digest": text_digest(opinion.replace("**", ""))}, remember=remembered.setdefault)["state"] == "written"
    assert host.values["f_opinion"] == "**审核依据在第 1 轮之后改过，需要重新提交**\n\n" + opinion
    assert steps.notice("admin", 1, "v2", delivered={"digest": text_digest(opinion.replace("**", ""))}, remember=remembered.setdefault)["state"] == "unchanged"
    assert Steps(host, ITEM, ROUND, "result", CONTRACT).text("admin", opinion, 1) == {"state": "kept"}


def test_voiding_an_in_progress_round_replaces_the_placeholder_even_on_retry():
    host = WorkItem()
    host.values["f_opinion"] = open_text(1)
    steps = Steps(host, ITEM, ROUND, "materials", CONTRACT)
    saved = {}
    for _ in range(2):
        assert steps.notice("admin", 1, "changed", delivered={"digest": text_digest(open_text(1).replace("**", ""))}, remember=saved.setdefault)["state"] in DONE
        assert void_text(1) in host.values["f_opinion"] and "审核中" not in host.values["f_opinion"]
    assert len(host.writes) == 1


def test_an_audit_checks_its_whole_basis_again_on_each_attempt():
    host = WorkItem()
    host.materials = [("f_plan", "a1"), ("f_drawing", "d0")]
    frozen = host.work_item_files("admin", ITEM, BOUND)["files"]
    steps = Steps(host, ITEM, ROUND, "result", CONTRACT)
    receipts = {}

    def check(customer, bound):
        return run([("materials", lambda writer: steps.materials(frozen, {**CONTRACT, "customer": customer}, host.work_item_files(writer, ITEM, bound)))], ["admin"], receipts, lambda done: None)

    host.materials.reverse()
    check("uaes", BOUND)
    assert receipts["materials"]["changed"] is False
    original = receipts["materials"]["basis"]
    assert original == basis_key("uaes", frozen, CONTRACT["scope"])
    assert original != basis_key("uaes", frozen, {"kind": "node", "template_id": "1", "node_id": "source"})
    current = {**CONTRACT, "outputs": {**OUTPUTS, "checks": "new"}}
    read = steps.materials(frozen, current, host.work_item_files("admin", ITEM, BOUND))
    assert read["paused"] and not read["changed"] and read["basis"] == original
    assert steps.materials(frozen, None, {})["changed"]

    check("li", BOUND)
    assert receipts["materials"]["changed"] is True and receipts["materials"]["basis"] != original
    rebound = {**BOUND, "f_plan": {"type_code": "T05", "reference": False}}
    check("uaes", rebound)
    assert receipts["materials"]["changed"] is True and receipts["materials"]["basis"] != original
    compare_only = {**BOUND, "f_plan": {"type_code": "T11", "reference": True}}
    check("uaes", compare_only)
    assert receipts["materials"]["changed"] is True and receipts["materials"]["basis"] != original

    host.materials = [("f_plan", "a1"), ("f_drawing", "d1")]
    check("uaes", BOUND)
    assert receipts["materials"]["changed"] is True and receipts["materials"]["basis"] != original


@pytest.mark.parametrize("hidden", ["f_plan", "f_drawing"])
def test_a_writer_missing_a_frozen_attachment_field_cannot_void_the_conclusion(hidden):
    host = WorkItem()
    host.materials = [("f_plan", "a1"), ("f_drawing", "d0")]
    frozen = host.work_item_files("admin", ITEM, BOUND)["files"]
    host.hidden_fields = {"first": {hidden}}
    steps = Steps(host, ITEM, ROUND, "materials", CONTRACT)
    writes = [("materials", lambda writer: steps.materials(frozen, CONTRACT, host.work_item_files(writer, ITEM, BOUND)))]
    receipts = {}

    assert run(writes, ["first"], receipts, lambda done: None)["state"] == "waiting_writer"
    assert receipts == {}
    assert run(writes, ["first", "admin"], receipts, lambda done: None)["state"] == "written"
    assert receipts["materials"]["changed"] is False
    assert receipts["materials"]["by"] == "admin"


def test_a_result_for_changed_materials_writes_no_conclusion_and_leaves_one_a_person_set():
    host = WorkItem()
    steps = Steps(host, ITEM, ROUND, "result", CONTRACT)
    assert steps.withhold("approver", lambda current: None) == {"state": "withheld"} and host.writes == []
    # What the field held as the round began is not taken for this round's.
    host.values["f_conclusion"] = IDS["不符合"]
    assert steps.withhold("approver", lambda current: IDS["不符合"]) == {"state": "withheld"} and host.values["f_conclusion"] is None
    host.values["f_conclusion"] = IDS["符合"]
    assert steps.withhold("approver", lambda current: None) == {"state": "kept", "label": "符合"} and host.values["f_conclusion"] == IDS["符合"]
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
    assert opinion.conclusion == "UNKNOWN" and opinion.markdown.endswith("另有 1 项待判断。\n")
    assert opinion.checks_markdown.startswith("**第 2 轮有 1 项待判断。**\n\n2-S1）控制计划（控制计划.xlsx）：")

    # Under way, it says so as 「PPAP 审核意见」 does; then the round's own text replaces it, read back by its marks.
    opened = Steps(host, ITEM, ROUND, "open", CONTRACT)
    assert opened.text("approver", open_text(2), 2, "checks")["state"] == "written" and host.values["f_checks"] == "**PPAP 第 2 轮审核中**\n"
    result = Steps(host, ITEM, ROUND, "result", CONTRACT)
    assert result.text("approver", opinion.checks_markdown, 2, "checks")["state"] == "written"
    assert host.values["f_checks"] == opinion.checks_markdown and result.text("admin", opinion.checks_markdown, 2, "checks")["state"] == "unchanged"
    # A later round's text is not taken for this one's, nor a round that did not run to its end for another's.
    assert not any(mark in opinion.checks_markdown for mark in checks_marks(12))
    heading = "第 2 轮没有待核对项。"
    assert any(mark in heading for mark in checks_marks(2)) and not any(mark in heading for mark in checks_marks(1))
    assert {what for _, what in host.writes} == {"checks"} and host.keys["checks"].isdisjoint(host.keys.get("opinion", set()))
    # The files change: it opens with the same line as 「PPAP 审核意见」, all it said stays.
    withdrawal = Steps(host, ITEM, ROUND, "materials", CONTRACT)
    delivered = {"digest": text_digest(opinion.checks_markdown.replace("**", ""))}
    assert withdrawal.notice("admin", 2, "v2", "checks_notice", delivered=delivered, remember={}.setdefault)["state"] == "written"
    assert host.values["f_checks"] == "**审核依据在第 2 轮之后改过，需要重新提交**\n\n" + opinion.checks_markdown
    with pytest.raises(MeegoError, match="meego_output_unavailable"):
        Steps(WorkItem(), ITEM, ROUND, "result", CONTRACT).text("approver", opinion.checks_markdown, 2, "checks")


def test_native_capacity_refusal_preserves_the_full_record_for_the_authorized_control():
    from product.meego_feedback import attachment_notes, attachment_notices, check_groups, checks_notices, opinion_notices
    from product.opinion_sheet import Check, Group, Row, Sheet, render, render_checks

    class Limited(WorkItem):
        def set_markdown(self, user_key, item, key, markdown, idempotency):
            if len(markdown) > 160:
                self.keys.setdefault("rejected", set()).add(idempotency)
                raise MeegoError("meego_field_update_failed", refusal="request", platform=50006)
            assert idempotency not in self.keys["rejected"]
            super().set_markdown(user_key, item, key, markdown, idempotency)

        def set_rich_fields(self, user_key, item, values, idempotency):
            if any(len(value) > 160 for value in values.values()):
                raise MeegoError("meego_field_update_failed", refusal="request", platform=1000053603)
            self.values.update(values)

    host = Limited(
        [
            *DEFINITIONS,
            {"field_key": "f_checks", "field_alias": "ppap_checks", "field_type_key": "multi_text"},
            {"field_key": "feedback", "field_type_key": "multi_text"},
        ]
    )
    steps = Steps(host, ITEM, ROUND, "result", WITH_FEEDBACK)
    files = [{"field_key": "f_plan", "name": "cp.xlsx", "file_version_id": "plan"}]
    rows = (Row("2-1", "G7", "问题" * 100, "补充", "依据甲"), Row("2-2", "G8", "第二项", "修正", "依据乙"))
    checks = (Check("2-S1", "控制计划", "cp.xlsx", "G9", "待核对" * 100, "plan"), Check("2-S2", None, None, "", "确认 [G] < 5%", None))
    sheet = Sheet((Group("file", "file", "控制计划", "cp.xlsx", rows, 2, "plan"),), checks)
    title = "PPAP 第 2 轮意见 · 需修改 2 处"
    for expected in ("written", "unchanged"):
        result = steps.text("writer", render(sheet, title), 2, notes=attachment_notes(2, files, sheet=sheet), note_notices=attachment_notices(2, files, sheet), notices=opinion_notices(title, sheet))
        assert result["state"] == result["attachments"] == expected
        receipt = steps.text("writer", render_checks(2, sheet), 2, "checks", notices=checks_notices(2, sheet))
        assert receipt["state"] == expected and receipt["notice_field"] == "f_checks"
    for key in ("f_opinion", "feedback", "f_checks"):
        assert "cp.xlsx" in host.values[key] and "2 项" in host.values[key] and "PPAP 审核" in host.values[key]
    assert len(host.writes) == 2 and sheet.groups[0].rows == rows
    native = host.field_text("reader", ITEM, "f_checks")
    groups = check_groups(sheet, 2, native, notice=True, digest=receipt["digest"])
    assert [g["file"] for g in groups] == ["cp.xlsx", None]
    assert [(r["number"], r["location"], r["check"]) for g in groups for r in g["rows"]] == [(c.number, c.location, c.check) for c in checks]
    assert not check_groups(sheet, 2, "", notice=True, digest=receipt["digest"])
    assert not check_groups(sheet, 2, checks_notices(1, sheet)[0], notice=True, digest=receipt["digest"])
    assert not check_groups(sheet, 2, native + "已失效", notice=True, digest=receipt["digest"])
    single = Sheet((), checks[:1])
    assert all(value in checks_notices(2, single)[0] for value in ("2-S1", "cp.xlsx", "G9"))
    many = Sheet((), tuple(Check(f"2-S{i}", "控制计划", f"cp-{i}.xlsx", "G9", "待核对", f"plan-{i}") for i in range(50)))
    host.values["f_checks"] = ""
    receipt = steps.text("writer", render_checks(2, many), 2, "checks", notices=checks_notices(2, many))
    assert receipt["state"] == "written"
    assert len(check_groups(many, 2, host.field_text("reader", ITEM, "f_checks"), notice=True, digest=receipt["digest"])) == 50


def test_only_the_visible_unedited_check_can_be_presented_as_structured_data():
    from product.meego_feedback import check_groups, checks_notices
    from product.opinion_sheet import Check, Sheet

    check = Check("1-S1", "追溯说明", "同名.pdf · 444 KB", "第 1 页", "请确认：甲、乙", "trace")
    sheet = Sheet((), (check,))
    visible = "第 1 轮有 1 项待判断。\n1-S1）追溯说明（同名.pdf · 444 KB）第 1 页：请确认：甲、乙"
    digest = text_digest(visible)
    assert not check_groups(sheet, 1, visible, digest=None)
    materials = [{"file_version_id": "trace", "field_key": "trace-source"}]
    files = [{"field_key": "trace-source", "field_name": "追溯资料"}]
    (group,) = check_groups(sheet, 1, visible, digest=digest, materials=materials, files=files)
    assert group["field_name"] == "追溯资料"
    assert group["file"] == check.file and group["document"] == check.document
    assert group["rows"] == [{"kind": "check", "number": check.number, "location": check.location, "check": check.check}]
    assert not check_groups(sheet, 1, visible.replace("乙", "丙"), digest=digest)
    assert not check_groups(sheet, 2, visible, digest=digest)
    assert not check_groups(sheet, 1, checks_notices(1, sheet)[0], digest=digest)
    assert not check_groups(sheet, 1, visible, notice=True, digest=digest)


def test_large_result_delivers_the_file_index_before_the_host_can_lose_the_request():
    from product.meego_feedback import attachment_notes, attachment_notices, opinion_notices
    from product.opinion_sheet import Group, Row, Sheet, render

    class Host(WorkItem):
        def set_rich_fields(self, user_key, item, values, idempotency):
            assert "长原文" not in str(values)
            self.values.update(values)

        def set_markdown(self, user_key, item, key, markdown, idempotency):
            assert "长原文" not in markdown
            super().set_markdown(user_key, item, key, markdown, idempotency)

    host = Host([*DEFINITIONS, {"field_key": "feedback", "field_type_key": "multi_text"}])
    files = [{"field_key": "f_plan", "name": "cp.xlsx", "file_version_id": "plan"}]
    row = Row("2-1", "G7", "长原文" * 50000, "补充", "依据甲")
    sheet = Sheet((Group("file", "file", "控制计划", "cp.xlsx", (row,), 1, "plan"),), ())
    title = "PPAP 第 2 轮意见 · 需修改 1 处"
    steps = Steps(host, ITEM, ROUND, "result", WITH_FEEDBACK)
    for expected in ("written", "unchanged"):
        receipt = steps.text("writer", render(sheet, title), 2, notes=attachment_notes(2, files, sheet=sheet), note_notices=attachment_notices(2, files, sheet), notices=opinion_notices(title, sheet))
        assert receipt["state"] == receipt["attachments"] == expected
        assert receipt["notice_field"] == "f_opinion"
    assert all(value in host.values[key] for key in ("feedback", "f_opinion") for value in ("2-1", "G7", "cp.xlsx", "PPAP 审核"))


def test_compact_delivery_never_replaces_a_permission_error_or_an_unknown_write():
    class Denied(WorkItem):
        def set_markdown(self, user_key, item, key, markdown, idempotency):
            assert markdown == "原始意见"
            raise MeegoError("meego_access_denied", refusal="permission", platform=50006)

    with pytest.raises(MeegoError, match="meego_access_denied"):
        Steps(Denied(), ITEM, ROUND, "result", CONTRACT).text("writer", "原始意见", 1, notices=("查看完整意见",))
    host = WorkItem()
    host.drop.add("opinion")
    assert Steps(host, ITEM, ROUND, "result", CONTRACT).text("writer", "原始意见", 1, notices=("查看完整意见",))["state"] == "unknown"
    assert len(host.keys["opinion"]) == 1


def test_attachment_notes_match_only_unique_originals_and_resolve_cross_file_numbers():
    from product.meego_feedback import attachment_notes
    from product.opinion_sheet import Check, Group, Row, SeeAlso, Sheet

    files = [
        {"field_key": "plan", "name": "same.xlsx", "file_version_id": "plan"},
        {"field_key": "flow", "name": "same.xlsx", "file_version_id": "flow"},
        {"field_key": "plan", "name": "other.pdf", "file_version_id": "other"},
    ]
    row = Row("2-1", "行 18", "未注明尺寸", "补足直径", "依据甲")
    second = Row("2-2", "第七页", "未注明来源", "补足名称", "依据乙")
    sheet = Sheet(
        (
            Group("first", "file", "控制计划", "cp.xlsx", (row,), 1, "plan"),
            Group("also", "file", "流程图", "pf.xlsx", (SeeAlso("2-1", "first", "控制计划"),), 0, "flow"),
            Group("other", "file", "补充文件", "other.pdf", (second,), 1, "other"),
        ),
        (Check("2-S1", None, None, "", "内部问题", None),),
    )
    notes = attachment_notes(2, files, sheet=sheet)
    assert set(notes) == {"plan", "flow"}
    for note in notes.values():
        assert all(text in note for text in (row.number, row.location, row.problem, row.fix, row.basis))
        assert "内部问题" not in note
    assert "另见 2-1" in notes["flow"] and "2-2" not in notes["flow"]
    assert notes["plan"].index("cp.xlsx") < notes["plan"].index("2-1") < notes["plan"].index("other.pdf") < notes["plan"].index("2-2")
    for duplicate in ("plan", "other"):
        ambiguous = attachment_notes(2, [*files, {"field_key": duplicate, "name": "any.xlsx", "file_version_id": "plan"}], sheet=sheet)
        assert "cp.xlsx" not in ambiguous["plan"] and "2-1" not in ambiguous["plan"]
    assert not attachment_notes(2, None, sheet=sheet)


def test_attachment_notes_never_present_a_prefix_as_a_complete_instructions_list():
    from product.meego_feedback import attachment_notes
    from product.opinion_sheet import Group, Row, Sheet

    files = [{"field_key": "plan", "name": "copy.pdf", "file_version_id": "plan"}]
    rows = (Row("2-1", "", "甲" * 35000, "", ""), Row("2-2", "", "尾条", "", ""))
    sheet = Sheet((Group("plan", "file", "控制计划", "copy.pdf", rows, 2, "plan"),), ())
    notes = attachment_notes(2, files, sheet=sheet)
    assert all(row.problem in notes["plan"] for row in rows)


def test_a_feedback_field_must_be_explicitly_bound_and_usable():
    slot = {"field_key": "feedback", "field_type_key": "multi_text"}
    host = WorkItem([*DEFINITIONS, slot])
    Steps(host, ITEM, ROUND, "result", CONTRACT).text("writer", "意见", 1, notes={"f_plan": "单栏意见"})
    assert host.values == {"f_opinion": "意见"}
    for change in ({"field_type_key": "multi_file"}, {"is_obsoleted": True}):
        host = WorkItem([*DEFINITIONS, slot | change])
        with pytest.raises(MeegoError, match="meego_output_invalid"):
            Steps(host, ITEM, ROUND, "result", WITH_FEEDBACK).text("writer", "意见", 1, notes={"f_plan": "单栏意见"})
        assert not host.writes


def test_lost_feedback_receipt_checks_the_whole_note_and_repairs_only_missing_fields():
    class Native(WorkItem):
        def set_rich_fields(self, user_key, item, values, idempotency):
            self._write(user_key, "fields", idempotency)
            self.sent = values
            self.values.update(values)
            raise MeegoError("meego_unavailable", unknown=True)

    host = Native(DEFINITIONS + [{"field_key": "feedback", "field_type_key": "multi_text"}])
    steps = Steps(host, ITEM, ROUND, "result", WITH_FEEDBACK)

    def write():
        return steps.text("writer", "PPAP 第 2 轮意见", 2, notes={"f_plan": "第 2 轮\n\n末条"})

    assert write()["state"] == "written"
    assert write()["state"] == "unchanged" and len(host.writes) == 2
    host.values["feedback"] = "第 2 轮"
    assert write()["attachments"] == "written" and host.sent == {"feedback": "第 2 轮\n\n末条"}
    assert len(host.writes) == 3
    assert steps.notice("writer", 2, "changed", delivered=write(), remember={}.setdefault)["attachments"] == "written"
    assert host.values["feedback"] == ""


def test_locked_attachment_note_leaves_a_partial_opinion_unconfirmed():
    class Locked(WorkItem):
        def set_rich_fields(self, user_key, item, values, idempotency):
            raise MeegoError("meego_access_denied", refusal="permission")

    host = Locked(DEFINITIONS + [{"field_key": "feedback", "field_type_key": "multi_text"}])
    steps = Steps(host, ITEM, ROUND, "result", WITH_FEEDBACK)
    receipts = {}
    result = run(
        [("opinion", lambda user: steps.text(user, "PPAP 第 2 轮意见", 2, notes={"f_plan": "内容"})), ("conclusion", lambda user: steps.conclusion(user, "NG", lambda current: None))],
        ["writer"],
        receipts,
        lambda _done: None,
    )
    assert result["state"] == "waiting_writer"
    assert result["step"] == "opinion" and "opinion" not in receipts
    assert host.values["f_opinion"] and "f_conclusion" not in host.values


@pytest.mark.parametrize("lost", [True, False])
def test_same_title_and_tail_cannot_hide_a_missing_instruction(lost):
    class Truncated(WorkItem):
        def set_markdown(self, user_key, item, key, markdown, idempotency):
            super().set_markdown(user_key, item, key, markdown.replace("2）保留公差 ±0.02 mm", ""), idempotency)
            if lost:
                raise MeegoError("meego_unavailable", unknown=True)

    host = Truncated()
    steps = Steps(host, ITEM, ROUND, "result", CONTRACT)
    text = "**PPAP 第 2 轮意见**\n\n1）首条\n\n2）保留公差 ±0.02 mm\n\n3）末条"
    for _ in range(2):
        assert steps.text("writer", text, 2)["state"] == "unknown"
    assert len(host.writes) == 1
    host.values["f_opinion"] = text
    assert steps.text("writer", text, 2)["state"] == "unchanged"


def test_void_notice_retry_cannot_adopt_a_truncated_record_as_the_original():
    host = WorkItem()
    host.values["f_opinion"] = "**PPAP 第 2 轮意见**\n\n首条\n\n" + "中间项" * 12000 + "\n\n末条"
    steps = Steps(host, ITEM, ROUND, "materials", CONTRACT)
    saved = {}
    delivered = {"digest": text_digest(host.field_text("writer", ITEM, "f_opinion"))}
    assert steps.notice("writer", 2, "changed", delivered=delivered, remember=saved.setdefault)["state"] == "written"
    original = host.values["f_opinion"]
    assert original.count("中间项") == 12000
    host.values["f_opinion"] = original.replace("中间项", "")
    assert steps.notice("writer", 2, "changed", delivered=delivered, remember=saved.setdefault)["state"] == "unknown"
    assert len(host.writes) == 1


def test_a_result_can_add_the_void_warning_and_cannot_remove_it_on_retry():
    host = WorkItem()
    steps = Steps(host, ITEM, ROUND, "result", CONTRACT)
    opinion = "PPAP 第 2 轮意见\n\n请补频次"
    host.values["f_opinion"] = opinion
    void = void_text(2) + "\n\n" + opinion
    assert steps.text("writer", void, 2)["state"] == "written"
    assert host.values["f_opinion"] == void
    assert steps.text("writer", opinion, 2)["state"] == "kept"
    assert host.values["f_opinion"] == void and len(host.writes) == 1


def test_withdrawal_never_clears_a_changed_option_or_relabels_a_manual_opinion():
    host = WorkItem()
    host.values.update(f_conclusion=IDS["不符合"], f_opinion="人工签署")
    steps = Steps(host, ITEM, ROUND, "materials", CONTRACT)
    assert steps.clear_conclusion("writer", "change", IDS["符合"])["state"] == "kept"
    assert steps.notice("writer", 2, "change", delivered={"digest": text_digest("原意见")}, remember={}.setdefault)["state"] == "kept"
    assert not host.writes


def test_reader_must_see_the_original_in_the_configured_node_before_feedback_is_published():
    scope = {"kind": "node", "template_id": "mechanical", "node_id": "files"}

    class Native(WorkItem):
        def work_item_files(self, user_key, item, bound, *, scope):
            visible = {("f_plan", "a1")} if scope["node_id"] == "other" else set()
            return {"visible_sources": visible}

        def field_values(self, user_key, item, field_keys):
            return {**super().field_values(user_key, item, field_keys), "f_plan": [{"uid": "a1", "name": "plan.xlsx"}]}

    host = Native()
    steps = Steps(host, ITEM, ROUND, "result", {**CONTRACT, "scope": scope})
    receipt = steps.text("writer", "本轮意见", 2, reader_key="supplier", materials=[{"field_key": "f_plan", "uid": "a1"}])
    assert receipt["state"] not in DONE and not host.writes


def test_rebinding_withdraws_only_the_owned_text_and_keeps_the_other_delivery_receipts():
    class Native(WorkItem):
        def set_rich_fields(self, user_key, item, values, idempotency):
            self.values.update(values)

    host = Native([*DEFINITIONS, {"field_key": "f_checks", "field_type_key": "multi_text"}, {"field_key": "new_checks", "field_type_key": "multi_text"}])
    previous = Steps(host, ITEM, ROUND, "result", CONTRACT)
    proof = previous.text("writer", "原核对项", 1, "checks")
    receipts = {"materials": {"paused": True}, "opinion": previous.text("writer", "原意见", 1), "checks": proof}
    host.values["f_opinion"] = "保留人工修改"
    confirmation = {"outputs": {**OUTPUTS, "checks": "new_checks"}, "revision": 2}
    assert previous.retire("writer", receipts, confirmation)["state"] == "written"
    assert host.values["f_checks"] == ""
    kept = previous.rebind_receipts(receipts, confirmation["outputs"])
    assert kept["opinion"] == receipts["opinion"] and "checks" not in kept
    active = Steps(host, ITEM, ROUND, "result", CONTRACT, confirmation)
    assert active.text("writer", "原核对项", 1, "checks")["state"] == "written"
    assert host.values["new_checks"] == "原核对项" and host.values["f_opinion"] == "保留人工修改"
    host.values["f_checks"] = "旧字段已修改"
    previous.retire("writer", receipts, confirmation)
    assert host.values["f_checks"] == "旧字段已修改"
