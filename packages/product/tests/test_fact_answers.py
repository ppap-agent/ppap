"""Positive deterministic recovery of existing frozen original facts."""

from copy import deepcopy

from audit.fact_questions import BooleanFactEvaluation, FactQuestion
from product.store.fact_answers import _questions, _recompute, _results


def machine():
    question = FactQuestion(file_version_id="original", field="visual.sop", prompt="SOP是否选中？", answer_type="boolean", locator={"kind": "pdf_page", "page": 1})
    evaluation = BooleanFactEvaluation(file_version_id="original", facts={"visual.sop": None, "visual.signature": True}, description="SOP和签字")
    return [
        {
            "item_key": "original:R1",
            "status": "UNABLE",
            "suggestions": "请核对",
            "locator": {"file_version_id": "original", "rule_item_id": "R1", "semantic": {"fact_questions": [question.model_dump()], "fact_evaluation": evaluation.model_dump()}},
        },
        {"item_key": "original:R2", "status": "PASS", "suggestions": "已核实", "locator": {"file_version_id": "original", "rule_item_id": "R2"}},
    ]


def test_one_answer_only_recomputes_its_dependent_result():
    findings = machine()
    original = deepcopy(findings)
    question = _questions(findings, {"original"})[0]
    answer = {
        "operation_id": "answer-1",
        "file_version_id": "original",
        "field": question["field"],
        "value": True,
        "answered_by": "alice",
        "answered_at": "2026-11-07T00:00:00+00:00",
        "locator": question["locator"],
    }
    results = _recompute(findings, question, [answer])
    assert len(results) == 1
    assert results[0]["status"] == "PASS"
    assert results[0]["item_key"] == "original:R1"
    assert results[0]["confirmed_by"] == ["alice"]
    assert results[0]["sources"] == [{key: answer[key] for key in ("file_version_id", "field", "locator", "answered_by", "answered_at", "value")}]
    assert _results([{"results": results}]) == results
    assert findings == original


