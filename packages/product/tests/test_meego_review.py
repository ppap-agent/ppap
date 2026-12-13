"""A review of a handed-in round: which control a node shows, what the reviewer takes a stance on, and what it says."""

from io import BytesIO
from zipfile import ZipFile

import pytest
from openpyxl import load_workbook
from product.meego_review import (
    LIST_HEADER,
    ROLLBACK_REASON_LIMIT,
    STALE_TEXT,
    WORDS_LIMIT,
    Refused,
    checks_markdown,
    list_name,
    list_workbook,
    mode,
    overall,
    pending_items,
    returned_items,
    returned_markdown,
    review_marks,
    rollback_reason,
    validate,
)
from product.opinion_sheet import Check, Group, Row, SeeAlso, Sheet, sheet_json
from product.settings import MeegoReviewPath


def node(key, state, owners=(), *, id=None):
    return {"id": id or key, "key": key, "name": key, "state": state, "owners": list(owners), "began_at": None, "finished_at": None}


def flow(*nodes, connections=(("handin", "review"), ("handin", "plan"), ("review", "board"))):
    return {
        "nodes": list(nodes),
        "connections": list(connections),
        "review_path": MeegoReviewPath(work_item_type_key="story", template_id=1, versions=frozenset({1}), handin="handin", review="review"),
    }


def handed(**changes):
    return {"node_key": "handin", "handin": "done", "voided": None, "review_state": None, **changes}


REVIEWING = flow(node("handin", "done", ["supplier"]), node("review", "ongoing", ["sqe"], id="id-review"), node("plan", "ongoing", ["planner"]), node("board", "unreached", ["chair"]))


def test_only_the_registered_handin_node_submits_before_the_first_round():
    for handoff in (None, handed(node_key=None)):
        assert mode(REVIEWING, "review", "sqe", handoff) == mode(REVIEWING, None, "sqe", handoff) == "readonly"
        assert mode(REVIEWING, "handin", "supplier", handoff) == "submit"
    # The hand-in node, by its key or its id, and by its key when the workflow cannot be read.
    again = flow(node("handin", "ongoing", ["supplier"], id="id-handin"), node("review", "unreached", ["sqe"]))
    assert mode(again, "handin", "supplier", handed(handin="refused")) == mode(again, "id-handin", "anyone", handed()) == mode(None, "handin", "supplier", handed()) == "submit"


def test_the_owner_of_the_node_after_the_hand_in_node_confirms_while_it_is_under_way_and_the_round_is_handed_in():
    # By the node's key or its id.
    assert mode(REVIEWING, "review", "sqe", handed()) == mode(REVIEWING, "id-review", "sqe", handed()) == "confirm"
    assert mode(REVIEWING, "plan", "planner", handed()) == "readonly"
    # A review that is being carried out, or whose rollback was refused, is still the reviewer's to finish.
    assert {mode(REVIEWING, "review", "sqe", handed(review_state=state)) for state in ("writing", "failed")} == {"confirm"}
    # Files changed after the hand-in: the reviewer still confirms, and can only reject (``validate``).
    assert mode(REVIEWING, "review", "sqe", handed(voided="materials")) == "confirm"


def test_precheck_is_not_a_review_and_reopening_it_blocks_the_review():
    graph = flow(
        node("handin", "done"),
        node("pre", "ongoing", ["operator"]),
        node("review", "ongoing", ["sqe"]),
        node("plan", "ongoing", ["other"]),
        connections=(("handin", "pre"), ("pre", "review"), ("handin", "plan")),
    )
    graph["review_path"] = graph["review_path"].model_copy(update={"precheck": "pre"})
    assert mode(graph, "pre", "operator", handed()) == "readonly"
    assert mode(graph, "review", "sqe", handed()) == "readonly"
    graph["nodes"][1]["state"] = "done"
    assert mode(graph, "review", "sqe", handed()) == "confirm"
    assert mode(graph, "plan", "other", handed()) == "readonly"
    graph["connections"].remove(("pre", "review"))
    assert mode(graph, "review", "sqe", handed()) == "readonly"
    graph["connections"].append(("handin", "review"))
    assert mode(graph, "review", "sqe", handed()) == "readonly"


