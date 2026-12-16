"""The audit task's state machine: events, effects, issues and the next action, with no I/O."""

import uuid

import pytest
from product import workflow as w

TASK = str(uuid.uuid4())
FOLDER = {"kind": "folder", "token": "fld"}


def listed(*names, extra=()):
    return [*({"token": "t-" + name, "name": name, "type": "file"} for name in names), *extra]


def version(name, sha=None):
    return {"file_id": "f-" + name, "id": "v-" + name, "sha256": sha or "sha-" + name, "original_filename": name, "byte_size": 1}


def prepared(*names, shas=None):
    """A task whose files are all imported and scheduled for their check."""
    state = w.apply(w.new_state(FOLDER, {"customer": "UAES", "deep_mode": False}), {"type": "discovered", "files": listed(*names)})
    for name in names:
        state = w.apply(state, {"type": "imported", "token": "t-" + name, "version": version(name, (shas or {}).get(name))})
        state = w.apply(state, {"type": "check_scheduled", "token": "t-" + name, "validation_id": "c-" + name})
    return state


def open_issues(state, facts):
    """The issues, without the note on where material comes from (always there before the audit starts)."""
    return [issue for issue in w.issues(TASK, state, facts) if issue["code"] != "SOURCES"]


def checks(**states):
    return {"validations": {"c-" + name: {"state": state, "reasons": []} for name, state in states.items()}}


def audit_row(name, match="matched", selection="selected", **more):
    checked = {"validation_id": "c-" + name, "validation": {"state": "valid", "reasons": []}}
    return {"file": version(name), "selection": selection, "removal_reason": None, **checked, "match": {"state": match, "rule": {"id": "r1", "title": "规则"}}, **more}


def audit(*rows, state="pending_confirm", **more):
    return {"id": TASK, "state": state, "files": list(rows), "input_revision": 0, "customer_preference": "UAES", "confirmation_basis_digest": "q1", "estimated_points": 2, "deep_mode": False, **more}


@pytest.mark.parametrize(
    "text,expected",
    [
        ("https://x.feishu.cn/drive/folder/AbC_123?from=share", {"kind": "folder", "token": "AbC_123"}),
        ("AbC_123", {"kind": "folder", "token": "AbC_123"}),
        ("https://x.feishu.cn/sheets/sht9", {"kind": "file", "token": "sht9", "doc_type": "sheet"}),
        ("https://x.larkoffice.com/file/box1", {"kind": "file", "token": "box1", "doc_type": "file"}),
    ],
)
def test_a_source_is_a_feishu_folder_or_file_link(text, expected):
    assert w.parse_source(text) == expected


@pytest.mark.parametrize("text,code", [("https://example.com/a.xlsx", "not_a_feishu_link"), ("/Users/me/a.xlsx", "not_a_feishu_link"), ("https://x.feishu.cn/wiki/wk1", "wiki_link_not_supported")])
def test_anything_else_is_not_a_source(text, code):
    with pytest.raises(w.Rejected, match=code):
        w.parse_source(text)


def test_a_new_task_first_reads_the_folder_then_imports_every_file_at_once():
    state = w.new_state(FOLDER, {})
    assert w.effects(state, {}) == [{"type": "discover"}]
    state = w.apply(state, {"type": "discovered", "files": listed("a.xlsx", "b.pdf", extra=[{"token": "sub", "name": "旧版", "type": "folder"}, {"token": "mm", "name": "脑图", "type": "mindnote"}])})
    assert [e["token"] for e in w.effects(state, {})] == ["t-a.xlsx", "t-b.pdf"]
    codes = {issue["code"]: issue for issue in w.issues(TASK, state, {})}
    assert set(codes) == {"SUBFOLDER_NOT_READ", "UNSUPPORTED_FILE", "SOURCES"} and not any(issue["blocking"] for issue in codes.values())
    # More material can be added from the start, only from a link the user gives.
    assert [a["id"] for a in codes["SOURCES"]["allowed_actions"]] == ["add_source"] and codes["SOURCES"]["allowed_actions"][0]["input_schema"]["required"] == ["source"]