def test_false_answer_verifies_frozen_when_false_proof_and_projects_supplier_actions():
    from audit.models import EvidenceSource, PdfPage
    from audit.proofs import NonEmptyExpect, TargetDefect
    from product.opinion_sheet import build_opinion
    from product.store.task_view import round_file_audits, round_read_view

    source = EvidenceSource(file_version_id="original", kind="visual", locator=PdfPage(page=1), excerpt="签字栏未识别")
    defect_r1 = TargetDefect(point_id="sig-1", field="供应商签字", source=source, actual="", expect=NonEmptyExpect(), rule_quote="须有供应商签字")
    defect_r2 = TargetDefect(point_id="sig-2", field="负责人签字", source=source, actual="", expect=NonEmptyExpect(), rule_quote="须有负责人签字")
    q1 = FactQuestion(file_version_id="original", field="visual.signature", prompt="签字栏是否已签字？", answer_type="boolean", locator={"kind": "pdf_page", "page": 1}, when_false=defect_r1)
    q2 = FactQuestion(file_version_id="original", field="visual.signature", prompt="签字栏是否已签字？", answer_type="boolean", locator={"kind": "pdf_page", "page": 1}, when_false=defect_r2)
    eval_r1 = BooleanFactEvaluation(file_version_id="original", facts={"visual.signature": None}, description="供应商签字", when_false={"visual.signature": defect_r1})
    eval_r2 = BooleanFactEvaluation(file_version_id="original", facts={"visual.signature": None}, description="负责人签字", when_false={"visual.signature": defect_r2})

    findings = [
        {
            "item_key": "original:rule:R1",
            "status": "UNABLE",
            "suggestions": "待人工确认",
            "locator": {
                "file_version_id": "original",
                "rule_item_id": "R1",
                "semantic": {
                    "rule_version_id": "rule-v1",
                    "clause_id": "R1",
                    "rule_text": "保证书须有供应商签字",
                    "sources": [source.model_dump(mode="json")],
                    "diagnostic_schema_version": "2",
                    "proof_points": [{"kind": "unread_gap", "point_id": "gap", "scope_label": "签字栏", "reason": "扫描模糊", "sources": [source.model_dump(mode="json")]}],
                    "fact_questions": [q1.model_dump(mode="json")],
                    "fact_evaluation": eval_r1.model_dump(mode="json"),
                },
            },
        },
        {
            "item_key": "original:rule:R2",
            "status": "UNABLE",
            "suggestions": "待人工确认",
            "locator": {
                "file_version_id": "original",
                "rule_item_id": "R2",
                "semantic": {
                    "rule_version_id": "rule-v1",
                    "clause_id": "R2",
                    "rule_text": "保证书须有负责人签字",
                    "sources": [source.model_dump(mode="json")],
                    "diagnostic_schema_version": "2",
                    "fact_questions": [q2.model_dump(mode="json")],
                    "fact_evaluation": eval_r2.model_dump(mode="json"),
                },
            },
        },
    ]

    # Shared question with per-clause when_false must merge cleanly without colliding or leaking when_false.
    questions = _questions(findings, {"original"})
    assert len(questions) == 1
    assert "when_false" not in questions[0]
    assert questions[0]["clause_ids"] == ["R1", "R2"]

    answer = {
        "operation_id": "answer-false",
        "file_version_id": "original",
        "field": "visual.signature",
        "value": False,
        "answered_by": "sqe-1",
        "answered_at": "2026-12-11T00:00:00+00:00",
        "locator": questions[0]["locator"],
    }
    recomputed = _recompute(findings, questions[0], [answer], allowed_versions={"original"})
    assert [row["status"] for row in recomputed] == ["NG", "NG"]
    assert [row["proof_points"][0]["point_id"] for row in recomputed] == ["sig-1", "sig-2"]

    round_data = {
        "id": "round-1",
        "execution": "completed",
        "result_attempt": 1,
        "inputs": [
            {
                "file_version_id": "original",
                "role": "target",
                "rule": {
                    "id": "rule-v1",
                    "body": {"type": "零件提交保证书", "rules": [{"id": "R1", "rule_to_check": "保证书须有供应商签字"}, {"id": "R2", "rule_to_check": "保证书须有负责人签字"}]},
                },
            }
        ],
        "findings": findings,
        "fact_results": {row["item_key"]: row for row in recomputed},
    }
    view = round_read_view(round_data, {"original": {"id": "original", "original_filename": "PSW.pdf", "document_type": "零件提交保证书"}})
    checks = view["files"][0]["audit"]["checks"]
    assert checks[0]["finding"]["status"] == "UNABLE" and checks[0]["outcome"] == "NG"
    assert "proof_points" not in checks[0]["confirmation"]
    assert [a["problem"] for a in checks[0]["diagnostic_actions"]] == ["“供应商签字”没有填写"]
    assert [a["problem"] for a in checks[1]["diagnostic_actions"]] == ["“负责人签字”没有填写"]

    from documents.diagnostic_actions import diagnostic_is_complete

    audits = round_file_audits(round_data, {"original"}, for_report=True)
    assert diagnostic_is_complete(audits["original"]["checks"][0]) is True
    opinion = build_opinion(
        number=1,
        audits=audits,
        files=[{"file_version_id": "original", "original_filename": "PSW.pdf", "document_type": "零件提交保证书"}],
        round_inputs=round_data["inputs"],
        customer="UAES",
    )
    assert opinion.conclusion == "NG"
    assert "“供应商签字”没有填写" in opinion.markdown and "“负责人签字”没有填写" in opinion.markdown
    assert "其余要求" not in opinion.markdown

    # When a sibling unknown fact on the same clause remains unanswered, completeness stays False.
    partial_eval = BooleanFactEvaluation(
        file_version_id="original",
        facts={"visual.signature": None, "visual.seal": None},
        description="供应商签字与盖章",
        when_false={"visual.signature": defect_r1},
    )
    partial_finding = deepcopy(findings[:1])
    partial_finding[0]["locator"]["semantic"]["fact_evaluation"] = partial_eval.model_dump(mode="json")
    partial_recomputed = _recompute(partial_finding, {**questions[0], "item_keys": ["original:rule:R1"]}, [answer], allowed_versions={"original"})
    assert partial_recomputed[0]["status"] == "NG"
    assert [p["kind"] for p in partial_recomputed[0]["proof_points"]] == ["target_defect", "unread_gap"]
    partial_round = {**round_data, "findings": partial_finding, "fact_results": {row["item_key"]: row for row in partial_recomputed}}
    partial_audits = round_file_audits(partial_round, {"original"}, for_report=True)
    assert diagnostic_is_complete(partial_audits["original"]["checks"][0]) is False

    # Tampered rule_quote in when_false is rejected by ProofChecker rather than published.
    tampered = deepcopy(findings[:1])
    tampered[0]["locator"]["semantic"]["rule_text"] = "与预冻结引文不符的条文"
    bad = _recompute(tampered, {**questions[0], "item_keys": ["original:rule:R1"]}, [answer], allowed_versions={"original"})
    assert bad[0]["status"] == "ERR" and "proof_points" not in bad[0]