def test_everyone_else_and_every_other_state_only_reads():
    assert mode(REVIEWING, "review", "supplier", handed()) == "readonly"  # not the node's owner
    assert mode(REVIEWING, "board", "chair", handed()) == "readonly"  # the node has not begun
    beside = flow(*REVIEWING["nodes"], connections=(("start", "handin"), ("start", "plan"), ("handin", "review")))
    assert mode(beside, "plan", "planner", handed()) == "readonly"  # a node running beside the hand-in node
    for handoff in (
        handed(handin="refused"),
        handed(handin="unknown"),
        handed(handin=None),
        handed(review_state="node_pending"),
        handed(review_state="done"),
        handed(review_state="returned"),
        handed(voided="reopened"),
        handed(voided="returned"),
    ):
        assert mode(REVIEWING, "review", "sqe", handoff) == "readonly", handoff
    # A node id that names no node, or two of them, is nobody's to confirm.
    twice = flow(node("handin", "done"), node("review", "ongoing", ["sqe"], id="x"), node("x", "ongoing", ["sqe"]))
    assert mode(REVIEWING, "gone", "sqe", handed()) == mode(twice, "x", "sqe", handed()) == "readonly"


def test_without_the_workflow_or_its_connections_nobody_confirms():
    assert mode(None, "review", "sqe", handed()) == "readonly"
    # Which node follows the hand-in node cannot be told: its owner is not asked to confirm, as nobody may release then.
    unread = {"nodes": REVIEWING["nodes"], "connections": None}
    assert mode(unread, "review", "sqe", handed()) == mode(unread, "plan", "planner", handed()) == "readonly"
    assert mode(unread, "board", "chair", handed()) == mode(unread, "review", "planner", handed()) == "readonly"
    assert mode(unread, "handin", "supplier", handed()) == "submit"
    # Connections that were read and lead nowhere from the hand-in node make no node its successor.
    assert mode({**unread, "connections": []}, "review", "sqe", handed()) == "readonly"


def test_the_decision_is_the_strictest_stance_and_approved_when_there_is_nothing_to_take_a_stance_on():
    assert overall([]) == overall(["approved", "approved"]) == "approved"
    assert overall(["approved", "conditional", "approved"]) == "conditional"
    assert overall(["conditional", "rejected", "approved"]) == overall(iter(["rejected"])) == "rejected"


SHEET = Sheet(
    groups=(
        Group(
            "g1", "file", "控制计划", "U08-CP.xlsx", (Row("2-1", "工作表「CP」C3", "检验频次没有填写", "需要：填写检验频次。", "《控制计划》第 3 条"), Row("2-2", "", "缺少批准签字", "补签。", "")), 2
        ),
        Group("g2", "file", "过程流程图", "PFD.pdf", (SeeAlso("2-1", "g1", "控制计划"),), 0),
        Group("missing", "missing", "缺少的文件", None, (Row("2-3", "", "缺少《图纸》（《控制计划》要用到）", "补交。", ""),), 1),
    ),
    checks=(Check("2-S1", "零件提交保证书", "PSW.pdf", "第 1 页", "第 1 页签字栏是否有供应商负责人签字？"), Check("2-S2", None, None, "", "核对提交的资料")),
)
MATERIALS = [
    {"field_key": "f_cp", "field_name": "7. 控制计划", "uid": "u1", "name": "U08-CP.xlsx", "type_code": "E08", "reference": False},
    {"field_key": "f_psw", "field_name": "18. 零件提交保证书", "uid": "u2", "name": "PSW.pdf", "type_code": "E18", "reference": False},
    {"field_key": "f_dr", "field_name": "1. 设计记录", "uid": "u3", "name": "图纸.pdf", "type_code": "图纸", "reference": True},
]


def test_a_round_leaves_its_checks_to_the_reviewer_each_with_the_field_its_file_sits_in():
    items = pending_items(SHEET, MATERIALS)
    assert items == [
        {"key": "2-S1", "number": "2-S1", "document": "零件提交保证书", "file": "PSW.pdf", "field_name": "18. 零件提交保证书", "location": "第 1 页", "text": "第 1 页签字栏是否有供应商负责人签字？"},
        {"key": "2-S2", "number": "2-S2", "document": None, "file": None, "field_name": None, "location": "", "text": "核对提交的资料"},
    ]
    # The same round read again, from what was kept of it, gives the same items under the same keys.
    assert pending_items(sheet_json(SHEET), MATERIALS) == items
    # A round kept before the fields were: the items without a field.
    assert [item["field_name"] for item in pending_items(SHEET, None)] == [None, None]