def test_one_failed_file_keeps_the_others_and_every_failure_is_reported():
    state = w.apply(w.new_state(FOLDER, {}), {"type": "discovered", "files": listed("a", "b", "c", "d")})
    for name in ("a", "b"):
        state = w.apply(state, {"type": "imported", "token": "t-" + name, "version": version(name)})
        state = w.apply(state, {"type": "check_scheduled", "token": "t-" + name, "validation_id": "c-" + name})
    for name in ("c", "d"):
        state = w.apply(state, {"type": "import_failed", "token": "t-" + name, "code": "feishu_download_failed"})
    facts = checks(a="valid", b="valid")
    (create,) = w.effects(state, facts)
    assert create["type"] == "create_audit" and [f["file_version_id"] for f in create["files"]] == ["v-a", "v-b"]
    failed = [issue for issue in w.issues(TASK, state, facts) if issue["code"] == "IMPORT_FAILED"]
    assert [issue["subject"]["filename"] for issue in failed] == ["c", "d"]
    assert [a["id"] for a in failed[0]["allowed_actions"]] == ["retry", "exclude"]
    view = w.project(TASK, state, facts)
    assert view["phase"] == "preparing" and view["result"]["stages"][1]["state"] == "partial"


def test_a_stage_waits_for_the_one_before_it():
    state = prepared("a", "b")
    assert w.effects(state, checks(a="valid", b="checking")) == []
    assert w.project(TASK, state, checks(a="valid", b="checking"))["next"]["kind"] == "wait"
    assert w.effects(state, checks(a="valid", b="valid"))[0]["type"] == "create_audit"


def test_an_unreadable_file_is_an_issue_and_the_readable_ones_go_on():
    state = prepared("a", "b")
    facts = checks(a="valid", b="invalid")
    assert [f["file_version_id"] for f in w.effects(state, facts)[0]["files"]] == ["v-a"]
    (issue,) = open_issues(state, facts)
    assert issue["code"] == "FILE_UNREADABLE" and issue["blocking"]


def test_the_same_content_twice_is_audited_once_and_said_so():
    state = prepared("a", "copy", shas={"a": "same", "copy": "same"})
    facts = checks(a="valid", copy="valid")
    assert [f["file_version_id"] for f in w.effects(state, facts)[0]["files"]] == ["v-a"]
    (issue,) = open_issues(state, facts)
    assert issue["code"] == "DUPLICATE_CONTENT" and not issue["blocking"]


def test_a_repeated_event_or_decision_changes_nothing_and_a_reused_request_is_a_conflict():
    state = prepared("a", "b")
    decision = {"type": "decided", "request_id": "r1", "issue_id": "i1", "action_id": "exclude", "subject": "t-b"}
    once = w.apply(state, decision)
    assert w.apply(once, decision) == once
    assert w.apply(once, {"type": "imported", "token": "t-a", "version": version("a")}) == once
    with pytest.raises(w.Rejected, match="request_conflict"):
        w.apply(once, {**decision, "action_id": "retry"})


def test_only_an_action_the_open_issue_lists_is_accepted():
    state = w.apply(prepared("a"), {"type": "import_failed", "token": "t-a", "code": "x"})
    found = w.issues(TASK, state, {})
    issue, action = w.find_issue(found, found[0]["id"], "exclude")
    assert action["id"] == "exclude"
    with pytest.raises(w.Rejected, match="action_not_allowed"):
        w.find_issue(found, issue["id"], "mark_pass")
    with pytest.raises(w.Rejected, match="issue_not_open"):
        w.find_issue(found, "iss_gone", "exclude")
    with pytest.raises(w.Rejected, match="action_not_allowed"):
        w.apply(state, {"type": "decided", "request_id": "r", "issue_id": issue["id"], "action_id": "mark_pass", "subject": "t-a"})


def test_a_decision_redoes_only_what_depends_on_it():
    state = w.apply(prepared("a", "b"), {"type": "audit_created"})
    facts = {**checks(a="valid", b="valid"), "audit": audit(audit_row("a"), audit_row("b"))}
    assert w.effects(state, facts) == []
    state = w.apply(state, {"type": "decided", "request_id": "r1", "issue_id": "i", "action_id": "exclude", "subject": "t-b"})
    (revise,) = w.effects(state, facts)
    assert revise["type"] == "revise_audit" and revise["expected_revision"] == 0
    assert {f["file_version_id"]: f["selection"] for f in revise["files"]} == {"v-a": "selected", "v-b": "removed"}
    # Once the audit task holds the revision, nothing is left to do.
    after = {**facts, "audit": audit(audit_row("a"), audit_row("b", selection="removed"), input_revision=1)}
    assert w.effects(state, after) == []


