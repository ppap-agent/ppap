"""The warrant proof binds each applicable condition to its original field."""

from datetime import date

import pytest
from audit.engine.checkers.psw_visual_evidence import prove_psw_observation
from audit.proofs import ScopeDefect, UnreadGap

_TODAY = date(2026, 10, 2)
_OPTIONS = dict(disposition_visible=True, approved_checked=False, conditional_checked=False, rejected_checked=False)
_SUBMISSION = dict.fromkeys(("dimensional_checked", "appearance_checked", "material_functional_checked", "statistical_checked", "requirements_yes_checked"), True)


@pytest.mark.parametrize("rule", (8, 9, 10))
@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, "NG"),
        ({"disposition_visible": False, "rejected_checked": None}, "NG"),
        ({"disposition_visible": None}, "UNABLE"),
        ({"approved_checked": True, "conditional_checked": True, "rejected_checked": None}, "NG"),
        ({"approved_checked": None}, "UNABLE"),
        ({"rejected_checked": True}, "PASS"),
    ],
)
def test_each_rule_requires_a_unique_disposition(psw_facts, rule, overrides, expected):
    facts = psw_facts(**(_OPTIONS | overrides))
    proof = prove_psw_observation(rule, facts, rule_text="认可情况须恰好勾选一个选项。")
    assert proof.status == expected
    if overrides.get("disposition_visible") is False:
        assert proof.cited_sources() == (facts["disposition_visible"].source,)
    if overrides.get("approved_checked") is True:
        (point,) = proof.proof_points()
        assert point.sources == tuple(facts[field].source for field in ("approved_checked", "conditional_checked"))


@pytest.mark.parametrize(("rule", "selected"), ((8, "conditional_checked"), (9, "approved_checked"), (10, "approved_checked")))
def test_unselected_branch_does_not_require_its_fields(psw_facts, rule, selected):
    facts = psw_facts(**(_OPTIONS | {selected: True}), approval_date=None, comments_present=False)
    proof = prove_psw_observation(rule, facts, rule_text="只检查适用分支。")
    assert proof.status == "PASS"
    assert set(proof.cited_sources()) == {facts[field].source for field in _OPTIONS}


@pytest.mark.parametrize("field", tuple(_SUBMISSION))
@pytest.mark.parametrize(("value", "expected"), ((False, "NG"), (None, "UNABLE"), (True, "PASS")))
def test_approved_requires_each_submission_result(psw_facts, field, value, expected):
    facts = psw_facts(**(_OPTIONS | {"approved_checked": True} | _SUBMISSION | {field: value}))
    proof = prove_psw_observation(8, facts, rule_text="批准时逐项勾选提交结果。")
    assert proof.status == expected
    if value is not True:
        (point,) = proof.proof_points()
        assert point.sources == (facts[field].source,)


def test_unchecked_and_unread_boxes_remain_distinct(psw_facts):
    facts = psw_facts(**(_OPTIONS | {"approved_checked": True} | _SUBMISSION | {"dimensional_checked": False, "appearance_checked": None}))
    proof = prove_psw_observation(8, facts, rule_text="批准时逐项勾选提交结果。")
    defect, gap = proof.proof_points()
    assert proof.status == "NG"
    assert isinstance(defect, ScopeDefect) and defect.sources == (facts["dimensional_checked"].source,)
    assert isinstance(gap, UnreadGap) and gap.sources == (facts["appearance_checked"].source,)


@pytest.mark.parametrize(
    ("value", "policy", "expected"),
    [
        ("2026年7月2日", "written_ymd", "PASS"),
        ("20261002", "written_ymd", "PASS"),
        ("20260939", "written_ymd", "NG"),
        ("2026-07-01", "required_date", "NG"),
        ("2026-10-03", "required_date", "NG"),
        (date(2026, 10, 2), "required_date", "PASS"),
        ("2026-09-39", "required_date", "NG"),
        ("2026-09-129", "written_ymd", "NG"),
        ("2026-02-30", "written_ymd", "NG"),
        ("待定", "written_ymd", "UNABLE"),
        ("待定", "required_date", "NG"),
        ("", "written_ymd", "UNABLE"),
        ("", "required_date", "NG"),
        (None, "required_date", "UNABLE"),
    ],
)
def test_date_uses_the_whole_written_value_and_frozen_blank_policy(psw_facts, value, policy, expected):
    facts = psw_facts(**(_OPTIONS | {"conditional_checked": True}), approval_date=value)
    proof = prove_psw_observation(9, facts, rule_text="条件批准时检查认可日期。", date_policy=policy, today=_TODAY)
    assert proof.status == expected
    assert facts["approval_date"].source in proof.cited_sources()
    if expected != "PASS":
        (point,) = proof.proof_points()
        assert point.sources == (facts["approval_date"].source,)


@pytest.mark.parametrize(("facts", "expected"), (({}, "UNABLE"), ({"comments_present": None}, "UNABLE"), ({"comments_present": False}, "NG"), ({"comments_present": True}, "PASS")))
def test_conditional_comments_keep_known_empty_separate_from_unread(psw_facts, facts, expected):
    proof = prove_psw_observation(10, psw_facts(**(_OPTIONS | {"conditional_checked": True} | facts)), rule_text="条件批准须填写补充评论。")
    assert proof.status == expected


@pytest.mark.parametrize(
    ("rule", "facts", "expected"),
    [
        (8, {"status": "PASS"}, "UNABLE"),
        (7, {"status": "PASS"}, "UNABLE"),
        (7, {"status": "NG", "submission_other_present": True}, "PASS"),
        (7, {"submission_other_present": False, "submission_any_checked": False}, "NG"),
        (3, {"psw_stamp_present": True, "psw_stamp_ending_text": "专用章", "psw_stamp_ends_with_company": True, "authorization_table_present": False}, "NG"),
        (3, {"psw_stamp_present": True, "psw_stamp_ending_text": None, "psw_stamp_ends_with_company": True, "authorization_table_present": False}, "UNABLE"),
        (3, {"psw_stamp_present": False, "psw_stamp_ending_text": None, "authorization_table_present": False}, "NG"),
    ],
)
def test_only_established_predicates_determine_the_clause(psw_facts, rule, facts, expected):
    assert prove_psw_observation(rule, psw_facts(**facts), rule_text="检查保证书对应字段。").status == expected


@pytest.mark.parametrize(("present", "text"), ((False, "公司"), (True, "")))
@pytest.mark.parametrize("rule", (3, 5))
def test_conflicting_stamp_presence_and_text_is_an_evidence_gap(psw_facts, rule, present, text):
    facts = psw_facts(psw_stamp_present=present, psw_stamp_ending_text=text, authorized_signature_present=True, authorization_table_present=False)
    proof = prove_psw_observation(rule, facts, rule_text="核验保证书印章。")
    assert proof.status == "UNABLE"
    (gap,) = proof.proof_points()
    assert set(gap.sources) == {facts["psw_stamp_present"].source, facts["psw_stamp_ending_text"].source}