def test_a_round_released_by_hand_gives_everything_it_found_to_fix_too_before_its_checks():
    items = pending_items(SHEET, MATERIALS, released=True)
    assert [item["key"] for item in items] == ["2-1", "2-2", "2-3", "2-S1", "2-S2"] and len({item["key"] for item in items}) == 5
    # The problem and the clause it rests on; how to fix it is the supplier's line. A 「另见」 is no second item.
    assert items[0] == {
        "key": "2-1",
        "number": "2-1",
        "document": "控制计划",
        "file": "U08-CP.xlsx",
        "field_name": "7. 控制计划",
        "location": "工作表「CP」C3",
        "text": "检验频次没有填写（《控制计划》第 3 条）",
    }
    assert (items[1]["text"], items[1]["field_name"]) == ("缺少批准签字", "7. 控制计划")
    # A document a checker found missing sits in no field.
    assert items[2] == {"key": "2-3", "number": "2-3", "document": "缺少的文件", "file": None, "field_name": None, "location": "", "text": "缺少《图纸》（《控制计划》要用到）"}


def test_a_file_name_in_two_fields_names_neither_and_an_audited_file_names_its_field_before_one_only_compared():
    twice = [*MATERIALS, {"field_key": "f_x", "field_name": "17.5 追溯说明", "uid": "u4", "name": "PSW.pdf", "type_code": "E17", "reference": False}]
    compared = [*MATERIALS, {"field_key": "f_dr", "field_name": "1. 设计记录", "uid": "u5", "name": "U08-CP.xlsx", "type_code": "图纸", "reference": True}]
    assert pending_items(SHEET, twice)[0]["field_name"] is None
    assert pending_items(SHEET, compared, released=True)[0]["field_name"] == "7. 控制计划"


FORM = {
    "category": {"type": "select", "options": [{"label": "供应商原因", "value": "opt_supplier"}, {"label": "主机厂原因", "value": "opt_oem"}]},
    "deadline": True,
    "list": True,
    "fields": [{"field_key": "f_cp", "name": "7. 控制计划"}, {"field_key": "f_psw", "name": "18. 零件提交保证书"}],
}
NO_FIELDS = {"category": {"type": None, "options": []}, "deadline": False, "list": False, "fields": []}
ITEMS = pending_items(SHEET, MATERIALS)


def stances(*values):
    return [{"key": item["key"], "stance": stance, **({"words": words} if words is not None else {})} for item, (stance, words) in zip(ITEMS, values, strict=True)]


def refusal(request, items=ITEMS, form=FORM, stale=False):
    with pytest.raises(Refused) as caught:
        validate(request, items, form, stale)
    return caught.value.code


def test_a_review_takes_a_stance_on_exactly_the_rounds_items_and_its_decision_is_the_strictest():
    approved = validate({"request_id": "r", "node_id": "review", "items": stances(("approved", None), ("approved", " 可以 "))}, ITEMS, FORM)
    assert (approved["decision"], approved["category"], approved["deadline"]) == ("approved", None, None)
    assert approved["items"] == [{**ITEMS[0], "source": "system", "stance": "approved", "words": ""}, {**ITEMS[1], "source": "system", "stance": "approved", "words": "可以"}]
    # Nothing to take a stance on is still a review, and an approval.
    assert validate({}, [], NO_FIELDS) == {"decision": "approved", "items": [], "category": None, "deadline": None}

    rejected = validate({"items": stances(("conditional", None), ("rejected", "请在交付追溯一栏补上文字说明后\n重新提交")), "category": "opt_oem", "deadline": "2027-01-10"}, ITEMS, FORM)
    # Words are one line; a rejection needs neither a category nor a deadline, and keeps none.
    assert (rejected["decision"], rejected["items"][1]["words"], rejected["category"], rejected["deadline"]) == ("rejected", "请在交付追溯一栏补上文字说明后 重新提交", None, None)