def test_a_task_from_before_every_task_named_its_rule_set_is_asked_for_one_even_when_its_files_matched():
    state = w.apply(prepared("a"), {"type": "audit_created"})
    state["options"]["customer"] = None
    customers = [{"key": "UAES", "name": "联电科技/UAES"}, {"key": "蔚来", "name": "蔚来/Nio"}]
    facts = {**checks(a="valid"), "audit": audit(audit_row("a"), customer_preference=None), "customers": {"customers": customers}}
    view = w.project(TASK, state, facts)
    assert view["phase"] == "awaiting_decision"
    (issue,) = [issue for issue in view["issues"] if issue["code"] != "SOURCES"]
    # The choice submits the rule set's key and reads as its registered name.
    assert issue["code"] == "CUSTOMER_REQUIRED"
    assert [(a["id"], a["label"]) for a in issue["allowed_actions"]] == [("set_customer:UAES", "按「联电科技/UAES」审"), ("set_customer:蔚来", "按「蔚来/Nio」审")]
    assert view["next"] == {"kind": "user_action", "issue_id": issue["id"], "prompt": issue["message"], "resolve_with": "resolve_issue"}
    state = w.apply(state, {"type": "decided", "request_id": "r1", "issue_id": issue["id"], "action_id": "set_customer:蔚来", "subject": None})
    assert w.effects(state, facts)[0]["customer_preference"] == "蔚来"


def test_a_folder_that_changed_is_the_users_decision_and_a_refresh_follows_it():
    state = w.apply(prepared("a", "b"), {"type": "audit_created"})
    facts = {**checks(a="valid", b="valid"), "audit": audit(audit_row("a"), audit_row("b"))}
    state = w.apply(state, {"type": "source_changed", "listing": "new", "added": ["t-c"], "removed": ["t-b"]})
    view = w.project(TASK, state, facts)
    assert view["phase"] == "awaiting_decision" and view["issues"][0]["code"] == "SOURCE_CHANGED"
    kept = w.apply(state, {"type": "decided", "request_id": "r1", "issue_id": "i", "action_id": "keep_snapshot", "subject": None})
    assert kept["listing"] == "new" and w.project(TASK, kept, facts)["phase"] == "ready_to_confirm"
    fresh = w.apply(state, {"type": "decided", "request_id": "r2", "issue_id": "i", "action_id": "refresh", "subject": None})
    assert w.effects(fresh, facts) == [{"type": "discover"}]
    fresh = w.apply(fresh, {"type": "discovered", "files": listed("a", "c")})
    assert fresh["files"]["t-b"]["excluded"] == "removed_from_source"
    assert [e["token"] for e in w.effects(fresh, facts)] == ["t-c"]


def test_the_quote_is_what_confirming_starts_and_next_never_confirms_by_itself():
    state = w.apply(prepared("a"), {"type": "audit_created"})
    facts = {**checks(a="valid"), "audit": audit(audit_row("a"), confirmation_scope={"target_file_version_ids": ["v-a"], "reference_file_version_ids": []})}
    view = w.project(TASK, state, facts)
    assert view["phase"] == "ready_to_confirm"
    assert view["result"]["quote"] == {"quote_id": "q1", "points": 2, "mode": "standard", "files_to_audit": 1, "reference_files": 0, "estimated_time": None}
    assert view["next"]["kind"] == "user_action" and view["next"]["then"] == {"tool": "confirm_audit", "arguments": {"task_id": TASK, "quote_id": "q1"}}
    assert view["result"]["summary"] == "已准备好：标准模式审核 1 份文件，预计扣 2 点。你同意后才会开始。"


@pytest.mark.parametrize(("code", "actions"), [("B01", ["exclude", "add_source"]), ("B02", ["exclude"]), ("B03", ["exclude", "add_source"])])
def test_file_precheck_blocks_hold_the_start_and_offer_actions_for_their_cause(code, actions):
    state = w.apply(prepared("a"), {"type": "audit_created"})
    block = {"code": code, "level": "block", "scope": "file", "problem": "文件受理阻断", "filename": "a", "file_version_id": "v-a", "number": "B-01"}
    facts = {**checks(a="valid"), "audit": audit(audit_row("a")), "precheck": {"conclusion": "fail", "blocks": [block], "warnings": []}}
    view = w.project(TASK, state, facts)
    (issue,) = [item for item in view["issues"] if item["code"].startswith("PRECHECK_")]
    assert view["phase"] == "awaiting_decision" and issue["blocking"] and issue["severity"] == "blocking"
    assert [action["id"] for action in issue["allowed_actions"]] == actions
    assert issue["subject"]["key"] == "t-a"