def test_v2_fact_answers_require_verified_proof_for_pass_and_ng_and_keep_sibling_questions_open():
    from audit.models import EvidenceSource, PdfPage
    from audit.proofs import ClauseProof, NonEmptyExpect, TargetDefect
    from product.store.fact_answers import _has_open_facts

    source = EvidenceSource(file_version_id="original", kind="visual", locator=PdfPage(page=1), excerpt="签字区")
    defect_sig = TargetDefect(point_id="sig", field="供应商签字", source=source, actual="", expect=NonEmptyExpect(), rule_quote="须有供应商签字")
    defect_seal = TargetDefect(point_id="seal", field="供应商盖章", source=source, actual="", expect=NonEmptyExpect(), rule_quote="须加盖公章")
    q_sig = FactQuestion(file_version_id="original", field="visual.sig", prompt="是否已签字？", answer_type="boolean", locator={"kind": "pdf_page", "page": 1}, when_false=defect_sig)
    q_seal = FactQuestion(file_version_id="original", field="visual.seal", prompt="是否已盖章？", answer_type="boolean", locator={"kind": "pdf_page", "page": 1}, when_false=defect_seal)
    evaluation = BooleanFactEvaluation(
        file_version_id="original",
        facts={"visual.sig": None, "visual.seal": None},
        description="签字与盖章",
        when_false={"visual.sig": defect_sig, "visual.seal": defect_seal},
    )
    finding = {
        "item_key": "original:rule:R1",
        "status": "UNABLE",
        "suggestions": "待确认",
        "locator": {
            "file_version_id": "original",
            "rule_item_id": "R1",
            "semantic": {
                "rule_version_id": "rule-v1",
                "clause_id": "R1",
                "rule_text": "须有供应商签字，且须加盖公章",
                "sources": [source.model_dump(mode="json")],
                "diagnostic_schema_version": "2",
                "fact_questions": [q_sig.model_dump(mode="json"), q_seal.model_dump(mode="json")],
                "fact_evaluation": evaluation.model_dump(mode="json"),
            },
        },
    }
    qs = _questions([finding], {"original"})
    assert [q["field"] for q in qs] == ["visual.sig", "visual.seal"]

    # 1. Answering False to the first question produces NG + unread_gap, keeping the sibling question open.
    ans_sig_false = {
        "operation_id": "op-1",
        "file_version_id": "original",
        "field": "visual.sig",
        "value": False,
        "answered_by": "sqe-1",
        "answered_at": "2026-12-11T00:00:00+00:00",
        "locator": qs[0]["locator"],
    }
    first = _recompute([finding], qs[0], [ans_sig_false], allowed_versions={"original"})[0]
    assert first["status"] == "NG"
    assert _has_open_facts(first) is True

    # Answering the second question settles the remaining unread_gap.
    ans_seal_false = {**ans_sig_false, "operation_id": "op-2", "field": "visual.seal", "locator": qs[1]["locator"]}
    both_false = _recompute([finding], qs[1], [ans_sig_false, ans_seal_false], allowed_versions={"original"})[0]
    assert both_false["status"] == "NG"
    assert [p["point_id"] for p in both_false["proof_points"]] == ["sig", "seal"]
    assert _has_open_facts(both_false) is False

    # Each question can also carry an independently required defect without a clause-wide formula.
    independent = deepcopy(finding)
    independent["locator"]["semantic"].pop("fact_evaluation")
    seal_present = {**ans_seal_false, "value": True}
    forward = _recompute([independent], qs[1], [ans_sig_false, seal_present], allowed_versions={"original"})[0]
    reverse = _recompute([independent], qs[0], [seal_present, ans_sig_false], allowed_versions={"original"})[0]
    assert forward["status"] == reverse["status"] == "NG"
    assert forward["clause_proof"] == reverse["clause_proof"]
    assert [p["point_id"] for p in forward["proof_points"]] == ["sig"]

    # 2. Answering True to all facts builds a verified Met ClauseProof.
    ans_sig_true = {**ans_sig_false, "operation_id": "op-3", "value": True}
    ans_seal_true = {**ans_seal_false, "operation_id": "op-4", "value": True}
    passed = _recompute([finding], qs[1], [ans_sig_true, ans_seal_true], allowed_versions={"original"})[0]
    assert passed["status"] == "PASS"
    assert ClauseProof.model_validate(passed["clause_proof"]).status == "PASS"

    # 3. In Schema v2, a False answer with no bound when_false defect cannot publish an unproven NG.
    unbound_q = FactQuestion(file_version_id="original", field="visual.sig", prompt="是否已签字？", answer_type="boolean", locator={"kind": "pdf_page", "page": 1})
    unbound_eval = BooleanFactEvaluation(file_version_id="original", facts={"visual.sig": None}, description="签字")
    unbound_finding = deepcopy(finding)
    unbound_finding["locator"]["semantic"]["fact_questions"] = [unbound_q.model_dump(mode="json")]
    unbound_finding["locator"]["semantic"]["fact_evaluation"] = unbound_eval.model_dump(mode="json")
    unbound_qs = _questions([unbound_finding], {"original"})
    still_unable = _recompute([unbound_finding], unbound_qs[0], [ans_sig_false], allowed_versions={"original"})[0]
    assert still_unable["status"] == "UNABLE"