def test_the_sqe_s_own_items_follow_the_rounds_and_may_name_a_bound_field():
    request = {
        "items": stances(("conditional", None), ("approved", None)),
        "added": [{"text": "控制计划的反应计划待下次变更时补充", "stance": "conditional", "field_key": "f_cp"}, {"text": "标签照片不清晰", "stance": "approved", "words": "下次注意"}],
        "category": "opt_supplier",
        "deadline": "2027-01-10",
    }
    review = validate(request, ITEMS, FORM)
    assert (review["decision"], review["category"], review["deadline"]) == ("conditional", "opt_supplier", "2027-01-10")
    assert [item["key"] for item in review["items"]] == ["2-S1", "2-S2", "added-1", "added-2"]
    assert review["items"][2] == {
        "key": "added-1",
        "source": "added",
        "field_key": "f_cp",
        "number": None,
        "document": None,
        "file": None,
        "field_name": "7. 控制计划",
        "location": "",
        "text": "控制计划的反应计划待下次变更时补充",
        "stance": "conditional",
        "words": "",
    }
    assert (review["items"][3]["field_name"], review["items"][3]["words"]) == (None, "下次注意")
    # A space with a text category takes the SQE's own words; one that configured neither asks for neither.
    text = {**FORM, "category": {"type": "text", "options": []}, "deadline": False}
    assert validate({**request, "category": " 模具待修 ", "deadline": None}, ITEMS, text)["category"] == "模具待修"
    assert validate({"items": request["items"]}, ITEMS, NO_FIELDS) == {"decision": "conditional", "items": review["items"][:2], "category": None, "deadline": None}


def test_a_request_of_another_shape_is_refused_as_invalid():
    good = stances(("approved", None), ("approved", None))
    bad = [
        None,
        [],
        {"items": "2-S1"},
        {"items": good, "added": {}},
        {"items": [*good[:1], "2-S2"]},
        {"items": [good[0], {**good[1], "stance": "maybe"}]},
        {"items": [good[0], {"stance": "approved"}]},
        {"items": [good[0], good[0], good[1]]},  # a stance on the same item twice
        {"items": [good[0], {**good[1], "words": 3}]},
        {"items": [good[0], {**good[1], "words": "长" * (WORDS_LIMIT + 1)}]},
        {"items": good, "added": [{"text": " ", "stance": "approved"}]},
        {"items": good, "added": [{"text": "补一条", "stance": "approved", "field_key": "f_unbound"}]},
        {"items": good, "added": [{"text": "补一条", "stance": "approved", "field_key": ["f_cp"]}]},
        {"items": good, "added": [{"text": "补一条"}]},
        {"items": good, "added": [{"text": "补一条", "stance": "approved"}] * 51},
    ]
    assert {refusal(request) for request in bad} == {"invalid_review_request"}
    # A conditional review without the category or deadline the space configured, or with ones it cannot write.
    conditional = {"items": stances(("conditional", None), ("approved", None)), "category": "opt_supplier", "deadline": "2027-01-10"}
    for change in ({"category": None}, {"category": "供应商原因"}, {"deadline": None}, {"deadline": "2027-1-10"}, {"deadline": "2027-02-30"}, {"deadline": "20270110"}, {"deadline": 20270110}):
        assert refusal({**conditional, **change}) == "invalid_review_request", change
    assert refusal({**conditional, "category": " "}, form={**FORM, "category": {"type": "text", "options": []}}) == "invalid_review_request"


def test_stances_on_other_items_than_the_rounds_and_a_rejection_without_words_are_refused():
    good = stances(("approved", None), ("approved", None))
    # One answer must never cover two different findings with the same reference.
    duplicate = {**ITEMS[1], "key": ITEMS[0]["key"]}
    assert refusal({"items": good[:1]}, items=[ITEMS[0], duplicate]) == "review_items_changed"
    assert refusal({"items": [{"key": "", "stance": "approved"}]}, items=[{**ITEMS[0], "key": ""}]) == "invalid_review_request"
    assert refusal({"items": good[:1]}) == refusal({"items": [*good, {"key": "2-S3", "stance": "approved"}]}) == refusal({}) == "review_items_changed"
    assert refusal({"items": [good[0], {"key": "1-S2", "stance": "approved"}]}) == "review_items_changed"
    assert refusal({"items": stances(("approved", None), ("rejected", None))}) == refusal({"items": stances(("approved", None), ("rejected", " \n "))}) == "review_words_required"
    assert refusal({"items": good, "added": [{"text": "补一条", "stance": "rejected"}]}) == "review_words_required"