def test_precheck_in_progress_or_failed_never_invites_confirmation():
    state = w.apply(prepared("a"), {"type": "audit_created"})
    progress = {"state": "running", "completed": 0, "total": 1, "attempt": 1}
    facts = {**checks(a="valid"), "audit": audit(audit_row("a")), "precheck_progress": progress}
    view = w.project(TASK, state, facts)
    assert view["phase"] == "preparing" and view["next"]["kind"] == "wait" and "quote" not in view["result"]
    assert "预检" in view["result"]["summary"] and "0/1" in view["result"]["summary"]
    progress.update(state="failed", error="resource_exhausted")
    failed = w.project(TASK, state, facts)
    assert failed["phase"] == "awaiting_decision" and "quote" not in failed["result"]
    assert "资源不足" in failed["next"]["prompt"]
    assert [a["id"] for a in failed["issues"][0]["allowed_actions"]] == ["retry_precheck"]
    progress.update(attempt=2)
    assert w.project(TASK, state, facts)["next"]["issue_id"] != failed["next"]["issue_id"]


def test_precheck_issues_offer_input_actions_and_the_stage_counts_other_clause_warnings():
    state = w.apply(prepared("a"), {"type": "audit_created"})
    warning = {"level": "warn", "problem": "需要核对", "filename": "a", "file_version_id": "v-a"}
    warnings = [
        {**warning, "code": "SCAN", "scope": "file", "number": "W-01"},
        {**warning, "code": "READ", "scope": "file", "number": "W-02"},
        {**warning, "code": "CP:1", "scope": "content", "action_kind": "supply", "number": "W-03"},
        {**warning, "code": "CP:2", "scope": "content", "action_kind": "complete_field", "number": "W-04"},
        {**warning, "code": "CP:3", "scope": "content", "action_kind": "verify", "number": "W-05"},
    ]
    facts = {**checks(a="valid"), "audit": audit(audit_row("a")), "precheck": {"conclusion": "pass", "blocks": [], "warnings": warnings, "unreviewed": 4}}
    view = w.project(TASK, state, facts)
    shown = [item for item in view["issues"] if item["code"].startswith("PRECHECK_")]
    assert view["phase"] == "ready_to_confirm"
    assert [(item["code"], item["severity"], [action["id"] for action in item["allowed_actions"]]) for item in shown] == [
        ("PRECHECK_SCAN", "info", ["add_source"]),
        ("PRECHECK_READ", "info", ["add_source"]),
        ("PRECHECK_CP:1", "info", ["add_source"]),
    ]
    (stage,) = [stage for stage in view["result"]["stages"] if stage["stage"] == "precheck"]
    assert stage == {"stage": "precheck", "state": "completed", "conclusion": "pass", "content_warnings": 2, "unreviewed": 4}


def test_a_finished_audit_asks_its_open_questions_and_then_points_at_the_results():
    state = w.apply(prepared("a"), {"type": "audit_created"})
    done = audit(audit_row("a"), state="completed", conclusion="NG", round_id="round")
    question = {"file_version_id": "v-a", "field": "sop", "prompt": "SOP 阶段已勾选？", "answer_type": "boolean", "fingerprint": "fp", "answered": False}
    asked = w.project(TASK, state, {"audit": done, "questions": {"questions": [question]}})
    assert asked["phase"] == "completed" and asked["next"]["kind"] == "user_action"
    assert asked["issues"][0]["allowed_actions"][0]["input_schema"]["properties"]["value"] == {"type": "boolean"}
    answered = w.project(TASK, state, {"audit": done, "questions": {"questions": [{**question, "answered": True}]}})
    assert answered["issues"] == [] and answered["next"] == {"kind": "call_tool", "tool": "get_results", "arguments": {"task_id": TASK}}
    assert answered["result"]["audit"]["conclusion"] == "NG"


def test_a_failed_report_leaves_the_conclusion_alone():
    state = w.apply(prepared("a"), {"type": "audit_created"})
    row = audit_row("a", audit={"conclusion": "NG", "execution": "completed", "report": {"state": "failed", "report_id": "rep", "regenerate_allowed": True}})
    view = w.project(TASK, state, {"audit": audit(row, state="completed", conclusion="NG", round_id="round")})
    (issue,) = view["issues"]
    assert issue["code"] == "REPORT_FAILED" and not issue["blocking"] and view["result"]["audit"]["conclusion"] == "NG"
    assert view["result"]["files"][0]["conclusion"] == "NG" and view["result"]["files"][0]["report"] == "failed"


def test_a_closed_task_does_nothing_more():
    state = w.apply(prepared("a"), {"type": "decided", "request_id": "r", "issue_id": "i", "action_id": "close", "subject": None})
    assert w.effects(state, checks(a="valid")) == [] and w.project(TASK, state, {})["phase"] == "closed"


def test_an_audit_started_elsewhere_is_read_as_a_task_without_a_folder():
    state = w.new_state({"kind": "task", "token": TASK}, {})
    state.update(manifest=[], audit=True, external=True)
    view = w.project(TASK, state, {"audit": audit(audit_row("a"), state="reviewing")})
    assert view["phase"] == "auditing" and view["result"]["stages"] == [] and view["result"]["files"][0]["filename"] == "a"
    assert w.effects(state, {"audit": audit(audit_row("a"))}) == []


def test_checks_that_did_not_run_are_said_to_be_unfinished_never_passed():
    state = w.apply(prepared("a", "b"), {"type": "audit_created"})
    failed = audit_row("a", audit={"execution": "review_failed", "conclusion": "UNKNOWN", "counts": {"error_count": 4}, "report": {"state": "not_eligible"}})
    done = audit_row("b", audit={"execution": "completed", "conclusion": "NG", "counts": {"error_count": 0}, "report": {"state": "ready"}})
    view = w.project(TASK, state, {"audit": audit(failed, done, state="completed", conclusion="ERROR", round_id="round")})
    (issue,) = view["issues"]
    assert issue["code"] == "CHECK_NOT_COMPLETED" and issue["subject"]["filename"] == "a" and "4 个检查项" in issue["message"] and not issue["blocking"]
    assert view["result"]["audit"]["conclusion"] == "ERROR"


def test_a_finished_audit_is_read_while_its_reports_are_still_being_made():
    state = w.apply(prepared("a"), {"type": "audit_created"})
    row = audit_row("a", audit={"conclusion": "NG", "execution": "completed", "report": {"state": "generating"}})
    running = audit(row, state="reviewing", execution="completed", conclusion="NG", round_id="round")
    view = w.project(TASK, state, {"audit": running})
    assert view["phase"] == "completed" and view["next"] == {"kind": "call_tool", "tool": "get_results", "arguments": {"task_id": TASK}}
    assert view["result"]["files"][0]["report"] == "generating"
    still = audit(row, state="reviewing", execution="running", round_id="round")
    assert w.project(TASK, state, {"audit": still})["phase"] == "auditing"


def test_a_recheck_suggestion_names_the_check_not_its_whole_clause():
    state = w.apply(prepared("a"), {"type": "audit_created"})
    done = audit(audit_row("a"), state="completed", conclusion="NG", round_id="round")
    clause = "PFMEA中S/O/D均为1~10的整数；超出范围或为空则不通过；\nS与失效后果匹配……" * 3
    named = {"item_key": "k1", "item": clause, "name": "S/O/D 评分是否合理", "file": "PFMEA.pdf", "hint": {}}
    unnamed = {"item_key": "k2", "item": clause, "name": None, "file": None, "hint": {}}
    first, second = w.project(TASK, state, {"audit": done, "hints": [named, unnamed]})["issues"]
    assert first["message"] == "「PFMEA.pdf」的检查项「S/O/D 评分是否合理」这次的结论与之前的结果不同，建议人工复核。"
    assert "超出范围" not in second["message"] and len(second["message"]) < 80