def test_a_round_whose_files_changed_after_the_hand_in_is_only_rejected_with_one_sentence_that_names_no_field():
    approving = {"items": stances(("approved", None), ("approved", None))}
    assert refusal(approving, stale=True) == refusal({**approving, "note": "  "}, stale=True) == "review_materials_changed"
    # The items and anything added are not read: the files they were about are no longer the ones in the fields.
    review = validate({"items": [{"key": "gone", "stance": "approved"}], "added": "x", "note": "递交后文件有改动，\n请重新提交"}, ITEMS, FORM, stale=True)
    assert review == {
        "decision": "rejected",
        "items": [
            {
                "key": "note",
                "source": "note",
                "number": None,
                "document": None,
                "file": None,
                "field_name": None,
                "location": "",
                "text": STALE_TEXT,
                "stance": "rejected",
                "words": "递交后文件有改动， 请重新提交",
            }
        ],
        "category": None,
        "deadline": None,
    }
    assert returned_items(review["items"]) == [{"field_name": None, "file": None, "words": "递交后文件有改动， 请重新提交"}]
    assert rollback_reason(review["items"]) == "递交后文件有改动， 请重新提交"


def reviewed(*values, added=()):
    request = {"items": stances(*values), "added": list(added), "category": "opt_supplier", "deadline": "2027-01-10"}
    return validate(request, ITEMS, FORM)["items"]


def test_the_supplier_is_shown_the_field_and_the_sqe_s_words_of_each_rejected_item_never_its_text():
    items = reviewed(
        ("rejected", "请在交付追溯一栏补上文字说明后重新提交"), ("conditional", "下次补"), added=[{"text": "标签照片不清晰", "stance": "rejected", "words": "换一张清晰的照片", "field_key": "f_cp"}]
    )
    assert returned_items(items) == [
        {"field_name": "18. 零件提交保证书", "file": "PSW.pdf", "words": "请在交付追溯一栏补上文字说明后重新提交"},
        {"field_name": "7. 控制计划", "file": None, "words": "换一张清晰的照片"},
    ]
    assert returned_items(reviewed(("approved", None), ("conditional", None))) == []


def test_the_rollback_reason_is_the_sqe_s_words_one_after_another_and_cut_short_it_says_how_many_items_there_are():
    one = reviewed(("rejected", "请在交付追溯一栏补上文字说明后重新提交"), ("approved", "这句不是给供应商的"))
    assert rollback_reason(one) == "请在交付追溯一栏补上文字说明后重新提交"
    two = reviewed(("rejected", "请补签字。"), ("rejected", "日期写错了"), added=[{"text": "补一条", "stance": "rejected", "words": "日期写错了"}])
    # A sentence that ends is not given a second end; the same words are said once.
    assert rollback_reason(two) == "请补签字。日期写错了"
    long = reviewed(("rejected", "甲" * 200), ("rejected", "乙" * 200))
    reason = rollback_reason(long)
    assert len(reason) == ROLLBACK_REASON_LIMIT and reason.startswith("甲" * 200 + "；乙") and reason.endswith("…（共 2 项）")
    assert rollback_reason(long, 1000) == "甲" * 200 + "；" + "乙" * 200 and rollback_reason(long, 20) == "甲" * 12 + "…（共 2 项）"


def test_every_stance_is_written_to_the_checks_record_under_marks_both_the_round_and_the_review_know():
    items = reviewed(
        ("conditional", "下次变更时补 @all"),
        ("approved", None),
        added=[{"text": "控制计划的反应计划待下次变更时补充", "stance": "conditional", "field_key": "f_cp"}, {"text": "标签照片*不清晰*", "stance": "approved"}],
    )
    text = checks_markdown(2, items)
    assert text == (
        "**第 2 轮评审结果：条件认可**\n\n"
        "第 2 轮有 4 项，SQE 的表态如下。\n\n"
        # What a person wrote can become no mention and no emphasis.
        "2-S1）【条件认可】零件提交保证书（PSW.pdf）第 1 页：第 1 页签字栏是否有供应商负责人签字？（SQE：下次变更时补 ＠all）\n\n"
        "2-S2）【认可】核对提交的资料\n\n"
        "补 1）【条件认可】7. 控制计划：控制计划的反应计划待下次变更时补充\n\n"
        "补 2）【认可】标签照片＊不清晰＊\n"
    )
    # The review's own mark is not in the record the round wrote (so the review is written over it), and the round's
    # opening words (``meego_writeback.checks_marks``) are in the review's (so the round's writeback leaves it).
    assert review_marks(2) == ("第 2 轮评审结果",) and review_marks(2)[0] in text and "第 2 轮有 " in text
    assert review_marks(2)[0] not in "**第 2 轮有 2 项待 SQE 判断，在评审节点的「PPAP 预审」控件里逐项表态。**\n" and review_marks(12)[0] not in text
    none = checks_markdown(3, [])
    assert none == "**第 3 轮评审结果：完全认可**\n\n第 3 轮没有要 SQE 核对的项。\n" and "第 3 轮没有要 SQE 核对的项" in none
    stale = validate({"note": "递交后文件有改动"}, ITEMS, FORM, stale=True)["items"]
    assert checks_markdown(2, stale) == "**第 2 轮评审结果：不认可**\n\n第 2 轮有 1 项，SQE 的表态如下。\n\n【不认可】递交之后文件改过（SQE：递交后文件有改动）\n"
    # A document a checker found missing is read by its group, an item in a file by the file.
    released = [{**item, "source": "system", "stance": "rejected", "words": "补交图纸"} for item in pending_items(SHEET, MATERIALS, released=True)[1:3]]
    assert checks_markdown(2, released).endswith(
        "2-2）【不认可】控制计划（U08-CP.xlsx）：缺少批准签字（SQE：补交图纸）\n\n2-3）【不认可】缺少的文件：缺少《图纸》（《控制计划》要用到）（SQE：补交图纸）\n"
    )