@pytest.mark.parametrize(
    ("package", "states", "said"),
    [
        (None, ["pending"], "逐文件报告生成中（已完成 0/1）。"),
        (None, ["ready", "generating"], "逐文件报告生成中（已完成 1/2）。"),
        (None, ["ready", "failed"], "逐文件报告已就绪 1 份，生成失败 1 份。"),
        (None, ["ready", "ready"], "逐文件报告已就绪 2 份。"),
        (None, [], ""),
        # The round's package report is said on its own, first (#385), and plainly when it failed or there is none.
        ({"state": "ready", "backfill_on_open": False}, ["ready", "ready"], "整包审核报告已就绪；逐文件报告已就绪 2 份。"),
        ({"state": "generating", "backfill_on_open": False}, ["ready"], "整包审核报告生成中；逐文件报告已就绪 1 份。"),
        ({"state": "failed", "backfill_on_open": False}, ["ready"], "整包审核报告生成失败；逐文件报告已就绪 1 份。"),
        ({"state": "not_eligible", "backfill_on_open": False}, [], "这一轮没有整包审核报告。"),
        (
            {"state": "not_eligible", "backfill_on_open": True},
            ["ready"],
            "这一轮还没有整包审核报告，在网页打开它的审核报告页会生成一次，不收费；生成后才能签发和交付飞书报告文档；逐文件报告已就绪 1 份。",
        ),
    ],
)
def test_reports_still_being_made_are_never_counted_as_none(package, states, said):
    assert w.reports_text(package, states, conclusion="NG", signed=False) == said


def test_a_round_with_a_technical_error_is_not_promised_signing_once_its_package_report_is_made():
    """#385: a round that ended before package reports and has a technical error is never signed or delivered, so
    making its package report is not said to allow either."""
    said = w.reports_text({"state": "not_eligible", "backfill_on_open": True}, ["ready"], conclusion="ERROR", signed=False)
    assert said == "这一轮还没有整包审核报告，在网页打开它的审核报告页会生成一次，不收费；逐文件报告已就绪 1 份。"
    assert "签发" not in w.backfill_on_open("ERROR", signed=False) and "签发" in w.backfill_on_open("UNKNOWN", signed=False)


def test_a_signed_round_without_its_package_report_is_told_only_its_document_waits_for_it():
    """#385 server3-3: a round signed before package reports is not told it can be signed once the report is made."""
    said = w.reports_text({"state": "not_eligible", "backfill_on_open": True}, ["ready"], conclusion="NG", signed=True)
    assert said == "这一轮还没有整包审核报告，在网页打开它的审核报告页会生成一次，不收费；生成后才能交付飞书报告文档；逐文件报告已就绪 1 份。"
    assert w.backfill_on_open("ERROR", signed=True) == w.backfill_on_open("ERROR", signed=False)


def test_a_round_without_its_package_report_is_not_offered_for_signing_or_delivery_until_its_report_page_makes_it():
    state = w.apply(prepared("a"), {"type": "audit_created"})
    done = audit(audit_row("a"), state="completed", conclusion="NG", round_id="round", creator={"mine": True})
    unsigned = {"state": "unsigned"}
    offered = w.project(TASK, state, {"audit": {**done, "package_report": {"state": "ready", "backfill_allowed": False}}, "signoff": unsigned})
    assert {"sign_round", "publish_report"} <= {action["tool"] for action in offered["available_actions"]}
    assert offered["result"]["audit"]["package_report"] == {"state": "ready", "backfill_on_open": False}
    earlier = w.project(TASK, state, {"audit": {**done, "package_report": {"state": "not_eligible", "backfill_allowed": True}}, "signoff": unsigned})
    assert not {"sign_round", "publish_report"} & {action["tool"] for action in earlier["available_actions"]}
    assert w.backfill_on_open("NG", signed=False).removesuffix("。") in earlier["result"]["summary"]
    # A round with a technical error is not told it signs once the report is made.
    errored = audit(audit_row("a"), state="completed", conclusion="ERROR", round_id="round", creator={"mine": True})
    told = w.project(TASK, state, {"audit": {**errored, "package_report": {"state": "not_eligible", "backfill_allowed": True}}, "signoff": unsigned})
    assert w.backfill_on_open("ERROR", signed=False).removesuffix("。") in told["result"]["summary"] and "签发" not in told["result"]["summary"]
    # Nor is a round already signed.
    signed = w.project(TASK, state, {"audit": {**done, "package_report": {"state": "not_eligible", "backfill_allowed": True}}, "signoff": {"state": "signed"}})
    assert "生成后才能交付飞书报告文档" in signed["result"]["summary"] and "签发" not in signed["result"]["summary"]


@pytest.mark.parametrize(
    ("item", "kind"),
    [
        ({"token": "fld1", "name": "资料", "type": "folder"}, "folder"),
        ({"token": "fil1", "name": "控制计划.xlsx", "type": "file"}, "file"),
        ({"token": "dox1", "name": "说明", "type": "docx", "url": "https://acme.feishu.cn/docx/dox1"}, "file"),
        ({"token": "sht1", "name": "表", "type": "sheet", "url": "https://acme.feishu.cn/sheets/OTHER"}, "file"),
        ({"token": "bas1", "name": "台账", "type": "bitable"}, "file"),
    ],
)
def test_every_listed_item_source_is_read_back_as_that_item(item, kind):
    parsed = w.parse_source(w.source_of(item))
    assert parsed["kind"] == kind and parsed["token"] == item["token"]


def test_items_that_cannot_be_audited_have_no_source():
    assert w.source_of({"token": "m1", "name": "脑图", "type": "mindnote"}) is None


def test_an_unreadable_folder_suggests_a_file_link():
    assert "如果这是一个文件，请用文件链接" in w.unreadable_source("folder", False)
    assert w.unreadable_source("file", False).startswith("读不到这个飞书文件。")


FILE = {"kind": "file", "token": "t-b", "doc_type": "file"}


def decide(state, action, value=None, request_id="r1"):
    return w.apply(state, {"type": "decided", "request_id": request_id, "issue_id": "i", "action_id": action, "subject": None, **({"value": value} if value else {})})


def test_a_source_that_cannot_be_read_is_replaced_in_the_same_task():
    state = w.apply(w.new_state(FOLDER, {}), {"type": "discover_failed", "code": "feishu_folder_not_found", "source": "fld"})
    (issue,) = w.issues(TASK, state, {})
    assert issue["code"] == "SOURCE_UNREADABLE" and [a["id"] for a in issue["allowed_actions"]] == ["replace_source", "retry"]
    assert issue["allowed_actions"][0]["input_schema"]["required"] == ["source"]
    state = decide(state, "replace_source", {"source": FILE})
    # The link the user gave is read instead; the unreadable one is gone with its issue.
    assert w.sources(state) == [FILE] and w.effects(state, {}) == [{"type": "discover"}]
    state = w.apply(state, {"type": "discovered", "files": listed("b")})
    assert [i["code"] for i in w.issues(TASK, state, {})] == ["SOURCES"]


def test_a_missing_file_is_added_to_the_same_task_and_the_price_follows():
    state = w.apply(prepared("a"), {"type": "audit_created"})
    warning = {"code": "W01", "level": "warn", "scope": "file", "problem": "缺少同零件的过程流程图", "filename": "a", "file_version_id": "v-a", "number": "W-01"}
    facts = {**checks(a="valid"), "audit": audit(audit_row("a")), "precheck": {"blocks": [], "warnings": [warning]}}
    before = w.project(TASK, state, facts)
    (told,) = [i for i in before["issues"] if i["code"] == "PRECHECK_W01"]
    assert "add_source" in [a["id"] for a in told["allowed_actions"]]
    state = decide(state, "add_source", {"source": FILE})
    assert w.sources(state) == [FOLDER, FILE] and w.effects(state, facts) == [{"type": "discover"}]
    # Both sources are read again; the new file is imported, checked and added to the same audit task.
    state = w.apply(state, {"type": "discovered", "files": listed("a", "b")})
    state = w.apply(state, {"type": "imported", "token": "t-b", "version": version("b")})
    state = w.apply(state, {"type": "check_scheduled", "token": "t-b", "validation_id": "c-b"})
    (revise,) = w.effects(state, {**facts, **checks(a="valid", b="valid")})
    assert revise["type"] == "revise_audit" and [f["file_version_id"] for f in revise["files"]] == ["v-a", "v-b"]
    # The audit task, revised, answers with a new quote and without the warning.
    revised = audit(audit_row("a"), audit_row("b"), confirmation_basis_digest="q2", input_revision=1)
    after = w.project(TASK, state, {**checks(a="valid", b="valid"), "audit": revised, "precheck": {"blocks": [], "warnings": []}})
    assert after["result"]["quote"]["quote_id"] == "q2" != before["result"]["quote"]["quote_id"]
    assert not [i for i in after["issues"] if i["code"].startswith("PRECHECK_")]


def test_independent_problems_are_all_shown_at_once():
    state = prepared("a", "b", "c")
    state = w.apply(state, {"type": "import_failed", "token": "t-c", "code": "feishu_download_failed"})
    codes = sorted(i["code"] for i in open_issues(state, checks(a="valid", b="invalid")))
    assert codes == ["FILE_UNREADABLE", "IMPORT_FAILED"]