def test_long_review_keeps_each_stance_and_the_reviewers_own_words():
    items = [
        {
            "key": f"2-S{index}",
            "source": "system",
            "number": f"2-S{index}",
            "document": "控制计划",
            "file": "CP.xlsx",
            "field_name": "7. 控制计划",
            "location": "",
            "text": "核对" * 30,
            "stance": "approved",
            "words": "",
        }
        for index in range(1, 31)
    ]
    for item in items:
        item["words"] = item["number"] + "的原话" * 400
    whole = checks_markdown(2, items)
    for item in items:
        assert item["words"] in whole
    assert whole.count("【认可】") == len(items)


def test_the_condition_list_holds_exactly_the_conditionally_approved_items_and_the_same_review_gives_the_same_bytes():
    items = reviewed(
        ("conditional", "下次变更时补"),
        ("approved", "不进清单"),
        added=[{"text": "=1+1", "stance": "conditional", "field_key": "f_cp"}, {"text": "不认可的不进清单", "stance": "rejected", "words": "重交"}],
    )
    data = list_workbook(2, items)
    assert list_workbook(2, [dict(item) for item in items]) == data and list_workbook(3, items) != data
    # No entry carries the time it was written at.
    with ZipFile(BytesIO(data)) as archive:
        assert {info.date_time for info in archive.infolist()} == {(1980, 1, 1, 0, 0, 0)}
    book = load_workbook(BytesIO(data))
    (sheet,) = book.worksheets
    rows = [tuple(cell.value for cell in row) for row in sheet.iter_rows()]
    assert sheet.title == "第2轮条件认可清单" and rows == [
        LIST_HEADER,
        ("2-S1", "零件提交保证书", "PSW.pdf", "18. 零件提交保证书", "第 1 页", "第 1 页签字栏是否有供应商负责人签字？", "下次变更时补"),
        # The SQE's own item; what they typed is text, never a formula.
        ("补 1", None, None, "7. 控制计划", None, "=1+1", None),
    ]
    assert sheet["F3"].data_type == "s"
    # No conditional item: the header alone.
    empty = load_workbook(BytesIO(list_workbook(2, reviewed(("approved", None), ("approved", None)))))
    assert [tuple(cell.value for cell in row) for row in empty.active.iter_rows()] == [LIST_HEADER]
    assert list_name(2) == "PPAP条件认可清单-第2轮.xlsx" and list_name(2) != list_name(12)


def test_native_return_keeps_each_target_and_never_truncates_or_activates_user_markup():
    returned = [
        {"field_name": "附件", "file": "A_v1.pdf", "words": "更换 @所有人"},
        {"field_name": "附件", "file": "B.pdf", "words": "[说明](https://example.com)"},
        {"field_name": None, "file": None, "words": "请重新提交"},
    ]
    text = returned_markdown(2, returned)
    assert text and "附件 · A_v1.pdf：更换" in text and "附件 · B.pdf：" in text and "请重新提交" in text
    assert "@" not in text and "https://" not in text and "None" not in text
    long = [{"words": "整改" * 18000}, {"words": "请补齐最后一项"}]
    assert all(item["words"] in returned_markdown(2, long) for item in long)
